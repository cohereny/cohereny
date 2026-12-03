"""
kernel/retention.py

What data Cohereny keeps, in which retention class, and for how long (CHY-17, ADR-046).

Two halves that change at different speeds:

  the inventory    which table belongs to which retention class, and which of
                   its columns are content. Code: it changes only with the
                   schema, and a new table comes with a migration anyway.
                   tests/test_retention.py fails when a table the migrations
                   create is missing here — whoever adds one has to say how
                   long it stays, or it would silently escape every period.
  the periods      how long a class is kept. Configuration: rows in
                   retention_policies, changed through the admin API and
                   audited. They differ by scenario — a credit process keeps
                   longer than a study aid — so they are set per scope, and the
                   nearest declaration on the scope chain applies.

**The content of a run expires before its trace.** `run_content` is what went
in and came out — inputs, outputs, free text — and it is cleared. `run_trace`
is the row itself: who started what, which model answered, who decided at the
gate. It is deleted later; Art. 26(6) of the AI Act asks deployers of
high-risk systems to keep the logs for at least six months.

**Only the two run classes take a period.** The audit log, context blocks and
benchmark measurements refuse UPDATE and DELETE by trigger — since CHY-85 also
against the application, which neither owns them nor holds DELETE on them.
Whether they need a period at all, and how one would delete past the trigger,
is CHY-242. Accounts leave through anonymization (ADR-016). A period nothing
could act on would be a promise the system does not keep, so those classes say
why instead.

"Retention class", not "data class": that name belongs to the privacy level of
a scope (ADR-041). One thing, one name.

**Two rule sets hold a period against the workflows that run under it.** A
high-risk workflow keeps trace and content six months (CHY-266, Art. 26(6) AI
Act) — a fixed floor. A scope in GxP mode asks for no number at all (CHY-302,
E3): how long a record is kept is the regulated user's decision, and what the
product prevents is that nobody made it. There the content period is one
somebody set, the trace is never shorter than the content, and neither is
shortened while a workflow is active. Both are checked on the two sides they
have — activating a workflow, changing a period — under one lock.

**The inventory also says what the application may do to each table** (CHY-85,
ADR-009). Migration 033 grants exactly that to the role `cohereny_app`, and
nothing more: the application owns no table, because an owner may switch off
the triggers that keep the audit log and the blocks append-only.
tests/test_app_privileges.py holds migration 033 to this list, and the
integration suite holds the database to it — a table nobody decided about fails
both.

Owned by the kernel like the audit log and the scopes: every context has rows
in it, and the kernel names their tables as strings without importing any of
them (ADR-030). Purging them is the business of the context that owns each
table.
"""
from __future__ import annotations

import enum
import hashlib
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

import asyncpg

from kernel import gxp_mode, redaction, scopes
from kernel.access import require
from kernel.audit import (
    ACTION_RETENTION_POLICY_CHANGED,
    ACTION_RETENTION_PURGED,
    read_entries,
    target_ref,
    write_audit,
)
from kernel.errors import (
    GxpContentPeriodNotSet,
    GxpPeriodShortened,
    GxpTraceShorterThanContent,
    HighRiskPeriodTooShort,
    ReasonRequiredInGxpMode,
    RetentionOverrideNotFound,
    ScopeNotFound,
)
from kernel.identity import Caller, resolve_actor
from kernel.schema import (
    ExternalStoreOut,
    RetentionClassOut,
    RetentionOverrideRemoval,
    RetentionOverview,
    RetentionPolicy,
    RetentionPolicySet,
    RetentionTable,
)


class RetentionClass(enum.StrEnum):
    """How long something stays, by what it is."""

    RUN_CONTENT = "run_content"
    RUN_TRACE = "run_trace"
    AUDIT = "audit"
    ACCOUNTS = "accounts"
    CONTEXT = "context"
    STRUCTURE = "structure"
    MEASUREMENTS = "measurements"


@dataclass(frozen=True)
class ClassRule:
    """What a retention class is and what a purge may do to it."""

    description: str
    action: str
    #: Why there is no period, for the classes that take none.
    reason: str | None = None

    @property
    def configurable(self) -> bool:
        return self.reason is None


RULES: dict[RetentionClass, ClassRule] = {
    RetentionClass.RUN_CONTENT: ClassRule(
        "What went into a run and came out: inputs, outputs, free-text reasons "
        "and comments. Cleared when the period ends; the run's trace stays.",
        "clear",
    ),
    RetentionClass.RUN_TRACE: ClassRule(
        "The run itself: who started it, which model answered, who decided at "
        "the gate and when. Deleted when the period ends.",
        "delete",
    ),
    RetentionClass.AUDIT: ClassRule(
        "The audit log and its hash chain (CHY-290).",
        "none",
        "Refuses UPDATE and DELETE by trigger, and the application holds neither "
        "right (CHY-85). Whether it needs a period, and a deletion path for one, "
        "is CHY-242.",
    ),
    RetentionClass.ACCOUNTS: ClassRule(
        "Actors and their scope memberships.",
        "none",
        "An account leaves through anonymization (POST /v1/admin/actors/{ref}/"
        "anonymize, ADR-016), not after a period. The time of its last request "
        "(last_seen_at, CHY-288) is overwritten, never kept as history, and goes "
        "with the anonymization.",
    ),
    RetentionClass.CONTEXT: ClassRule(
        "Curated material: context blocks, governance keys, the question bank, "
        "learning proposals.",
        "none",
        "Context blocks refuse UPDATE and DELETE by trigger: their history is the "
        "record of what applied when. The author's identity leaves through "
        "anonymization.",
    ),
    RetentionClass.STRUCTURE: ClassRule(
        "How the installation is set up: scopes, workflow definitions, "
        "configuration, these periods.",
        "none",
        "Configuration, not personal data; it is changed, not expired.",
    ),
    RetentionClass.MEASUREMENTS: ClassRule(
        "Benchmark runs, measurements and reports (ADR-043).",
        "none",
        "Measurements refuse UPDATE and DELETE by trigger; drift detection needs "
        "their history (ADR-044), and anchors are curated test cases, not user "
        "data.",
    ),
}


