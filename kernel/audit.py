"""
core/audit.py

Write path for the append-only audit log (CHY-31).

Every state change that a reviewer, an auditor or a supervisory authority might
later ask about goes through here. The table itself is physically append-only
since migration 011 — UPDATE, DELETE and TRUNCATE all raise — so this module is
the only way anything ever gets in.

Why a helper rather than an INSERT at each call site:
  Two reasons that only show up later. Consistent action naming ("block.created",
  not "created_block"), and the ability to add a field — a request id, a source
  system — in one place instead of thirty. The audit log is also the one table
  where a forgotten column is not a bug you can fix afterwards: entries written
  without it stay written without it.

Why the caller passes its own connection:
  The audit entry must share the transaction with the change it records. Writing
  it on a separate connection means a rollback can undo the change and leave the
  entry, or commit the change and lose the entry. Both make the log a liar, and
  a log that is occasionally wrong is harder to use than none at all.

Called by:
  - api/v1/admin.py   (actor anonymization)
  - further call sites as governance lands (CHY-30, CHY-32, CHY-60, CHY-65)

Dependencies:
  - asyncpg
"""
from __future__ import annotations

import json

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel

import asyncpg

# CHY-298: what each action records, held at write time.
from kernel.audit_events import check_entry

# Action naming: "{entity}.{past participle}", lowercase, dot-separated. The
# constants exist so a typo is a NameError at import time rather than a row that
# silently never matches a filter.
ACTION_ACTOR_PROVISIONED = "actor.provisioned"
ACTION_ACTOR_ROLE_CHANGED = "actor.role_changed"
# The account was marked as, or released from being, a technical account
# (CHY-163). Its own action, not part of role_changed: what an account may do
# and whether it is a person are different questions.
ACTION_ACTOR_SERVICE_ACCOUNT_CHANGED = "actor.service_account_changed"
ACTION_ACTOR_ANONYMIZED = "actor.anonymized"
# Version 1 of a new line. Defined since the first audit table and written by
# nothing until CHY-171: a block had no record of who wrote it until somebody
# approved it.
ACTION_BLOCK_CREATED = "block.created"
# A draft changed in place. Without it, who wrote a version was knowable only
# for the person who created it — and four eyes asks about everyone who did
# (CHY-163, ADR-045).
ACTION_BLOCK_EDITED = "block.edited"
ACTION_BLOCK_SUPERSEDED = "block.superseded"
ACTION_BLOCK_DEPRECATED = "block.deprecated"
ACTION_BLOCK_SUBMITTED = "block.submitted"
ACTION_BLOCK_WITHDRAWN = "block.withdrawn"
ACTION_BLOCK_APPROVED = "block.approved"
ACTION_BLOCK_REJECTED = "block.rejected"
# A retention period was set, changed or removed (CHY-17, ADR-046). From and to
# both: a period that changes without saying from what cannot be judged later.
# And the reason, where one was given — required where the change reaches a
# scope in GxP mode, and read for identifiers before it is written (CHY-283).
ACTION_RETENTION_POLICY_CHANGED = "retention.policy_changed"
# One purge run: what it cleared and deleted, per table, and the periods it
# applied. Its absence for longer than the timer interval is the signal that
# the purge stopped — a silent run and a failed one look the same otherwise.
ACTION_RETENTION_PURGED = "retention.purged"
# The first entry of a block that was copied upward. Names the line and version
# it came from; the block itself carries no link back (ADR-042, CHY-65).
ACTION_BLOCK_PROMOTED = "block.promoted"
ACTION_SCOPE_CREATED = "scope.created"
ACTION_SCOPE_MEMBER_ADDED = "scope.member_added"
# ── CHY-256: a membership ends by revocation ──────────────────────────────────
# Who ended whose membership in a scope, and whether they ended their own. The
# row keeps the date and the person too (migration 051); the log is where the
# account review starts (EU-119, EU-128), and it holds the earlier periods
# beside the later grants. A grant after a revocation is `member_added` again,
# with `again: true` in its payload.
ACTION_SCOPE_MEMBER_REVOKED = "scope.member_revoked"
# ─────────────────────────────────────────────────────────────────────────────
# Who classified direct model calls in a scope, from what to what (CHY-199). The
# table keeps every setting too; the log is where an auditor looks first.
ACTION_SCOPE_DIRECT_CALL_RISK_CLASS_SET = "scope.direct_call_risk_class_set"
# The GxP mode of a scope (CHY-279): two entries for one switch, because two
# people decide it. The request names who asked; the approval names who
# confirmed and repeats who asked, so the log alone shows four eyes without a
# join. An entry for switching off does not exist, because switching off does
# not: a scope in GxP mode stays in it, and an auditor reading the log may rely
# on that.
ACTION_SCOPE_GXP_MODE_REQUESTED = "scope.gxp_mode_requested"
ACTION_SCOPE_GXP_MODE_ENABLED = "scope.gxp_mode_enabled"
# A request dropped before anyone approved it: by whom, whose request, and the
# reason given. The reason is repeated here on purpose — it is an
# administrative note, bounded and without personal data (migration 049), and
# the log is where an auditor asks why a switch that was asked for never came.
ACTION_SCOPE_GXP_MODE_WITHDRAWN = "scope.gxp_mode_withdrawn"
# The competence order of a scope (CHY-180, ADR-050): an area that votes at a
# gate, and who belongs to it. A revocation is an entry of its own — the row
# keeps its date, the log keeps every change, a grant again included.
ACTION_REVIEW_AREA_CREATED = "review_area.created"
ACTION_REVIEW_AREA_MEMBER_ADDED = "review_area.member_added"
ACTION_REVIEW_AREA_MEMBER_REVOKED = "review_area.member_revoked"
# EU AI Act Art. 14. The decision was already stored on the run; without an
# entry here there was no record of who made it (CHY-88).
ACTION_PILOT_RUN_STARTED = "pilot.run_started"
ACTION_PILOT_OVERSIGHT_DECIDED = "pilot.oversight_decided"
ACTION_PILOT_RUN_CANCELLED = "pilot.run_cancelled"
ACTION_PILOT_RUN_DELETED = "pilot.run_deleted"
# A fallback fired: the model that answered is not the one the routing table
# chose. Audited because the routing table records what was INTENDED, and only
# this row records what happened -- a DORA or MaRisk reviewer asks the second
# question, and it cannot be reconstructed afterwards (CHY-87).
#
# Only on the fallback, not on every call. An entry per completion would drown
# the log and say nothing: "the first candidate answered" is the normal case,
# and a log that records the normal case hides the exception.
ACTION_ROUTING_FELL_BACK = "routing.fell_back"
# Which model answers at which tier is a governance decision, not a setting:
# in the banking pilot the map is the local/cloud boundary. It is audited for
# the same reason a block approval is (CHY-42).
ACTION_WORKFLOW_CONFIG_CHANGED = "workflow.config_changed"
# Releasing a graph is the moment a workflow becomes something that runs
# against real data — audited like a block approval, and for the same reason
# (CHY-82).
ACTION_WORKFLOW_CREATED = "workflow.created"
ACTION_WORKFLOW_ACTIVATED = "workflow.activated"
ACTION_WORKFLOW_DEPRECATED = "workflow.deprecated"
# A run and the decision at its gate. The second is an Art. 14 record: it has
# to say who approved, or it is not a record (CHY-127).
ACTION_RUN_STARTED = "workflow.run_started"
ACTION_RUN_OVERSIGHT = "workflow.run_oversight_decided"
# A person had a run's values put back in place of its placeholders (CHY-234,
# E4). Who, which run, which steps -- never a value: the entry is evidence of
# the reading, not a copy of what was read.
ACTION_RUN_CONTENT_RESOLVED = "workflow.run_content_resolved"
# A person stopped a run (CHY-200, Art. 14(4)(e)). Who, from which state, which
# nodes were stopped -- the reason stays with the run, where its period clears
# it, not in a log that is kept for good.
ACTION_RUN_CANCELLED = "workflow.run_cancelled"
# A document arrived for a run and was read and scanned (CHY-174, ADR-049).
# Name, size, pages, what was replaced per category and the findings by kind
# and rule -- also when there are none: "scanned, nothing" is a different
# answer from "never scanned". Never an excerpt: that would be document text.
ACTION_RUN_DOCUMENT_RECEIVED = "workflow.run_document_received"
# Nobody decided at a gate (CHY-254, ADR-050): the run ended as `expired` after
# the gate's time limit or the content period. No actor -- no person acted, and
# the entry says so by naming none.
ACTION_RUN_EXPIRED = "workflow.run_expired"
# A gate escalated along its escalation edge to a further gate (ADR-050): on a
# timeout, and from CHY-180 on when votes differ. Gate, reason, target -- never
# content.
ACTION_RUN_ESCALATED = "workflow.run_escalated"
# A run reached a gate (CHY-223, ADR-050): which review level applied and why —
# the gate as drawn, the data class of its scope, the workflow's risk class —
# and whether the areas of the gate before had disagreed. No actor: the engine
# reached it, no person did.
ACTION_RUN_GATE_REACHED = "workflow.run_gate_reached"
# A person judged a pass of a sample gate afterwards (CHY-223): confirmed or
# objected. The reason stays with the run, not in the log.
ACTION_SAMPLE_REVIEWED = "workflow.sample_reviewed"
# The same for a direct call drawn for review (CHY-269). Its reason stays with
# the sample and is cleared with the scope's content period.
ACTION_DIRECT_CALL_SAMPLE_REVIEWED = "direct_call.sample_reviewed"
# A loop used up its loop_limit (CHY-150): which node, which edge, the limit,
# and where the run went — on along the other edges, or failed. The approval
# question "criterion met, or budget spent?" is answered here and not only by
# a counter somebody has to know to compare. No actor: the engine stopped the
# loop, no person did.
ACTION_RUN_LOOP_EXHAUSTED = "workflow.loop_exhausted"
# ── versions of a workflow (CHY-291) ──────────────────────────────────────────
# A new version was made from a released one: the whole graph copied into a
# draft. One entry for the copy, with source and target version and the counts
# -- not one per node: the nodes are what the source already had, and the
# entries for changes to the draft come from editing it (CHY-285).
ACTION_WORKFLOW_VERSION_CREATED = "workflow.version_created"
# A node of a draft was changed (CHY-291): which node, which fields -- never
# the values, which are configuration a reader finds on the version itself.
ACTION_WORKFLOW_NODE_CHANGED = "workflow.node_changed"
# A node of a draft was removed, and with it the edges that touched it
# (CHY-291): ref and type of the node, the edges by the refs of their ends.
# The same shape CHY-285 gives `node_added` (node_ref, node_type).
ACTION_WORKFLOW_NODE_REMOVED = "workflow.node_removed"

