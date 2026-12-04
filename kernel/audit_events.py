"""
kernel/audit_events.py

The catalog of audit events: every action the audit log can hold, who acts,
what it points at and which fields its payload carries (CHY-298).

Why a catalog in code and not a table in a document:
  A customer validating Cohereny asks which events the audit trail records and
  with which fields (PIC/S PI 041-1 §9.6, FDA Part 11). A hand-written answer
  goes stale the day somebody adds a field — arc42 §5.6 did. So the answer is
  written here, once, and two things hold it to the code:

  - `write_audit` refuses an entry the catalog does not describe: an unknown
    action, a field it does not name, a field it names as always present but
    missing, an actor where it says the system acts (or none where it says an
    account acts), a target of another kind. The audit write fails, and with it
    the transaction of the change it records — the same rule as for a failed
    INSERT (see `write_audit`). Six call sites build their payload with a
    spread (`**detail`); no static reading sees those keys, the check at write
    time does.
  - scripts/gxp_docs.py writes the event catalog of gxp/records-and-audit-trail
    (.md and .de.md) from this module, and tests/test_gxp_docs.py fails when the
    committed documents are not what it writes.

What each event and each field means, in words, is not here but in
gxp/audit-events.yaml, English and German in the same record: this module holds
what write_audit enforces, that file what a customer reads. Two files, held
together by tests/test_gxp_docs.py in both directions.

What this is not: a schema for the values. The catalog says which fields an
entry carries, not their types; a value is evidence of what the code did, and
the code is where its type is decided.

The kernel uses nobody (ADR-030 zone 3): this module imports nothing from the
contexts. The node fields of `workflow.node_added` are therefore written out
here as well as in contexts/orchestration/service.py (`_NODE_AUDIT_FIELDS`);
tests/test_audit_events.py holds the two together.

Called by:
  - kernel/audit.py        (write_audit: check_entry)
  - scripts/gxp_docs.py    (the generated event catalog)

Dependencies:
  - none
"""
from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Any
from uuid import UUID


class Actor(enum.StrEnum):
    """Who stands in `audit_log.actor_id` for an event."""

    #: A signed-in account: a person, or a technical account (CHY-163).
    ACCOUNT = "account"
    #: Nobody: the engine, the purge or a timer acted. actor_id is NULL, and the
    #: entry says so by naming no one.
    SYSTEM = "system"
    #: Either, depending on the path: a fallback inside a workflow run started
    #: by the engine names no account, the same fallback on /v1/complete does.
    EITHER = "either"


#: In `Event.targets` beside the kinds: the entry points at nothing. The
#: account report is about every account at once, and names none (CHY-288).
NO_TARGET = None
#: In `Event.targets` beside the kinds: the entry points at whatever the person
#: named. An export of the audit trail filtered to one object stands in that
#: object's history, and an object of any kind can be filtered for (CHY-286).
#: Any kind, not no target: that is NO_TARGET, and an event takes both only
#: where it says so.
ANY_TARGET = "*"


@dataclass(frozen=True)
class Event:
    """One action of the audit log: what write_audit holds an entry to."""

    actor: Actor
    #: The kinds of `target_ref` (`{kind}:{id}`) the entry may point at, and
    #: NO_TARGET or ANY_TARGET where it points at nothing or at what was named.
    targets: tuple[str | None, ...]
    #: Fields every entry of this action carries.
    fields: tuple[str, ...] = ()
    #: Fields an entry carries only in some cases; gxp/audit-events.yaml says when.
    optional: tuple[str, ...] = ()
    #: Written by an SQL function of a migration rather than by write_audit.
    #: The check at write time does not see these; tests/test_audit_events.py
    #: reads the migrations instead.
    written_in_sql: bool = False
    #: Belongs to the LangGraph pilots, which the workflow runner replaces
    #: (ADR-028, CHY-179). Still written while a pilot runs.
    retiring: bool = False