#: A table privilege the application can be granted. Nothing else is ever
#: granted to it: no TRUNCATE, REFERENCES or TRIGGER, and no ownership.
Privilege = Literal["SELECT", "INSERT", "UPDATE", "DELETE"]

#: The two privileges most tables share; the rest are spelled out per table.
READ: tuple[Privilege, ...] = ("SELECT",)
APPEND: tuple[Privilege, ...] = ("SELECT", "INSERT")


@dataclass(frozen=True)
class TableEntry:
    """One table: whose it is, what class its rows are, which columns are content,
    and what the application may do to it."""

    owner: str
    row_class: RetentionClass
    #: Columns cleared as `run_content` while the row stays as `run_trace`.
    content_columns: tuple[str, ...] = ()
    #: Granted to `cohereny_app` by migration 033 (CHY-85). Required: a table
    #: nobody decided about would otherwise get nothing and fail at run time,
    #: or everything and hold no line.
    access: tuple[Privilege, ...] = field(kw_only=True)
    #: UPDATE granted on these columns only, never on the row (`GRANT UPDATE (…)`).
    #: A table privilege covers every column, those added later included; a table
    #: listed here has no UPDATE in `access`. review_votes: a vote may lose its
    #: reason to the purge and nothing else about it may change (CHY-282, 053).
    #: actors: the columns kernel/identity.py writes, so id and created_at stay
    #: as they were (CHY-288, 056).
    update_columns: tuple[str, ...] = field(default=(), kw_only=True)