# ── CHY-285: the entries the GxP audit found missing ─────────────────────────
#
# The graph of a draft workflow (ADR-050). Who drew which node and which edge,
# and who took an edge away, was knowable only from the final graph — which
# says nothing about the way there, and nothing about edges that are gone.
# Structure in the entry (ref, type, endpoints, review settings), free text by
# field name only: the graph itself stays in its tables, as a block's content
# stays in its versions (ADR-045), and the log is kept for good. The payload
# builders live in contexts/orchestration/service.py (node_audit_payload,
# connection_audit_payload) so that a version copy (CHY-291) writes the same
# entries for the same facts.
ACTION_WORKFLOW_NODE_ADDED = "workflow.node_added"
ACTION_WORKFLOW_CONNECTION_ADDED = "workflow.connection_added"
ACTION_WORKFLOW_CONNECTION_REMOVED = "workflow.connection_removed"
# How a run ended when the engine ended it. `run_started` and the gate
# decisions were in the log, the end was not: whether a run completed or
# failed, and at which node, could be read only from the run row, which the
# trace period deletes. No actor — the engine ended it, no person did. Never
# the error text: it may carry what a library or a model wrote.
ACTION_RUN_COMPLETED = "workflow.run_completed"
ACTION_RUN_FAILED = "workflow.run_failed"
# One direct call (/v1/complete) answered: which model was chosen and which
# answered, with which block versions as context, for whom, in which scope
# (CHY-201, folded into CHY-285). The routing table says what was intended,
# `routing.fell_back` says when the intention was not met; this entry is the
# one that says what happened in every case. Never prompt or answer.
ACTION_DIRECT_CALL_ANSWERED = "direct_call.answered"
# A person asked to sign one decision at one gate pass, in GxP mode, before
# signing in again at the identity provider (CHY-280, REQ-GATE-006). The
# request's id, gate, decision, checksum and expiry: the decision's own entry
# names the same id, so the two show that the sign-in came between them. Never
# a name or a token.
ACTION_RUN_SIGNING_REQUESTED = "workflow.signing_requested"

