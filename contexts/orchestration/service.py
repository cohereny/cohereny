"""
contexts/orchestration/service.py

Use cases of the orchestration context (ADR-030, CHY-82).

The published interface, together with schema and errors. Each function owns a
transaction, asks the aggregate for the decision and the store for the
execution, and returns something that has nothing to do with HTTP.

Callable from outside the API on purpose. ADR-030 point 4 turns on it: when the
runner of CHY-127 arrives it uses this interface rather than building a second
way to read a graph — and two ways to read a graph become two opinions about
which edges exist.

Dependencies:
  - contexts.orchestration.{graph, store, schema, errors}
  - kernel.{access, audit, identity, mapping_cipher, redaction}
"""
from __future__ import annotations

import itertools
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from contexts.orchestration import conditions
from contexts.orchestration import dataflow
from contexts.orchestration import decider
from contexts.orchestration import definition
from contexts.orchestration import execution
from contexts.orchestration import graph as analysis
from contexts.orchestration import output_schema
from contexts.orchestration import runner
from contexts.orchestration import store
from contexts.orchestration import votes
# Re-exported, not merely imported. A caller of `advance_run` has to be able
# to build an ExecutorRegistry — it is a parameter of the published interface,
# so it is published here. `execution` itself stays internal, and the boundary
# guard is right to say so: it caught the transport importing it directly
# within a minute of the route being written.
from contexts.orchestration.execution import (
    ConditionEvaluator,
    ExecutorRegistry,
    NodeContext,
    NodeExecutor,
    NodeResult,
    evaluate_edge_condition,
)
# Re-exported for the same reason: an executor reads the run's own input under
# this key -- the model call takes `identifiers_to_redact` from there (CHY-63)
# -- and `dataflow` stays internal.
from contexts.orchestration.dataflow import RUN_INPUT
# Re-exported: the transport builds the installation's ceiling from its
# configuration and hands it in (ADR-049); `documents` stays internal.
from contexts.orchestration import documents
from contexts.orchestration.documents import DocumentLimits, DocumentUpload

__all__ = [
    "RUN_INPUT",
    "ConditionEvaluator",
    "DocumentLimits",
    "DocumentUpload",
    "ExecutorRegistry",
    "NodeExecutor",
    "NodeResult",
    "evaluate_edge_condition",
]
from contexts.orchestration.errors import (
    ConnectionNotFound,
    DocumentAlreadyReceived,
    DocumentNotExpected,
    DocumentNotFromStarter,
    MalformedCondition,
    OrchestrationError,
    GateBelowMinimum,
    NotInReviewArea,
    OversightGateMissing,
    SampleAlreadyJudged,
    SampleContentPurged,
    SampleNotFound,
    ReviewAreaAmbiguous,
    ReviewAreaNotAtGate,
    ReviewAreaUnresolved,
    RunAlreadyFinished,
    RunContentPurged,
    RunDidNotSettle,
    RunNotAwaitingDocuments,
    RunNotAwaitingOversight,
    RunNotFound,
    WorkflowNotRunnable,
    InvalidNodeRef,
    NodeNotFound,
    SubWorkflowCycle,
    WorkflowInvalid,
    WorkflowNotEditable,
    WorkflowNotFound,
    # versions of a workflow (CHY-291)
    ComparedWorkflowNotFound,
    ServiceAccountMayNotActivate,
    WorkflowVersionInProgress,
    WorkflowVersionRetired,
    WorkflowVersionSourceIsDraft,
    # the signature at a gate (CHY-281, CHY-282)
    GateContentDiffers,
    GateMeaningMissing,
    SignedContentNotNamed,
    SignerNameMissing,
    # a sign-in of its own for every signature (CHY-280)
    FreshSignInRequired,
    SigningRequestOutsideGxpMode,
)
from contexts.orchestration.schema import (
    ContextRequirements,
    DocumentFinding,
    GateSignatureOut,
    NodeExecutionOut,
    OversightDecision,
    ReviewSampleDetail,
    ReviewSampleOut,
    ReviewSampleVerdict,
    RunCancelRequest,
    RunDocumentOut,
    RunDocumentsOut,
    ExhaustedLoopOut,
    RunNodesOut,
    RunResolvedOut,
    RunResolveRequest,
    WorkflowRunOut,
    WorkflowRunStart,
    ConnectionCreate,
    NodeCreate,
    ValidationOut,
    ViolationOut,
    WorkflowCreate,
    WorkflowDefinition,
    WorkflowListOut,
    WorkflowNode,
    WorkflowConnection,
    WorkflowStatusPut,
    # versions of a workflow (CHY-291)
    NodeUpdate,
    WorkflowComparisonOut,
    WorkflowVersionCreate,
    WorkflowVersionsOut,
    # finding runs (CHY-286)
    RunFilter,
    RunListOut,
    RunSummaryOut,
    # a sign-in of its own for every signature (CHY-280)
    SigningRequestCreate,
    SigningRequestOut,
)
from kernel import acting, current_call, digest, gxp_mode, mapping_cipher, review_areas, signatures
from kernel.access import require
from kernel.audit import (
    ACTION_DIRECT_CALL_SAMPLE_REVIEWED,
    ACTION_WORKFLOW_ACTIVATED,
    ACTION_WORKFLOW_CONNECTION_ADDED,
    ACTION_WORKFLOW_CONNECTION_REMOVED,
    ACTION_WORKFLOW_CREATED,
    ACTION_WORKFLOW_NODE_ADDED,
    ACTION_RUN_CANCELLED,
    ACTION_RUN_COMPLETED,
    ACTION_RUN_FAILED,
    ACTION_RUN_CONTENT_RESOLVED,
    ACTION_RUN_DOCUMENT_RECEIVED,
    ACTION_RUN_ESCALATED,
    ACTION_RUN_EXPIRED,
    ACTION_RUN_GATE_REACHED,
    ACTION_RUN_LOOP_EXHAUSTED,
    ACTION_SAMPLE_REVIEWED,
    ACTION_RUN_OVERSIGHT,
    ACTION_RUN_STARTED,
    ACTION_WORKFLOW_DEPRECATED,
    # versions of a workflow (CHY-291)
    ACTION_WORKFLOW_NODE_CHANGED,
    ACTION_WORKFLOW_NODE_REMOVED,
    ACTION_WORKFLOW_VERSION_CREATED,
    # a sign-in of its own for every signature (CHY-280)
    ACTION_RUN_SIGNING_REQUESTED,
    entries_for,
    target_ref,
    write_audit,
)
from kernel.errors import AccessDenied, CursorUnknown
from kernel.identity import Caller, display_names, full_name_of, resolve_actor, sign_in_of
from kernel.redaction import (
    RedactionPolicy,
    identifiers_from,
    identifiers_in,
    merged,
    placeholders_in,
    rebased,
    redact,
    redact_structure,
    refuse_identifiers_in,
    renamed,
    reserve,
    resolved,
)
from kernel import retention
from kernel.retention import Periods, PurgeResult, RetentionClass
import steps
# CHY-290: the seal of a finished run, and the check of every seal.
from contexts.orchestration import seal
from kernel import audit_chain
from kernel.audit import ACTION_RETENTION_PURGED, ACTION_RUN_SEALED
# CHY-287: the readable report of a run.
from contexts.orchestration import report as report_page
from contexts.orchestration.schema import ReportFormat, RunReportOut, RunSealOut
from kernel import audit_search
from kernel.audit import ACTION_RUN_REPORT_EXPORTED

logger = logging.getLogger(__name__)

#: Graph changes are allowed only here. The same rule context_blocks follows:
#: what a reviewer released must not change underneath the release.
EDITABLE_STATUS = "draft"

#: A person stopped the run (CHY-200, AI Act Art. 14(4)(e)).
CANCELLED = "cancelled"

#: Nobody decided at a gate before its time limit or the content period ran out
#: (CHY-254, ADR-050).
EXPIRED = "expired"

#: A run in one of these is over; advancing it again is a no-op rather than an
#: error, so a duplicate call from a retrying client cannot restart it.
_TERMINAL_RUN_STATES: frozenset[str] = frozenset(
    {"complete", "failed", "rejected", CANCELLED, EXPIRED})

#: The one status from which a human decision is accepted.
AWAITING = "awaiting_oversight"

#: The one status in which documents are accepted, and from which no node runs
#: (ADR-049).
AWAITING_DOCUMENTS = "awaiting_documents"


def _node_out(row) -> WorkflowNode:
    return WorkflowNode(**store.row_to_dict(row))


def _connection_out(row) -> WorkflowConnection:
    return WorkflowConnection(**dict(row))


def _definition_out(row, nodes=(), connections=()) -> WorkflowDefinition:
    return WorkflowDefinition(
        **store.row_to_dict(row),
        nodes=[_node_out(n) for n in nodes],
        connections=[_connection_out(c) for c in connections],
    )


def _as_mapping(raw) -> dict:
    """A stored JSONB column as a dict, whatever asyncpg handed back.

    asyncpg returns JSONB as str on some versions and as dict on others — the
    third place in this codebase to meet that, and the reason both store
    modules carry a row_to_dict.
    """
    if raw is None:
        return {}
    if isinstance(raw, str):
        return json.loads(raw)
    return dict(raw)


def _as_requirements(raw) -> ContextRequirements | None:
    """The stored `context_requirements` as the model, or None (CHY-134).

    Validated on the way out of the database rather than trusted. The CHECK in
    migration 022 makes a malformed value unstorable, so this cannot normally
    fail — and if it ever does, a run that stops with a validation message is
    the outcome to want. Composing everything instead, which is what a silently
    dropped requirement would do, is the failure that looks like success.
    """
    if raw is None:
        return None
    return ContextRequirements.model_validate(
        json.loads(raw) if isinstance(raw, str) else raw
    )


def _as_condition(raw) -> dict | None:
    """A stored condition as a mapping, or None for an unconditional edge.

    Absence answers differently here than in `_as_mapping`: a node without
    configuration has an empty one, but an edge without a condition does not
    have an empty condition — it is unguarded, and `Edge.has_condition`
    derives exactly that distinction from this return value.
    """
    if raw is None:
        return None
    return _as_mapping(raw)


async def _load_graph(conn_or_pool, workflow_id: UUID) -> analysis.Graph:
    """The stored graph, in the shape the analysis and the runner work on.

    Reduced to what those two read — id, ref, type and join policy of a node;
    the ends, guard, label and loop_limit of an edge. Handing them full rows
    would let a future rule quietly start depending on a column nobody loads.

    `join_policy` was missing here until CHY-260 (09.11.2026). The runner's
    own tests build their graphs by hand, with the policy, so they passed;
    every stored join meanwhile behaved as `wait_any`, and a `wait_all` step
    started on its first input and read the others as missing.
    """
    node_rows = await store.nodes(conn_or_pool, workflow_id)
    edge_rows = await store.connections(conn_or_pool, workflow_id)
    return analysis.Graph(
        nodes=[
            analysis.Node(id=r["id"], node_ref=r["node_ref"], node_type=r["node_type"],
                          join_policy=r["join_policy"])
            for r in node_rows
        ],
        edges=[
            analysis.Edge(
                id=r["id"], source=r["source_node_id"], target=r["target_node_id"],
                loop_limit=r["loop_limit"], condition=_as_condition(r["condition"]),
                label=r["label"],
            )
            for r in edge_rows
        ],
    )


# ── reading ───────────────────────────────────────────────────────────────────

async def list_workflows(pool, caller: Caller, scope_id: UUID | None = None) -> WorkflowListOut:
    require(await resolve_actor(pool, caller), "consumer")
    rows = (await store.workflows_in_scope(pool, scope_id) if scope_id is not None
            else await store.all_workflows(pool))
    items = [_definition_out(r) for r in rows]
    return WorkflowListOut(items=items, total=len(items))


async def get_workflow(pool, caller: Caller, workflow_id: UUID) -> WorkflowDefinition:
    """The definition without its graph.

    Nodes and edges come from `get_graph`. A listing entry and a full graph are
    different requests with different costs, and returning the graph here would
    make every list of ten workflows load ten graphs.
    """
    require(await resolve_actor(pool, caller), "consumer")
    row = await store.workflow(pool, workflow_id)
    if row is None:
        raise WorkflowNotFound
    return _definition_out(row)


async def get_graph(pool, caller: Caller, workflow_id: UUID) -> WorkflowDefinition:
    require(await resolve_actor(pool, caller), "consumer")
    row = await store.workflow(pool, workflow_id)
    if row is None:
        raise WorkflowNotFound
    return _definition_out(
        row,
        await store.nodes(pool, workflow_id),
        await store.connections(pool, workflow_id),
    )


# ── writing ───────────────────────────────────────────────────────────────────

async def create_workflow(pool, caller: Caller, body: WorkflowCreate) -> WorkflowDefinition:
    author = await resolve_actor(pool, caller)
    require(author, "contributor")
    async with pool.acquire() as conn, conn.transaction():
        row = await store.insert_workflow(conn, body, author.id)
        await write_audit(
            conn, action=ACTION_WORKFLOW_CREATED, actor_id=author.id,
            target=target_ref("workflow", row["id"]),
            # The risk class decides what every gate of this workflow asks at
            # least (CHY-223); who set it, and to what, is part of the record
            # of creating the workflow (CHY-285). None is a value too: it
            # means "nobody classified", and that counts as high.
            payload={"name": body.name, "scope_id": str(body.scope_id),
                     "version": row["version"], "risk_class": body.risk_class},
        )
    return _definition_out(row)


async def _require_draft(conn, workflow_id: UUID):
    """Lock the workflow and return its row; refuse if it is not a draft."""
    row = await store.lock_workflow(conn, workflow_id)
    if row is None:
        raise WorkflowNotFound
    if row["status"] != EDITABLE_STATUS:
        raise WorkflowNotEditable(row["status"])
    return row


# ── the graph in the audit log (CHY-285) ──────────────────────────────────────
#
# What an entry about a node or an edge carries, in one place: `add_node` and
# `add_connection` write it, and a copy of a graph into a new version (CHY-291)
# writes the same entries for the nodes and edges it copies, so a reader of the
# log meets one shape for one fact.
#
# Structure in full, free text by field name. A node's config holds prompt
# templates, its mappings and output schema are definitions a person wrote;
# like a block's content (ADR-045) they belong in the table that holds the
# graph, not in a log that is never deleted. What is in full is what a
# reviewer asks about: which node of which type, what it reviews and how, and
# which edge joins which nodes under which condition.

#: Node columns copied into the entry as they are.
_NODE_AUDIT_FIELDS = (
    "node_ref", "node_type", "name", "join_policy", "task_type", "function",
    "function_version", "document_name", "document_max_bytes", "document_max_pages",
    "target_workflow_id", "target_workflow_version", "review_role", "review_timeout",
    "on_timeout", "review_areas", "review_sample_rate", "signature_meaning",
)
#: Node columns named in the entry only when set, never copied.
_NODE_AUDIT_BY_NAME = ("description", "config", "context_requirements", "output_schema",
                       "input_mapping", "output_mapping")