class UndeclaredAuditEntryError(Exception):
    """An entry the event catalog does not describe.

    A programming error, not a caller's: no request can choose an action or a
    payload key. Deliberately not a KernelError, so api/main.py maps it to
    nothing and the caller sees a 500 with the request id — and the change the
    entry was meant to record is rolled back with it.
    """


#: The node columns `workflow.node_added` copies, in the order of
#: contexts/orchestration/service.py `_NODE_AUDIT_FIELDS`.
NODE_FIELDS: tuple[str, ...] = (
    "node_ref", "node_type", "name", "join_policy", "task_type", "function",
    "function_version", "document_name", "document_max_bytes", "document_max_pages",
    "target_workflow_id", "target_workflow_version", "review_role", "review_timeout",
    "on_timeout", "review_areas", "review_sample_rate", "signature_meaning",
)

#: The edge fields both connection events carry (`connection_audit_payload`).
CONNECTION_FIELDS: tuple[str, ...] = (
    "connection_id", "source_node_ref", "target_node_ref", "label", "execution_mode",
    "loop_limit", "condition",
)

#: The fields every status move of a block carries (contexts/repository/service.py
#: `_move`), and those it carries in some cases: a reason when one was given, the
#: mode in a direct scope, four eyes for a data-flow block.
_MOVE = ("from_status", "to_status", "version")
_MOVE_OPTIONAL = ("reason", "mode", "four_eyes")

A, S, E = Actor.ACCOUNT, Actor.SYSTEM, Actor.EITHER