# ── CHY-286: searching the trail ──────────────────────────────────────────────
# Somebody exported part of the audit trail as CSV or JSONL: who, the filters,
# the format. A copy that leaves the installation, complete — unlike reading a
# page, which is not recorded. Written before the first line goes out
# (kernel/audit_search.py::record_export); with a target, it stands in that
# object's history. The reason search text is never in it, only whether there
# was one: it is unchecked free text, and this log is kept for good.
ACTION_AUDIT_LOG_EXPORTED = "audit_log.exported"

# ── CHY-288: the account review ───────────────────────────────────────────────
# Somebody took the account report: every account with its role, the technical
# account flag, its memberships with their periods and the changes to all of
# it. Who, in which format, from when the changes were asked for, and how many
# accounts it held. Recorded on every retrieval, not only on a file download:
# the report is always complete and unpaged, so each retrieval is a copy of
# who had which access — personal data about every account at once.
ACTION_ACCOUNT_REPORT_EXPORTED = "account_report.exported"

# ── CHY-290: integrity of the log and of finished runs ────────────────────────
# A finished run's record was sealed: two SHA-256 checksums, of its trace and of
# its content, taken in the transaction that ended it (contexts/orchestration/
# seal.py). The run's rows stay writable for the purge, and the application role
# may update them; this entry is where `cc verify` learns what they were at the
# end. No actor: the end is sealed whoever brought it about. Never content —
# only the checksums and how many rows they cover.
ACTION_RUN_SEALED = "workflow.run_sealed"
# `cc verify` ran: its result, the head of the chain as `seq:hash`, how many
# links and runs it checked, and per kind how many problems it found. Recorded
# so that the log shows the check was made and what it said — not as an anchor:
# an entry in the database is no proof against whoever can rewrite the database.
# No actor: the command runs as the installation, like the purge.
ACTION_AUDIT_CHAIN_VERIFIED = "audit_chain.verified"