def _plain(value):
    """A JSON-safe copy of a column value: intervals as seconds, decimals as
    numbers, UUIDs as text.

    The forms `kernel/digest.py` uses: an export reads a timeout as a number,
    not as Python's `str(timedelta)` ("2 days, 0:00:00"), and a sample rate as
    0.1, not as the "0.100" a NUMERIC(4, 3) column hands back.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, timedelta):
        total = value.total_seconds()
        return int(total) if total.is_integer() else total
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return str(value)


def node_audit_payload(row) -> dict:
    """The audit payload for one node row, as `insert_node` returns it."""
    return {
        **{name: _plain(row[name]) for name in _NODE_AUDIT_FIELDS},
        "node_id": str(row["id"]),
        "fields": sorted(name for name in _NODE_AUDIT_BY_NAME
                         if row[name] not in (None, {}, [])),
    }


def connection_audit_payload(row, *, source_node_ref: str, target_node_ref: str) -> dict:
    """The audit payload for one edge row, with the refs of its endpoints.

    The condition is copied: a guard such as `{"op": "eq", "field": "risk",
    "value": "high"}` is the edge's meaning, small, and written by a person
    about the workflow, not about a case.
    """
    return {
        "connection_id": str(row["id"]),
        "source_node_ref": source_node_ref, "target_node_ref": target_node_ref,
        "label": row["label"], "execution_mode": row["execution_mode"],
        "loop_limit": row["loop_limit"], "condition": row["condition"],
    }


async def add_node(pool, caller: Caller, workflow_id: UUID, body: NodeCreate) -> WorkflowNode:
    author = await resolve_actor(pool, caller)
    require(author, "contributor")
    async with pool.acquire() as conn, conn.transaction():
        workflow = await _require_draft(conn, workflow_id)
        if await store.node_by_ref(conn, workflow_id, body.node_ref):
            raise InvalidNodeRef(body.node_ref)
        row = await store.insert_node(conn, workflow_id, body)
        await write_audit(
            conn, action=ACTION_WORKFLOW_NODE_ADDED, actor_id=author.id,
            target=target_ref("workflow", workflow_id),
            payload={"version": workflow["version"], **node_audit_payload(row)},
        )
    return _node_out(row)


async def add_connection(
    pool, caller: Caller, workflow_id: UUID, body: ConnectionCreate
) -> WorkflowConnection:
    """Edges name their endpoints by `node_ref`, not by id.

    A client that has just posted two nodes knows the refs it chose; making it
    keep the returned ids to draw an edge between them is bookkeeping the
    server can do. The refs are unique per workflow, which is what makes it
    unambiguous.
    """
    author = await resolve_actor(pool, caller)
    require(author, "contributor")
    async with pool.acquire() as conn, conn.transaction():
        workflow = await _require_draft(conn, workflow_id)
        source = await store.node_by_ref(conn, workflow_id, body.source_node_ref)
        target = await store.node_by_ref(conn, workflow_id, body.target_node_ref)
        if source is None or target is None:
            raise NodeNotFound
        row = await store.insert_connection(
            conn, workflow_id, source_id=source["id"], target_id=target["id"], body=body
        )
        await write_audit(
            conn, action=ACTION_WORKFLOW_CONNECTION_ADDED, actor_id=author.id,
            target=target_ref("workflow", workflow_id),
            payload={"version": workflow["version"], **connection_audit_payload(
                row, source_node_ref=body.source_node_ref,
                target_node_ref=body.target_node_ref)},
        )
    return _connection_out(row)


async def remove_connection(pool, caller: Caller, workflow_id: UUID, connection_id: UUID) -> None:
    """Take an edge out of a draft. The entry says which edge it was: an edge
    that is gone has no row left to tell (CHY-285)."""
    author = await resolve_actor(pool, caller)
    require(author, "contributor")
    async with pool.acquire() as conn, conn.transaction():
        workflow = await _require_draft(conn, workflow_id)
        gone = await store.delete_connection(conn, workflow_id, connection_id)
        if gone is None:
            raise ConnectionNotFound
        await write_audit(
            conn, action=ACTION_WORKFLOW_CONNECTION_REMOVED, actor_id=author.id,
            target=target_ref("workflow", workflow_id),
            payload={"version": workflow["version"], **connection_audit_payload(
                gone, source_node_ref=gone["source_node_ref"],
                target_node_ref=gone["target_node_ref"])},
        )


async def update_node(pool, caller: Caller, workflow_id: UUID, node_id: UUID,
                      body: NodeUpdate) -> WorkflowNode:
    """Replace a draft's node, ref excepted (CHY-291).

    Without this a new version could only *add* to the graph it copied; the
    reason for most new versions — another prompt, another schema, another
    gate — needs an existing node to change. Draft only, like every other
    graph change, and the trigger of 052 holds the same line in the database.

    Audited with the fields that differ, never their values: the values are
    the configuration, which a reader finds on the version itself.
    """
    author = await resolve_actor(pool, caller)
    require(author, "contributor")
    async with pool.acquire() as conn, conn.transaction():
        await _require_draft(conn, workflow_id)
        before = await store.node(conn, workflow_id, node_id)
        if before is None:
            raise NodeNotFound
        after = await store.update_node(conn, workflow_id, node_id, body)
        await write_audit(
            conn, action=ACTION_WORKFLOW_NODE_CHANGED, actor_id=author.id,
            target=target_ref("workflow", workflow_id),
            payload={"node_ref": before["node_ref"], "node_id": str(node_id),
                     "fields": definition.changed_fields(definition.node_content(before),
                                                         definition.node_content(after))},
        )
    return _node_out(after)


async def remove_node(pool, caller: Caller, workflow_id: UUID, node_id: UUID) -> None:
    """Remove a node of a draft, and every edge into or out of it (CHY-291).

    A draft is rebuilt freely and judged by the validator at activation
    (decided by Thomas, 11.11.2026): a node whose removal takes the gate away
    is a draft that cannot be released, not a graph that runs without one.
    Released versions are frozen — here and by the trigger of 052 — so no
    run ever loses a node it has executed.

    The edges go in the same transaction, and before the node: the foreign
    keys would refuse the other order. The audit entry names them by the refs
    of their ends, so a reader sees what the graph lost without the ids.
    """
    author = await resolve_actor(pool, caller)
    require(author, "contributor")
    async with pool.acquire() as conn, conn.transaction():
        await _require_draft(conn, workflow_id)
        node = await store.node(conn, workflow_id, node_id)
        if node is None:
            raise NodeNotFound
        refs = {row["id"]: row["node_ref"] for row in await store.nodes(conn, workflow_id)}
        removed_edges = await store.delete_edges_of_node(conn, workflow_id, node_id)
        await store.delete_node(conn, workflow_id, node_id)
        await write_audit(
            conn, action=ACTION_WORKFLOW_NODE_REMOVED, actor_id=author.id,
            target=target_ref("workflow", workflow_id),
            payload={"node_ref": node["node_ref"], "node_type": node["node_type"],
                     "node_id": str(node_id),
                     "connections_removed": [
                         {"source_node_ref": refs[edge["source_node_id"]],
                          "target_node_ref": refs[edge["target_node_id"]]}
                         for edge in removed_edges]},
        )


# ── versions (CHY-291) ────────────────────────────────────────────────────────

async def create_version(pool, caller: Caller, workflow_id: UUID,
                         body: WorkflowVersionCreate) -> WorkflowDefinition:
    """The next version of a workflow: a draft that copies a released version.

    The whole graph comes along — every column of every node, every edge with
    its guard and limit — because a new version that started empty would be a
    new workflow, and the point of a version is that it differs from the last
    one by what the author changed and nothing else.

    From a released version only: a draft is edited, not copied. One draft per
    line: the next number is taken at creation, and two drafts released in the
    other order would leave `superseded_by_version` pointing downwards. The
    line is locked for the transaction so two requests cannot both take the
    same number; the unique indexes of 052 are the last wall behind that.

    The source may be the active version or a retired one — the second is how
    a version is reinstated: as a new version, validated and released like any.

    The reason goes into the audit log, which is kept for good, so it is read
    with the shipped redaction rules before anything is read or written and
    refused where they find an identifier (`ReasonCarriesIdentifiers`, the
    check of CHY-279). A name nobody lists they do not find (CHY-235).

    **In GxP mode the reason is required (CHY-283).** A new version is where a
    change to a released workflow begins, and "what is to change" is the
    reason Annex 11 §9 asks for; the scope is the source version's.
    """
    refuse_identifiers_in(body.reason)
    author = await resolve_actor(pool, caller)
    require(author, "contributor")
    async with pool.acquire() as conn, conn.transaction():
        # The line first, then the row: one lock order for every writer of a
        # line (store.lock_line_of), or a new version and an activation deadlock.
        line = await store.lock_line_of(conn, workflow_id)
        source = await store.lock_workflow(conn, workflow_id)
        if source is None:
            raise WorkflowNotFound
        if source["status"] == EDITABLE_STATUS:
            raise WorkflowVersionSourceIsDraft(source["version"])
        await gxp_mode.require_reason(conn, source["scope_id"], body.reason,
                                      what="a new version of a workflow")
        for row in line:
            if row["status"] == EDITABLE_STATUS:
                raise WorkflowVersionInProgress(row["version"], row["id"])
        version = max((row["version"] for row in line), default=source["version"]) + 1
        row = await store.insert_version(conn, source["id"], version=version, created_by=author.id)
        nodes, edges = await store.copy_graph(conn, source["id"], row["id"])
        # One entry for the copy. Not one per node: the nodes are what the
        # source already had, and the entries for changes to the draft come
        # from editing it (CHY-285).
        await write_audit(
            conn, action=ACTION_WORKFLOW_VERSION_CREATED, actor_id=author.id,
            target=target_ref("workflow", row["id"]),
            payload={"lineage_id": str(source["lineage_id"]),
                     "from_workflow_id": str(source["id"]), "from_version": source["version"],
                     "to_version": version, "nodes": len(nodes), "connections": len(edges),
                     "reason": body.reason},
        )
    return _definition_out(row, nodes, edges)


async def list_versions(pool, caller: Caller, workflow_id: UUID) -> WorkflowVersionsOut:
    """Every version of the workflow this version belongs to, oldest first."""
    require(await resolve_actor(pool, caller), "consumer")
    row = await store.workflow(pool, workflow_id)
    if row is None:
        raise WorkflowNotFound
    rows = await store.lineage(pool, row["lineage_id"])
    return WorkflowVersionsOut(lineage_id=row["lineage_id"],
                               items=[_definition_out(r) for r in rows], total=len(rows))


async def _canonical(conn_or_pool, definition_row) -> dict:
    """The stored definition in the form the digest and the comparison work on."""
    return definition.canonical_definition(
        definition_row,
        await store.nodes(conn_or_pool, definition_row["id"]),
        await store.connections(conn_or_pool, definition_row["id"]),
    )


async def compare_versions(pool, caller: Caller, workflow_id: UUID,
                           other_id: UUID) -> WorkflowComparisonOut:
    """What differs between two versions, by node_ref (CHY-291).

    Any two definitions, not only two of one line: the answer says whether they
    share a line, and a reviewer comparing a copy with its original in another
    scope has a legitimate question too. Both digests are the ones
    `workflow.activated` carries, so `identical` means what the audit means.
    """
    require(await resolve_actor(pool, caller), "consumer")
    row = await store.workflow(pool, workflow_id)
    if row is None:
        raise WorkflowNotFound
    other = await store.workflow(pool, other_id)
    if other is None:
        raise ComparedWorkflowNotFound(other_id)
    form, other_form = await _canonical(pool, row), await _canonical(pool, other)
    this_digest = definition.definition_digest(form)
    other_digest = definition.definition_digest(other_form)
    own = definition.DEFINITION_FIELDS
    return WorkflowComparisonOut(
        workflow_id=row["id"], other_workflow_id=other["id"],
        version=row["version"], other_version=other["version"],
        same_lineage=row["lineage_id"] == other["lineage_id"],
        definition_digest=this_digest, other_definition_digest=other_digest,
        identical=this_digest == other_digest,
        definition_fields=definition.changed_fields(
            {key: form[key] for key in own}, {key: other_form[key] for key in own}),
        nodes=definition.compare_nodes(form, other_form),
        connections=definition.compare_connections(form, other_form),
    )


# ── validation and activation ─────────────────────────────────────────────────

async def validate_workflow(pool, caller: Caller, workflow_id: UUID, *,
                            limits: DocumentLimits) -> ValidationOut:
    """A dry run. Says what activation would refuse, and changes nothing.

    Separate from activation because the two questions are asked at different
    moments: an editor wants to know while building, and a release wants to
    know at the last possible instant. Answering the first by attempting the
    second would activate workflows by accident.

    `limits` is the installation's ceiling for documents, which a document
    node may not exceed (ADR-049).
    """
    require(await resolve_actor(pool, caller), "consumer")
    if await store.workflow(pool, workflow_id) is None:
        raise WorkflowNotFound

    violations = await _violations(pool, workflow_id, limits)
    # Warnings are told while somebody is building, not only at release
    # (CHY-325): a join that may never fire fails runs, not activation.
    warnings = analysis.join_warnings(await _load_graph(pool, workflow_id))
    return ValidationOut(
        workflow_id=workflow_id,
        valid=not violations,
        violations=[ViolationOut(**v.__dict__) for v in violations],
        warnings=[ViolationOut(**w.__dict__) for w in warnings],
    )


async def _violations(conn_or_pool, workflow_id: UUID, limits: DocumentLimits, *,
                      gxp_mode: bool | None = None) -> list[analysis.Violation]:
    """Everything wrong with this graph, in-workflow rules and the call graph.

    The cycle check is separate in `graph.py` because it needs a second query;
    it is joined back here, where reading is allowed, so that a caller asking
    "is this workflow releasable" gets one answer rather than two.

    `gxp_mode` is the scope's mode where the caller has read it already — the
    activation, for its four eyes; otherwise it is read when a rule needs it.
    """
    graph = await _load_graph(conn_or_pool, workflow_id)
    violations = analysis.validate(graph)

    # Guards are checked here and not in graph.py: `analysis.validate` works on
    # the reduced graph and knows nothing about what a condition is. Checking
    # at activation is the whole point of choosing data over an expression —
    # the answer arrives while somebody is looking at the workflow, instead of
    # failing a run half way through (CHY-130).
    for edge in graph.edges:
        if edge.condition is None:
            continue
        try:
            conditions.check(edge.condition)
        except MalformedCondition as exc:
            violations.append(analysis.Violation(
                rule="malformed_condition",
                message=str(exc),
                connection_id=edge.id,
            ))

    # A compute node names code, and only the code knows whether it exists
    # (ADR-048). Refused here, at activation, not by the first run that reaches
    # the node — the acceptance of CHY-173.
    compute = {node.id: node.node_ref for node in graph.of_type("compute")}
    document = {node.id: node.node_ref for node in graph.of_type("document")}
    if compute or document or graph.of_type("human_review"):
        rows = await store.node_details(conn_or_pool, workflow_id)
        violations += _gate_violations(
            graph, rows, await _gate_areas_on_chain(conn_or_pool, workflow_id, rows),
            await _floor(conn_or_pool, workflow_id))
        for row in rows:
            if row["id"] in compute and steps.lookup(row["function"], row["function_version"]) is None:
                violations.append(analysis.Violation(
                    rule="unknown_function",
                    message=(f"{row['function']}@{row['function_version']} is not a registered "
                             f"step. Registered: {', '.join(steps.known())}."),
                    node_ref=compute[row["id"]],
                ))
            if row["id"] in document:
                violations += _above_ceiling(row, document[row["id"]], limits)
        violations += await _meaning_violations(conn_or_pool, workflow_id, graph, rows,
                                                gxp_mode=gxp_mode)

    calls: dict[UUID, set[UUID]] = {}
    for row in await store.sub_workflow_calls(conn_or_pool):
        calls.setdefault(row["workflow_id"], set()).add(row["target_workflow_id"])
    for cycle in analysis.sub_workflow_cycles(calls, workflow_id):
        violations.append(analysis.Violation(
            rule="sub_workflow_cycle",
            message=SubWorkflowCycle(cycle).args[0],
        ))
    return violations


async def _meaning_violations(conn_or_pool, workflow_id: UUID, graph, rows, *,
                              gxp_mode: bool | None) -> list[analysis.Violation]:
    """In GxP mode every gate fixes the meaning of a signature (CHY-281, E6).

    Refused at activation so the gap shows while somebody looks at the
    workflow, not when a person tries to sign. Asked of every gate, a sample
    gate included: the minimum of its scope can raise it to one that waits for
    a decision (CHY-223). The decision refuses the same gap again
    (GateMeaningMissing), for a version released before its scope went into
    GxP mode.
    """
    without = [graph.ref(row["id"]) for row in rows
               if row["id"] in {gate.id for gate in graph.of_type("human_review")}
               and row.get("signature_meaning") is None]
    if not without:
        return []
    if gxp_mode is None:
        definition = await store.workflow(conn_or_pool, workflow_id)
        gxp_mode = await store.gxp_mode(conn_or_pool, definition["scope_id"])
    if not gxp_mode:
        return []
    return [analysis.Violation(rule="gate_without_signature_meaning",
                               message=GateMeaningMissing(ref).args[0], node_ref=ref)
            for ref in sorted(without)]


def _escalation_edges(graph, node_id: UUID) -> frozenset[UUID]:
    """A node's outgoing edges guarded by the escalation guard (ADR-050)."""
    return frozenset(e.id for e in graph.successors(node_id)
                     if conditions.is_escalation(e.condition))


async def _floor(conn_or_pool, workflow_id: UUID) -> votes.Minimum:
    """The minimum of this workflow's gates: its scope's data class, its risk class."""
    definition = await store.workflow(conn_or_pool, workflow_id)
    return votes.minimum(await store.data_class(conn_or_pool, definition["scope_id"]),
                         definition["risk_class"])


async def _gate_areas_on_chain(conn_or_pool, workflow_id: UUID,
                               rows) -> dict[str, review_areas.Resolved]:
    """Every area a gate of this workflow names, as its scope chain defines them."""
    names = sorted({name for row in rows for name in (row.get("review_areas") or [])})
    if not names:
        return {}
    definition = await store.workflow(conn_or_pool, workflow_id)
    return await review_areas.resolve(conn_or_pool, definition["scope_id"], names)


def _gate_violations(graph, rows,
                     areas: Mapping[str, review_areas.Resolved] | None = None,
                     floor: votes.Minimum | None = None,
                     ) -> list[analysis.Violation]:
    """What activation refuses about a gate (ADR-050): its time limit, its
    areas, where it escalates to, and whether it asks for enough people.

    `areas` are the review areas the gates name, resolved on the workflow's
    scope chain; a name missing from it is defined nowhere above. `floor` is
    the minimum of the scope's data class and the workflow's risk class.
    """
    by_id = {row["id"]: row for row in rows}
    found: list[analysis.Violation] = []
    for gate in graph.of_type("human_review"):
        row = by_id.get(gate.id)
        if row is None:
            continue
        found += _timeout_violations(gate, row)
        found += _area_violations(gate, row, areas or {})
        found += _escalation_violations(graph, gate, by_id)
        if floor is not None:
            found += _level_violations(graph, gate, by_id, floor)
    return found


def _level_violations(graph, gate, by_id, floor: votes.Minimum) -> list[analysis.Violation]:
    """A gate below the minimum of its data and its risk is refused (CHY-223).

    Except one reached only after the areas of the gate before disagreed: they
    have looked, and the higher authority decides as drawn — the credit
    committee with one vote (Thomas, 09.11.2026). A gate that a timeout can
    reach is not excepted: nobody looked before it.
    """
    row = by_id[gate.id]
    rank = votes.strictness(row["review_role"], row.get("review_areas"))
    if rank >= floor.rank or _only_after_differing_votes(graph, gate, by_id):
        return []
    because = " and ".join(
        f"the data class {floor.data_class}" if source == "data_class" else
        f"the risk class {floor.risk_class or 'none (counts as high)'}"
        for source in floor.because)
    return [analysis.Violation(
        rule="review_below_minimum", node_ref=gate.node_ref,
        message=(f"{gate.node_ref} asks for {votes.LEVELS[rank]}, and {because} "
                 f"{'require' if len(floor.because) > 1 else 'requires'} at least "
                 f"{floor.level} (ADR-050). Set review_role, or name more review areas."))]


def _only_after_differing_votes(graph, gate, by_id) -> bool:
    """Whether a gate can be reached only because the areas before disagreed:
    every connection into it is an escalation, from a gate whose areas can
    differ and which does not escalate on a timeout."""
    incoming = graph.predecessors(gate.id)
    if not incoming:
        return False
    for edge in incoming:
        source = by_id.get(edge.source)
        if (source is None or not conditions.is_escalation(edge.condition)
                or source["on_timeout"] == "escalate"
                or len(source.get("review_areas") or []) < votes.AREAS_THAT_CAN_DIFFER):
            return False
    return True


def _timeout_violations(gate, row) -> list[analysis.Violation]:
    """A time limit without `on_timeout` would wait without saying what happens;
    `on_timeout` without a time limit never acts."""
    timeout, action = row["review_timeout"], row["on_timeout"]
    if timeout is not None and action is None:
        return [analysis.Violation(
            rule="timeout_without_action", node_ref=gate.node_ref,
            message=(f"{gate.node_ref} has a review_timeout but no on_timeout. Say what "
                     f"happens when nobody decides: reject (the run expires) or "
                     f"escalate (ADR-050)."))]
    if action is not None and timeout is None:
        return [analysis.Violation(
            rule="action_without_timeout", node_ref=gate.node_ref,
            message=(f"{gate.node_ref} has on_timeout but no review_timeout, so it never "
                     f"acts. Without a time limit a gate expires with the content "
                     f"period of its scope (ADR-050)."))]
    return []


def _area_violations(gate, row, areas: Mapping[str, review_areas.Resolved],
                     ) -> list[analysis.Violation]:
    """Each named area applies here and has somebody to vote for it (CHY-180).

    One vote per area, so the role may not say otherwise: `approver` with two
    or more areas promises one person where there are several, `four_eyes`
    with exactly one promises two where there is one vote.
    """
    names = row.get("review_areas") or []
    found = []
    for name in names:
        if name not in areas:
            found.append(analysis.Violation(
                rule="unknown_review_area", node_ref=gate.node_ref,
                message=(f"{gate.node_ref} asks for the review area {name!r}, which is "
                         f"defined neither on the workflow's scope nor above it "
                         f"(POST /v1/scopes/{{id}}/review-areas).")))
        elif areas[name].members == 0:
            found.append(analysis.Violation(
                rule="review_area_without_members", node_ref=gate.node_ref,
                message=(f"Nobody belongs to the review area {name!r} that {gate.node_ref} "
                         f"asks for, so the gate could never be decided.")))
    role = row["review_role"]
    if ((len(names) >= votes.AREAS_THAT_CAN_DIFFER and role == "approver")
            or (len(names) == 1 and role == "four_eyes")):
        found.append(analysis.Violation(
            rule="review_role_contradicts_areas", node_ref=gate.node_ref,
            message=(f"{gate.node_ref} names {len(names)} review area(s), one vote each, "
                     f"and review_role {role}, which says otherwise. Leave the role out: "
                     f"with areas, the areas say who decides (ADR-050).")))
    return found