# ── the events ────────────────────────────────────────────────────────────────
#
# In the order of the constants in kernel/audit.py. The key is the action as it
# stands in the table; tests/test_audit_events.py holds the keys and the
# constants to each other in both directions.
EVENTS: dict[str, Event] = {
    # accounts
    "actor.provisioned": Event(A, ("actor",), ("role", "is_service_account", "source")),
    "actor.role_changed": Event(A, ("actor",), ("from", "to", "source")),
    "actor.service_account_changed": Event(A, ("actor",), ("from", "to", "source")),
    "actor.anonymized": Event(A, ("actor",), ("legal_basis", "previous_role")),
    # context blocks
    "block.created": Event(A, ("block",), ("version", "block_type", "scope_id")),
    "block.edited": Event(A, ("block",), ("version", "fields")),
    "block.superseded": Event(
        A, ("block",),
        ("from_version", "to_version", "from_status", "author_id", "change_reason"), written_in_sql=True),
    "block.deprecated": Event(A, ("block",), ("to_status", "retired_versions")),
    "block.submitted": Event(A, ("block",), _MOVE, _MOVE_OPTIONAL),
    "block.withdrawn": Event(A, ("block",), _MOVE, _MOVE_OPTIONAL),
    "block.approved": Event(A, ("block",), (*_MOVE, "author_id", "approved_by"), _MOVE_OPTIONAL),
    "block.rejected": Event(A, ("block",), _MOVE, _MOVE_OPTIONAL),
    # retention
    "retention.policy_changed": Event(
        A, ("retention",),
        ("retention_class", "scope_id", "from_keep_days", "had_policy", "reason"),
        ("to_keep_days", "removed")),
    "retention.purged": Event(
        S, ("retention",),
        ("counts", "affected", "installation", "scopes_with_own_period")),
    # context blocks
    "block.promoted": Event(
        A, ("block",),
        ("from_block_id", "from_version", "from_scope_id", "to_scope_id")),
    # scopes
    "scope.created": Event(
        A, ("scope",),
        ("scope_path", "node_type", "parent_id", "privacy_level")),
    "scope.member_added": Event(A, ("scope",), ("member_id", "role", "again")),
    "scope.member_revoked": Event(A, ("scope",), ("member_id", "role", "self")),
    "scope.direct_call_risk_class_set": Event(
        A, ("scope",),
        ("from", "to", "effective", "sample_rate")),
    "scope.gxp_mode_requested": Event(A, ("scope",), ("request_id",)),
    "scope.gxp_mode_enabled": Event(A, ("scope",), ("request_id", "requested_by", "requested_at")),
    "scope.gxp_mode_withdrawn": Event(A, ("scope",), ("request_id", "requested_by", "reason")),
    # review areas
    "review_area.created": Event(A, ("scope",), ("area", "area_id")),
    "review_area.member_added": Event(A, ("scope",), ("area", "member_id", "again")),
    "review_area.member_revoked": Event(A, ("scope",), ("area", "member_id")),
    # pilots (retiring)
    "pilot.run_started": Event(
        A, ("pilot_run",),
        ("pilot_name", "input_file", "config_version", "overrides"), retiring=True),
    "pilot.oversight_decided": Event(
        A, ("pilot_run",),
        ("decision", "started_by", "decided_by"), retiring=True),
    "pilot.run_cancelled": Event(
        A, ("pilot_run",),
        ("from_status",), ("in_flight", "released_oversight_gate"), retiring=True),
    "pilot.run_deleted": Event(A, ("pilot_run",), ("status", "owner_id"), retiring=True),
    # model calls
    "routing.fell_back": Event(
        E, ("task_type", "workflow_run"),
        ("chosen", "answered", "attempts"), ("workflow_id", "node_ref", "iteration", "task_type")),
    "workflow.config_changed": Event(
        A, ("workflow_config",),
        ("version", "sections"), retiring=True),
    # workflows
    "workflow.created": Event(A, ("workflow",), ("name", "scope_id", "version", "risk_class")),
    "workflow.activated": Event(
        A, ("workflow",),
        ("from_status", "to_status", "version", "lineage_id", "supersedes_version", "definition_digest", "digest_algorithm",
         "warnings", "self_approved")),
    "workflow.deprecated": Event(
        A, ("workflow",),
        ("from_status", "to_status", "version", "lineage_id"), ("superseded_by_version", "superseded_by")),
    "workflow.run_started": Event(
        A, ("workflow_run",),
        ("workflow_id", "workflow_version", "redactions"), ("documents_expected",)),
    "workflow.run_oversight_decided": Event(
        A, ("workflow_run",),
        ("decision", "node_id", "execution_id", "reason_given", "required", "self_approved",
         "meaning", "content_sha256", "electronic_signature", "signing_request",
         "authenticated_at"),
        ("approvals", "level", "area", "votes")),
    "workflow.run_content_resolved": Event(A, ("workflow_run",), ("nodes", "started_by_reader")),
    "workflow.run_cancelled": Event(
        A, ("workflow_run",),
        ("from_status", "nodes", "started_by_canceller", "reason_given")),
    "workflow.run_document_received": Event(
        A, ("workflow_run",),
        ("name", "media_type", "bytes", "pages", "characters", "redactions", "findings")),
    "workflow.run_expired": Event(S, ("workflow_run",), ("node_ref", "reason", "waiting_since")),
    "workflow.run_escalated": Event(
        S, ("workflow_run",),
        ("node_ref", "reason", "to"), ("votes",)),
    "workflow.run_gate_reached": Event(
        S, ("workflow_run",),
        ("node_ref", "level", "gate", "minimum", "because", "data_class", "risk_class", "areas", "after_differing_votes"), ("sample_rate", "drawn")),
    "workflow.sample_reviewed": Event(
        A, ("workflow_run",),
        ("node_ref", "sample_id", "verdict", "reason_given", "self_approved")),
    "direct_call.sample_reviewed": Event(
        A, ("direct_call_sample",),
        ("scope_id", "task_type", "verdict", "reason_given", "self_approved")),
    "workflow.loop_exhausted": Event(
        S, ("workflow_run",),
        ("node_ref", "to", "loop_limit", "went_on_to", "run_failed")),
    "workflow.version_created": Event(
        A, ("workflow",),
        ("lineage_id", "from_workflow_id", "from_version", "to_version", "nodes", "connections", "reason")),
    "workflow.node_changed": Event(A, ("workflow",), ("node_ref", "node_id", "fields")),
    "workflow.node_removed": Event(
        A, ("workflow",),
        ("node_ref", "node_type", "node_id", "connections_removed")),
    "workflow.node_added": Event(A, ("workflow",), ("version", *NODE_FIELDS, "node_id", "fields")),
    "workflow.connection_added": Event(A, ("workflow",), ("version", *CONNECTION_FIELDS)),
    "workflow.connection_removed": Event(A, ("workflow",), ("version", *CONNECTION_FIELDS)),
    "workflow.run_completed": Event(S, ("workflow_run",), ("from_status", "workflow_version")),
    "workflow.run_failed": Event(
        S, ("workflow_run",),
        ("from_status", "workflow_version", "node_ref", "cause"),
        ("in_flight", "last_seen", "waiting")),
    "direct_call.answered": Event(
        A, ("scope",),
        ("task_type", "chosen", "answered", "fell_back", "block_versions", "redactions", "sample_id")),
    "workflow.signing_requested": Event(
        A, ("workflow_run",),
        ("signing_request", "node_id", "decision", "content_sha256", "meaning", "requested_at", "expires_at")),
    # searching the trail, the account review, integrity (CHY-286, CHY-288, CHY-290)
    "audit_log.exported": Event(A, (NO_TARGET, ANY_TARGET), ("format", "query")),
    "account_report.exported": Event(A, (NO_TARGET,), ("format", "changes_since", "accounts")),
    "workflow.run_sealed": Event(
        S, ("workflow_run",),
        ("status", "form", "algorithm", "trace_sha256", "content_sha256", "rows")),
    "audit_chain.verified": Event(
        S, ("audit_chain",),
        ("result", "head", "links", "entries", "anchors_given", "anchors_matched", "problems",
         "runs")),
    # the readable report of a run (CHY-287): a person through the API, nobody
    # through `cc report run`
    "workflow.run_report_exported": Event(E, ("workflow_run",), ("format", "seal")),
    # the export of the installation (CHY-289): `cc export`, as the installation
    "installation.exported": Event(S, (NO_TARGET,), ("form", "tables")),
}