# ── CHY-287: the readable report of a run ─────────────────────────────────────
# Somebody took the report of one run — its steps, signatures, audit trail and
# what its seal says now — as JSON or as a page to print. The format and the
# seal's state with its checksums, so that a printout found later can be matched
# to its retrieval. Recorded on every retrieval, before the report is returned;
# the report carries this entry as the last of its trail. An account through
# the API, nobody through `cc report run`, which runs as the installation.
ACTION_RUN_REPORT_EXPORTED = "workflow.run_report_exported"

# ── CHY-289: the export of the installation ───────────────────────────────────
# `cc export` began a complete copy of the installation's records: the form of
# the export and how many tables it holds. Written before anything is read, in a
# transaction of its own, so an export that fails halfway is recorded too; the
# copy holds this entry and names it in its manifest. No actor: the command runs
# as the installation, from the host.
ACTION_INSTALLATION_EXPORTED = "installation.exported"


def target_ref(entity_type: str, entity_id: UUID | str) -> str:
    """Build the `{type}:{uuid}` reference used by audit_log.target_ref.

    The schema stores one text column rather than the entity_type/entity_id pair
    the original ticket described. That is deliberate and predates this change:
    a pair cannot be covered by a foreign key either (see ADR-025 on polymorphic
    references), so splitting it buys nothing and costs an index.
    """
    return f"{entity_type}:{entity_id}"