#: Every table the migrations leave behind, and the migration runner's own.
#:
#: `access` is what the code needs, found by reading every statement it sends —
#: an upsert (ON CONFLICT DO UPDATE) needs UPDATE as well. UPDATE and DELETE on
#: the run tables are mostly the purge (ADR-046); the rows of a run's children go
#: with it by ON DELETE CASCADE, which runs as the owner and needs no grant.
INVENTORY: dict[str, TableEntry] = {
    # orchestration — workflow runs (ADR-028)
    "workflow_runs": TableEntry("orchestration", RetentionClass.RUN_TRACE,
                                ("input_data", "result", "error_message"),
                                access=("SELECT", "INSERT", "UPDATE", "DELETE")),
    "node_executions": TableEntry("orchestration", RetentionClass.RUN_TRACE,
                                  ("input_data", "output_data", "error_message"),
                                  access=("SELECT", "INSERT", "UPDATE")),
    "loop_counters": TableEntry("orchestration", RetentionClass.RUN_TRACE,
                                access=("SELECT", "INSERT", "UPDATE")),
    # Drawn passes of sample gates and their verdict (CHY-223). DELETE: they go
    # with their run, leaf first, as the votes do.
    "review_samples": TableEntry("orchestration", RetentionClass.RUN_TRACE, ("reason",),
                                 access=("SELECT", "INSERT", "UPDATE", "DELETE")),
    # Direct calls drawn for review (CHY-269): prompt, answer and reason are
    # content, cleared after the scope's run_content period; the row, with its
    # verdict, goes after the run_trace period. Placeholders only — no mapping.
    "direct_call_samples": TableEntry("orchestration", RetentionClass.RUN_TRACE,
                                      ("prompt", "answer", "reason"),
                                      access=("SELECT", "INSERT", "UPDATE", "DELETE")),
    # A vote is written once (CHY-282, migration 053): the purge clears its
    # reason, the trace period deletes it with its run, nothing rewrites it.
    "review_votes": TableEntry("orchestration", RetentionClass.RUN_TRACE, ("reason",),
                               access=("SELECT", "INSERT", "DELETE"),
                               update_columns=("reason",)),
    # What each placeholder of a run stands for, sealed (CHY-234). UPDATE: a step
    # extends it under a row lock, the purge clears it; the row goes with its run.
    "pii_mappings": TableEntry("orchestration", RetentionClass.RUN_TRACE,
                               ("nonce", "ciphertext"),
                               access=("SELECT", "INSERT", "UPDATE")),
    # A run's documents as text (CHY-174, ADR-049). The text is content; name,
    # size, pages and the counted findings are the trace. UPDATE: the purge.
    "workflow_run_documents": TableEntry("orchestration", RetentionClass.RUN_TRACE, ("text",),
                                         access=("SELECT", "INSERT", "UPDATE")),
    # Signing requests of a run's gates (CHY-280, migration 054): written once,
    # never changed; they go with their gate pass by ON DELETE CASCADE, a used
    # one after its vote (store.delete_runs). No content: a checksum and a decision.
    "signing_requests": TableEntry("orchestration", RetentionClass.RUN_TRACE,
                                   access=("SELECT", "INSERT")),
    # One row per version (CHY-291). UPDATE: the status transitions, and the
    # retirement of the active version by its successor. Every write is bounded
    # to the draft by the triggers of migration 052; the rights say what the
    # application sends, the triggers say when the database takes it.
    "workflow_definitions": TableEntry("orchestration", RetentionClass.STRUCTURE,
                                       access=("SELECT", "INSERT", "UPDATE")),
    # UPDATE and DELETE: a draft's node is replaced in place or removed with its
    # edges (PUT/DELETE /nodes/{id}, CHY-291); a released graph is frozen by
    # trigger (052), so neither reaches a version that has runs.
    "workflow_nodes": TableEntry("orchestration", RetentionClass.STRUCTURE,
                                 access=("SELECT", "INSERT", "UPDATE", "DELETE")),
    # Replaced as a whole when a draft's edges change; frozen once released (052).
    "workflow_connections": TableEntry("orchestration", RetentionClass.STRUCTURE,
                                       access=("SELECT", "INSERT", "DELETE")),
    # pilots — the LangGraph pilots, replaced by the runner (ADR-028)
    # input_file is content: a file name can carry a person's name.
    "pilot_runs": TableEntry("pilots", RetentionClass.RUN_TRACE,
                             ("input_file", "result_json", "events_json", "error_message"),
                             access=("SELECT", "INSERT", "UPDATE", "DELETE")),
    # Written once, deleted only by the purge.
    "transparency_records": TableEntry("pilots", RetentionClass.RUN_TRACE,
                                       access=("SELECT", "INSERT", "DELETE")),
    "run_coverage": TableEntry("pilots", RetentionClass.RUN_TRACE,
                               access=("SELECT", "INSERT", "UPDATE")),
    "question_bank": TableEntry("pilots", RetentionClass.CONTEXT, access=APPEND),
    "workflow_configs": TableEntry("pilots", RetentionClass.STRUCTURE,
                                   access=("SELECT", "INSERT", "UPDATE")),
    # learning
    # Nothing writes feedback yet (CHY-40); the purge clears and deletes it.
    "feedback_events": TableEntry("learning", RetentionClass.RUN_TRACE, ("comment",),
                                  access=("SELECT", "UPDATE", "DELETE")),
    # Read-only until something writes them (CHY-40, CHY-68): the grant comes
    # with the code that needs it, in the same change.
    "learning_proposals": TableEntry("learning", RetentionClass.CONTEXT, access=READ),
    "benchmark_runs": TableEntry("learning", RetentionClass.MEASUREMENTS, access=READ),
    "benchmark_measurements": TableEntry("learning", RetentionClass.MEASUREMENTS,
                                         access=READ),
    "benchmark_reports": TableEntry("learning", RetentionClass.MEASUREMENTS, access=READ),
    # repository
    # UPDATE for status transitions only; the trigger refuses everything else,
    # and a new version goes through cc_supersede_block (migration 034).
    "context_blocks": TableEntry("repository", RetentionClass.CONTEXT,
                                 access=("SELECT", "INSERT", "UPDATE")),
    # Filled by migrations.
    "governance_keys": TableEntry("repository", RetentionClass.CONTEXT, access=READ),
    # kernel
    "audit_log": TableEntry("kernel", RetentionClass.AUDIT, access=APPEND),
    # CHY-290: one link per audit entry (migration 055), kept as long as the log.
    # SELECT only: the trigger writes each link as the owner, and a link the
    # application could write would be a link nobody could trust.
    "audit_chain": TableEntry("kernel", RetentionClass.AUDIT, access=READ),
    # UPDATE column by column since 056 (CHY-288): the upsert on sign-in, the
    # role from the IdP's groups, anonymization (ADR-016) and the throttled
    # last_seen_at. Never id or created_at.
    "actors": TableEntry("kernel", RetentionClass.ACCOUNTS,
                         access=("SELECT", "INSERT"),
                         update_columns=("idp_sub", "display_name", "role", "is_service_account",
                                         "is_anonymized", "anonymized_at", "last_seen_at")),
    # UPDATE for the revocation only (migration 051, CHY-256): a trigger holds
    # every other column, and a revoked row, still. No DELETE: a membership
    # ends with a date, and the runs seen under it stay provable.
    "scope_memberships": TableEntry("kernel", RetentionClass.ACCOUNTS,
                                    access=("SELECT", "INSERT", "UPDATE")),
    # The competence order of a scope (CHY-180): which areas vote at a gate, and
    # who belongs to them. UPDATE on the members revokes and grants again; a
    # revoked row stays, so a vote cast under it stays provable.
    "review_areas": TableEntry("kernel", RetentionClass.STRUCTURE, access=APPEND),
    "review_area_members": TableEntry("kernel", RetentionClass.ACCOUNTS,
                                      access=("SELECT", "INSERT", "UPDATE")),
    "scope_nodes": TableEntry("kernel", RetentionClass.STRUCTURE, access=APPEND),
    # Each classification of direct model calls is a row; the newest applies
    # (CHY-199). Append-only like the scopes it classifies.
    "direct_call_risk_classes": TableEntry("kernel", RetentionClass.STRUCTURE, access=APPEND),
    # The GxP mode of a scope (CHY-279): a request by one person, an approval by
    # another. Append-only on both sides — an approval is the switch, and the
    # application holds no right that could turn it back.
    "gxp_mode_requests": TableEntry("kernel", RetentionClass.STRUCTURE, access=APPEND),
    "gxp_mode_approvals": TableEntry("kernel", RetentionClass.STRUCTURE, access=APPEND),
    # A request dropped with a reason; the reason is an administrative note,
    # not run content, and so not a content column.
    "gxp_mode_withdrawals": TableEntry("kernel", RetentionClass.STRUCTURE, access=APPEND),
    "retention_policies": TableEntry("kernel", RetentionClass.STRUCTURE,
                                     access=("SELECT", "INSERT", "UPDATE", "DELETE")),
    # created by migrations/runner.py, not by a migration; the application
    # never reads it
    "schema_migrations": TableEntry("migrations", RetentionClass.STRUCTURE, access=()),
}


@dataclass(frozen=True)
class ExternalStore:
    """Data written outside the tables above."""

    name: str
    retention_class: RetentionClass
    handled_by: str