def _escalation_violations(graph, gate, by_id) -> list[analysis.Violation]:
    """A gate that can escalate has an edge to go along, and it leads to a higher
    authority: a gate with an area of its own that the escalating gate does not
    name — the credit committee, with one vote (Thomas, 09.11.2026) — or else
    one that asks for at least as many people."""
    row = by_id[gate.id]
    escalations = _escalation_edges(graph, gate.id)
    found = []
    if not escalations:
        why = ("escalates on timeout" if row["on_timeout"] == "escalate" else
               "has review areas whose votes can differ"
               if len(row.get("review_areas") or []) >= votes.AREAS_THAT_CAN_DIFFER else None)
        if why:
            found.append(analysis.Violation(
                rule="escalation_without_edge", node_ref=gate.node_ref,
                message=(f"{gate.node_ref} {why} but has no escalation edge. Add an edge "
                         f"guarded by {dict(conditions.ESCALATION)} to the gate of the "
                         f"higher authority (ADR-050).")))
    source = votes.strictness(row["review_role"], row.get("review_areas"))
    for edge in graph.successors(gate.id):
        if edge.id not in escalations:
            continue
        target = graph.node(edge.target)
        target_row = by_id.get(target.id, {})
        if target.node_type != "human_review":
            found.append(analysis.Violation(
                rule="escalation_not_to_gate", node_ref=gate.node_ref,
                connection_id=edge.id,
                message=(f"The escalation edge of {gate.node_ref} leads to "
                         f"{target.node_ref}, a {target.node_type}. Escalating hands the "
                         f"decision to a higher authority: another human_review.")))
        elif (not set(target_row.get("review_areas") or []) - set(row.get("review_areas") or [])
              and votes.strictness(target_row.get("review_role"),
                                   target_row.get("review_areas")) < source):
            found.append(analysis.Violation(
                rule="escalation_to_weaker_gate", node_ref=gate.node_ref,
                connection_id=edge.id,
                message=(f"{gate.node_ref} escalates to {target.node_ref}, which asks for "
                         f"fewer people. The higher authority may not decide with less.")))
    return found


def _above_ceiling(row, node_ref: str, limits: DocumentLimits) -> list[analysis.Violation]:
    """A document node whose limits exceed the installation's ceiling (ADR-049).

    Refused at activation rather than clipped at the upload: a definition that
    promises 50 MB on an installation that takes 10 would be released saying
    something that is not true, and the first large file would find out.
    """
    found = []
    for column, ceiling, setting in (
        ("document_max_bytes", limits.max_bytes, "DOCUMENT_MAX_BYTES"),
        ("document_max_pages", limits.max_pages, "DOCUMENT_MAX_PAGES"),
    ):
        if row[column] is not None and row[column] > ceiling:
            found.append(analysis.Violation(
                rule="document_limit_above_installation",
                message=(f"{column} is {row[column]}; this installation accepts at most "
                         f"{ceiling} ({setting}). A node can narrow the installation's "
                         f"limit, not widen it."),
                node_ref=node_ref,
            ))
    return found


async def set_workflow_status(
    pool, caller: Caller, workflow_id: UUID, body: WorkflowStatusPut, *,
    limits: DocumentLimits,
) -> WorkflowDefinition:
    """Release or retire a workflow.

    Activation validates first, inside the same transaction that reads the
    status FOR UPDATE. Validating outside it would check a graph that another
    request could still change before the status is written — the check would
    pass and the released graph would be a different one.

    Retiring is not validated. A workflow already active is being taken out of
    service, and refusing that because its graph has meanwhile become invalid
    would trap the exact workflow somebody wants to stop.

    **A workflow that left the draft does not return to it (CHY-248).** Back in
    `draft` its graph could be edited again — underneath the runs that used it,
    which is the change `WorkflowNotEditable` exists to refuse. Until
    2026-11-07 the transition was accepted; the contract fuzzer reopened an
    active workflow and then failed to delete an edge its runs had counted.
    A released workflow changes by a new version (`create_version`).

    **Activating a version retires the active one of its line (CHY-291, E9,
    decided 11.11.2026).** In the same transaction, before the new one becomes
    active — the unique index allows one active version per line and is checked
    per statement — and audited twice: the retired version's entry names what
    superseded it, the activated version's entry names what it supersedes.
    Running runs are not touched: each run pins the version row it started on.

    **A retired version does not return to active** (`WorkflowVersionRetired`):
    reinstating is a new version made from it. The trigger of 052 refuses the
    transition as well; the service answers first, with a sentence.

    The entry `workflow.activated` carries the **SHA-256 of the canonical
    definition** (`definition.py`, `kernel/digest.py`): the evidence that what
    runs is what was validated. Whoever asks later recomputes it from the rows.

    **In GxP mode a second person releases (CHY-338).** Whoever created the
    version or changed its graph as a draft does not activate it, and neither
    does an admin (`decider.judge_release`). Outside GxP mode the activation is
    what it was, and the entry says whether an author released their own
    version (`self_approved`).
    """
    performer = await resolve_actor(pool, caller)
    require(performer, "reviewer")
    # Releasing a change is a person's answer (decided by Thomas, 12.11.2026);
    # retiring a version without a successor stays open to automation.
    if body.status == "active" and performer.is_service_account:
        raise ServiceAccountMayNotActivate

    async with pool.acquire() as conn, conn.transaction():
        # The line first, then the row — the lock order of create_version.
        await store.lock_line_of(conn, workflow_id)
        current = await store.lock_workflow(conn, workflow_id)
        if current is None:
            raise WorkflowNotFound
        if body.status == EDITABLE_STATUS and current["status"] != EDITABLE_STATUS:
            raise WorkflowNotEditable(current["status"])

        if body.status != "active":
            row = await store.set_status(conn, workflow_id, body.status)
            await write_audit(
                conn, action=ACTION_WORKFLOW_DEPRECATED, actor_id=performer.id,
                target=target_ref("workflow", workflow_id),
                payload={"from_status": current["status"], "to_status": body.status,
                         "version": current["version"],
                         "lineage_id": str(current["lineage_id"])},
            )
            return _definition_out(row)

        if current["status"] == "deprecated":
            raise WorkflowVersionRetired(current["version"])
        # Four eyes on the release (CHY-338), before anything about the graph
        # is said: whoever may not release learns that first, as at a gate. A
        # retired version first, though — nobody releases it, and its sentence
        # (make a new version) is the one that helps.
        # One reading of the mode for both rules that ask it (CHY-338, CHY-281).
        gxp_mode = await store.gxp_mode(conn, current["scope_id"])
        self_approved = await _release_judged(conn, performer, current, gxp_mode=gxp_mode)
        violations = await _violations(conn, workflow_id, limits, gxp_mode=gxp_mode)
        if violations:
            raise WorkflowInvalid(violations)
        # Art. 26(6) AI Act (CHY-266): a high-risk workflow — or one nobody
        # classified, which counts as high (ADR-050) — goes live only where
        # its trace and content are kept six months.
        if current["risk_class"] in (None, "high"):
            await retention.require_high_risk_periods(conn, current["scope_id"])
        # GxP mode (CHY-302, E3): whatever the risk class, a workflow goes
        # live there only once somebody has set how long its runs' content is
        # kept — the reasons given at its gates are part of it (CHY-283).
        await retention.require_gxp_periods(conn, current["scope_id"])

        definition_digest = definition.definition_digest(await _canonical(conn, current))
        # What the person releasing was warned about goes on record with the
        # release (CHY-325): a run that later fails at such a join can be
        # traced to a shape that was known when the version went live.
        warnings = analysis.join_warnings(await _load_graph(conn, workflow_id))
        predecessor = await _retire_predecessor(conn, performer.id, current)
        row = await store.set_status(conn, workflow_id, body.status)
        await write_audit(
            conn, action=ACTION_WORKFLOW_ACTIVATED, actor_id=performer.id,
            target=target_ref("workflow", workflow_id),
            payload={"from_status": current["status"], "to_status": body.status,
                     "version": current["version"],
                     "lineage_id": str(current["lineage_id"]),
                     "supersedes_version": None if predecessor is None else predecessor["version"],
                     "definition_digest": definition_digest,
                     "digest_algorithm": digest.ALGORITHM,
                     "warnings": [{"rule": w.rule, "node_ref": w.node_ref} for w in warnings],
                     # The check of CHY-338, in every entry: True, False or
                     # None ("not established"), as at the gate (CHY-275).
                     "self_approved": self_approved},
        )
    return _definition_out(row)


async def _release_judged(conn, performer, current, *, gxp_mode: bool) -> bool | None:
    """Who wrote this version, and may `performer` release it (CHY-338)?

    Read in the activating transaction, on the locked row: the graph of a draft
    is changed only under the same row lock (`_require_draft`), so no author
    can join between this read and the activation. The mode is the scope's
    at this moment, like a gate's (E5), read once by the caller.
    """
    authors = decider.authors_of(
        await entries_for(conn, target_ref("workflow", current["id"]),
                          decider.AUTHORING_ACTIONS),
        created_by=current["created_by"])
    return decider.judge_release(performer, authors=authors, gxp_mode=gxp_mode)


async def _retire_predecessor(conn, performer_id: UUID, successor):
    """The active version of the line steps down for `successor` (E9).

    The line is locked as a whole, so a second activation waits here and then
    finds the successor active. At most one version is active per line (052),
    so `active` holds at most one row besides the successor itself.
    """
    line = await store.lock_lineage(conn, successor["lineage_id"])
    active = [row for row in line
              if row["status"] == "active" and row["id"] != successor["id"]]
    if not active:
        return None
    predecessor = active[0]
    retired = await store.retire_superseded(conn, predecessor["id"],
                                            by_version=successor["version"])
    await write_audit(
        conn, action=ACTION_WORKFLOW_DEPRECATED, actor_id=performer_id,
        target=target_ref("workflow", predecessor["id"]),
        payload={"from_status": "active", "to_status": "deprecated",
                 "version": predecessor["version"],
                 "lineage_id": str(successor["lineage_id"]),
                 "superseded_by_version": successor["version"],
                 "superseded_by": str(successor["id"])},
    )
    return retired

# ── running a workflow (CHY-127) ──────────────────────────────────────────────

@dataclass(frozen=True)
class Advance:
    """What one call to `advance_run` achieved."""

    run: WorkflowRunOut
    rounds: int
    executed: tuple[str, ...] = ()
    #: Set by `record_oversight` alone: whoever started the run approved its
    #: result, outside GxP mode (CHY-275, E4). The transport answers it with
    #: the `Cohereny-Notice` header.
    self_approved: bool = False


@dataclass(frozen=True)
class Placeholders:
    """What a run's identifiers are replaced by, and the keys its mapping is
    sealed with (CHY-234).

    Handed in by the transport like the executors: the redaction rules of a
    scope come from the repository, which this context does not import
    (ADR-030), and the keys from the configuration.
    """

    policy_for: Callable[[UUID | None], Awaitable[RedactionPolicy]]
    keys: mapping_cipher.KeyRing


@dataclass(frozen=True)
class Engine:
    """What advances a run: the executors, and the pool they work in (CHY-92).

    The pool is the system pool. The engine works for the installation and sees
    every run; whether the person behind a request may start or decide one is
    checked before the engine is handed the run. The two travel together from
    the transport to `advance_run` and nowhere else, so they are one argument —
    and since CHY-234 so do the placeholders a run is stored with.
    """

    registry: ExecutorRegistry
    pool: object
    placeholders: Placeholders


def _run_out(row) -> WorkflowRunOut:
    d = dict(row)
    for column in ("input_data", "result"):
        if isinstance(d.get(column), str):
            d[column] = json.loads(d[column])
    return WorkflowRunOut(**d)


async def _load_state(conn, run_id: UUID) -> runner.RunState:
    return runner.rebuild_state(
        await store.executions(conn, run_id),
        await store.traversals(conn, run_id),
    )


@dataclass(frozen=True)
class _NodeDetail:
    """A node's own configuration and how it addresses its inputs.

    Kept out of `graph.Node` on purpose. The graph is what the state machine
    reads, and the state machine must stay decidable without a database — a
    routing rule that could reach into a node's configuration would end that
    property quietly, on the day someone finds it convenient.
    """

    config: dict
    #: Only a context_compose node has one; every other type stores NULL,
    #: which the database enforces (022). None means "everything the scope
    #: offers", not "nothing" — the difference the empty list would blur.
    context_requirements: ContextRequirements | None
    #: Only an llm_call has one, and it must (023). The key its model is
    #: routed by — carried from the row, never defaulted to the node type.
    task_type: str | None
    #: Only an llm_call may have one (039): the shape its answer is checked
    #: against before anything reads it (CHY-175).
    output_schema: dict | None
    #: Only a compute node has them, and must (040): the registered function
    #: and its pinned version (ADR-048).
    function: str | None
    function_version: int | None
    input_mapping: dict
    #: Only a document node has one, and must (041): the run's document it
    #: hands on (ADR-049).
    document_name: str | None = None


#: Stands in for a node the details query did not return. Every node has a row
#: with NOT NULL DEFAULT '{}' (018), so this is unreachable through the API —
#: but a KeyError here would surface as a failed run with a traceback instead
#: of an empty configuration, and an empty configuration is what the schema
#: promises.
_NO_DETAIL = _NodeDetail(
    config={}, context_requirements=None, task_type=None, output_schema=None,
    function=None, function_version=None, input_mapping={},
)


async def _load_node_details(conn, workflow_id: UUID) -> dict[UUID, _NodeDetail]:
    """Configuration and input mapping for every node of a workflow."""
    return {
        row["id"]: _NodeDetail(
            config=_as_mapping(row["config"]),
            context_requirements=_as_requirements(row["context_requirements"]),
            task_type=row["task_type"],
            output_schema=(_as_mapping(row["output_schema"])
                           if row["output_schema"] is not None else None),
            function=row["function"],
            function_version=row["function_version"],
            input_mapping=_as_mapping(row["input_mapping"]),
            document_name=row["document_name"],
        )
        for row in await store.node_details(conn, workflow_id)
    }


async def _node_input(conn, graph, run_row, node_id: UUID,
                      details: dict[UUID, _NodeDetail]) -> dict:
    """What this pass of this node receives.

    Assembled at **claim** time and written to `node_executions.input_data`,
    which makes it the record of what the node actually saw rather than a
    reconstruction of what it probably saw. On a loop those differ: the third
    pass read what its predecessor produced on the third pass, and by the time
    anyone asks, a fourth pass has replaced the answer a reconstruction would
    find.
    """
    edges = graph.predecessors(node_id)
    upstream: dict[str, dict] = {}
    if edges:
        rows = await store.predecessor_outputs(
            conn, run_row["id"], [edge.source for edge in edges]
        )
        upstream = {
            graph.ref(row["node_id"]): _as_mapping(row["output_data"])
            for row in rows
        }
    return dataflow.build_input(
        run_input=dict(run_row["input_data"] or {}),
        upstream=upstream,
        input_mapping=details.get(node_id, _NO_DETAIL).input_mapping,
    )


@dataclass(frozen=True)
class _Claim:
    """A node written down as started, with everything needed to run it.

    Carried from `_claim` to the executor rather than re-read there. The two
    happen in different transactions, and a second read could see a different
    world — the point of claiming is that this pass is decided.
    """

    step: object
    execution_id: UUID
    input_data: dict
    config: dict
    context_requirements: ContextRequirements | None
    task_type: str | None
    scope_id: object
    #: Checked by the service after the executor, not by the executor: an
    #: executor is injected and replaceable, the check is not (CHY-175).
    output_schema: dict | None = None
    function: str | None = None
    function_version: int | None = None
    #: The run's mapping as it stood at the claim (CHY-234); None before 036.
    run_mapping: Mapping[str, str] | None = None
    #: For a document node, its document as the run keeps it (ADR-049): read
    #: in the claim's transaction, like the node's input.
    document: Mapping | None = None
    #: The connections whose tokens this pass used up. A gate reads from them
    #: whether the run came by an escalation, and why (CHY-223).
    consumed: tuple[UUID, ...] = ()


async def _claim(conn, graph, run_row, steps, *,
                 run_mapping: Mapping[str, str] | None = None) -> list[_Claim]:
    """Write down that these nodes have started, and spend their tokens.

    In its own transaction, and **before** anything runs. Two reasons, and both
    are about what a crash leaves behind:

    A node that ran before leaving a trace could be handed out again by a
    concurrent advance — `in_flight` is read back from exactly these rows.

    And tokens are spent by *starting*, not by finishing. A node that died
    halfway would otherwise leave its token in place and arm itself again on
    the next advance, which is an infinite loop wearing the costume of a retry.
    """
    details = await _load_node_details(conn, run_row["workflow_id"])
    # The scope lives on the definition, not on the run — read once per round
    # rather than once per node, since every node of a run shares it.
    definition = await store.workflow(conn, run_row["workflow_id"])
    scope_id = definition["scope_id"] if definition else None
    claimed = []
    for step in steps:
        consumed = list(runner.consume(graph, await _load_state(conn, run_row["id"]), step.node_id))
        node_input = await _node_input(conn, graph, run_row, step.node_id, details)
        execution_id = await store.start_execution(conn, store.NewExecution(
            run_id=run_row["id"], node_id=step.node_id, iteration=step.iteration,
            consumed=consumed, input_data=node_input,
        ))
        detail = details.get(step.node_id, _NO_DETAIL)
        claimed.append(_Claim(
            step=step, execution_id=execution_id["id"], input_data=node_input,
            config=detail.config, context_requirements=detail.context_requirements,
            task_type=detail.task_type, scope_id=scope_id, run_mapping=run_mapping,
            output_schema=detail.output_schema,
            function=detail.function, function_version=detail.function_version,
            document=await _document_of(conn, run_row["id"], detail.document_name),
            consumed=tuple(consumed),
        ))
    return claimed


async def _document_of(conn, run_id: UUID, name: str | None) -> dict | None:
    """The run's document of this name, for the document node that hands it on."""
    if name is None:
        return None
    row = await store.run_document(conn, run_id, name)
    if row is None:
        return None
    return {**dict(row), "findings": _as_list(row["findings"])}


def _as_list(raw) -> list:
    """A stored JSONB array as a list, whatever asyncpg handed back (see `_as_mapping`)."""
    if isinstance(raw, str):
        return json.loads(raw)
    return list(raw or [])


# ── the run's placeholders (CHY-234) ──────────────────────────────────────────

def _opened(row, run_id: UUID, keys: mapping_cipher.KeyRing | None) -> dict[str, str] | None:
    """The run's mapping in the clear, or None for a run started before CHY-234.

    Whether a run keeps placeholders is decided by its row, never by whether a
    key is at hand: a missing key stops the run, it never lets a value through.
    Such a run, started before migration 036, keeps its values until its
    content period ends (E6) and is replaced only at each model call.
    """
    if row is None:
        return None
    if keys is None:
        msg = f"run {run_id} keeps its placeholders, and no key was handed in to open them"
        raise mapping_cipher.MappingKeyError(msg)
    if row["ciphertext"] is None:
        msg = f"the mapping of run {run_id} was cleared with its content"
        raise mapping_cipher.MappingUnreadableError(msg)
    sealed = mapping_cipher.Sealed(row["key_id"], bytes(row["nonce"]), bytes(row["ciphertext"]))
    return mapping_cipher.unseal(sealed, run_id=run_id, keys=keys)