async def write_audit(
    conn: asyncpg.Connection,
    *,
    action: str,
    actor_id: UUID | None = None,
    target: str | None = None,
    payload: dict[str, Any] | None = None,
) -> UUID:
    """Append one entry. Returns its id.

    actor_id is nullable because some entries have no human author — a scheduled
    benchmark, a system migration. It is *not* nullable as a convenience for call
    sites that did not bother to resolve the actor; those should resolve it.

    Deliberately no try/except. If the audit write fails, the surrounding
    transaction must fail with it: a state change that could not be recorded is
    exactly the change that must not silently happen.

    The entry is checked against the event catalog first (CHY-298,
    kernel/audit_events.py): an action, field, actor or target the catalog does
    not describe raises UndeclaredAuditEntryError, with the same effect as a failed
    INSERT. The catalog is what the supplier documentation tells a customer the
    log holds; an entry that contradicts it would make that document wrong.
    """
    check_entry(action, actor_id=actor_id, target=target, payload=payload or {})
    return await conn.fetchval(
        "INSERT INTO audit_log (actor_id, action, target_ref, payload) "
        "VALUES ($1, $2, $3, $4::text::jsonb) RETURNING id",
        actor_id,
        action,
        target,
        json.dumps(payload or {}),
    )


# Moved here from domain/governance.py with CHY-106. It describes audit_log,
# which the kernel owns; it lived under `governance` only because merge-request
# approvals were the first thing anybody audited. A schema in the wrong module
# is how a table acquires a second owner.
#
# A comment and not part of the docstring: Pydantic publishes the docstring as
# the schema description, and where a file used to live is no business of an
# API consumer. Caught by the contract diff.
class AuditLogEntry(BaseModel):
    """A single audit log entry — immutable, append-only.

    action:     action identifier (e.g. "block.created", "block.approved")
    target_ref: reference to the affected object (e.g. "block:{uuid}")
    payload:    full context at the time of the action (who, what, with what)

    Important: entries are never updated or deleted. Corrections are written
    as new entries referencing the erroneous original entry. This is a hard
    invariant for GDPR compliance.
    """

    id: UUID
    actor_id: UUID | None = None
    # The role actor_id held when the entry was written, copied from the actors
    # table by the trigger of migration 050 (CHY-285). None where no person
    # acted, and for entries written before that migration.
    actor_role: str | None = None
    action: str
    target_ref: str | None = None
    payload: dict[str, Any] = {}
    created_at: datetime


async def read_entries(pool, *, target: str | None = None,
                       actor_id: UUID | None = None,
                       limit: int = 100, offset: int = 0) -> list[AuditLogEntry]:
    """A page of the log, newest first, optionally narrowed to one target or actor.

    The log is read only in the kernel — here, in `entries_for` below, and in
    kernel/audit_search.py, which answers the combined filters of CHY-286 and
    serves GET /v1/audit-log since. api/v1/audit.py assembled the query itself
    until CHY-123 — a transport module holding the schema of a kernel-owned
    table.

    **Who may read what is not decided here**, and that is deliberate rather
    than an omission. The rule is "reviewer or higher, or the author of the
    block in question", and authorship belongs to the repository context. The
    kernel uses nobody (ADR-030 zone 3), so it cannot ask. The composition
    stays in the transport layer, which is the only one allowed to see both.
    """
    where, params = "", []
    if target is not None:
        where = "WHERE target_ref = $1"
        params = [target]
    elif actor_id is not None:
        where = "WHERE actor_id = $1"
        params = [actor_id]

    # The column list is written twice, here and in `entries_for`;
    # tests/test_audit_log.py holds both to actor_role (050).
    rows = await pool.fetch(
        "SELECT id, actor_id, actor_role, action, target_ref, payload, created_at "
        f"FROM audit_log {where} "
        f"ORDER BY created_at DESC, id DESC "
        f"LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}",
        *params, limit, offset,
    )
    return [AuditLogEntry(**dict(r)) for r in rows]


async def entries_for(conn, target: str, actions: tuple[str, ...]) -> list[AuditLogEntry]:
    """Every entry of one target with one of these actions, oldest first.

    For a decision made inside a transaction: four eyes asks who wrote a block
    version since its line was last approved (CHY-163, ADR-045). On the
    caller's connection, so the answer belongs to the transaction that acts on
    it, and unpaged — one block has few entries, and a page boundary would
    split the answer.
    """
    rows = await conn.fetch(
        "SELECT id, actor_id, actor_role, action, target_ref, payload, created_at "
        "FROM audit_log WHERE target_ref = $1 AND action = ANY($2::text[]) "
        "ORDER BY created_at, id",
        target, list(actions),
    )
    return [AuditLogEntry(**dict(r)) for r in rows]