#: Not created by any migration, and part of the inventory all the same.
EXTERNAL_STORES: tuple[ExternalStore, ...] = (
    ExternalStore(
        "LangGraph checkpoints (tables checkpoints, checkpoint_blobs, "
        "checkpoint_writes, checkpoint_migrations, same database)",
        RetentionClass.RUN_CONTENT,
        "Created by the LangGraph pilots and holding their full state; they go "
        "with the pilots (CHY-179) and are not purged by Cohereny until then.",
    ),
    ExternalStore(
        "Langfuse traces (optional)",
        RetentionClass.RUN_CONTENT,
        "The operator's Langfuse instance; its retention is set there.",
    ),
    ExternalStore(
        "Redis cache of composed contexts",
        RetentionClass.CONTEXT,
        "Expires by TTL (ADR-010).",
    ),
    ExternalStore(
        "Pilot input files (PILOT_INPUT_DIR)",
        RetentionClass.RUN_CONTENT,
        "The operator's file system; Cohereny only reads them.",
    ),
)

#: Tables that exist in the database without any migration creating them.
EXTERNAL_TABLES: frozenset[str] = frozenset(
    {"checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"}
)

#: What the application may do to them. LangGraph upserts and deletes its own
#: state; the tables are created by migrations/runner.py as the migration role,
#: because the application role may not run DDL (CHY-85).
EXTERNAL_TABLE_ACCESS: tuple[Privilege, ...] = ("SELECT", "INSERT", "UPDATE", "DELETE")

CONFIGURABLE: tuple[RetentionClass, ...] = tuple(c for c, r in RULES.items() if r.configurable)

#: What a content column becomes when it is cleared, where NULL is not allowed.
#: Everything else becomes NULL.
CLEARED_VALUES: dict[tuple[str, str], str] = {
    ("workflow_runs", "input_data"): "'{}'::jsonb",
    ("pilot_runs", "input_file"): "'[purged]'",
    # Read back by the event stream of a finished run, which expects a list.
    ("pilot_runs", "events_json"): "'[]'::jsonb",
}


def clear_assignments(table: str) -> str:
    """The SET clause that clears a table's content columns, from the inventory.

    The stores carry their UPDATE as static SQL — an assembled query is what
    S608 counts, and the repository keeps that finding counted rather than
    silenced. tests/test_retention_purge.py holds every one of those
    statements to this clause, so a column added to the inventory fails a
    test until the store clears it too.
    """
    columns = INVENTORY[table].content_columns
    if not columns:
        message = f"{table} has no content columns"
        raise ValueError(message)
    return ", ".join(f"{c} = {CLEARED_VALUES.get((table, c), 'NULL')}" for c in columns)


@dataclass(frozen=True)
class Periods:
    """The period of each configurable class, installation-wide and in every scope.

    Computed once per purge, from the stored policies and the scope tree, so
    every context applies the same answer inside the same transaction.
    """

    installation: dict[str, int | None]
    by_scope: dict[UUID, dict[str, int | None]]
    #: Scopes whose content period nobody set: the shipped default applies
    #: there (CHY-302, `on_shipped_default`).
    content_on_default: frozenset[UUID] = frozenset()

    def finite(self, retention_class: RetentionClass) -> tuple[list[UUID], list[int]]:
        """Scopes with a period for this class, as two arrays for `unnest`.

        A scope that keeps without limit is left out: nothing of it expires.
        """
        pairs = [(scope_id, days[retention_class.value])
                 for scope_id, days in self.by_scope.items()
                 if days.get(retention_class.value) is not None]
        return [p[0] for p in pairs], [p[1] for p in pairs]

    def installation_days(self, retention_class: RetentionClass) -> int | None:
        """For what belongs to no scope: pilot runs, feedback without a workflow."""
        return self.installation.get(retention_class.value)


def periods_from(policies: Iterable, scope_rows: Iterable) -> Periods:
    """The period of every scope, from its path — no query per scope.

    `scope_rows` carry `id` and the ltree `scope_path` as text; a scope's
    ancestors are the scopes whose path is a prefix of its own.
    """
    policies = list(policies)
    by_scope: dict[UUID, dict[str, int | None]] = {}
    content_on_default: set[UUID] = set()
    for scope_id, chain in scopes.chains_from_paths(scope_rows).items():
        chain_ids = [row["id"] for row in chain]
        by_scope[scope_id] = {
            c.value: effective_keep_days(policies, chain_ids, c.value)[0] for c in CONFIGURABLE
        }
        if on_shipped_default(policies, chain_ids, RetentionClass.RUN_CONTENT.value):
            content_on_default.add(scope_id)
    installation = {c.value: effective_keep_days(policies, [], c.value)[0] for c in CONFIGURABLE}
    return Periods(installation=installation, by_scope=by_scope,
                   content_on_default=frozenset(content_on_default))


async def current_periods(conn) -> Periods:
    """Every period as it applies now, read on the purge's own connection."""
    return periods_from(await _policies(conn), await scopes.all_paths(conn))


@dataclass(frozen=True)
class PurgeResult:
    """What one context's purge did: how many rows per counter, and which.

    `affected` names the rows behind a counter — the run ids a purge cleared
    or deleted (CHY-285). Counts alone could not say afterwards whether a run
    missing from an export was purged or taken (CHY-289, CHY-290). A context
    that has no ids worth naming, or whose rows are not runs, leaves them out
    and keeps its counts.
    """

    counts: dict[str, int] = field(default_factory=dict)
    affected: dict[str, list[UUID]] = field(default_factory=dict)


#: Up to this many ids a purge entry lists them; above, it writes their
#: SHA-256 and the count. A thousand UUIDs are about 40 kB of JSONB — a size
#: the log carries for a handful of entries a year, but not for a purge that
#: catches up on months at once. The hash still ties the entry to one exact set
#: of runs (CHY-290): whoever holds the ids — an export taken before the purge
#: (CHY-289) — can check them against it; whoever does not cannot take any
#: from it.
AFFECTED_IDS_LISTED = 1000