def _sealed(mapping: Mapping[str, str], run_id: UUID, keys: mapping_cipher.KeyRing) -> dict:
    sealed = mapping_cipher.seal(mapping, run_id=run_id, keys=keys)
    return {"key_id": sealed.key_id, "nonce": sealed.nonce, "ciphertext": sealed.ciphertext}


def _with_placeholders(run_input: Mapping, policy: RedactionPolicy) -> tuple[dict, dict, dict]:
    """The input as it is stored, the run's mapping, and the counts per category.

    Every text of the input is replaced (E2), by the scope's rules and every
    name the caller listed. The list itself is not stored -- it is what it
    protects. It goes into the mapping, so later steps still search for each
    name (kernel.redaction.reserve).
    """
    listed = identifiers_from(run_input.get("identifiers_to_redact"))
    rest = {key: value for key, value in run_input.items() if key != "identifiers_to_redact"}
    stored, redaction = redact_structure(
        rest, identifiers=merged(policy.identifiers, listed), rules=policy.rules)
    mapping = reserve(listed, known=redaction.replacements, taken=redaction.preexisting)
    return stored, mapping, redaction.counts


async def _require_reason_in_gxp_mode(conn, run_row, reason: str | None, *,
                                      what: str) -> None:
    """In GxP mode a decision about a run is refused without a reason (CHY-283).

    The mode is the scope's of the run's workflow, read now: a run that
    reached its gate before the scope was switched on is decided under the
    rule all the same (E5).

    The reason stays where it was — with the run, as content, with the run's
    placeholders, cleared when the content period ends. That is the decision
    of 11.11.2026 (E3): not a copy in a log kept for good, but a content
    period somebody set (CHY-302). The audit entry says that a reason was
    given, and names the row that holds it.
    """
    definition = await store.workflow(conn, run_row["workflow_id"])
    await gxp_mode.require_reason(conn, definition["scope_id"], reason, what=what)


async def _reason_with_placeholders(conn, run_row, reason: str | None,
                                    placeholders: Placeholders) -> str | None:
    """A reason as it is stored -- given at the gate or when stopping the run
    (CHY-200) -- with the run's placeholders (E7).

    Whoever rejects easily writes the name into the reason -- "not the file of
    Ms Mustermann". Replaced like the input, by the run's mapping, the scope's
    rules and the shipped patterns, under the row lock; a value the run did not
    know yet extends its mapping. A run started before CHY-234 keeps its values
    here as everywhere (E6).
    """
    if not reason:
        return reason
    stored, _counts = await _with_run_placeholders(conn, run_row, reason, placeholders)
    return stored


async def _with_run_placeholders(conn, run_row, text: str,
                                 placeholders: Placeholders) -> tuple[str, dict[str, int]]:
    """A text as the run stores it, and what was replaced per category.

    By the run's mapping, the scope's rules, the shipped patterns and every
    value the run knows -- the names listed at its start among them --, under
    the mapping's row lock; a value the run did not know yet extends the
    mapping (E7). The run's own row is locked by the caller, first, as
    everywhere. A run without a mapping keeps its values (E6).
    """
    run_id = run_row["id"]
    current = _opened(await store.lock_pii_mapping(conn, run_id), run_id, placeholders.keys)
    if current is None:
        return text, {}
    definition = await store.workflow(conn, run_row["workflow_id"])
    policy = await placeholders.policy_for(definition["scope_id"] if definition else None)
    redaction = redact({"text": text}, rules=policy.rules, known=current,
                       identifiers=merged(policy.identifiers, identifiers_in(current)))
    if redaction.replacements != current:
        await store.update_pii_mapping(
            conn, run_id, **_sealed(redaction.replacements, run_id, placeholders.keys))
    return redaction.texts["text"], dict(redaction.counts)


async def _merged_output(conn, run_id: UUID, claim: _Claim, result: NodeResult,
                         keys: mapping_cipher.KeyRing | None) -> dict:
    """The node's output with its new names merged into the run's mapping.

    Under the row lock (E1). Another step of the run may have recorded since
    this one was claimed and handed out the same name for somebody else; then
    this step's names move, in its output as in the mapping
    (kernel.redaction.rebased).
    """
    output = dict(result.output)
    if claim.run_mapping is None or result.run_mapping is None:
        return output
    current = _opened(await store.lock_pii_mapping(conn, run_id), run_id, keys)
    if current is None:
        msg = f"the mapping of run {run_id} disappeared while a step was running"
        raise mapping_cipher.MappingUnreadableError(msg)
    mapping, renames = rebased(
        claim.run_mapping, result.run_mapping, current,
        taken=placeholders_in(output) - frozenset(result.run_mapping))
    if mapping != current:
        await store.update_pii_mapping(conn, run_id, **_sealed(mapping, run_id, keys))
    return renamed(output, renames)


async def advance_run(pool, run_id: UUID, *, registry: ExecutorRegistry,
                      keys: mapping_cipher.KeyRing | None = None) -> Advance:
    """Move a run as far as it will go, then stop.

    The one operation this module offers, and the reason there is only one:
    **starting a run and resuming it after a review are the same thing.** A
    gate is a row, so continuing means rebuilding the state and asking the
    machine what is next — exactly what starting does. Two functions would be
    two paths through the state machine, and the second one would be the one
    nobody exercises.

    Each round is two transactions, not one:

      1. lock the run, rebuild its state, plan, and claim the nodes to run
      2. …run them, outside any transaction…
      3. lock again, record the results, place the tokens they produce

    An LLM call inside an open transaction would hold a row lock for the length
    of a model's answer. The lock is there to make "decide and claim" atomic,
    which takes milliseconds; doing the work is not part of that.

    A node that raises does not take the run down quietly: its execution is
    recorded as `failed`, the run becomes `failed`, and the message survives.
    The alternative — swallowing it and carrying on — would produce a run that
    completed without doing its work, which is indistinguishable from success.

    `keys` open the run's placeholder mapping (CHY-234). Only a run without one
    — started before migration 036 — advances without them.

    How many rounds one advance may take follows from the definition
    (`runner.round_limit`, ADR-026). A run that still has work after them is
    ended as `failed` and the error raised (CHY-327): a bug that spins is worse
    than one that stops, and one that stops with the run at `running` leaves
    nothing that would ever end it.
    """
    executed: list[str] = []
    limit: int | None = None

    for round_number in itertools.count(1):
        async with pool.acquire() as conn, conn.transaction():
            run_row = await store.lock_run(conn, run_id)
            if run_row is None:
                raise RunNotFound
            # Over, or not started yet and not by this: a run waiting for its
            # documents starts with the last one (`receive_document`). Planning
            # here would run the steps that need no document while the others
            # wait. One test for both since CHY-327, to keep this function
            # within the complexity limit the round limit added to.
            if run_row["status"] in _TERMINAL_RUN_STATES | {AWAITING_DOCUMENTS}:
                return Advance(_run_out(run_row), round_number - 1, tuple(executed))

            graph = await _load_graph(conn, run_row["workflow_id"])
            # Once: the run is pinned to its version, its graph does not change.
            limit = limit or runner.round_limit(graph)
            state = await _load_state(conn, run_id)
            decision = runner.plan(graph, state)

            if decision.outcome in (runner.Outcome.COMPLETE, runner.Outcome.FAILED):
                row = await _end_as_planned(conn, graph, run_row, decision)
                return Advance(_run_out(row), round_number - 1, tuple(executed))

            if decision.outcome is runner.Outcome.RUN and not decision.steps:
                # RUN with nothing to start: work is in flight that this call
                # did not launch. Returning rather than spinning — whoever owns
                # that node will advance the run when it finishes. Before the
                # limit: this round claims nothing, so it cannot exceed it.
                return Advance(_run_out(run_row), round_number - 1, tuple(executed))

            if round_number > limit:
                # Ended here, under the run's lock and before the raise, so the
                # transaction commits it (CHY-327, R2-05). No node is at fault:
                # every one claimed so far has been recorded.
                await _fail_run(conn, run_row, str(RunDidNotSettle(run_id, limit)),
                                node_ref=None, cause="did_not_settle")
                break

            if decision.outcome is runner.Outcome.AWAIT_REVIEW:
                # The gate is claimed like any other node, and that is not
                # bookkeeping. Three things depend on it: the audit trail says
                # the run *reached* the gate rather than merely stopping; its
                # tokens are spent, so a second advance does not plan it again;
                # and releasing it has a row to complete. Without the claim,
                # the decision would have nothing to attach to and the run
                # would show a gap exactly where a human intervened.
                if await _at_gates(conn, graph, run_row, decision.steps):
                    row = await store.set_run_status(conn, run_id, "awaiting_oversight")
                    return Advance(_run_out(row), round_number - 1, tuple(executed))
                # Every gate reached was `sample`: passed, and the run goes on.
                continue

            run_mapping = _opened(await store.pii_mapping(conn, run_id), run_id, keys)
            claimed = await _claim(conn, graph, run_row, decision.steps, run_mapping=run_mapping)

        for claim in claimed:
            node = graph.node(claim.step.node_id)
            executed.append(node.node_ref)
            await _execute_and_record(
                pool, run_id,
                _Job(graph=graph, node=node, claim=claim, run_row=run_row),
                registry=registry, keys=keys,
            )

    raise RunDidNotSettle(run_id, limit)


async def _end_as_planned(conn, graph, run_row, decision: runner.Plan):
    """End a run the plan says is over: `complete`, or `failed` when tokens
    are left at a join that cannot fire (CHY-325, R2-01).

    The second is not a `complete` with a remark: the run did not reach what
    follows the join, a gate among it, and `complete` would say it had. One
    helper for both so that `advance_run` keeps a single test for "over".
    """
    if decision.outcome is runner.Outcome.COMPLETE:
        return await _complete_run(conn, run_row)
    stranded = [graph.ref(n) for n in decision.stranded]
    return await _fail_run(conn, run_row, decision.reason, node_ref=stranded[0],
                           cause="join_never_ready", waiting=stranded)


async def _at_gates(conn, graph, run_row, steps) -> bool:
    """Claim the gates the run has reached; True if it waits at one of them.

    A gate at `sample` does not hold the run (CHY-223): it passes, and a drawn
    pass goes into the review queue. Every other level waits for a person.
    """
    waiting = False
    for claim in await _claim(conn, graph, run_row, steps):
        reached = await _gate_reached(conn, graph, run_row, claim)
        if reached.level == votes.SAMPLE:
            await _pass_sample(conn, run_row, claim, drawn=reached.drawn)
        else:
            waiting = True
    return waiting


@dataclass(frozen=True)
class _Reached:
    """The level that applies at a gate, and — at `sample` — whether this pass
    was drawn for review."""

    level: str
    drawn: bool = False


async def _gate_reached(conn, graph, run_row, claim: _Claim) -> _Reached:
    """Fix the review level of a gate the run has just reached, and say why (CHY-223).

    The stricter of the gate as drawn and the minimum of its scope's data class
    and the workflow's risk class — as they are now, not as they were at the
    release, so a scope classified stricter makes its gates stricter at once.
    Except after the areas of the gate before disagreed: they have looked, and
    the higher authority decides as drawn (Thomas, 09.11.2026).

    Written to the execution, which the decision reads, and to the audit log.
    """
    node_id = claim.step.node_id
    floor = await _floor(conn, run_row["workflow_id"])
    role = await store.review_role(conn, node_id)
    areas = await store.review_areas(conn, node_id)
    gate_rank = votes.strictness(role, areas)
    after_differing = await _after_differing_votes(conn, graph, run_row["id"], claim.consumed)
    level = votes.applies(gate_rank, floor, after_differing_votes=after_differing)
    await store.set_review_level(conn, claim.execution_id, level)
    payload = {"node_ref": graph.ref(node_id), "level": level,
               "gate": votes.LEVELS[gate_rank], "minimum": floor.level,
               "because": list(floor.because), "data_class": floor.data_class,
               "risk_class": floor.risk_class, "areas": list(areas or []),
               "after_differing_votes": after_differing}
    reached = _Reached(level)
    if level == votes.SAMPLE:
        # Whether this pass was drawn stands in the entry, with the share it was
        # drawn from (ADR-050 point 6) — checkable, since the draw is a hash.
        rate = await store.review_sample_rate(conn, node_id)
        reached = _Reached(level, drawn=votes.drawn(claim.execution_id, rate))
        payload |= {"sample_rate": float(rate), "drawn": reached.drawn}
    await write_audit(
        conn, action=ACTION_RUN_GATE_REACHED, actor_id=None,
        target=target_ref("workflow_run", run_row["id"]), payload=payload,
    )
    return reached


async def _pass_sample(conn, run_row, claim: _Claim, *, drawn: bool) -> None:
    """A sample gate the run does not wait at: passed, and queued if drawn."""
    if drawn:
        await store.insert_sample(conn, claim.execution_id, run_row["id"])
    await _release(conn, run_row, {"id": claim.execution_id, "node_id": claim.step.node_id},
                   output={"decision": "sampled", "drawn": drawn})


async def _after_differing_votes(conn, graph, run_id: UUID, consumed) -> bool:
    """Whether the run reached this gate only because the areas before disagreed.

    Every connection it came by is an escalation, and every gate it came from
    escalated for `votes_differ` — not for a timeout, after which nobody had
    looked (CHY-223).
    """
    edges = [e for e in graph.edges if e.id in set(consumed)]
    if not edges or not all(conditions.is_escalation(e.condition) for e in edges):
        return False
    outputs = await store.predecessor_outputs(conn, run_id, [e.source for e in edges])
    reasons = [_as_mapping(row["output_data"]).get("reason") for row in outputs]
    return len(reasons) == len({e.source for e in edges}) and all(
        reason == "votes_differ" for reason in reasons)


@dataclass(frozen=True)
class _Job:
    """One claimed node, ready to run.

    The values always travel together — they are what `_claim` handed back —
    and bundling them is what keeps the function below at a size where its
    argument list is readable rather than counted.
    """

    graph: object
    node: object
    claim: _Claim
    run_row: object


async def _execute_and_record(
    pool, run_id: UUID, job: _Job, *, registry: ExecutorRegistry,
    keys: mapping_cipher.KeyRing | None = None,
) -> None:
    """Run one node and write down where the run goes next.

    The execution happens outside a transaction; only recording it takes one.
    A failure is recorded the same way a success is — the run stops, and it
    stops saying why. That holds for **every** exception, not only for this
    context's own: an executor calls into routing, completion and the
    repository, and until CHY-145 their errors passed through and left the run
    at `running` forever. Expected failures arrive as `OrchestrationError` and
    end here; anything else is recorded and then raised again.
    """
    node, claim = job.node, job.claim
    step = claim.step
    ctx = NodeContext(
        run_id=run_id, workflow_id=job.run_row["workflow_id"],
        node_id=node.id, node_ref=node.node_ref,
        node_type=node.node_type, iteration=step.iteration,
        config=claim.config, context_requirements=claim.context_requirements,
        task_type=claim.task_type, input_data=claim.input_data,
        scope_id=claim.scope_id, actor_id=job.run_row["actor_id"],
        run_mapping=claim.run_mapping,
        output_schema=claim.output_schema,
        function=claim.function, function_version=claim.function_version,
        document=claim.document,
    )
    try:
        result = await registry.for_type(node.node_type, node.node_ref)(ctx)
        # Here and not in the executor: executors are injected (ADR-028 point 3),
        # and one that forgot the check must not be able to skip it. Before the
        # edges are judged, so a guard can read what was checked (CHY-175).
        if claim.output_schema is not None:
            result = output_schema.checked(result, claim.output_schema, node.node_ref)
        # inf and nan fail the node with a named reason, before a guard reads
        # them and before the database refuses them (CHY-327, R2-07).
        result = execution.finite(result, node.node_ref)
        # Inside this `try`, not after it (CHY-327, R2-04): judging the edges
        # happens after the claim like everything else here, and an evaluator
        # that raised between the two blocks left the run at `running`.
        conditions = await _judged(job, registry, result)
    except OrchestrationError as exc:
        await _record_failure(pool, run_id, claim.execution_id, str(exc),
                              node_ref=node.node_ref)
        return
    except Exception as exc:
        # Not an expected failure, so it is raised again — a bug has to stay
        # loud. But first it is written down. The execution was claimed in its
        # own committed transaction, so an exception that simply passed through
        # here left the run and the execution at `running` for good: no
        # status, no message, and nothing that would ever advance it (CHY-145,
        # shown with a ModelRefused from an llm_call before the fix).
        await _record_failure(pool, run_id, claim.execution_id, _unexpected(exc),
                              node_ref=node.node_ref)
        raise

    try:
        await _record(pool, job, result, conditions, keys=keys)
    except (mapping_cipher.MappingKeyError, mapping_cipher.MappingUnreadableError) as exc:
        # Written down before it is raised, as for an executor's exception: a
        # mapping that does not open must not leave the run at `running`.
        await _record_failure(
            pool, run_id, claim.execution_id, f"{type(exc).__name__}: {exc}",
            node_ref=node.node_ref,
        )
        raise
    except Exception as exc:
        # Anything else recording raises, the same way (CHY-327, R2-07): the
        # database refusing the output was the case found. `_record`'s
        # transaction is rolled back by then, so the failure is written in a
        # new one — and if the database is gone altogether, that raises too,
        # which is the case of CHY-326 and not one this can mend.
        await _record_failure(pool, run_id, claim.execution_id, _unexpected(exc),
                              node_ref=node.node_ref)
        raise


async def _judged(job: _Job, registry: ExecutorRegistry, result: NodeResult) -> dict:
    """Whether each guarded outgoing edge of the node holds for its result."""
    judged = {}
    for edge in job.graph.successors(job.node.id):
        if edge.has_condition:
            judged[edge.id] = await registry.evaluate_condition(edge.id, edge.condition, result)
    return judged


def _unexpected(exc: Exception) -> str:
    """What a run keeps of an exception nobody expected: its type and the
    request's id, not its message. A library's message can name an address or
    a value, and the run is read by everyone who may read the run. The
    traceback is written to the application log by whoever catches the raise
    that follows (CHY-97)."""
    return current_call.with_reference(
        f"unexpected error ({type(exc).__name__}), details in the application log")


async def _record(pool, job: _Job, result: NodeResult, conditions: dict, *,
                  keys: mapping_cipher.KeyRing | None) -> None:
    """Write down what one node produced and where the run goes next.

    Under the run's lock, and that is not caution for its own sake: a person
    may have stopped the run while this node was working (CHY-200). Its result
    is then dropped — the execution stays `cancelled`, the run stays stopped,
    and nothing it produced moves the run on.

    The same holds when the run was given up for dead (CHY-326): `cc runs
    reap` ended the execution as `failed`, and an answer arriving after that
    is dropped rather than written over the end.
    """
    node, claim, run_id = job.node, job.claim, job.run_row["id"]
    async with pool.acquire() as conn, conn.transaction():
        run_row = await _locked_unless_stopped(conn, run_id, claim.execution_id)
        if run_row is None:
            return
        output = await _merged_output(conn, run_id, claim, result, keys)
        state = await _load_state(conn, run_id)
        firing = runner.fire(job.graph, state, node.id, conditions=conditions)
        await store.complete_execution(
            conn, claim.execution_id, output=output, model_used=result.model_used,
        )
        await _record_exhausted(conn, job.graph, run_id, node.id, firing)
        if firing.failure:
            await _fail_run(conn, run_row, firing.failure,
                            node_ref=node.node_ref, cause="no_way_on")
            return
        await store.record_traversals(conn, run_id, list(firing.taken))