del A, S, E


def check_entry(action: str, *, actor_id: UUID | None, target: str | None,
                payload: dict[str, Any]) -> None:
    """Refuse an entry the catalog does not describe (see the module docstring).

    Every finding at once, so the error names everything that is wrong with
    the entry rather than the first thing.
    """
    event = EVENTS.get(action)
    if event is None:
        msg = (f"audit action {action!r} is not in the event catalog; "
               f"declare it in kernel/audit_events.py EVENTS")
        raise UndeclaredAuditEntryError(msg)
    found: list[str] = []
    allowed = set(event.fields) | set(event.optional)
    unknown = sorted(set(payload) - allowed)
    if unknown:
        found.append(f"fields not in the catalog: {unknown}")
    missing = sorted(set(event.fields) - set(payload))
    if missing:
        found.append(f"fields the catalog says are always there are missing: {missing}")
    if event.actor is Actor.ACCOUNT and actor_id is None:
        found.append("the catalog says an account acts, and no actor was given")
    if event.actor is Actor.SYSTEM and actor_id is not None:
        found.append("the catalog says the system acts, and an actor was given")
    kind = target.split(":", 1)[0] if target else None
    if kind not in event.targets and not (kind is not None and ANY_TARGET in event.targets):
        found.append(f"target kind {kind!r} is not one of {list(event.targets)}")
    if found:
        msg = f"audit entry {action!r} does not match the event catalog: " + "; ".join(found)
        raise UndeclaredAuditEntryError(msg)