def affected_summary(ids: list[UUID]) -> dict:
    """The ids of a counter as the purge entry carries them.

    Sorted, so the same set always gives the same list and the same hash,
    whichever order the database returned it in.
    """
    ordered = sorted(str(i) for i in ids)
    if len(ordered) <= AFFECTED_IDS_LISTED:
        return {"count": len(ordered), "ids": ordered}
    digest = hashlib.sha256("\n".join(ordered).encode("ascii")).hexdigest()
    return {"count": len(ordered), "sha256": digest}


async def record_purge(conn, counts: dict[str, int], periods: Periods, *,
                       affected: dict[str, list[UUID]] | None = None) -> None:
    """The audit entry of one purge run, in the purge's transaction.

    Written even when nothing expired: a run that found nothing and a run that
    never happened must look different, and the newest entry is what GET
    /v1/admin/retention reports as the last purge.

    `affected` is written per counter as `affected_summary` shapes it, also
    when it is empty: an entry that names no runs and an entry written before
    anyone named them must look different (CHY-285).
    """
    await write_audit(
        conn, action=ACTION_RETENTION_PURGED, actor_id=None,
        target=target_ref("retention", "purge"),
        payload={"counts": counts,
                 "affected": {key: affected_summary(ids)
                              for key, ids in sorted((affected or {}).items())},
                 "installation": periods.installation,
                 "scopes_with_own_period": sum(
                     1 for days in periods.by_scope.values() if days != periods.installation)},
    )


def effective_keep_days(policies: Iterable, chain_root_first: list[UUID],
                        retention_class: str) -> tuple[int | None, UUID | None]:
    """The period that applies in a scope, and the scope that declared it.

    The nearest declaration wins — the scope itself, then its parent, up to
    the installation-wide row (declared at None). Not the strictest, as for
    the privacy level (ADR-041): for retention, longer is not stricter, and
    neither is shorter. `keep_days` None keeps without limit.
    """
    policy = _declaring_policy(policies, chain_root_first, retention_class)
    if policy is None:
        return None, None
    return policy["keep_days"], policy["scope_id"]


def _declaring_policy(policies: Iterable, chain_root_first: list[UUID], retention_class: str):
    """The stored row whose period applies in a scope, or None where there is none.

    One reading of "the nearest declaration wins" for the two things asked of
    it: how many days (`effective_keep_days`), and whether anybody set them
    (`on_shipped_default`).
    """
    declared = {p["scope_id"]: p for p in policies
                if p["retention_class"] == retention_class}
    for scope_id in reversed(chain_root_first):
        if scope_id in declared:
            return declared[scope_id]
    return declared.get(None)


def on_shipped_default(policies: Iterable, chain_root_first: list[UUID],
                       retention_class: str) -> bool:
    """Whether the period that applies in a scope is the one Cohereny shipped (CHY-302).

    The shipped periods are the installation-wide rows of migration 030, and
    they name nobody: `set_by` is NULL until an admin sets the period through
    the API, which always writes who. So the default applies exactly where no
    scope on the chain declares the class and the installation-wide row still
    has no `set_by`.

    What counts is that somebody decided, not what (E3): an installation-wide
    period an admin set is a decision, also where it is the 30 days that were
    shipped. A row written past the API — by SQL, as the owner — on the
    installation is not: nobody answers for it in the audit log. An
    installation without the row declares nothing, which is no decision either.
    """
    policy = _declaring_policy(policies, chain_root_first, retention_class)
    return policy is None or (policy["scope_id"] is None and policy.get("set_by") is None)


# ── high-risk workflows keep their logs six months (CHY-266, Art. 26(6) AI Act) ──

#: Six months. Art. 26(6) asks a deployer of a high-risk AI system to keep the
#: logs it generates "for a period appropriate to the intended purpose ... of
#: at least six months"; the run trace's default (183 days) was chosen for it.
HIGH_RISK_MIN_KEEP_DAYS = 183

#: Both, decided by Thomas, 10.11.2026: the trace is the log, and the content
#: is what a reviewer of a high-risk run has to be able to read back.
HIGH_RISK_CLASSES: tuple[RetentionClass, ...] = (RetentionClass.RUN_TRACE,
                                                 RetentionClass.RUN_CONTENT)

#: The scopes that hold an active workflow counting as high-risk. Read by the
#: orchestration context, which owns workflows; the kernel imports no context,
#: so the transport hands the reader in (as the purge gets workflow_scopes).
HighRiskScopes = Callable[[asyncpg.Connection], Awaitable[set[UUID]]]


def _too_short(days: int | None) -> bool:
    """None keeps without limit, which is long enough."""
    return days is not None and days < HIGH_RISK_MIN_KEEP_DAYS


async def lock_period_rules(conn) -> None:
    """One lock for every side of the period rules, held to the end of the transaction.

    A period being shortened and a workflow being activated each check the
    other's state; run at the same moment, each would pass against the state
    before the other. The lock makes them take turns. Since CHY-302 a third
    side takes it: a scope entering GxP mode checks the periods of the
    workflows active below it, and an activation reads the mode only after it
    holds this lock — so of a switch and an activation that meet, the second
    sees the first.

    The key keeps its first name (CHY-266): it is a name in the database's
    lock space, not a description.
    """
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('cohereny:high-risk-retention'))")