async def _record_exhausted(conn, graph: analysis.Graph, run_id: UUID, node_id: UUID,
                            firing: runner.Firing) -> None:
    """One audit entry per loop that used up its limit at this node (CHY-150).

    Written whatever happens next — the run going on along a default edge, on
    along another branch, or failing — because whoever decides at the gate
    asks whether the criterion was met or only the budget spent, and the
    counter in `loop_counters` answers that only to somebody who knows to
    compare it with the limit. In the caller's transaction, with the state
    change it explains.
    """
    if not firing.exhausted:
        return
    edges = {e.id: e for e in graph.successors(node_id)}
    went_on = sorted(graph.ref(edges[t].target) for t in firing.taken if t in edges)
    for edge_id in firing.exhausted:
        edge = edges[edge_id]
        await write_audit(
            conn, action=ACTION_RUN_LOOP_EXHAUSTED, actor_id=None,
            target=target_ref("workflow_run", run_id),
            payload={"node_ref": graph.ref(node_id), "to": graph.ref(edge.target),
                     "loop_limit": edge.loop_limit, "went_on_to": went_on,
                     "run_failed": firing.failure is not None},
        )


async def _record_failure(pool, run_id: UUID, execution_id: UUID, message: str, *,
                          node_ref: str) -> None:
    """End a claimed execution and its run as failed, saying why — unless a
    person stopped the run meanwhile (CHY-200): then both stay `cancelled`; or
    the reaper ended it (CHY-326): then it has failed once, and stays so."""
    async with pool.acquire() as conn, conn.transaction():
        run_row = await _locked_unless_stopped(conn, run_id, execution_id)
        if run_row is None:
            return
        await store.fail_execution(conn, execution_id, message)
        await _fail_run(conn, run_row, message, node_ref=node_ref, cause="node_failed")


async def _locked_unless_stopped(conn, run_id: UUID, execution_id: UUID):
    """Lock the run and return its row; None if a person stopped it while a
    node was working, if it is gone, or if somebody else ended this node's
    execution meanwhile.

    The last is the reaper's case (CHY-326): a process that took longer than
    `IN_FLIGHT_LIMIT` was given up for dead, its execution and its run ended
    as `failed`. Asked of the execution, not of the run: after a sibling of
    the same round failed the run, this node's result is still recorded, as
    it was before — only an execution that is no longer `running` has an end
    a late answer must not overwrite.

    The lock comes before the mapping's, as everywhere: run first, then
    mapping, so two writers never wait on each other in opposite order.
    """
    run_row = await store.lock_run(conn, run_id)
    if run_row is None or run_row["status"] == CANCELLED:
        return None
    if not await store.execution_running(conn, execution_id):
        return None
    return run_row


async def _complete_run(conn, run_row):
    """The engine ends a run as `complete`, and says so in the log (CHY-285)."""
    row = await _end_run(conn, run_row["id"], "complete", result={})
    await _run_ended(conn, run_row, ACTION_RUN_COMPLETED, {})
    return row


async def _fail_run(conn, run_row, error: str, *, node_ref: str | None, cause: str,
                    **detail):
    """The engine ends a run as `failed`, and says so in the log (CHY-285).

    The one place for every failure the engine brings about, so a new way for
    a run to fail cannot forget its entry. The entry names the node where it
    happened and why in one word — `node_failed` (an executor raised),
    `no_way_on` (no edge could be taken after a node or a gate),
    `did_not_settle` (the round limit, no node at fault, CHY-327),
    `process_lost` (no sign of life past the limit, CHY-326),
    `join_never_ready` (tokens left at a join that cannot fire, CHY-325) — never the
    error text, which may carry what a library or a model wrote. `detail`
    adds what a cause has to say beyond that. Ends a person
    brings about — cancelled, rejected — and ends by time — expired — write
    their own entries where they happen. Returns the ended run's row.
    """
    row = await _end_run(conn, run_row["id"], "failed", error=error)
    await _run_ended(conn, run_row, ACTION_RUN_FAILED,
                     {"node_ref": node_ref, "cause": cause, **detail})
    return row


async def _run_ended(conn, run_row, action: str, detail: dict) -> None:
    """The entry of an end by the engine's hand: the state the run came from,
    its workflow version, and what the end says about itself. No actor: no
    person acted."""
    await write_audit(
        conn, action=action, actor_id=None, target=target_ref("workflow_run", run_row["id"]),
        payload={"from_status": run_row["status"],
                 "workflow_version": run_row["workflow_version"], **detail},
    )


async def _end_run(conn, run_id: UUID, status: str, *, result: dict | None = None,
                   error: str | None = None):
    """The one way a run reaches an end: its status, then its seal (CHY-290).

    Every end comes through here — complete and failed by the engine, rejected
    at a gate, cancelled by a person, expired by time — so a new way for a run
    to end cannot forget its seal; tests/test_run_seal.py holds that no end is
    set past it. The seal is taken after the status and before the entry that
    says how the run ended, in the same transaction: what it covers is what the
    transaction commits.
    """
    row = await store.set_run_status(conn, run_id, status, result=result, error=error)
    await _seal_run(conn, run_id, status)
    return row


async def _seal_run(conn, run_id: UUID, status: str) -> None:
    """Write the checksums of the run's record into the log (`workflow.run_sealed`).

    The log is chained (migration 055), so the checksums cannot change unseen;
    the rows they cover stay writable for the purge, and `cc verify` compares
    the two (`check_run_seals`). No actor: the seal is the end's, whoever
    brought it about. Never content — contexts/orchestration/seal.py.
    """
    record = await store.run_record(conn, run_id)
    await write_audit(
        conn, action=ACTION_RUN_SEALED, actor_id=None,
        target=target_ref("workflow_run", run_id),
        payload=seal.seal(record).payload(status),
    )


async def start_workflow_run(
    pool, caller: Caller, workflow_id: UUID, body: WorkflowRunStart, *, engine: Engine,
) -> Advance:
    """Create a run of an active workflow and push it as far as it goes.

    Only `active`. A draft has not been through the validator, and the
    validator is what guarantees the three mandatory nodes and a limit on every
    back edge — running a draft would be running a graph nobody released
    (ADR-004, CHY-82).

    The version is pinned onto the run at creation. `workflow_definitions.id`
    already identifies one version row, but carrying the number as well means
    an audit can answer "which version ran" without resolving a foreign key
    into a table whose rows may since have been retired.

    The run is created as the starter — row-level security admits it because
    they are its starter (CHY-92) — and then advanced by the `engine` in the
    system context: the engine works for the installation, and the starter's
    right to run the workflow is what was checked here.

    **The run is stored with placeholders** (CHY-234). Its input is replaced
    before the first row is written, the mapping back to the values is sealed
    into `pii_mappings` in the same transaction, and from here on every step
    reads and writes placeholders. The audit entry counts what was replaced,
    per category — counts, never values.

    **A workflow with document nodes does not start here** (ADR-049). The run
    is created as `awaiting_documents`, the audit entry names the documents it
    waits for, and nothing runs until the last of them has arrived
    (`receive_document`). Its mapping exists from now on, so each document is
    stored with the same placeholders as the input.
    """
    starter = await resolve_actor(pool, caller)
    require(starter, "contributor")

    async with acting.acting_as(pool, starter.id) as conn, conn.transaction():
        definition = await store.workflow(conn, workflow_id)
        if definition is None:
            raise WorkflowNotFound
        if definition["status"] != "active":
            raise WorkflowNotRunnable(definition["status"])

        expected = [r["document_name"] for r in await store.document_nodes(conn, workflow_id)]
        policy = await engine.placeholders.policy_for(definition["scope_id"])
        stored_input, mapping, counts = _with_placeholders(body.input_data, policy)
        row = await store.insert_run(conn, store.NewRun(
            workflow_id=workflow_id, workflow_version=definition["version"],
            actor_id=starter.id, input_data=stored_input,
            awaits_documents=bool(expected),
        ))
        await store.insert_pii_mapping(
            conn, row["id"], **_sealed(mapping, row["id"], engine.placeholders.keys))
        await write_audit(
            conn, action=ACTION_RUN_STARTED, actor_id=starter.id,
            target=target_ref("workflow_run", row["id"]),
            payload={"workflow_id": str(workflow_id),
                     "workflow_version": definition["version"],
                     "redactions": counts,
                     **({"documents_expected": expected} if expected else {})},
        )
    if expected:
        return Advance(_run_out(row), 0)
    return await advance_run(engine.pool, row["id"], registry=engine.registry,
                             keys=engine.placeholders.keys)


# ── documents of a run (CHY-174, ADR-049) ─────────────────────────────────────

async def run_documents(pool, caller: Caller, run_id: UUID) -> RunDocumentsOut:
    """Which documents a run expects, and what arrived for each (ADR-049).

    Visible to whoever sees the run (CHY-92). Without the text: what a document
    says is read by the steps it reaches, and with the values by whoever may
    resolve the run's content (CHY-234) — not by a listing.
    """
    reader = await resolve_actor(pool, caller)
    require(reader, "consumer")
    async with acting.acting_as(pool, reader.id) as conn:
        row = await store.run(conn, run_id)
        if row is None:
            raise RunNotFound
        expected = [r["document_name"] for r in await store.document_nodes(conn, row["workflow_id"])]
        received = {r["name"]: r for r in await store.run_documents(conn, run_id)}
    return RunDocumentsOut(
        run_id=run_id, status=row["status"],
        documents=[_document_out(name, received.get(name)) for name in expected],
    )


def _document_out(name: str, row) -> RunDocumentOut:
    if row is None:
        return RunDocumentOut(name=name, received=False)
    return RunDocumentOut(
        name=name, received=True, media_type=row["media_type"], bytes=row["bytes"],
        pages=row["pages"], characters=row["characters"],
        findings=[DocumentFinding(**f) for f in _as_list(row["findings"])],
        received_at=row["received_at"],
    )


@dataclass(frozen=True)
class _Expected:
    """A document node of the run's definition: what it accepts."""

    max_bytes: int | None
    max_pages: int | None
    all_names: tuple[str, ...]


async def _check_upload(conn, uploader_id: UUID, run_row, name: str) -> _Expected:
    """Everything that refuses a document before its bytes are read.

    Asked twice: before the file is parsed, so a document that will be refused
    costs no parsing, and again under the run's lock, because between the two
    the run may have been stopped, cleared or completed by another upload.
    """
    if run_row is None:
        raise RunNotFound
    if run_row["actor_id"] != uploader_id:
        raise DocumentNotFromStarter
    if run_row["content_purged_at"] is not None:
        raise RunContentPurged
    if run_row["status"] != AWAITING_DOCUMENTS:
        raise RunNotAwaitingDocuments(run_row["status"])
    nodes = {r["document_name"]: r for r in await store.document_nodes(conn, run_row["workflow_id"])}
    node = nodes.get(name)
    if node is None:
        raise DocumentNotExpected(name, sorted(nodes))
    if any(r["name"] == name for r in await store.run_documents(conn, run_row["id"])):
        raise DocumentAlreadyReceived(name)
    return _Expected(node["document_max_bytes"], node["document_max_pages"], tuple(sorted(nodes)))


async def receive_document(pool, caller: Caller, upload: DocumentUpload, *,
                           engine: Engine, limits: DocumentLimits) -> RunDocumentsOut:
    """Take one document of a run, and start the run with the last one (ADR-049).

    **Only the starter, only while the run waits, only a document its
    definition expects, each once.** There is no upload token: the binding of a
    document is its run, and the run is its starter's (decided 08.11.2026).

    **Read once, scanned once, here.** The file is turned into text
    (`documents.read`: media type, the node's limits under the installation's,
    no text layer refused) outside any transaction, then scanned
    (`core.ingress`), then stored with the run's placeholders — the run's
    mapping exists since its start, so the same person keeps the same
    placeholder in the input and in every document, and the names listed at
    the start are replaced here as well. The file itself is not kept.

    **Audited also when the scan found nothing**: name, size, pages, what was
    replaced per category, the findings by kind and rule — never an excerpt. A
    finding does not stop the run; the text reaches every step fenced, as in
    the pilot (CHY-135).

    **The last document starts the run**, in this call, as `start_workflow_run`
    would have: the run's lock makes sure exactly one upload does, however
    many arrive at once.
    """
    run_id, name = upload.run_id, upload.name
    uploader = await resolve_actor(pool, caller)
    require(uploader, "consumer")
    async with acting.acting_as(pool, uploader.id) as conn:
        expected = await _check_upload(conn, uploader.id, await store.run(conn, run_id), name)

    document = documents.read(upload.data, upload.content_type, installation=limits,
                              node_max_bytes=expected.max_bytes,
                              node_max_pages=expected.max_pages)
    found = documents.findings(document.text)

    async with acting.acting_as(pool, uploader.id) as conn, conn.transaction():
        run_row = await store.lock_run(conn, run_id)
        await _check_upload(conn, uploader.id, run_row, name)
        text, counts = await _with_run_placeholders(conn, run_row, document.text,
                                                    engine.placeholders)
        await store.insert_document(conn, store.NewDocument(
            run_id=run_id, name=name, media_type=document.media_type,
            bytes=document.bytes, pages=document.pages,
            characters=len(document.text), text=text, findings=found,
        ))
        await write_audit(
            conn, action=ACTION_RUN_DOCUMENT_RECEIVED, actor_id=uploader.id,
            target=target_ref("workflow_run", run_id),
            payload={"name": name, "media_type": document.media_type,
                     "bytes": document.bytes, "pages": document.pages,
                     "characters": len(document.text), "redactions": counts,
                     "findings": found},
        )
        arrived = {r["name"] for r in await store.run_documents(conn, run_id)}
        complete = arrived >= set(expected.all_names)
        if complete:
            await store.start_waiting_run(conn, run_id)

    if complete:
        await advance_run(engine.pool, run_id, registry=engine.registry,
                          keys=engine.placeholders.keys)
    return await run_documents(pool, caller, run_id)


async def get_run(pool, caller: Caller, run_id: UUID) -> WorkflowRunOut:
    """A run, if the caller may see it (CHY-92); otherwise as if it did not exist."""
    reader = await resolve_actor(pool, caller)
    require(reader, "consumer")
    async with acting.acting_as(pool, reader.id) as conn:
        row = await store.run(conn, run_id)
    if row is None:
        raise RunNotFound
    return _run_out(row)


async def run_visible(pool, actor_id: UUID, run_id: UUID) -> bool:
    """Whether this actor sees the run — the same row security as reading it (CHY-92).

    For callers outside this context that need the answer, not the run: the
    audit log hands a run's history to exactly the people who see the run
    (CHY-303).
    """
    async with acting.acting_as(pool, actor_id) as conn:
        return await store.run_visible(conn, run_id)


async def direct_sample_visible(pool, actor_id: UUID, sample_id: UUID) -> bool:
    """Whether this actor sees the drawn direct call (CHY-269); see run_visible."""
    async with acting.acting_as(pool, actor_id) as conn:
        return await store.direct_sample_visible(conn, sample_id)


async def run_nodes(pool, caller: Caller, run_id: UUID) -> RunNodesOut:
    """What each node of a run produced, in the order it ran (CHY-229).

    The same role as reading the run itself: whoever may see its input may see
    what was made of it. Read this before deciding at a `human_review` gate —
    the decision is about this output. Visible to the same people as the run
    itself (CHY-92): starter, members of the workflow's scope chain, admin.
    """
    reader = await resolve_actor(pool, caller)
    require(reader, "consumer")
    async with acting.acting_as(pool, reader.id) as conn:
        row = await store.run(conn, run_id)
        if row is None:
            raise RunNotFound
        nodes, exhausted = await _steps(conn, row)
    return RunNodesOut(run_id=run_id, status=row["status"], nodes=nodes,
                       exhausted_loops=exhausted)


async def _steps(conn, run_row) -> tuple[list[NodeExecutionOut], list[ExhaustedLoopOut]]:
    """Every pass of a run with the decisions at its gates, and its exhausted loops.

    One reading for GET …/nodes and for the report (CHY-287), so the two show
    a run the same way.
    """
    run_id = run_row["id"]
    history = await store.execution_history(conn, run_id)
    graph = await _load_graph(conn, run_row["workflow_id"])
    counted = {r["connection_id"]: r["traversals"]
               for r in await store.traversals(conn, run_id)}
    signed: dict[UUID, list[GateSignatureOut]] = {}
    for vote in await store.gate_signatures(conn, run_id):
        signed.setdefault(vote["execution_id"], []).append(_signature_out(vote))
    return ([_execution_out(r, signed) for r in history],
            _exhausted_loops(graph, counted))


# ── the readable report of a run (CHY-287) ────────────────────────────────────

async def run_report(pool, caller: Caller, run_id: UUID, *,
                     report_format: ReportFormat) -> RunReportOut:
    """A run as one record to read, print and sign, for a reviewer who sees it (CHY-287).

    `reviewer`, as for the run's history in the audit log (CHY-286): the report
    carries that history. Whoever does not see the run gets RunNotFound, as on
    the run's own route (CHY-92). Recorded as `workflow.run_report_exported`.
    """
    reader = await resolve_actor(pool, caller)
    require(reader, "reviewer")
    async with acting.acting_as(pool, reader.id) as conn:
        return await build_report(conn, run_id, actor_id=reader.id,
                                  report_format=report_format)


async def build_report(conn, run_id: UUID, *, actor_id: UUID | None,
                       report_format: ReportFormat) -> RunReportOut:
    """The report of a run as `conn` sees it, its retrieval recorded on `conn`.

    One transaction: the report and the entry recording it commit together, or
    neither does — nothing is returned unrecorded. The entry is written after
    the run and its seal are read and before its history is, so the history in
    the report ends with this retrieval and a printout names its own entry.

    The seal is judged as `cc verify` judges it (report.seal_now), from the
    rows `conn` sees and the purges the log records. `actor_id` None for
    `cc report run`, which works on a connection in the system context.
    """
    async with conn.transaction():
        row = await store.run(conn, run_id)
        if row is None:
            raise RunNotFound
        nodes, exhausted = await _steps(conn, row)
        sealed = await _seal_now(conn, row)
        retrieval_id = await write_audit(
            conn, action=ACTION_RUN_REPORT_EXPORTED, actor_id=actor_id,
            target=target_ref("workflow_run", run_id),
            payload=report_page.audit_payload(report_format, sealed))
        trail = [entry async for entry in audit_search.every_entry(
            conn, audit_search.AuditQuery(target=target_ref("workflow_run", run_id),
                                          newest_first=False),
            names={"workflow": workflow_names})]
        labels = await store.workflow_labels(conn, [row["workflow_id"]])
        starter = (await display_names(conn, [row["actor_id"]])
                   if row["actor_id"] is not None else {})
    [recorded] = [entry for entry in trail if entry.id == retrieval_id]
    return RunReportOut(
        retrieval_id=retrieval_id, generated_at=recorded.created_at, run=_run_out(row),
        workflow_name=labels.get(row["workflow_id"]),
        started_by=starter.get(row["actor_id"]), steps=nodes, exhausted_loops=exhausted,
        seal=sealed, audit_trail=trail)