async def require_high_risk_periods(conn, scope_id: UUID) -> None:
    """Before a high-risk workflow becomes active in `scope_id`: both periods
    there are at least six months, or HighRiskPeriodTooShort. Takes the lock."""
    await lock_period_rules(conn)
    policies = await _policies(conn)
    chain_ids = [row["id"] for row in await scopes.ancestor_chain(conn, scope_id)]
    short = {c.value: days for c in HIGH_RISK_CLASSES
             if _too_short(days := effective_keep_days(policies, chain_ids, c.value)[0])}
    if short:
        raise HighRiskPeriodTooShort({scope_id: short}, HIGH_RISK_MIN_KEEP_DAYS,
                                     activating=True)


def shortened_below_minimum(retention_class: str, before: Periods, after: Periods,
                            high_risk: set[UUID]) -> dict[UUID, dict[str, int]]:
    """High-risk scopes where a change makes the period shorter and under six months.

    Only shorter: a scope already under the minimum — activated before this
    rule, or configured by hand — must not block an unrelated change, nor the
    one that lengthens its own period towards the minimum.
    """
    if retention_class not in {c.value for c in HIGH_RISK_CLASSES}:
        return {}
    found: dict[UUID, dict[str, int]] = {}
    for scope_id in high_risk:
        old = before.by_scope.get(scope_id, before.installation).get(retention_class)
        new = after.by_scope.get(scope_id, after.installation).get(retention_class)
        if _too_short(new) and (old is None or new < old):
            found[scope_id] = {retention_class: new}
    return found


async def _refuse_shortening(conn, retention_class: str, before: Periods, after: Periods,
                             high_risk_scopes: HighRiskScopes) -> None:
    """After a change, inside its transaction: refuse it if it shortened a
    high-risk scope below six months. Raising rolls the change back."""
    found = shortened_below_minimum(retention_class, before, after,
                                    await high_risk_scopes(conn))
    if found:
        raise HighRiskPeriodTooShort(found, HIGH_RISK_MIN_KEEP_DAYS, activating=False)


# ── a scope in GxP mode keeps what somebody decided (CHY-302, E3) ─────────────

#: The scopes that hold an active workflow, whatever its risk class. Read by
#: the orchestration context and handed in by the transport, as HighRiskScopes
#: is: the kernel knows which scopes are in GxP mode, not where workflows run.
ActiveWorkflowScopes = Callable[[asyncpg.Connection], Awaitable[set[UUID]]]


@dataclass(frozen=True)
class WorkflowReaders:
    """What a period change asks about workflows, in one hand.

    Two questions, both the orchestration context's to answer and both needed
    by every change of a period: where a high-risk workflow is active
    (CHY-266), and where any is (CHY-302). They travel together, so they are
    one argument — and a caller cannot hand in one and forget the other.
    """

    high_risk_scopes: HighRiskScopes
    active_workflow_scopes: ActiveWorkflowScopes


#: How the refusal names a period change (CHY-283).
_A_PERIOD_CHANGE = "a change of a retention period"

_CONTENT = RetentionClass.RUN_CONTENT.value
_TRACE = RetentionClass.RUN_TRACE.value


def _shorter(days: int | None, than: int | None) -> bool:
    """Whether a period ends before another; None keeps without limit."""
    return days is not None and (than is None or days < than)


def trace_shorter_than_content(days: dict[str, int | None]) -> bool:
    """Whether a scope's run trace would be deleted before its content is cleared.

    The content hangs on the trace's row, so that is also the content going
    early — and the record of who decided not outliving what was decided
    (21 CFR 11.10(e)).
    """
    return _shorter(days.get(_TRACE), days.get(_CONTENT))


def _trace_and_content(days: dict[str, int | None]) -> tuple[int | None, int | None]:
    return days.get(_TRACE), days.get(_CONTENT)


async def require_gxp_periods(conn, scope_id: UUID) -> None:
    """Before a workflow becomes active in `scope_id`: if the scope is in GxP
    mode, somebody has set its content period and the trace is kept at least
    as long — or GxpContentPeriodNotSet, GxpTraceShorterThanContent.

    Takes the lock first and reads the mode after, on purpose: an approval of
    GxP mode that was underway has landed by then (`lock_period_rules`). For a
    scope outside GxP mode there is nothing to hold.
    """
    await lock_period_rules(conn)
    if not await gxp_mode.gxp_mode_of(conn, scope_id):
        return
    policies = await _policies(conn)
    chain_ids = [row["id"] for row in await scopes.ancestor_chain(conn, scope_id)]
    if on_shipped_default(policies, chain_ids, _CONTENT):
        raise GxpContentPeriodNotSet([scope_id], occasion="activating")
    days = {c: effective_keep_days(policies, chain_ids, c)[0] for c in (_TRACE, _CONTENT)}
    if trace_shorter_than_content(days):
        raise GxpTraceShorterThanContent({scope_id: _trace_and_content(days)},
                                         occasion="activating")


async def require_gxp_periods_before_switch(conn, scope_id: UUID, *,
                                            active_workflow_scopes: ActiveWorkflowScopes) -> None:
    """Before `scope_id` enters GxP mode: what the mode asks of periods holds
    in the scope and in every scope below it. The `before_switch` of
    kernel.gxp_mode.approve, completed by the transport with the reader.

    The mode applies at once, also to workflows that are active already (E5).
    Refused rather than those workflows stopped (see the report of CHY-302 for
    the alternative): stopping is a change to somebody else's workflow that
    nobody asked for, and the refusal names the one thing to set first.

    The content period only where a workflow is active — that is the rule of
    activation, applied to the ones that passed before it existed. The trace
    in every scope below: "never shorter" has no exception for a scope whose
    workflows are retired, their runs are still kept there.
    """
    await lock_period_rules(conn)
    scope_rows = await scopes.all_paths(conn)
    periods = periods_from(await _policies(conn), scope_rows)
    reached = scopes.at_or_below(scope_rows, scope_id)
    unset = reached & await active_workflow_scopes(conn) & periods.content_on_default
    if unset:
        raise GxpContentPeriodNotSet(unset, occasion="switching")
    short = {scope: _trace_and_content(periods.by_scope[scope]) for scope in reached
             if trace_shorter_than_content(periods.by_scope[scope])}
    if short:
        raise GxpTraceShorterThanContent(short, occasion="switching")