async def _seal_now(conn, run_row) -> RunSealOut:
    """What the run's seal says about its rows now, judged as `cc verify` judges it."""
    ended = run_row["status"] in _TERMINAL_RUN_STATES
    if not ended:
        return report_page.seal_now([], None, seal.Accounted(), ended=False)
    run_id = run_row["id"]
    entries = [seal.SealEntry(run_id, entry.payload, entry.created_at)
               for entry in await entries_for(conn, target_ref("workflow_run", run_id),
                                              (ACTION_RUN_SEALED,))]
    if not entries:
        return report_page.seal_now([], None, seal.Accounted(), ended=True)
    return report_page.seal_now(entries, await store.run_record(conn, run_id),
                           await _accounted(conn), ended=True)


def _exhausted_loops(graph: analysis.Graph, counted: dict[UUID, int]) -> list[ExhaustedLoopOut]:
    """The loops whose counter reached their limit (CHY-150).

    Derived, not stored: `loop_counters` is the truth, and the audit entry
    `workflow.loop_exhausted` the event. Shown with the outputs because that is
    what a person reads before deciding at a gate.
    """
    return [ExhaustedLoopOut(from_ref=graph.ref(e.source), to_ref=graph.ref(e.target),
                             loop_limit=e.loop_limit)
            for e in graph.edges
            if e.loop_limit is not None and counted.get(e.id, 0) >= e.loop_limit]


def _execution_out(row, signed: Mapping[UUID, list[GateSignatureOut]] | None = None,
                   ) -> NodeExecutionOut:
    """One pass as a reader sees it; at a gate, with what is decided on.

    At a `human_review` gate the input the run stored when it reached it, its
    checksum — what a decision sends back as `content_sha256` — and, where
    `signed` is given, the decisions cast there (CHY-281, CHY-282). The input
    is gone once the run's content is purged, and so is its checksum.
    """
    d = dict(row)
    execution_id = d.pop("id")
    stored_input = d.pop("input_data")
    output = d.pop("output_data")
    d["output"] = json.loads(output) if isinstance(output, str) else output
    if d["node_type"] == "human_review":
        gate_input = None if stored_input is None else _as_mapping(stored_input)
        d["input"] = gate_input
        d["input_sha256"] = (None if gate_input is None
                             else signatures.content_checksum(gate_input))
        if signed is not None:
            d["signatures"] = signed.get(execution_id, [])
    return NodeExecutionOut(**d)


def _signature_out(vote) -> GateSignatureOut:
    """A vote as it reads now: against the gate's input as it is stored now.

    The state is computed on every reading, never stored — a stored "valid"
    would be the one thing a changed input does not change (kernel/signatures.py).
    """
    gate_input = None if vote["input_data"] is None else _as_mapping(vote["input_data"])
    state = signatures.content_state(vote["content_sha256"], gate_input,
                                     content_purged=vote["content_purged"])
    return GateSignatureOut(
        actor_id=vote["actor_id"], decision=vote["decision"], reason=vote["reason"],
        area=vote["area"], cast_at=vote["cast_at"], meaning=vote["meaning"],
        is_electronic_signature=vote["is_electronic_signature"],
        signer_name=vote["signer_name"], signer_username=vote["signer_username"],
        signer_role=vote["signer_role"], content_sha256=vote["content_sha256"],
        content_state=state,
        signed=signatures.counts_as_signed(
            is_electronic_signature=vote["is_electronic_signature"], state=state),
        signing_request_id=vote["signing_request_id"],
        signing_requested_at=vote["signing_requested_at"],
        authenticated_at=vote["authenticated_at"],
        authentication_methods=vote["authentication_methods"],
        authentication_context=vote["authentication_context"],
    )


async def resolve_run(pool, caller: Caller, run_id: UUID, body: RunResolveRequest, *,
                      keys: mapping_cipher.KeyRing) -> RunResolvedOut:
    """A run's input and its steps' outputs with the values put back (CHY-234).

    For whoever started the run, and from `reviewer` up for whoever sees it
    (CHY-92): at the gate one has to be able to check that the right person is
    meant (E4, decided 06.11.2026). A run the caller does not see is not found,
    as everywhere; one they see without the role is refused. Everyone else
    reads placeholders.

    Every resolution is audited in the same transaction as the reading -- who,
    which run, which steps; never a value.
    """
    reader = await resolve_actor(pool, caller)
    require(reader, "consumer")
    async with acting.acting_as(pool, reader.id) as conn, conn.transaction():
        row = await store.run(conn, run_id)
        if row is None:
            raise RunNotFound
        if row["actor_id"] != reader.id:
            require(reader, "reviewer")
        if row["content_purged_at"] is not None:
            raise RunContentPurged
        # None for a run started before CHY-234: stored with its values, it is
        # returned as it is.
        mapping = _opened(await store.pii_mapping(conn, run_id), run_id, keys) or {}
        nodes = [
            out.model_copy(update={"output": resolved(out.output, mapping),
                                   "input": resolved(out.input, mapping),
                                   "error_message": resolved(out.error_message, mapping)})
            for out in map(_execution_out, await store.execution_history(conn, run_id))
            if body.nodes is None or out.node_ref in body.nodes
        ]
        await write_audit(
            conn, action=ACTION_RUN_CONTENT_RESOLVED, actor_id=reader.id,
            target=target_ref("workflow_run", run_id),
            payload={"nodes": sorted({n.node_ref for n in nodes}),
                     "started_by_reader": row["actor_id"] == reader.id},
        )
    run = _run_out(row)
    return RunResolvedOut(run_id=run_id, status=run.status,
                          input_data=resolved(run.input_data, mapping), nodes=nodes)


async def cancel_run(pool, caller: Caller, run_id: UUID, body: RunCancelRequest, *,
                     engine: Engine) -> WorkflowRunOut:
    """Stop a run that has not finished (CHY-200, AI Act Art. 14(4)(e)).

    Allowed for whoever started the run, and from `reviewer` up for whoever
    sees it (CHY-92, decided 07.11.2026) — the same people who may have its
    values put back. A run the caller does not see is not found.

    **`cancelled` is neither a failure nor a rejection.** The run and every
    node that had not finished — the gate it waits at, or the node in flight —
    end as `cancelled`. Nothing is recorded as a decision at the gate: stopping
    a run is not judging its output, and an Art. 14 record of a judgement
    nobody made would be worse than none. A node still working when the stop
    arrives finishes, and its result is dropped (`_record`).

    **The reason is optional — outside GxP mode** — and stored with the run's
    placeholders, like a reason at the gate (E7); who stopped the run, and
    when, is audited either way. The audit entry names the state and the
    stopped nodes and says whether a reason was given, never the reason: the
    log is kept for good, the run's content only for its period. In a scope in
    GxP mode stopping a run without a reason is refused (CHY-283).

    A run that is already over is refused rather than stopped a second time —
    see RunAlreadyFinished.
    """
    canceller = await resolve_actor(pool, caller)
    require(canceller, "consumer")
    async with acting.acting_as(pool, canceller.id) as conn, conn.transaction():
        run_row = await store.lock_run(conn, run_id)
        if run_row is None:
            raise RunNotFound
        if run_row["actor_id"] != canceller.id:
            require(canceller, "reviewer")
        if run_row["status"] in _TERMINAL_RUN_STATES:
            raise RunAlreadyFinished(run_row["status"])
        await _require_reason_in_gxp_mode(conn, run_row, body.reason, what="stopping a run")
        reason = await _reason_with_placeholders(conn, run_row, body.reason, engine.placeholders)
        stopped = await store.cancel_open_executions(conn, run_id, reason)
        row = await _end_run(conn, run_id, CANCELLED, error=reason)
        await write_audit(
            conn, action=ACTION_RUN_CANCELLED, actor_id=canceller.id,
            target=target_ref("workflow_run", run_id),
            payload={"from_status": run_row["status"], "nodes": stopped,
                     "started_by_canceller": run_row["actor_id"] == canceller.id,
                     # CHY-283: the reason itself is the run's error_message.
                     "reason_given": gxp_mode.reason_given(body.reason)},
        )
    return _run_out(row)


@dataclass(frozen=True)
class _Result:
    """What is being decided on, as far as the rule of who may decide asks.

    One value, because the three travel together from the gate and from both
    kinds of sample to `_self_approval` and nowhere else.
    """

    #: Whose GxP mode applies: the workflow's scope, or the direct call's.
    scope_id: UUID
    starters: decider.Starters
    #: What the warning names it by — the run, the sample. Ids, never content
    #: (CONVENTIONS §5).
    ids: Mapping[str, str]


async def _self_approval(conn, actor, result: _Result, *, approves: bool,
                         gxp_mode: bool | None = None) -> bool | None:
    """Apply the rule of who may decide (decider.py), with the mode as it is now.

    Refuses in GxP mode — an admin, the starter, anyone while the starters
    cannot be established (CHY-284, CHY-275) — and otherwise answers whether
    this is the starter approving their own result. The mode is read on the
    decision's connection, inside its transaction: a scope switched on while
    the run waited decides under GxP rules (E5).

    A self-approval is allowed outside GxP mode so that a one-person
    installation can work at all, and it is not left quiet: the caller writes
    the answer into the audit entry and the transport into the response; the
    warning here is for whoever reads the application log.

    `gxp_mode` is passed by a caller that reads the mode for something else as
    well — the gate, for the signature (CHY-281) — so that both rules apply
    one reading, not two that a switch in between could tell apart.
    """
    if gxp_mode is None:
        gxp_mode = await store.gxp_mode(conn, result.scope_id)
    self_approved = decider.judge_decision(
        actor, starters=result.starters, gxp_mode=gxp_mode, approves=approves)
    if self_approved:
        logger.warning(
            "A result was approved by the person who started it: nobody second "
            "reviewed it (CHY-275). Allowed outside GxP mode and marked self_approved "
            "in the audit log; in GxP mode it is refused.",
            extra={**result.ids, "actor_id": str(actor.id),
                   "scope_id": str(result.scope_id)},
        )
    return self_approved


async def _starters_of_run(conn, run_row) -> decider.Starters:
    """Who started the run, and the runs above it (E4).

    A run nothing called is its own line, known from the row already held.
    Only a run a sub_workflow node started is read upwards — in the context of
    the person deciding, so what they may not see is missing and reported as
    not established rather than read around row security.
    """
    if run_row["parent_run_id"] is None:
        return decider.starters_of([run_row])
    return decider.starters_of(await store.run_line(conn, run_row["id"]))


def _marked(advance: Advance, self_approved: bool | None) -> Advance:
    """The advance, saying that the starter approved it — for the response's notice."""
    return replace(advance, self_approved=self_approved is True)


async def record_oversight(
    pool, caller: Caller, run_id: UUID, body: OversightDecision, *, engine: Engine,
) -> Advance:
    """A human decides at the gate, and the run moves on — or stops for good.

    `reviewer`, and the decision is audited with the actor. An Art. 14 record
    that cannot say who approved is not a record.

    **Rejection ends the run as `rejected`, not `failed`.** Nothing went wrong:
    a person looked and said no. Conflating the two would make a governance
    decision show up as an incident in every report that counts failures — the
    same distinction the pilots draw, and the reason `rejected` is a status of
    its own (CHY-83). The gate's execution says the same: it completes with
    the decision and the reason as its output, it does not fail (CHY-328).

    Approval completes the gate's execution and hands the run back to
    `advance_run`. Not a second path through the state machine: continuing
    after a decision is the same operation as starting, which is the property
    the whole design rests on (ADR-028 point 2).

    **Four eyes are two people (CHY-176).** Every decision is a row in
    `review_votes`, whose primary key refuses a second decision by the same
    person. A `four_eyes` gate completes only when two different people have
    approved; the first approval is recorded and audited, and the run stays at
    the gate. Until 2026-09-30 the value was stored and never read, and the
    first approval closed every gate.

    **Only someone who may see the run decides it (CHY-92).** The decision is
    taken in the reviewer's own context, so a run outside their scopes is not
    found — the role alone is not enough. The engine continues afterwards in
    the system context.

    **The reason is stored with placeholders** (CHY-234, E7), like everything
    else the run keeps. **In GxP mode there is no decision without one
    (CHY-283)** — approval and rejection alike; the mode is read here, so it
    holds for a run that was waiting when the scope was switched on (E5). The
    reason is the vote's (`review_votes.reason`), not the log's: the audit
    entry says `reason_given` and carries the `execution_id` that, with the
    actor, is that vote's key.

    **At a gate with areas, each area casts one vote (CHY-180, ADR-050).** The
    reviewer votes for their area — or names it, if they belong to several of
    the gate's areas. The gate waits until every area has voted, a rejection
    included. All approve → released; all reject → `rejected`; the votes
    differ → escalated along the gate's escalation edge to a higher authority,
    where the run waits again (BTO 1.1 Tz. 6). Who may vote for an area the
    database decides as well: a current membership (migration 043).

    **A technical account never decides (CHY-275).** Its role may suffice, but
    it is not a person; refused before the run is looked up, so the refusal
    says nothing about whether the run exists.

    **Whoever started the run is too close to it (CHY-275, E4).** In GxP mode
    the starter — of this run or of a run above it — is refused, whatever the
    decision; outside it an approval by the starter is accepted, audited as
    `self_approved`, logged as a warning and reported in `Advance.self_approved`.
    **And in GxP mode an admin does not decide (CHY-284).** Both are asked once
    the run is found and before anything else about it, with the scope's mode
    as it is at that moment: a run already waiting when the mode was switched
    on is decided under it (E5). See decider.py for the rule.

    **In GxP mode every signature has a sign-in of its own (CHY-280,
    REQ-GATE-006).** The decision names a signing request the person made for
    it (`request_signature`), and the token is from a sign-in at the identity
    provider after that request. Without both, `FreshSignInRequired`; the vote
    keeps the sign-in and the request. A signing request outside GxP mode is
    refused rather than ignored.
    """
    reviewer = await resolve_actor(pool, caller)
    require(reviewer, "reviewer")
    decider.require_person(reviewer)

    async with acting.acting_as(pool, reviewer.id) as conn, conn.transaction():
        run_row = await store.lock_run(conn, run_id)
        if run_row is None:
            raise RunNotFound
        definition_row = await store.workflow(conn, run_row["workflow_id"])
        # Not `gxp_mode`: that is the kernel module, used below for the reason.
        in_gxp_mode = await store.gxp_mode(conn, definition_row["scope_id"])
        self_approved = await _self_approval(
            conn, reviewer,
            _Result(definition_row["scope_id"], await _starters_of_run(conn, run_row),
                    ids={"run_id": str(run_id)}),
            approves=body.decision == votes.APPROVED, gxp_mode=in_gxp_mode,
        )
        if run_row["status"] != AWAITING:
            raise RunNotAwaitingOversight(run_row["status"])

        gate = await store.running_execution(conn, run_id)
        if gate is None:
            # The run says it is waiting and no node is. Refused rather than
            # guessed at: approving a gate that was never claimed would let the
            # run continue from a position nobody recorded.
            raise OversightGateMissing(run_id)

        await _require_reason_in_gxp_mode(conn, run_row, body.reason,
                                          what="a decision at a gate")

        # What the decision is cast on, and in GxP mode the signature it is
        # (CHY-281, CHY-282) and the sign-in made for it (CHY-280). Before
        # anything is written: a refusal leaves the gate as it was.
        signer = _signer(caller, reviewer) if in_gxp_mode else None
        if signer is None and body.signing_request is not None:
            raise SigningRequestOutsideGxpMode
        signing = await _signing(conn, gate, body, reviewer.id, signer=signer)
        if signer is not None:
            signing = replace(signing, reauthentication=await _reauthenticated(
                conn, gate, body, signing, caller))

        # Before it is written anywhere: the vote, the gate and the run each
        # keep it (CHY-234, E7).
        reason = await _reason_with_placeholders(conn, run_row, body.reason, engine.placeholders)
        tally = await _tally(conn, run_row, gate,
                             replace(signing, reason=reason), body.area)
        await write_audit(
            conn, action=ACTION_RUN_OVERSIGHT, actor_id=reviewer.id,
            target=target_ref("workflow_run", run_id),
            # self_approved (CHY-275): true where the starter approved their
            # own run, null where that could not be established. Always
            # written, so an entry without the key is one from before the rule.
            # The signature without its name (CHY-281): meaning, checksum and
            # whether it is one. The log is kept for good and stays
            # pseudonymous (ADR-016); the plain name is in the vote, which
            # goes with the run's trace. The role is the entry's actor_role.
            # The request and the sign-in time (CHY-280): with the request's
            # own entry they show, for good, that the sign-in came between the
            # two. Null outside GxP mode, and always written, as self_approved.
            payload={"decision": body.decision, "node_id": str(gate["node_id"]),
                     # CHY-283: where the reason is — the vote of this actor
                     # on this execution — and whether there is one.
                     "execution_id": str(gate["id"]),
                     "reason_given": gxp_mode.reason_given(body.reason),
                     "self_approved": self_approved,
                     "meaning": signing.meaning, "content_sha256": signing.content_sha256,
                     "electronic_signature": signing.signer is not None,
                     **_sign_in_payload(signing.reauthentication),
                     **tally.payload},
        )

        if tally.outcome == votes.PENDING:
            # Four eyes, first pair, or an area still to vote: recorded,
            # audited, and the run waits. Nothing is completed or fired.
            return _marked(Advance(_run_out(run_row), 0), self_approved)

        if tally.outcome == votes.REJECTED:
            # The gate completes with the decision, as an escalation does — it
            # does not fail (CHY-328). A failed gate showed in `GET …/nodes` as
            # broken, and a count of failed steps (ADR-044, way 3) would count
            # a person's no as an incident. The reason stays with the gate, in
            # its output: a content column like `error_message`, purged and
            # resolved alike (E7). The run ends through _end_run, sealed (CHY-290).
            await store.complete_execution(
                conn, gate["id"],
                output={"decision": votes.REJECTED, "reason": reason}, model_used=None)
            row = await _end_run(conn, run_id, "rejected", error=reason)
            return Advance(_run_out(row), 0)

        if tally.outcome == votes.ESCALATED:
            # The areas disagree: neither may overrule the other, so the
            # decision goes up (ADR-050). The votes are in the entry, by area.
            # A run with nowhere to escalate fails there, and advancing it
            # below finds it over.
            await _escalate(conn, run_row, _Gate(gate["id"], gate["node_id"]),
                            reason="votes_differ", detail={"votes": tally.payload["votes"]})
        else:
            await _release(conn, run_row, gate)

    return _marked(await advance_run(engine.pool, run_id, registry=engine.registry,
                                     keys=engine.placeholders.keys), self_approved)


def _signer(caller: Caller, reviewer) -> store.Signer:
    """Who signs, as they are now — in GxP mode, where a decision is a signature.

    The name, the username and the role are copied into the vote (CHY-281,
    E6): after an erasure (ADR-016) the actors row would hold none of them. No
    full name in the token is refused, never filled in with the username: that
    would be a manifestation that is no name (21 CFR 11.50(a)(1)).
    """
    name = full_name_of(caller)
    if name is None:
        raise SignerNameMissing
    return store.Signer(name, caller.username, reviewer.role)


async def _signing(conn, gate, body: OversightDecision | SigningRequestCreate,
                   reviewer_id: UUID, *, signer: store.Signer | None) -> store.Vote:
    """The vote as cast on this gate's input — and with a `signer`, as a signature.

    Every vote carries the checksum of the gate's input as the run stored it
    (CHY-282, E7) and the meaning the gate fixes, if any (CHY-281, E6). A
    checksum the person sends is compared first: if it is not the gate's, the
    input they read is not the input at the gate, and the decision would land
    on content nobody saw.

    A `signer` is given in GxP mode, where the decision is an electronic
    signature (21 CFR Part 11), and two more things are refused rather than
    made up: a decision that does not name the input it signs, and a gate
    that fixes no meaning. Outside GxP mode nothing personal is copied: a
    plain name in a run's trace leaves the pseudonymous design for nothing.

    The reason is filled in by the caller, with the run's placeholders.
    """
    row = await store.gate_to_sign(conn, gate["id"])
    if row["input_data"] is None:
        # The content period ran out while the run waited; the expiry of
        # gates ends such a run (ADR-050). There is nothing to bind a vote to.
        raise RunContentPurged
    checksum = signatures.content_checksum(_as_mapping(row["input_data"]))
    if body.content_sha256 is not None and body.content_sha256 != checksum:
        raise GateContentDiffers
    vote = store.Vote(reviewer_id, body.decision, None, meaning=row["signature_meaning"],
                      content_sha256=checksum)
    if signer is None:
        return vote
    if body.content_sha256 is None:
        raise SignedContentNotNamed
    if row["signature_meaning"] is None:
        raise GateMeaningMissing(row["node_ref"])
    return replace(vote, signer=signer)


async def _reauthenticated(conn, gate, body: OversightDecision, signing: store.Vote,
                           caller: Caller) -> store.Reauthentication:
    """The sign-in this signature is given with, if it was made for it (CHY-280).

    The decision names a signing request; it has to be this person's, for
    this gate pass, this decision and the checksum just computed — a request
    for anything else is no statement about this decision. The token's
    auth_time has to be at or after the request, and the request not expired
    (kernel/signatures.py). A request signs once without a check here: it is
    bound to one person and one gate pass, where that person votes once (the
    primary key of 027, ReviewerAlreadyDecided). That the sign-in signed
    nothing before, the database refuses at the insert (migration 054) — a
    check here would be a second round trip and a race.
    """
    if body.signing_request is None:
        raise FreshSignInRequired(signatures.NO_SIGNING_REQUEST)
    request = await store.signing_request(conn, body.signing_request)
    if (request is None or request["execution_id"] != gate["id"]
            or request["actor_id"] != signing.actor_id
            or request["decision"] != body.decision
            or request["content_sha256"] != signing.content_sha256):
        raise FreshSignInRequired(signatures.SIGNING_REQUEST_UNKNOWN)
    sign_in = sign_in_of(caller)
    shortfall = signatures.sign_in_shortfall(
        sign_in.at if sign_in is not None else None,
        requested_at=request["requested_at"], expires_at=request["expires_at"],
        now=request["now"])
    if shortfall is not None:
        raise FreshSignInRequired(shortfall)
    return store.Reauthentication(request["id"], sign_in.at, sign_in.methods, sign_in.context)


def _sign_in_payload(reauthentication: store.Reauthentication | None) -> dict:
    """The sign-in as the audit entry of a decision names it (CHY-280).

    The request's id and the sign-in's time, nothing about how: amr and acr
    are the identity provider's words, kept with the vote, not judged here,
    and an entry kept for good holds only what took effect (ADR-032).
    """
    if reauthentication is None:
        return {"signing_request": None, "authenticated_at": None}
    return {"signing_request": str(reauthentication.signing_request_id),
            "authenticated_at": reauthentication.at.isoformat()}


async def request_signature(pool, caller: Caller, run_id: UUID,
                            body: SigningRequestCreate) -> SigningRequestOut:
    """A person asks to sign one decision at the gate a run waits at (CHY-280).

    In GxP mode every signature needs a sign-in of its own (REQ-GATE-006): an
    authentication at the identity provider made for that decision, not the
    one the session began with. The request is how the API knows the order —
    it is kept with the database's time, and the decision counts only with a
    sign-in after it (`record_oversight`). Valid for
    `signatures.SIGNING_REQUEST_LIFETIME`, and for one decision.

    Everything the decision itself would refuse before the sign-in is refused
    here already, so nobody signs in again to be turned away: role, technical
    account, the starter and admin rule with the mode as it is now (E5), the
    run waiting at a gate, the checksum of its input, the gate's meaning and
    the full name in the token. Outside GxP mode there is nothing to sign, and
    a request is refused rather than kept for nothing.

    Audited in the same transaction: who asked to sign which decision on which
    input, and until when — the decision's entry names the same request.
    """
    reviewer = await resolve_actor(pool, caller)
    require(reviewer, "reviewer")
    decider.require_person(reviewer)

    async with acting.acting_as(pool, reviewer.id) as conn, conn.transaction():
        run_row = await store.lock_run(conn, run_id)
        if run_row is None:
            raise RunNotFound
        definition_row = await store.workflow(conn, run_row["workflow_id"])
        if not await store.gxp_mode(conn, definition_row["scope_id"]):
            raise SigningRequestOutsideGxpMode
        await _self_approval(
            conn, reviewer,
            _Result(definition_row["scope_id"], await _starters_of_run(conn, run_row),
                    ids={"run_id": str(run_id)}),
            approves=body.decision == votes.APPROVED, gxp_mode=True,
        )
        if run_row["status"] != AWAITING:
            raise RunNotAwaitingOversight(run_row["status"])
        gate = await store.running_execution(conn, run_id)
        if gate is None:
            raise OversightGateMissing(run_id)
        signing = await _signing(conn, gate, body, reviewer.id,
                                 signer=_signer(caller, reviewer))
        row = await store.open_signing_request(conn, gate["id"], signing,
                                               signatures.SIGNING_REQUEST_LIFETIME)
        await write_audit(
            conn, action=ACTION_RUN_SIGNING_REQUESTED, actor_id=reviewer.id,
            target=target_ref("workflow_run", run_id),
            payload={"signing_request": str(row["id"]), "node_id": str(gate["node_id"]),
                     "decision": body.decision, "content_sha256": signing.content_sha256,
                     "meaning": signing.meaning,
                     "requested_at": row["requested_at"].isoformat(),
                     "expires_at": row["expires_at"].isoformat()},
        )
    return SigningRequestOut(
        id=row["id"], run_id=run_id, node_ref=row["node_ref"], decision=body.decision,
        content_sha256=signing.content_sha256, meaning=signing.meaning,
        requested_at=row["requested_at"], expires_at=row["expires_at"])


@dataclass(frozen=True)
class _Tally:
    """What a vote added up to, and what the audit entry says about it."""

    outcome: str
    payload: dict


async def _tally(conn, run_row, gate, vote: store.Vote, area: str | None) -> _Tally:
    """Write the vote and count the gate (CHY-176, CHY-180).

    The vote first: a second decision by the same person, a second vote for an
    area, a vote without membership — the tables refuse each before anything
    is audited.
    """
    names = await store.review_areas(conn, gate["node_id"])
    role = await store.review_role(conn, gate["node_id"])
    # The level fixed when the run reached the gate (CHY-223) — the node's role
    # for a gate reached before migration 044.
    level = await store.review_level(conn, gate["id"]) or role
    if not names:
        # An area named here would be accepted and take no effect, and the
        # reviewer could believe they voted for it (CHY-328, ADR-032). Refused
        # before the vote is written, as at a gate that asks for other areas.
        if area is not None:
            raise ReviewAreaNotAtGate(area, [])
        await store.record_vote(conn, gate["id"], vote)
        approved = (await store.approvals(conn, gate["id"])
                    if vote.decision == votes.APPROVED else 0)
        return _Tally(votes.without_areas(level, vote.decision, approved),
                      {"approvals": approved, "level": level,
                       "required": votes.APPROVALS_REQUIRED.get(level, 1)})

    if votes.strictness(level, None) > votes.strictness(role, names):
        raise GateBelowMinimum(level)
    areas = await _gate_areas(conn, run_row, names)
    chosen = await _voting_area(conn, vote.actor_id, areas, area)
    await store.record_vote(conn, gate["id"],
                            replace(vote, area=(areas[chosen].id, chosen)))
    cast = await store.area_votes(conn, gate["id"])
    by_name = {name: cast[found.id] for name, found in areas.items() if found.id in cast}
    return _Tally(votes.by_areas([found.id for found in areas.values()], cast),
                  {"area": chosen, "votes": by_name, "required": sorted(areas)})


async def _gate_areas(conn, run_row, names: list[str]) -> dict[str, review_areas.Resolved]:
    """The areas a gate names, as the workflow's scope chain defines them now."""
    definition = await store.workflow(conn, run_row["workflow_id"])
    found = await review_areas.resolve(conn, definition["scope_id"], names)
    missing = sorted(set(names) - set(found))
    if missing:
        raise ReviewAreaUnresolved(missing)
    return found


async def _voting_area(conn, reviewer_id: UUID, areas: dict[str, review_areas.Resolved],
                       requested: str | None) -> str:
    """The area this reviewer votes for at this gate.

    Named when given; otherwise the one area of the gate they belong to. Checked
    here for an answer a person can read — the database checks again on write.
    """
    if requested is not None and requested not in areas:
        raise ReviewAreaNotAtGate(requested, sorted(areas))
    mine = await review_areas.current_areas(conn, reviewer_id,
                                            [found.id for found in areas.values()])
    if requested is not None:
        if areas[requested].id not in mine:
            raise NotInReviewArea(requested)
        return requested
    candidates = sorted(name for name, found in areas.items() if found.id in mine)
    if not candidates:
        raise NotInReviewArea
    if len(candidates) > 1:
        raise ReviewAreaAmbiguous(candidates)
    return candidates[0]


async def _release(conn, run_row, gate, output: Mapping | None = None) -> None:
    """The gate is approved — or passed, at `sample` — complete it and send the
    run along its plain edges.

    A run that cannot go on fails here, saying why; advancing it afterwards
    finds it over and leaves it.
    """
    run_id = run_row["id"]
    await store.complete_execution(
        conn, gate["id"], output=dict(output or {"decision": votes.APPROVED}), model_used=None
    )
    graph = await _load_graph(conn, run_row["workflow_id"])
    state = await _load_state(conn, run_id)
    # A release takes the plain edges; the escalation edges are not part of
    # it, or a gate that ends the workflow on approval would fail (ADR-050).
    firing = runner.fire(graph, state, gate["node_id"], conditions={},
                         excluding=_escalation_edges(graph, gate["node_id"]))
    await _record_exhausted(conn, graph, run_id, gate["node_id"], firing)
    if firing.failure:
        await _fail_run(conn, run_row, firing.failure,
                        node_ref=graph.ref(gate["node_id"]), cause="no_way_on")
        return
    await store.record_traversals(conn, run_id, list(firing.taken))
    await store.set_run_status(conn, run_id, "running")


# ── the review queue (CHY-223, CHY-269, ADR-050) ──────────────────────────────
#
# Two sources, one queue: the passes of sample gates, and the direct calls drawn
# where the minimum review is sample. Whoever may see one may see it in the
# queue — RLS decides for both (CHY-92, migration 048) — and a verdict means the
# same for both: the output went on, a person judges it afterwards.

async def list_samples(pool, caller: Caller, *, open_only: bool = True) -> list[ReviewSampleOut]:
    """Everything drawn that the caller may see, oldest first."""
    reader = await resolve_actor(pool, caller)
    require(reader, "consumer")
    async with acting.acting_as(pool, reader.id) as conn:
        rows = await store.samples(conn, open_only=open_only)
    return [ReviewSampleOut(**dict(row)) for row in rows]


async def sample_detail(pool, caller: Caller, sample_id: UUID) -> ReviewSampleDetail:
    """One entry, with what there is to judge where the queue keeps it.

    A direct call keeps its prompt and answer with placeholders until its
    scope's content period ends. A workflow pass keeps nothing of its own: the
    output is the run's, read where the run is (`/v1/workflows/runs/{id}/nodes`).
    """
    reader = await resolve_actor(pool, caller)
    require(reader, "consumer")
    async with acting.acting_as(pool, reader.id) as conn:
        row = await store.workflow_sample(conn, sample_id) or await store.direct_sample(
            conn, sample_id)
    if row is None:
        raise SampleNotFound(sample_id)
    return ReviewSampleDetail(**dict(row))


@dataclass(frozen=True)
class SampleJudged:
    """A sample with its verdict, and whether its originator gave it (CHY-275)."""

    sample: ReviewSampleOut
    #: Whoever started the run — or made the direct call — confirmed their own
    #: result, outside GxP mode (E4). The transport answers it with the
    #: `Cohereny-Notice` header; it is not a field of the sample, because no
    #: later read of the sample could fill it — the mark is in the audit entry.
    self_approved: bool = False


#: The verdict that lets a sampled result stand — what `approved` is at a gate.
_CONFIRMED = "confirmed"


async def judge_sample(pool, caller: Caller, sample_id: UUID, body: ReviewSampleVerdict,
                       *, placeholders: Placeholders) -> SampleJudged:
    """A person judges a drawn sample afterwards: confirmed or objected (ADR-050 point 6).

    From `reviewer` up, and only who may see it. Once per sample. The reason is
    stored with placeholders and cleared with the content; a sample whose
    content is cleared has nothing left to judge. An objection recalls nothing —
    the output went on — it is counted, a signal from operation (ADR-044, way 3).
    A technical account never judges (CHY-275).

    Nor, in GxP mode, does an admin (CHY-284) or whoever started the run or
    made the call (CHY-275, E4) — the rule of the gate, decider.py. Outside
    GxP mode a confirmation by the originator is accepted and marked
    `self_approved`: in the audit entry, as a warning in the log, and in the
    answer. It counts into the signals from operation like any other verdict,
    which is why it has to be tellable from one. In GxP mode a verdict without
    a reason is refused, confirmed or objected (CHY-283).
    """
    reviewer = await resolve_actor(pool, caller)
    require(reviewer, "reviewer")
    decider.require_person(reviewer)
    async with acting.acting_as(pool, reviewer.id) as conn, conn.transaction():
        sample = await store.lock_workflow_sample(conn, sample_id)
        if sample is not None:
            return await _judge_workflow_pass(conn, reviewer, sample, body, placeholders)
        sample = await store.lock_direct_sample(conn, sample_id)
        if sample is not None:
            return await _judge_direct_call(conn, reviewer, sample, body, placeholders)
    raise SampleNotFound(sample_id)


async def _judge_workflow_pass(conn, reviewer, sample, body: ReviewSampleVerdict,
                               placeholders: Placeholders) -> SampleJudged:
    """The verdict on a pass of a sample gate. The reason takes the run's
    placeholders (CHY-234, E7). Whoever started the run — or a run above it —
    is its originator (E4)."""
    run_row = await store.lock_run(conn, sample["run_id"])
    self_approved = await _self_approval(
        conn, reviewer,
        _Result(sample["scope_id"], await _starters_of_run(conn, run_row),
                ids={"run_id": str(sample["run_id"]), "sample_id": str(sample["sample_id"])}),
        approves=body.verdict == _CONFIRMED,
    )
    if sample["verdict"] is not None:
        raise SampleAlreadyJudged(sample["sample_id"])
    if run_row["content_purged_at"] is not None:
        raise RunContentPurged
    await _require_reason_in_gxp_mode(conn, run_row, body.reason,
                                      what="a verdict on a sample")
    reason = await _reason_with_placeholders(conn, run_row, body.reason, placeholders)
    row = await store.record_verdict(conn, sample["sample_id"], body.verdict, reason,
                                     reviewer.id)
    await write_audit(
        conn, action=ACTION_SAMPLE_REVIEWED, actor_id=reviewer.id,
        target=target_ref("workflow_run", sample["run_id"]),
        payload={"node_ref": sample["node_ref"], "verdict": body.verdict,
                 # CHY-283: the reason itself is review_samples.reason.
                 "sample_id": str(sample["sample_id"]),
                 "reason_given": gxp_mode.reason_given(body.reason),
                 "self_approved": self_approved},
    )
    return SampleJudged(ReviewSampleOut(**{**dict(sample), **dict(row)}),
                        self_approved=self_approved is True)


async def _judge_direct_call(conn, reviewer, sample, body: ReviewSampleVerdict,
                             placeholders: Placeholders) -> SampleJudged:
    """The verdict on a drawn direct call (CHY-269).

    The reason is replaced by the scope's rules and the shipped patterns before
    it is kept. There is no mapping to number on from — the call kept none — so
    a value the rules catch becomes a placeholder that resolves to nothing,
    which is the point: nothing here may turn back into a name.

    Whoever made the call is its originator (CHY-275, E4).
    """
    self_approved = await _self_approval(
        conn, reviewer,
        _Result(sample["scope_id"], decider.caller_of_direct_call(sample["called_by"]),
                ids={"sample_id": str(sample["sample_id"])}),
        approves=body.verdict == _CONFIRMED,
    )
    if sample["verdict"] is not None:
        raise SampleAlreadyJudged(sample["sample_id"])
    if sample["content_purged_at"] is not None:
        raise SampleContentPurged(sample["sample_id"])
    await gxp_mode.require_reason(conn, sample["scope_id"], body.reason,
                                  what="a verdict on a sample")
    reason = body.reason
    if reason:
        policy = await placeholders.policy_for(sample["scope_id"])
        reason = redact({"text": reason}, rules=policy.rules,
                        identifiers=policy.identifiers).texts["text"]
    row = await store.record_direct_verdict(conn, sample["sample_id"], body.verdict, reason,
                                            reviewer.id)
    await write_audit(
        conn, action=ACTION_DIRECT_CALL_SAMPLE_REVIEWED, actor_id=reviewer.id,
        target=target_ref("direct_call_sample", sample["sample_id"]),
        payload={"scope_id": str(sample["scope_id"]), "task_type": sample["task_type"],
                 "verdict": body.verdict, "self_approved": self_approved,
                 "reason_given": gxp_mode.reason_given(body.reason)},
    )
    return SampleJudged(ReviewSampleOut(**{**dict(sample), **dict(row)}),
                        self_approved=self_approved is True)


@dataclass(frozen=True)
class DirectCall:
    """What a direct call keeps if it is drawn: placeholders only (CHY-269)."""

    scope_id: UUID
    called_by: UUID
    task_type: str
    model_used: str
    block_versions: Mapping[str, int]
    prompt: str
    answer: str