def shortened_in_gxp_mode(before: Periods, after: Periods,
                          in_service: set[UUID]) -> dict[UUID, dict[str, tuple]]:
    """Scopes in GxP mode with an active workflow where a change shortens a period.

    Both classes, any amount: there is no floor to stay above, the floor is
    the value that was set. Per scope the classes as (before, after).
    """
    found: dict[UUID, dict[str, tuple]] = {}
    for scope_id in in_service:
        old = before.by_scope.get(scope_id, before.installation)
        new = after.by_scope.get(scope_id, after.installation)
        classes = {c: (old.get(c), new.get(c)) for c in (_CONTENT, _TRACE)
                   if _shorter(new.get(c), old.get(c))}
        if classes:
            found[scope_id] = classes
    return found


def trace_newly_shorter(before: Periods, after: Periods,
                        in_gxp: set[UUID]) -> dict[UUID, tuple]:
    """Scopes in GxP mode where a change puts the trace below the content.

    Only where the change does it. A scope that was there already must not
    block an unrelated change, nor the one that mends it step by step — the
    reasoning of `shortened_below_minimum`.
    """
    return {
        scope_id: _trace_and_content(after.by_scope[scope_id])
        for scope_id in in_gxp
        if scope_id in after.by_scope
        and trace_shorter_than_content(after.by_scope[scope_id])
        and not trace_shorter_than_content(before.by_scope.get(scope_id, {}))
    }


async def _refuse_in_gxp_mode(conn, before: Periods, after: Periods, in_gxp: set[UUID],
                              active_workflow_scopes: ActiveWorkflowScopes) -> None:
    """After a change, inside its transaction: refuse what GxP mode does not
    take. Raising rolls the change back.

    Three rules, the narrowest sentence first: a period shortened under an
    active workflow; an active workflow dropped back onto the shipped content
    period (an override removed above it); a trace that would now end before
    the content.
    """
    if not in_gxp:
        return
    in_service = in_gxp & await active_workflow_scopes(conn)
    shortened = shortened_in_gxp_mode(before, after, in_service)
    if shortened:
        raise GxpPeriodShortened(shortened)
    unset = (after.content_on_default - before.content_on_default) & in_service
    if unset:
        raise GxpContentPeriodNotSet(unset, occasion="changing")
    short = trace_newly_shorter(before, after, in_gxp)
    if short:
        raise GxpTraceShorterThanContent(short, occasion="changing")


def require_reason_for_change(scope_rows, in_gxp: set[UUID], scope_id: UUID | None,
                              reason: str | None) -> None:
    """In GxP mode a period does not change without a reason (CHY-283).

    Which mode counts for a period is decided by what the period reaches, not
    by where it is written: a period set on a scope applies below it, and the
    installation-wide one wherever no scope sets its own. So the reason is
    required where the scope, any scope below it — or, for the
    installation-wide period, any scope at all — is in GxP mode. Whether a
    scope further down has an override of its own is not weighed: the rule
    stays one a person can predict before sending.
    """
    if gxp_mode.reason_given(reason):
        return
    if in_gxp & scopes.at_or_below(scope_rows, scope_id):
        raise ReasonRequiredInGxpMode(_A_PERIOD_CHANGE)


async def _policies(conn) -> list:
    return await conn.fetch(
        "SELECT retention_class, scope_id, keep_days, set_by, set_at "
        "FROM retention_policies ORDER BY retention_class, scope_id NULLS FIRST"
    )


async def overview(pool, caller: Caller, scope_id: UUID | None = None) -> RetentionOverview:
    """Every retention class with its tables and periods; for one scope, what applies there.

    `reviewer` and above: whoever supervises the installation must be able to
    read how long it keeps what, not only whoever changes it (CHY-17).
    """
    require(await resolve_actor(pool, caller), "reviewer")
    rows = await _policies(pool)
    chain_ids: list[UUID] = []
    if scope_id is not None:
        chain = await scopes.ancestor_chain(pool, scope_id)
        if not chain:
            raise ScopeNotFound(scope_id)
        chain_ids = [row["id"] for row in chain]

    classes = []
    for retention_class, rule in RULES.items():
        tables = [
            RetentionTable(table=name, owner=entry.owner,
                           content_columns=list(entry.content_columns))
            for name, entry in INVENTORY.items()
            if entry.row_class is retention_class
            or (retention_class is RetentionClass.RUN_CONTENT and entry.content_columns)
        ]
        stored = [RetentionPolicy(**dict(r)) for r in rows
                  if r["retention_class"] == retention_class.value]
        out = RetentionClassOut(
            retention_class=retention_class.value, description=rule.description,
            action=rule.action, configurable=rule.configurable, reason=rule.reason,
            tables=tables, policies=stored,
        )
        if scope_id is not None and rule.configurable:
            out.effective_keep_days, out.effective_from_scope = effective_keep_days(
                rows, chain_ids, retention_class.value)
            out.effective_is_shipped_default = on_shipped_default(
                rows, chain_ids, retention_class.value)
        classes.append(out)

    # The newest purge, so a supervisor sees whether the periods are applied
    # at all, and monitoring can alarm on its age rather than on a job status.
    last = await read_entries(pool, target=target_ref("retention", "purge"), limit=1)
    return RetentionOverview(
        scope_id=scope_id, classes=classes,
        last_purge_at=last[0].created_at if last else None,
        last_purge_counts=last[0].payload.get("counts") if last else None,
        external_stores=[ExternalStoreOut(name=s.name, retention_class=s.retention_class.value,
                                          handled_by=s.handled_by)
                         for s in EXTERNAL_STORES],
    )