async def draw_direct_call(pool, call: DirectCall, sample_rate: Decimal) -> UUID | None:
    """Draw a direct call for review at `sample_rate`; its id if drawn, else None.

    The call gets an id of its own, and whether it is drawn is a hash of that
    id, as for a pass of a sample gate (votes.drawn): the same id is drawn or
    not every time it is asked. Kept for the caller, in their name — RLS lets a
    caller write their own call (migration 048) — with what the model saw and
    answered, never the values.
    """
    sample_id = uuid4()
    if not votes.drawn(sample_id, sample_rate):
        return None
    async with acting.acting_as(pool, call.called_by) as conn:
        await store.insert_direct_sample(conn, sample_id, call, sample_rate)
    return sample_id


# ── gates nobody decides (CHY-254, ADR-050) ───────────────────────────────────

async def expire_gates(pool, periods: Periods, *, dry_run: bool = False,
                       keys: mapping_cipher.KeyRing | None = None) -> dict[str, int]:
    """End or escalate the gates nobody decided in time. Returns the counts.

    Started by the operator's timer (`cc oversight expire`), never by the API
    process — as the purge (ADR-046 point 5). In the system context: the
    command works for the installation and must reach every run (CHY-92).

    A waiting gate is due when the content period of its scope has passed since
    the run reached it, or its own `review_timeout` has. Then:

    - **content period passed** → the run ends as `expired`, whatever the gate
      says about timeouts: its content may not be kept longer, and an escalation
      would only keep it waiting. The content is cleared with it, at once
    - **time limit passed, `on_timeout = escalate`** → the gate ends with
      `decision = escalated` and the run goes along its escalation edge to the
      next gate, where it waits again
    - **time limit passed, `on_timeout = reject`** → the run ends as `expired`

    Each run in its own transaction, under its lock, and checked again there: a
    person may have decided since it was found. A decision that came first
    wins. An escalation with no edge left to take fails the run and counts as
    `gates_failed`. `dry_run` counts what would happen and changes nothing.
    """
    scope_ids, keep_days = periods.finite(RetentionClass.RUN_CONTENT)
    async with pool.acquire() as conn:
        due = await store.waiting_gates(conn, scope_ids, keep_days)
    counts = {"gates_expired": 0, "gates_escalated": 0, "gates_failed": 0}
    escalated: list[UUID] = []
    for gate in due:
        escalate = not gate["content_due"] and gate["on_timeout"] == "escalate"
        if dry_run:
            counts["gates_escalated" if escalate else "gates_expired"] += 1
            continue
        async with pool.acquire() as conn, conn.transaction():
            run_row = await store.lock_run(conn, gate["run_id"])
            current = await store.running_execution(conn, gate["run_id"])
            if (run_row is None or run_row["status"] != AWAITING or current is None
                    or current["id"] != gate["execution_id"]):
                continue
            if not escalate:
                await _expire_gate(conn, gate)
                counts["gates_expired"] += 1
            elif await _escalate(conn, run_row, _Gate(gate["execution_id"], gate["node_id"]),
                                 reason="timeout"):
                escalated.append(gate["run_id"])
                counts["gates_escalated"] += 1
            else:
                counts["gates_failed"] += 1
    for run_id in escalated:
        # The escalation edge leads to a gate (activation checks it), so this
        # claims that gate and stops: no step runs, and no executor is needed.
        await advance_run(pool, run_id, registry=ExecutorRegistry(), keys=keys)
    return counts


async def _expire_gate(conn, gate) -> None:
    """The run and its gate end as `expired`; the audit entry names no person.

    Past the content period, the content goes in the same transaction. Left to
    the purge, it would stay a whole period more: the purge counts a finished
    run from `completed_at`, and that is now. The message goes with it — the
    inventory counts `error_message` as content (kernel/retention.py) —, so a
    cleared run looks like every other; why it ended stays in the audit entry.
    """
    reason = "content_period" if gate["content_due"] else "timeout"
    message = (
        f"Nobody decided at {gate['node_ref']} before the content period of its scope ran "
        f"out (ADR-050)."
        if reason == "content_period" else
        f"Nobody decided at {gate['node_ref']} within its time limit "
        f"({gate['review_timeout']}); on_timeout is reject (ADR-050)."
    )
    await store.expire_execution(conn, gate["execution_id"], message)
    await _end_run(conn, gate["run_id"], EXPIRED, error=message)
    if reason == "content_period":
        await store.clear_run_content(conn, [gate["run_id"]])
    await write_audit(
        conn, action=ACTION_RUN_EXPIRED, actor_id=None,
        target=target_ref("workflow_run", gate["run_id"]),
        payload={"node_ref": gate["node_ref"], "reason": reason,
                 "waiting_since": gate["started_at"].isoformat()},
    )


@dataclass(frozen=True)
class _Gate:
    """A gate execution: which row, and which node of the graph."""

    execution_id: UUID
    node_id: UUID


async def _escalate(conn, run_row, gate: _Gate, *, reason: str,
                    detail: dict | None = None) -> bool:
    """The gate ends as escalated and the run moves along its escalation edge.

    Two reasons lead here (ADR-050): `timeout`, from `cc oversight expire`, and
    `votes_differ`, when the areas at a gate disagree. The audit entry names no
    person either way — the escalation is the gate's result, and the votes that
    led to it are entries of their own.

    False when there is no edge to take — then the run fails, saying why,
    rather than waiting at a gate that cannot decide.
    """
    await store.complete_execution(
        conn, gate.execution_id,
        output={"decision": conditions.ESCALATED, "reason": reason}, model_used=None)
    graph = await _load_graph(conn, run_row["workflow_id"])
    state = await _load_state(conn, run_row["id"])
    firing = runner.escalate(graph, state, gate.node_id,
                             escalation_edges=_escalation_edges(graph, gate.node_id))
    await _record_exhausted(conn, graph, run_row["id"], gate.node_id, firing)
    if firing.failure:
        await _fail_run(conn, run_row, firing.failure,
                        node_ref=graph.ref(gate.node_id), cause="no_way_on")
        return False
    await store.record_traversals(conn, run_row["id"], list(firing.taken))
    await store.set_run_status(conn, run_row["id"], "running")
    await write_audit(
        conn, action=ACTION_RUN_ESCALATED, actor_id=None,
        target=target_ref("workflow_run", run_row["id"]),
        payload={"node_ref": graph.ref(gate.node_id), "reason": reason,
                 "to": sorted(graph.ref(e.target) for e in graph.successors(gate.node_id)
                              if e.id in firing.taken),
                 **(detail or {})},
    )
    return True


# ── runs whose process died (CHY-326) ─────────────────────────────────────────

#: How long a run may go without a sign of life before `cc runs reap` gives it
#: up for dead. A sign of life is a node starting or ending (store.stale_runs).
#: The longest a live process goes without one is a round's claimed nodes run
#: one after another: each model call may try every model of its fallback
#: chain, each for up to five minutes (core/completion.py), and a fork claims
#: several nodes in one round. An hour covers a chain of four models at a fork
#: of three; six leave room for slower hosts — and are still short against a
#: content period, which is counted in days. A run reaped while alive after all
#: loses only its late answer (`_locked_unless_stopped`).
IN_FLIGHT_LIMIT = timedelta(hours=6)


async def reap_runs(pool, periods: Periods, *, older_than: timedelta = IN_FLIGHT_LIMIT,
                    dry_run: bool = False) -> dict[str, int]:
    """End the runs whose process died. Returns the counts.

    A node's claim is committed before it runs; if the process ends before the
    result is recorded — a deploy during a model call — the run stays
    `running`, and nothing would ever continue it: `advance_run` is called
    only where a run changes state, and the run changes none. The purge leaves
    a running run alone, so its content outlived every period (R3-01).

    Started by the operator's timer (`cc runs reap`), with `cc oversight
    expire` and `cc retention purge`; in the system context, like those. A run
    `running` without a sign of life for longer than `older_than` ends as
    `failed`, its executions in flight with it, saying the process did not
    return. The audit entry (`workflow.run_failed`, cause `process_lost`)
    names no person: none acted. Past the content period of its scope,
    counted from the last sign of life, the content goes in the same step —
    as for an expired gate, because the purge would count the run from its
    new `completed_at` and keep it a whole period more.

    Each run in its own transaction, under its lock, and checked again there:
    a late process may have recorded since it was found. `dry_run` counts
    what would happen and changes nothing.
    """
    scope_ids, keep_days = periods.finite(RetentionClass.RUN_CONTENT)
    async with pool.acquire() as conn:
        found = await store.stale_runs(conn, older_than, scope_ids, keep_days)
    counts = {"runs_reaped": 0, "runs_cleared": 0}
    for candidate in found:
        if not dry_run:
            async with pool.acquire() as conn, conn.transaction():
                run_row = await store.lock_run(conn, candidate["run_id"])
                if run_row is None or not await store.still_stale(
                        conn, candidate["run_id"], older_than):
                    continue
                await _reap(conn, run_row, candidate)
        counts["runs_reaped"] += 1
        counts["runs_cleared"] += bool(candidate["content_due"])
    return counts


async def _reap(conn, run_row, candidate) -> None:
    """The run and its executions in flight end as `failed`; past the content
    period the content goes too. In the caller's transaction, under the lock."""
    last_seen = candidate["last_seen"].isoformat()
    message = (f"The process running this run did not return: no sign of life since "
               f"{last_seen} (CHY-326).")
    in_flight = await store.fail_open_executions(conn, run_row["id"], message)
    await _fail_run(conn, run_row, message,
                    node_ref=in_flight[0] if len(in_flight) == 1 else None,
                    cause="process_lost", in_flight=in_flight, last_seen=last_seen)
    if candidate["content_due"]:
        await store.clear_run_content(conn, [run_row["id"]])


# ── retention (CHY-17, ADR-046) ───────────────────────────────────────────────

async def purge_runs(conn, periods: Periods) -> PurgeResult:
    """Apply the retention periods to workflow runs, in the caller's transaction.

    Content first: clear what went in and came out of every run past its
    `run_content` period — its documents among it —, mark it, keep the row.
    Then the trace: delete every run past its `run_trace` period, leaf first.
    The period of a run is the one that applies in its workflow's scope
    (kernel.retention). Finished runs count, and so do runs waiting for
    documents, which do no work (ADR-049); a running run, or one at a gate, is
    not touched here (CHY-254). Neither is left for good: `expire_gates` ends a
    gate nobody decides, `reap_runs` a run whose process died (CHY-326), and
    from then on the run is an ended one like every other.
    """
    scope_ids, keep_days = periods.finite(RetentionClass.RUN_CONTENT)
    cleared = await store.runs_past_period(conn, scope_ids, keep_days, only_uncleared=True)
    if cleared:
        await store.clear_run_content(conn, cleared)

    scope_ids, keep_days = periods.finite(RetentionClass.RUN_TRACE)
    expired = await store.runs_past_period(conn, scope_ids, keep_days, only_uncleared=False)
    deleted, held = await store.delete_runs(conn, expired) if expired else ([], 0)
    # The ids go into the purge's audit entry (CHY-285): a run that is missing
    # from an export can then be found in the log as purged. The held runs are
    # not named — nothing happened to them yet.
    return PurgeResult(
        counts={"workflow_runs_cleared": len(cleared), "workflow_runs_deleted": len(deleted),
                "workflow_runs_held": held},
        affected={"workflow_runs_cleared": cleared, "workflow_runs_deleted": deleted},
    )


async def purge_direct_samples(conn, periods: Periods) -> PurgeResult:
    """Apply the retention periods to drawn direct calls, in the caller's transaction.

    As for runs (CHY-269): content first — prompt, answer and reason cleared
    after the scope's `run_content` period, the verdict kept —, then the row,
    deleted after its `run_trace` period. Counted from when it was drawn.
    """
    scope_ids, keep_days = periods.finite(RetentionClass.RUN_CONTENT)
    cleared = await store.direct_samples_past_period(conn, scope_ids, keep_days,
                                                     only_uncleared=True)
    if cleared:
        await store.clear_direct_samples(conn, cleared)

    scope_ids, keep_days = periods.finite(RetentionClass.RUN_TRACE)
    expired = await store.direct_samples_past_period(conn, scope_ids, keep_days,
                                                     only_uncleared=False)
    if expired:
        await store.delete_direct_samples(conn, expired)
    return PurgeResult(
        counts={"direct_call_samples_cleared": len(cleared),
                "direct_call_samples_deleted": len(expired)},
        affected={"direct_call_samples_cleared": cleared,
                  "direct_call_samples_deleted": expired},
    )


async def high_risk_scopes(conn) -> set[UUID]:
    """Scopes holding an active workflow that counts as high-risk (CHY-266).

    Handed to the kernel by the transport when a retention period changes:
    the kernel decides whether the change shortens what such a scope keeps,
    and imports no context to find out which scopes those are.
    """
    return await store.high_risk_scopes(conn)


async def active_workflow_scopes(conn) -> set[UUID]:
    """Scopes holding an active workflow, whatever its risk class (CHY-302).

    Handed to the kernel by the transport, as `high_risk_scopes` is: the
    kernel decides what GxP mode asks of the periods in such a scope — when a
    period changes and when a scope is switched on — and imports no context to
    learn where workflows run.
    """
    return await store.active_workflow_scopes(conn)


async def workflow_scopes(conn) -> dict[UUID, UUID]:
    """Each workflow's scope, for a context that keeps rows per workflow.

    Published so that context does not join workflow_definitions itself — the
    table is this context's (CHY-231).
    """
    return await store.workflow_scopes(conn)


# ── finding runs (CHY-286) ────────────────────────────────────────────────────

async def workflow_names(pool, workflow_ids: list[UUID]) -> dict[UUID, str]:
    """`name vN` per workflow id, for the audit search to name its targets.

    Published so the audit log names a workflow without reading this context's
    table (ADR-030): the transport hands this to kernel.audit_search, which
    cannot import a context. Workflow definitions are readable by every
    consumer (`get_workflow`), so their names are no secret from a reader.
    """
    return await store.workflow_labels(pool, list(workflow_ids))


#: A page of the run list. Smaller than the audit log's bound: every row is a
#: run, and a page is for looking through, not for copying.
RUN_PAGE_MAX = 200


async def list_runs(pool, caller: Caller, filters: RunFilter | None = None, *,
                    after: UUID | None = None, limit: int = 50) -> RunListOut:
    """Runs the caller sees, newest first, narrowed by status, workflow, starter and period.

    Before CHY-286 a run could be found only by its id, which somebody had to
    have kept: no list, so nothing showed which runs had failed, been rejected
    or expired (US-054), and a run whose id was lost could not be found again
    for as long as it was kept (21 CFR 11.10(c)).

    Row security decides what is listed, as for one run (CHY-92): starter,
    members of the workflow's scope chain, admin. The list shows nobody a run
    they could not open by id.

    Narrowing by starter to somebody else needs admin, as the audit log's
    question "what did this person do" does (CHY-31): a list of one person's
    runs is a record of that person, even when each run in it is visible. One's
    own runs are always open.
    """
    filters = filters or RunFilter()
    reader = await resolve_actor(pool, caller)
    require(reader, "consumer")
    started_by = filters.started_by
    if started_by is not None and started_by != reader.id and not reader.has_at_least("admin"):
        raise AccessDenied(required="admin", actual=reader.role)
    async with acting.acting_as(pool, reader.id) as conn:
        position = None
        if after is not None:
            position = await store.run_position(conn, after)
            if position is None:
                raise CursorUnknown.run()
        rows = await store.runs(conn, filters, position=position,
                                limit=min(limit, RUN_PAGE_MAX))
    names = await display_names(pool, [row["actor_id"] for row in rows])
    return RunListOut(items=[
        RunSummaryOut(**dict(row), actor_name=names.get(row["actor_id"])) for row in rows])


# ── checking the seals (CHY-290) ──────────────────────────────────────────────

async def check_run_seals(conn) -> seal.RunsReport:
    """Every seal against its run as it is now, for `cc verify`.

    On the caller's connection, in its transaction and in the system context:
    the check works for the installation and has to see every run, whoever
    started it. The seals and the purges are read from the audit log, whose
    chain `cc verify` checks beside this — a seal is worth what the chain says
    about the entry that holds it.

    A run's rows may change after its end in two ways the log accounts for:
    the purge clears its content (named in `retention.purged`, or by an expiry
    past the content period) and later deletes it (named in `retention.purged`).
    Anything else is a problem — contexts/orchestration/seal.py says which.
    A finished run without a seal ended before migration 055; it is counted,
    not judged.
    """
    accounted = await _accounted(conn)
    report = seal.RunsReport()
    sealed_runs: set[UUID] = set()
    async for entry in audit_chain.entries_with_action(conn, ACTION_RUN_SEALED):
        run_id = _run_of(entry.target_ref)
        if run_id is None:
            report.add(seal.RunProblem(seal.SEAL_UNREADABLE, None,
                                       f"seal entry {entry.id} names {entry.target_ref!r}"))
            continue
        sealed_runs.add(run_id)
        seal.judge(report, seal.SealEntry(run_id, entry.payload, entry.created_at),
                   await store.run_record(conn, run_id), accounted)
    async for run_id in store.finished_run_ids(conn):
        if run_id not in sealed_runs:
            report.counts["finished_unsealed"] += 1
    return report


def _run_of(target: str | None) -> UUID | None:
    """The run a `workflow_run:<id>` target names; None for anything else.

    A seal and an expiry are written only with this target. Another one means
    the entry was changed — the chain reports that as well —, and the check
    reports it rather than guess which run was meant, or stop.
    """
    kind, _, raw = (target or "").partition(":")
    if kind != "workflow_run":
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def _ids(raw_ids) -> set[UUID]:
    """The run ids a purge entry lists; one that is not an id is left out, and
    its run then counts as unaccounted — reported, not hidden."""
    found = set()
    for raw in raw_ids:
        run_id = _run_of(f"workflow_run:{raw}")
        if run_id is not None:
            found.add(run_id)
    return found


async def _accounted(conn) -> seal.Accounted:
    """What the log says the purge and the expiry did to runs.

    The purge names the runs it cleared and deleted (CHY-285, kernel/retention.py
    affected_summary) — up to a bound by id, above it by a hash only. An expiry
    past the content period clears the run in the same step and names it as
    its target (`_expire_gate`).
    """
    cleared: set[UUID] = set()
    deleted: set[UUID] = set()
    hashed_until = None
    async for entry in audit_chain.entries_with_action(conn, ACTION_RETENTION_PURGED):
        affected = entry.payload.get("affected", {})
        for key, into in (("workflow_runs_cleared", cleared), ("workflow_runs_deleted", deleted)):
            summary = affected.get(key)
            if summary is None:
                continue
            if "ids" in summary:
                into.update(_ids(summary["ids"]))
            else:
                hashed_until = entry.created_at
    async for entry in audit_chain.entries_with_action(conn, ACTION_RUN_EXPIRED):
        run_id = _run_of(entry.target_ref)
        if entry.payload.get("reason") == "content_period" and run_id is not None:
            cleared.add(run_id)
    return seal.Accounted(frozenset(cleared), frozenset(deleted), hashed_until)