async def set_policy(pool, caller: Caller, retention_class: str,
                     body: RetentionPolicySet, *,
                     workflows: WorkflowReaders) -> RetentionPolicy:
    """Set a period, installation-wide or for one scope, audited. `admin`.

    The old value is read under lock and written into the entry next to the
    new one: a period that changes without saying from what is a change nobody
    can judge afterwards — the same reasoning as for a role change.

    Refused if it shortens the run trace or content below six months in a
    scope with an active high-risk workflow, also from further up the chain
    (CHY-266).

    **The reason goes into the entry (CHY-283)**, and with it into a log that
    is kept for good — so it is read with the shipped redaction rules before
    anything else happens and refused where they find an identifier. Where the
    change reaches a scope in GxP mode it is required
    (`require_reason_for_change`).

    **In GxP mode a period is a decision that stands (CHY-302):** refused if it
    shortens trace or content under an active workflow there, or puts the
    trace below the content (`_refuse_in_gxp_mode`).
    """
    redaction.refuse_identifiers_in(body.reason)
    performer = await resolve_actor(pool, caller)
    require(performer, "admin")

    async with pool.acquire() as conn, conn.transaction():
        await lock_period_rules(conn)
        # The tree once, for the whole change: which scopes there are, and
        # which of them are in GxP mode. Neither moves under the lock — an
        # approval of GxP mode holds it while it checks and writes.
        scope_rows = await scopes.all_paths(conn)
        in_gxp = gxp_mode.scopes_in_gxp_mode(scope_rows)
        require_reason_for_change(scope_rows, in_gxp, body.scope_id, body.reason)
        before = periods_from(await _policies(conn), scope_rows)
        previous = await conn.fetchrow(
            "SELECT keep_days FROM retention_policies "
            "WHERE retention_class = $1 AND scope_id IS NOT DISTINCT FROM $2 FOR UPDATE",
            retention_class, body.scope_id,
        )
        try:
            row = await conn.fetchrow(
                "INSERT INTO retention_policies (retention_class, scope_id, keep_days, set_by) "
                "VALUES ($1, $2, $3, $4) "
                "ON CONFLICT ON CONSTRAINT retention_policies_one_per_scope DO UPDATE "
                "SET keep_days = EXCLUDED.keep_days, set_by = EXCLUDED.set_by, "
                "set_at = clock_timestamp() "
                "RETURNING retention_class, scope_id, keep_days, set_by, set_at",
                retention_class, body.scope_id, body.keep_days, performer.id,
            )
        except asyncpg.exceptions.ForeignKeyViolationError as exc:
            raise ScopeNotFound(body.scope_id) from exc
        await write_audit(
            conn, action=ACTION_RETENTION_POLICY_CHANGED, actor_id=performer.id,
            target=target_ref("retention", retention_class),
            payload={"retention_class": retention_class,
                     "scope_id": str(body.scope_id) if body.scope_id else None,
                     "from_keep_days": previous["keep_days"] if previous else None,
                     "had_policy": previous is not None,
                     "to_keep_days": body.keep_days,
                     "reason": body.reason},
        )
        after = periods_from(await _policies(conn), scope_rows)
        await _refuse_shortening(conn, retention_class, before, after,
                                 workflows.high_risk_scopes)
        await _refuse_in_gxp_mode(conn, before, after, in_gxp,
                                  workflows.active_workflow_scopes)
    return RetentionPolicy(**dict(row))


async def remove_override(pool, caller: Caller, retention_class: str,
                          removal: RetentionOverrideRemoval, *,
                          workflows: WorkflowReaders) -> None:
    """Take a scope's own period away, so the inherited one applies again. `admin`.

    Only for a scope. The installation-wide period can be changed, not
    removed: without it, a scope nobody configured would keep without limit
    because a row was missing, not because anyone decided so.

    Refused like set_policy if the inherited period is shorter and under six
    months in a scope with an active high-risk workflow (CHY-266).

    A removal is a change of the period like any other: the reason is read,
    required and audited as in set_policy (CHY-283), and the inherited period
    is held to the same rules in GxP mode — shorter under an active workflow,
    back on the shipped default, or a trace below the content (CHY-302).
    """
    scope_id, reason = removal.scope_id, removal.reason
    redaction.refuse_identifiers_in(reason)
    performer = await resolve_actor(pool, caller)
    require(performer, "admin")

    async with pool.acquire() as conn, conn.transaction():
        await lock_period_rules(conn)
        scope_rows = await scopes.all_paths(conn)
        in_gxp = gxp_mode.scopes_in_gxp_mode(scope_rows)
        require_reason_for_change(scope_rows, in_gxp, scope_id, reason)
        before = periods_from(await _policies(conn), scope_rows)
        removed = await conn.fetchrow(
            "DELETE FROM retention_policies WHERE retention_class = $1 AND scope_id = $2 "
            "RETURNING keep_days",
            retention_class, scope_id,
        )
        if removed is None:
            raise RetentionOverrideNotFound(retention_class, scope_id)
        await write_audit(
            conn, action=ACTION_RETENTION_POLICY_CHANGED, actor_id=performer.id,
            target=target_ref("retention", retention_class),
            payload={"retention_class": retention_class, "scope_id": str(scope_id),
                     "from_keep_days": removed["keep_days"], "had_policy": True,
                     "removed": True, "reason": reason},
        )
        after = periods_from(await _policies(conn), scope_rows)
        await _refuse_shortening(conn, retention_class, before, after,
                                 workflows.high_risk_scopes)
        await _refuse_in_gxp_mode(conn, before, after, in_gxp,
                                  workflows.active_workflow_scopes)
