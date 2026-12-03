"""
contexts/orchestration/store.py

Data access for the orchestration context — the only place with SQL
(ADR-030, CHY-82).

`workflow_definitions`, `workflow_nodes` and `workflow_connections` have
existed since 001_initial, and until the runner of ADR-028 nothing wrote them:
all ten endpoints answered 501. Checked at the host rather than assumed — zero rows in dev, test
and prod on 2026-09-04. That same check turned up the migration lag of test
and prod (CHY-161; first noted here under the wrong number, CHY-128).

Column lists are written out in each query rather than kept in a constant and
interpolated. Interpolating even a constant makes it a built query — to any
reader and to S608 — and that finding is worth reserving for the two places
where something really varies. The repository store made the same call for the
same reason. Nine near-identical SELECT lists is the price, and it is paid in
reading rather than in risk.

Dependencies:
  - asyncpg
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from asyncpg.exceptions import (
    CheckViolationError,
    ForeignKeyViolationError,
    UniqueViolationError,
)

from contexts.orchestration.errors import (
    AreaAlreadyVoted,
    DocumentAlreadyReceived,
    DocumentNodeExists,
    FreshSignInRequired,
    NodeNotStorable,
    NotInReviewArea,
    ReviewerAlreadyDecided,
    TargetWorkflowNotFound,
    WorkflowVersionInProgress,
)
from kernel import scopes, signatures
from kernel.errors import ScopeNotFound
from kernel.gxp_mode import gxp_mode_of


# ── reading ───────────────────────────────────────────────────────────────────

async def workflow(conn_or_pool, workflow_id: UUID):
    return await conn_or_pool.fetchrow(
        "SELECT id, lineage_id, scope_id, name, description, version, superseded_by_version,"
        "       status, risk_classification, risk_class, created_by, created_at "
        "FROM workflow_definitions WHERE id = $1",
        workflow_id,
    )


async def lock_workflow(conn, workflow_id: UUID):
    """The status, held for the length of the transaction.

    Two concurrent activations would otherwise both read `draft`, both validate
    the graph they saw, and both write — and the second would have validated a
    graph the first had already released.

    The whole row since CHY-291: a new version copies it, and the activation
    needs the line it belongs to.
    """
    return await conn.fetchrow(
        "SELECT id, lineage_id, scope_id, name, description, version, superseded_by_version, "
        "       status, risk_classification, risk_class, created_by, created_at "
        "FROM workflow_definitions WHERE id = $1 FOR UPDATE",
        workflow_id,
    )


async def lineage(conn_or_pool, lineage_id: UUID) -> list:
    """Every version of one workflow, oldest first (CHY-291)."""
    return await conn_or_pool.fetch(
        "SELECT id, lineage_id, scope_id, name, description, version, superseded_by_version, "
        "       status, risk_classification, risk_class, created_by, created_at "
        "FROM workflow_definitions WHERE lineage_id = $1 ORDER BY version",
        lineage_id,
    )


async def lock_line_of(conn, workflow_id: UUID) -> list:
    """Every version of the line `workflow_id` belongs to, held for the
    transaction, in the order of their numbers (CHY-291).

    Taken *before* the row itself by every writer that needs the line —
    activating a version and making one — so all of them lock a line's rows in
    one order. Row first and line second deadlocked: activating v2 held v2 and
    waited for v1, while a new version from v1 held v1 and waited for v2.
    `lineage_id` never changes (052), so the subquery may read it unlocked. An
    unknown id locks nothing; the row lock after it answers with None.
    """
    return await conn.fetch(
        "SELECT id, version, status FROM workflow_definitions "
        "WHERE lineage_id = (SELECT lineage_id FROM workflow_definitions WHERE id = $1) "
        "ORDER BY version FOR UPDATE",
        workflow_id,
    )


async def lock_lineage(conn, lineage_id: UUID) -> list:
    """Every version of the line, held for the transaction (CHY-291).

    A new version takes the next number and the activation retires the active
    one: both read the whole line and write into it, and two of them at once
    would otherwise both count the same versions. The unique indexes of 052
    would catch the second as a constraint violation; the lock makes it wait
    and then see the first.
    """
    return await conn.fetch(
        "SELECT id, version, status FROM workflow_definitions "
        "WHERE lineage_id = $1 ORDER BY version FOR UPDATE",
        lineage_id,
    )


async def high_risk_scopes(conn) -> set[UUID]:
    """Scopes with an active workflow that counts as high-risk (CHY-266).

    `high`, or not classified at all, which counts as `high` (ADR-050): a
    forgotten classification may not shorten what has to be kept.
    """
    rows = await conn.fetch(
        "SELECT DISTINCT scope_id FROM workflow_definitions "
        "WHERE status = 'active' AND (risk_class IS NULL OR risk_class = 'high')"
    )
    return {row["scope_id"] for row in rows}


async def active_workflow_scopes(conn) -> set[UUID]:
    """Scopes with an active workflow of any risk class (CHY-302)."""
    rows = await conn.fetch(
        "SELECT DISTINCT scope_id FROM workflow_definitions WHERE status = 'active'"
    )
    return {row["scope_id"] for row in rows}


async def all_workflows(pool) -> list:
    return await pool.fetch(
        "SELECT id, lineage_id, scope_id, name, description, version, superseded_by_version,"
        "       status, risk_classification, risk_class, created_by, created_at "
        "FROM workflow_definitions ORDER BY name, version"
    )


async def workflows_in_scope(pool, scope_id: UUID) -> list:
    return await pool.fetch(
        "SELECT id, lineage_id, scope_id, name, description, version, superseded_by_version,"
        "       status, risk_classification, risk_class, created_by, created_at "
        "FROM workflow_definitions WHERE scope_id = $1 ORDER BY name, version",
        scope_id,
    )


async def nodes(conn_or_pool, workflow_id: UUID) -> list:
    return await conn_or_pool.fetch(
        "SELECT id, workflow_id, node_ref, node_type, name, description, "
        "       join_policy, config, context_requirements, task_type, output_schema, "
        "       function, function_version, document_name, document_max_bytes, "
        "       document_max_pages, target_workflow_id, target_workflow_version, "
        "       input_mapping, output_mapping, review_role, review_timeout, on_timeout, "
        "       review_areas, review_sample_rate, signature_meaning "
        "FROM workflow_nodes WHERE workflow_id = $1 ORDER BY node_ref",
        workflow_id,
    )


async def connections(conn_or_pool, workflow_id: UUID) -> list:
    return await conn_or_pool.fetch(
        "SELECT id, workflow_id, source_node_id, target_node_id, condition, label, "
        "       execution_mode, loop_limit "
        "FROM workflow_connections WHERE workflow_id = $1 ORDER BY id",
        workflow_id,
    )


async def node_by_ref(conn, workflow_id: UUID, node_ref: str):
    return await conn.fetchrow(
        "SELECT id, node_ref FROM workflow_nodes "
        "WHERE workflow_id = $1 AND node_ref = $2",
        workflow_id, node_ref,
    )


async def sub_workflow_calls(conn_or_pool) -> list:
    """Every sub_workflow edge in the estate: caller → callee.

    The whole set rather than a walk from one workflow. The call graph is small
    — one row per sub_workflow node — and fetching it once lets the cycle check
    run as pure code instead of as a recursive query that would have to be
    reasoned about separately from the traversal it duplicates.
    """
    return await conn_or_pool.fetch(
        "SELECT workflow_id, target_workflow_id FROM workflow_nodes "
        "WHERE node_type = 'sub_workflow' AND target_workflow_id IS NOT NULL"
    )


# ── writing ───────────────────────────────────────────────────────────────────

async def insert_workflow(conn, body, created_by: UUID):
    """Create version 1 of a workflow in a scope.

    An unknown scope is translated to `ScopeNotFound` — a 404 — rather than
    leaving as a foreign-key violation and a 500 (CHY-165, found by
    Schemathesis on its first run).
    """
    try:
        return await _insert_workflow(conn, body, created_by)
    except ForeignKeyViolationError as exc:
        if exc.constraint_name == "workflow_definitions_scope_id_fkey":
            raise ScopeNotFound(body.scope_id) from exc
        raise


async def _insert_workflow(conn, body, created_by: UUID):
    return await conn.fetchrow(
        "INSERT INTO workflow_definitions "
        "(scope_id, name, description, risk_classification, created_by, risk_class) "
        "VALUES ($1, $2, $3, $4::text::jsonb, $5, $6) "
        "RETURNING id, lineage_id, scope_id, name, description, version, superseded_by_version,"
        "          status, risk_classification, risk_class, created_by, created_at",
        body.scope_id, body.name, body.description,
        json.dumps(body.risk_classification), created_by, body.risk_class,
    )


async def insert_node(conn, workflow_id: UUID, body):
    """Write one node, and turn the table's refusals into sentences.

    The CHECK constraints of `workflow_nodes` carry rules the request model
    cannot: they span two columns, or they use a vocabulary that belongs to
    another context (ADR-030). Letting them arrive as a 500 would tell a caller
    the server broke, when it refused something it can name.
    """
    try:
        return await _insert_node(conn, workflow_id, body)
    except CheckViolationError as exc:
        raise NodeNotStorable(exc.constraint_name or "an unnamed constraint") from exc
    except UniqueViolationError as exc:
        # The ref is checked before the insert (service.add_node); the document
        # name is the other unique key, and only the index can say so at once.
        if exc.constraint_name == "workflow_nodes_one_node_per_document":
            raise DocumentNodeExists(body.document_name) from exc
        raise
    except ForeignKeyViolationError as exc:
        # Only the target reference is the caller's: the path workflow was
        # looked up and locked before this insert (service.add_node).
        if exc.constraint_name == "workflow_nodes_target_workflow_id_fkey":
            raise TargetWorkflowNotFound(body.target_workflow_id) from exc
        raise


def _node_values(body) -> tuple:
    """A node's columns after `node_ref`, in the order the INSERT and the UPDATE
    name them: $3 to $25 in both (CHY-291). One marshalling for two writers."""
    return (
        body.node_type, body.name, body.description, body.join_policy, json.dumps(body.config),
        # NULL and not '{}': the column is absent for every node type but one,
        # and an empty object would be a second spelling of "no requirements"
        # that the CHECK in 022 refuses anyway. Without tags the key is left out,
        # not written as null: the CHECK in 046 accepts `tags` only as a
        # non-empty array, and a node that names none is what it was before.
        None if body.context_requirements is None
        else body.context_requirements.model_dump_json(exclude_none=True),
        body.task_type,
        # NULL for "no schema", as for context_requirements above.
        None if body.output_schema is None else json.dumps(body.output_schema),
        body.function, body.function_version,
        body.document_name, body.document_max_bytes, body.document_max_pages,
        body.target_workflow_id, body.target_workflow_version,
        json.dumps(body.input_mapping), json.dumps(body.output_mapping),
        body.review_role, body.review_timeout, body.on_timeout, body.review_areas,
        body.review_sample_rate, body.signature_meaning,
    )


async def _insert_node(conn, workflow_id: UUID, body):
    return await conn.fetchrow(
        "INSERT INTO workflow_nodes "
        "(workflow_id, node_ref, node_type, name, description, join_policy, config, "
        " context_requirements, task_type, output_schema, function, function_version, "
        " document_name, document_max_bytes, document_max_pages, "
        " target_workflow_id, target_workflow_version, input_mapping, output_mapping, "
        " review_role, review_timeout, on_timeout, review_areas, review_sample_rate, signature_meaning) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7::text::jsonb, $8::text::jsonb, $9, "
        "        $10::text::jsonb, $11, $12, $13, $14, $15, $16, $17, "
        "        $18::text::jsonb, $19::text::jsonb, $20, $21, $22, $23, $24, $25) "
        "RETURNING id, workflow_id, node_ref, node_type, name, description, "
        "          join_policy, config, context_requirements, task_type, output_schema, "
        "          function, function_version, document_name, document_max_bytes, "
        "          document_max_pages, target_workflow_id, target_workflow_version, "
        "          input_mapping, output_mapping, review_role, review_timeout, on_timeout, "
        "          review_areas, review_sample_rate, signature_meaning",
        workflow_id, body.node_ref, *_node_values(body),
    )


async def node(conn, workflow_id: UUID, node_id: UUID):
    """One node of a workflow, every column — what `update_node` replaces."""
    return await conn.fetchrow(
        "SELECT id, workflow_id, node_ref, node_type, name, description, "
        "       join_policy, config, context_requirements, task_type, output_schema, "
        "       function, function_version, document_name, document_max_bytes, "
        "       document_max_pages, target_workflow_id, target_workflow_version, "
        "       input_mapping, output_mapping, review_role, review_timeout, on_timeout, "
        "       review_areas, review_sample_rate, signature_meaning "
        "FROM workflow_nodes WHERE workflow_id = $1 AND id = $2",
        workflow_id, node_id,
    )


async def update_node(conn, workflow_id: UUID, node_id: UUID, body):
    """Replace a draft's node, ref excepted, with the same translations as the
    insert (CHY-291). None when the node is not in this workflow."""
    try:
        return await conn.fetchrow(
            "UPDATE workflow_nodes SET "
            " node_type = $3, name = $4, description = $5, join_policy = $6, "
            " config = $7::text::jsonb, context_requirements = $8::text::jsonb, "
            " task_type = $9, output_schema = $10::text::jsonb, function = $11, "
            " function_version = $12, document_name = $13, document_max_bytes = $14, "
            " document_max_pages = $15, target_workflow_id = $16, "
            " target_workflow_version = $17, input_mapping = $18::text::jsonb, "
            " output_mapping = $19::text::jsonb, review_role = $20, review_timeout = $21, "
            " on_timeout = $22, review_areas = $23, review_sample_rate = $24, "
            " signature_meaning = $25 "
            "WHERE workflow_id = $1 AND id = $2 "
            "RETURNING id, workflow_id, node_ref, node_type, name, description, "
            "          join_policy, config, context_requirements, task_type, output_schema, "
            "          function, function_version, document_name, document_max_bytes, "
            "          document_max_pages, target_workflow_id, target_workflow_version, "
            "          input_mapping, output_mapping, review_role, review_timeout, on_timeout, "
            "          review_areas, review_sample_rate, signature_meaning",
            workflow_id, node_id, *_node_values(body),
        )
    except CheckViolationError as exc:
        raise NodeNotStorable(exc.constraint_name or "an unnamed constraint") from exc
    except UniqueViolationError as exc:
        if exc.constraint_name == "workflow_nodes_one_node_per_document":
            raise DocumentNodeExists(body.document_name) from exc
        raise
    except ForeignKeyViolationError as exc:
        if exc.constraint_name == "workflow_nodes_target_workflow_id_fkey":
            raise TargetWorkflowNotFound(body.target_workflow_id) from exc
        raise


async def delete_edges_of_node(conn, workflow_id: UUID, node_id: UUID) -> list:
    """Every edge into or out of the node, removed; their ends come back so the
    audit entry can name them by ref (CHY-291)."""
    return await conn.fetch(
        "DELETE FROM workflow_connections "
        "WHERE workflow_id = $1 AND (source_node_id = $2 OR target_node_id = $2) "
        "RETURNING source_node_id, target_node_id",
        workflow_id, node_id,
    )


async def delete_node(conn, workflow_id: UUID, node_id: UUID) -> str:
    """The node itself, after its edges (`delete_edges_of_node`): the foreign
    keys of the edges would refuse the other order."""
    return await conn.execute(
        "DELETE FROM workflow_nodes WHERE workflow_id = $1 AND id = $2",
        workflow_id, node_id,
    )


# ── versions (CHY-291) ────────────────────────────────────────────────────────
#
# The two copy statements are literal, not assembled from a column list (which
# S608 would count, and rightly: a built query deserves a second look). The one
# list that matters — which node columns a copy carries — is read back out of
# the literal by `copied_node_columns`, and tests hold it to information_schema.
# A column added by a later migration and forgotten here fails that test instead
# of silently missing from every new version.

COPY_NODES_SQL = (
    "INSERT INTO workflow_nodes "
    "(workflow_id, node_ref, node_type, name, description, join_policy, config, "
    " context_requirements, task_type, output_schema, function, function_version, "
    " document_name, document_max_bytes, document_max_pages, "
    " target_workflow_id, target_workflow_version, input_mapping, output_mapping, "
    " review_role, review_timeout, on_timeout, review_areas, review_sample_rate, signature_meaning) "
    "SELECT $2, node_ref, node_type, name, description, join_policy, config, "
    "       context_requirements, task_type, output_schema, function, function_version, "
    "       document_name, document_max_bytes, document_max_pages, "
    "       target_workflow_id, target_workflow_version, input_mapping, output_mapping, "
    "       review_role, review_timeout, on_timeout, review_areas, review_sample_rate, signature_meaning "
    "FROM workflow_nodes WHERE workflow_id = $1 "
    "RETURNING id, workflow_id, node_ref, node_type, name, description, "
    "          join_policy, config, context_requirements, task_type, output_schema, "
    "          function, function_version, document_name, document_max_bytes, "
    "          document_max_pages, target_workflow_id, target_workflow_version, "
    "          input_mapping, output_mapping, review_role, review_timeout, on_timeout, "
    "          review_areas, review_sample_rate, signature_meaning"
)

# The edges are re-tied by node_ref: the copied nodes have new ids, and the ref
# is unique per workflow (001), so the join is exact.
COPY_CONNECTIONS_SQL = (
    "INSERT INTO workflow_connections "
    "(workflow_id, source_node_id, target_node_id, condition, label, execution_mode, loop_limit) "
    "SELECT $2, new_source.id, new_target.id, "
    "       edge.condition, edge.label, edge.execution_mode, edge.loop_limit "
    "FROM workflow_connections edge "
    "JOIN workflow_nodes old_source ON old_source.id = edge.source_node_id "
    "JOIN workflow_nodes old_target ON old_target.id = edge.target_node_id "
    "JOIN workflow_nodes new_source ON new_source.workflow_id = $2 "
    "                              AND new_source.node_ref = old_source.node_ref "
    "JOIN workflow_nodes new_target ON new_target.workflow_id = $2 "
    "                              AND new_target.node_ref = old_target.node_ref "
    "WHERE edge.workflow_id = $1 "
    "RETURNING id, workflow_id, source_node_id, target_node_id, condition, label, "
    "          execution_mode, loop_limit"
)


def _column_list(sql: str, table: str) -> tuple[str, ...]:
    """The columns an INSERT names, read out of its text."""
    head = f"INSERT INTO {table} ("
    start = sql.index(head) + len(head)
    return tuple(name.strip() for name in sql[start:sql.index(")", start)].split(","))


def _selected_list(sql: str) -> tuple[str, ...]:
    start = sql.index("SELECT ") + len("SELECT ")
    return tuple(name.strip() for name in sql[start:sql.index(" FROM ", start)].split(","))


def copied_node_columns() -> tuple[str, ...]:
    """The node columns a new version carries, in INSERT order, `workflow_id` excluded."""
    return _column_list(COPY_NODES_SQL, "workflow_nodes")[1:]


def selected_node_columns() -> tuple[str, ...]:
    """The columns the copy reads, in SELECT order, the target workflow excluded.
    Must equal `copied_node_columns`; a test holds them together."""
    return _selected_list(COPY_NODES_SQL)[1:]


def copied_connection_columns() -> tuple[str, ...]:
    """The edge columns a new version carries, the four ids excluded."""
    return _column_list(COPY_CONNECTIONS_SQL, "workflow_connections")[3:]


async def insert_version(conn, source_id: UUID, *, version: int, created_by: UUID):
    """The next version of a line as a draft: the definition copied, the
    graph still to come (`copy_graph`).

    Copied in SQL rather than read and re-written: the JSONB of the source
    arrives as it is, through no codec. The unique indexes of 052 are
    translated to the domain, although the line is locked (service) and they
    should never fire: a 500 is not an answer to a caller's request.
    """
    try:
        return await conn.fetchrow(
            "INSERT INTO workflow_definitions "
            "(lineage_id, version, scope_id, name, description, risk_classification, "
            " risk_class, created_by) "
            "SELECT lineage_id, $2, scope_id, name, description, risk_classification, "
            "       risk_class, $3 "
            "FROM workflow_definitions WHERE id = $1 "
            "RETURNING id, lineage_id, scope_id, name, description, version, "
            "          superseded_by_version, status, risk_classification, risk_class, "
            "          created_by, created_at",
            source_id, version, created_by,
        )
    except UniqueViolationError as exc:
        if exc.constraint_name in ("workflow_definitions_one_draft_per_lineage",
                                   "workflow_definitions_one_row_per_version"):
            raise WorkflowVersionInProgress(version, source_id) from exc
        raise


async def copy_graph(conn, source_id: UUID, target_id: UUID) -> tuple[list, list]:
    """Every node and every edge of `source_id`, copied onto `target_id`.

    Nodes first: the edges are re-tied by ref to the nodes that now exist.
    Returns both as rows, so the caller answers with what was copied.
    """
    nodes = await conn.fetch(COPY_NODES_SQL, source_id, target_id)
    edges = await conn.fetch(COPY_CONNECTIONS_SQL, source_id, target_id)
    return nodes, edges


async def retire_superseded(conn, workflow_id: UUID, *, by_version: int):
    """The active version steps down for the one that is being activated (E9).

    One statement for both columns: the guard of 052 takes
    `superseded_by_version` only together with active → deprecated.
    """
    return await conn.fetchrow(
        "UPDATE workflow_definitions SET status = 'deprecated', superseded_by_version = $2 "
        "WHERE id = $1 AND status = 'active' "
        "RETURNING id, lineage_id, scope_id, name, description, version, superseded_by_version, "
        "          status, risk_classification, risk_class, created_by, created_at",
        workflow_id, by_version,
    )


async def insert_connection(conn, workflow_id: UUID, *, source_id: UUID,
                            target_id: UUID, body):
    return await conn.fetchrow(
        "INSERT INTO workflow_connections "
        "(workflow_id, source_node_id, target_node_id, condition, label, "
        " execution_mode, loop_limit) "
        "VALUES ($1, $2, $3, $4::text::jsonb, $5, $6, $7) "
        "RETURNING id, workflow_id, source_node_id, target_node_id, condition, "
        "          label, execution_mode, loop_limit",
        workflow_id, source_id, target_id,
        None if body.condition is None else json.dumps(body.condition), body.label,
        body.execution_mode, body.loop_limit,
    )


async def delete_connection(conn, workflow_id: UUID, connection_id: UUID):
    """Delete one edge; return what it was, or None if there was no such edge.

    The row comes back with the refs of its endpoints because the audit entry
    of the removal (CHY-285) has to name the edge, and after this statement
    nothing else can.
    """
    return await conn.fetchrow(
        "DELETE FROM workflow_connections c WHERE c.workflow_id = $1 AND c.id = $2 "
        "RETURNING c.id, c.label, c.execution_mode, c.loop_limit, c.condition, "
        "  (SELECT n.node_ref FROM workflow_nodes n WHERE n.id = c.source_node_id) "
        "    AS source_node_ref, "
        "  (SELECT n.node_ref FROM workflow_nodes n WHERE n.id = c.target_node_id) "
        "    AS target_node_ref",
        workflow_id, connection_id,
    )


async def set_status(conn, workflow_id: UUID, status: str):
    return await conn.fetchrow(
        "UPDATE workflow_definitions SET status = $1 WHERE id = $2 "
        "RETURNING id, lineage_id, scope_id, name, description, version, superseded_by_version,"
        "          status, risk_classification, risk_class, created_by, created_at",
        status, workflow_id,
    )


def row_to_dict(row) -> dict:
    """A row with its JSONB columns parsed.

    asyncpg returns JSONB as str on some versions and as dict on others. The
    repository context learned this the same way and has the same helper.
    """
    d = dict(row)
    for column in ("config", "input_mapping", "output_mapping",
                   "risk_classification", "context_requirements", "output_schema"):
        if isinstance(d.get(column), str):
            d[column] = json.loads(d[column])
    return d


# ── runs (CHY-127) ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class NewRun:
    """The row a starting run is made of.

    An object rather than seven parameters, and the two parent fields are the
    reason: `insert_run` and `insert_child_run` differed only in whether they
    were set, and repeated the same twelve-column RETURNING list to say so. Two
    functions that differ by two optional values are one function with two
    optional values.
    """

    workflow_id: UUID
    workflow_version: int
    actor_id: UUID
    input_data: dict
    #: Set when a sub_workflow node started this run. Its own row, its own
    #: audit trail, its own loop counters — not a subgraph (ADR-028 point 2).
    parent_run_id: UUID | None = None
    parent_node_id: UUID | None = None
    #: True when the definition has document nodes: the run is created as
    #: `awaiting_documents` and starts with its last document (ADR-049).
    awaits_documents: bool = False


async def insert_run(conn, new: NewRun):
    """A run, `running` from now — or `awaiting_documents`, not started yet.

    `started_at` stays empty for a run that waits: it has not started, and a
    duration measured from its creation would count the time it took somebody
    to find a file.
    """
    return await conn.fetchrow(
        "INSERT INTO workflow_runs "
        "(workflow_id, workflow_version, actor_id, input_data, status, started_at, "
        " parent_run_id, parent_node_id) "
        "VALUES ($1, $2, $3, $4::text::jsonb, "
        "        CASE WHEN $7 THEN 'awaiting_documents' ELSE 'running' END, "
        "        CASE WHEN $7 THEN NULL ELSE now() END, $5, $6) "
        "RETURNING id, workflow_id, workflow_version, status, actor_id, input_data, "
        "          result, error_message, started_at, completed_at, created_at, "
        "          parent_run_id, parent_node_id",
        new.workflow_id, new.workflow_version, new.actor_id,
        json.dumps(new.input_data), new.parent_run_id, new.parent_node_id,
        new.awaits_documents,
    )


async def start_waiting_run(conn, run_id: UUID):
    """`awaiting_documents` → `running`, stamped with the moment it starts."""
    return await conn.fetchrow(
        "UPDATE workflow_runs SET status = 'running', started_at = now() "
        "WHERE id = $1 AND status = 'awaiting_documents' "
        "RETURNING id, workflow_id, workflow_version, status, actor_id, input_data, "
        "          result, error_message, started_at, completed_at, created_at, "
        "          parent_run_id, parent_node_id",
        run_id,
    )


async def lock_run(conn, run_id: UUID):
    """The run, held for the length of the advance.

    Two advances at once — an API call and a resumption, say — would otherwise
    both read the same state, both plan the same step, and both start it. The
    lock is what makes "advance" a single-threaded operation per run without
    any of it living in a process.
    """
    return await conn.fetchrow(
        "SELECT id, workflow_id, workflow_version, status, actor_id, input_data, "
        "       result, error_message, started_at, completed_at, created_at, "
        "       parent_run_id, parent_node_id, content_purged_at "
        "FROM workflow_runs WHERE id = $1 FOR UPDATE",
        run_id,
    )


async def run_visible(conn, run_id: UUID) -> bool:
    """Whether the run exists for whoever `conn` acts for — row security decides (CHY-92)."""
    return await conn.fetchval("SELECT EXISTS (SELECT 1 FROM workflow_runs WHERE id = $1)", run_id)


async def run(conn_or_pool, run_id: UUID):
    return await conn_or_pool.fetchrow(
        "SELECT id, workflow_id, workflow_version, status, actor_id, input_data, "
        "       result, error_message, started_at, completed_at, created_at, "
        "       parent_run_id, parent_node_id, content_purged_at "
        "FROM workflow_runs WHERE id = $1",
        run_id,
    )


async def run_line(conn, run_id: UUID) -> list:
    """The run and every run above it through `parent_run_id`, as `conn` sees them.

    For the question who started what is being decided on (CHY-275, E4): a
    run a sub_workflow node started has the starters of the runs above it as
    well. Row security applies to each step up (migration 035), so the line
    ends where the person `conn` acts for may not look; the reader finds the
    gap as a `parent_run_id` that is not among the ids
    (`decider.starters_of`). UNION, not UNION ALL: the line cannot loop — a
    parent exists before its child — and if a row ever said otherwise the
    query would still end.
    """
    return await conn.fetch(
        "WITH RECURSIVE line AS ("
        "    SELECT id, actor_id, parent_run_id FROM workflow_runs WHERE id = $1 "
        "  UNION "
        "    SELECT above.id, above.actor_id, above.parent_run_id "
        "    FROM workflow_runs above JOIN line ON above.id = line.parent_run_id"
        ") SELECT id, actor_id, parent_run_id FROM line",
        run_id,
    )


# ── the run's mapping (CHY-234) ───────────────────────────────────────────────
#
# Sealed and opened by the service with kernel.mapping_cipher; here it is bytes.

async def insert_pii_mapping(conn, run_id: UUID, *, key_id: str, nonce: bytes,
                             ciphertext: bytes) -> None:
    await conn.execute(
        "INSERT INTO pii_mappings (run_id, key_id, nonce, ciphertext) VALUES ($1, $2, $3, $4)",
        run_id, key_id, nonce, ciphertext,
    )


async def pii_mapping(conn, run_id: UUID):
    """The run's sealed mapping, or None for a run started before CHY-234."""
    return await conn.fetchrow(
        "SELECT key_id, nonce, ciphertext FROM pii_mappings WHERE run_id = $1", run_id)


async def lock_pii_mapping(conn, run_id: UUID):
    """As `pii_mapping`, held until the transaction ends.

    Two steps of a run that both found something new would otherwise both
    extend the mapping they read, and the second write would drop the first
    one's names (E1, decided 06.11.2026).
    """
    return await conn.fetchrow(
        "SELECT key_id, nonce, ciphertext FROM pii_mappings WHERE run_id = $1 FOR UPDATE",
        run_id)


async def update_pii_mapping(conn, run_id: UUID, *, key_id: str, nonce: bytes,
                             ciphertext: bytes) -> None:
    await conn.execute(
        "UPDATE pii_mappings SET key_id = $2, nonce = $3, ciphertext = $4, "
        "sealed_at = clock_timestamp() WHERE run_id = $1",
        run_id, key_id, nonce, ciphertext,
    )


# ── documents of a run (CHY-174, ADR-049) ─────────────────────────────────────

async def document_nodes(conn, workflow_id: UUID) -> list:
    """The document nodes of a workflow — what its runs expect — by name."""
    return await conn.fetch(
        "SELECT document_name, document_max_bytes, document_max_pages "
        "FROM workflow_nodes WHERE workflow_id = $1 AND node_type = 'document' "
        "ORDER BY document_name",
        workflow_id,
    )


async def run_documents(conn, run_id: UUID) -> list:
    """What arrived for a run, without the text: a listing is not a reading."""
    return await conn.fetch(
        "SELECT name, media_type, bytes, pages, characters, findings, received_at "
        "FROM workflow_run_documents WHERE run_id = $1 ORDER BY name",
        run_id,
    )


async def run_document(conn, run_id: UUID, name: str):
    """One document with its text, for the document node that hands it on."""
    return await conn.fetchrow(
        "SELECT name, media_type, pages, text, findings "
        "FROM workflow_run_documents WHERE run_id = $1 AND name = $2",
        run_id, name,
    )


@dataclass(frozen=True)
class NewDocument:
    """A document as it is kept: text with the run's placeholders, never the file."""

    run_id: UUID
    name: str
    media_type: str
    bytes: int
    pages: int | None
    characters: int
    text: str
    #: Kind, rule and count per finding — never an excerpt (ADR-049 point 7).
    findings: list[dict]


async def insert_document(conn, new: NewDocument) -> None:
    """Keep one document of a run. A second one under the same name is refused
    by the primary key, and translated: what arrived stays as it arrived."""
    try:
        await conn.execute(
            "INSERT INTO workflow_run_documents "
            "(run_id, name, media_type, bytes, pages, characters, text, findings) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8::text::jsonb)",
            new.run_id, new.name, new.media_type, new.bytes, new.pages, new.characters,
            new.text, json.dumps(new.findings),
        )
    except UniqueViolationError:
        raise DocumentAlreadyReceived(new.name) from None


async def executions(conn_or_pool, run_id: UUID) -> list:
    """Every pass through every node of this run, oldest first.

    The whole history and not only the latest per node: a loop produces several
    passes, and which pass a node is on is what the state machine hands back as
    `iteration`.
    """
    return await conn_or_pool.fetch(
        "SELECT node_id, iteration, status, consumed_edges, output_data, model_used "
        "FROM node_executions WHERE run_id = $1 ORDER BY started_at, iteration",
        run_id,
    )


async def execution_history(conn_or_pool, run_id: UUID) -> list:
    """Every pass through every node, as somebody reading the run needs it (CHY-229).

    `executions` above is the runner's view: node ids, consumed edges, output.
    A reader — above all whoever decides at a `human_review` gate — needs to
    know which node each pass belongs to and why one failed, so the node's
    ref, type and name come along and the error does too.
    """
    return await conn_or_pool.fetch(
        "SELECT e.id, n.node_ref, n.node_type, n.name, e.iteration, e.status, "
        "       e.input_data, e.output_data, e.model_used, e.error_message, "
        "       e.started_at, e.completed_at "
        "FROM node_executions e JOIN workflow_nodes n ON n.id = e.node_id "
        "WHERE e.run_id = $1 ORDER BY e.started_at, e.iteration",
        run_id,
    )


async def traversals(conn_or_pool, run_id: UUID) -> list:
    return await conn_or_pool.fetch(
        "SELECT connection_id, traversals FROM loop_counters WHERE run_id = $1",
        run_id,
    )


@dataclass(frozen=True)
class NewExecution:
    """One pass through one node, about to begin."""

    run_id: UUID
    node_id: UUID
    iteration: int
    #: The connections whose tokens this pass uses up. Recorded on *start*, not
    #: on finish: a node that died halfway would otherwise leave its token in
    #: place and arm itself again — an infinite loop in the costume of a retry.
    consumed: list[UUID]
    input_data: dict


async def start_execution(conn, new: NewExecution):
    """Record that a node has begun, before it does anything.

    Written first and not after: `in_flight` is read back from exactly these
    rows, and a node that ran without leaving a trace first could be handed out
    a second time by a concurrent advance. The consumed edges go in here too —
    they are consumed by *starting*, not by finishing, or a crash mid-node
    would leave the token to arm the same node again.
    """
    return await conn.fetchrow(
        "INSERT INTO node_executions "
        "(run_id, node_id, iteration, status, consumed_edges, input_data, started_at) "
        "VALUES ($1, $2, $3, 'running', $4::uuid[], $5::text::jsonb, now()) "
        "RETURNING id",
        new.run_id, new.node_id, new.iteration, new.consumed,
        json.dumps(new.input_data),
    )


async def complete_execution(conn, execution_id: UUID, *,
                             output: dict, model_used: str | None) -> None:
    """A pass that produced something.

    Two functions rather than one with a `status` parameter. Completing and
    failing take different data — an output and a model on one side, a message
    on the other — and a single function has to accept all of it and trust the
    caller to pass the right half. The status then becomes a flag that can be
    wrong, and a failed execution carrying an output looks like a successful one.

    `allow_nan=False` (CHY-327): Python writes `Infinity` and `NaN`, which are
    not JSON and which PostgreSQL refuses. The runner fails a node with such an
    output before it gets here (`execution.finite`); this is the line behind
    that check, and it raises in Python with the reason rather than in the
    database with a syntax error.
    """
    await conn.execute(
        "UPDATE node_executions SET status = 'complete', output_data = $2::text::jsonb, "
        "       model_used = $3, completed_at = now() "
        "WHERE id = $1",
        execution_id, json.dumps(output, allow_nan=False), model_used,
    )


async def fail_execution(conn, execution_id: UUID, error: str) -> None:
    await conn.execute(
        "UPDATE node_executions SET status = 'failed', error_message = $2, "
        "       completed_at = now() WHERE id = $1",
        execution_id, error,
    )


async def cancel_open_executions(conn, run_id: UUID, reason: str | None) -> list[str]:
    """Stop every node of the run that has not finished; returns their node_refs.

    Usually one — the gate the run waits at, or the node in flight — but a fork
    can have several branches running, and all of them stop with the run
    (CHY-200).
    """
    rows = await conn.fetch(
        "WITH stopped AS ("
        "    UPDATE node_executions SET status = 'cancelled', error_message = $2, "
        "           completed_at = now() "
        "    WHERE run_id = $1 AND status IN ('pending', 'running') "
        "    RETURNING node_id) "
        "SELECT n.node_ref FROM stopped s JOIN workflow_nodes n ON n.id = s.node_id "
        "ORDER BY n.node_ref",
        run_id, reason,
    )
    return [row["node_ref"] for row in rows]


async def record_traversals(conn, run_id: UUID, edge_ids: list[UUID]) -> None:
    """Count each edge one more time.

    ON CONFLICT rather than read-modify-write: two branches of a fork can reach
    the same edge in the same advance, and a read-then-write would lose one of
    them. The counter is what loop_limit is compared against, so losing one is
    an extra lap.
    """
    if not edge_ids:
        return
    await conn.executemany(
        "INSERT INTO loop_counters (run_id, connection_id, traversals) "
        "VALUES ($1, $2, 1) "
        "ON CONFLICT (run_id, connection_id) DO UPDATE "
        "SET traversals = loop_counters.traversals + 1",
        [(run_id, edge_id) for edge_id in edge_ids],
    )


async def set_run_status(conn, run_id: UUID, status: str, *,
                         result: dict | None = None, error: str | None = None):
    """Move the run, and stamp completed_at only when it is actually over.

    `awaiting_oversight` is not an end: a run that came back from a gate and
    finished later would otherwise carry the timestamp of the moment it
    stopped, which is the one thing a duration must not be measured from.
    """
    return await conn.fetchrow(
        "UPDATE workflow_runs SET status = $2, result = $3::text::jsonb, "
        "       error_message = $4, "
        "       completed_at = CASE WHEN $2 IN ('complete', 'failed', 'rejected', 'cancelled', "
        "                                      'expired') "
        "                           THEN now() ELSE completed_at END "
        "WHERE id = $1 "
        "RETURNING id, workflow_id, workflow_version, status, actor_id, input_data, "
        "          result, error_message, started_at, completed_at, created_at, "
        "          parent_run_id, parent_node_id",
        run_id, status, json.dumps(result) if result is not None else None, error,
    )


async def running_execution(conn, run_id: UUID):
    """The node this run is currently sitting on.

    At a gate there is exactly one — `runner.plan` stops the whole run at a
    review, so nothing else is in flight. Ordered and limited anyway: a query
    that assumes uniqueness and is wrong returns an arbitrary row, and an
    arbitrary row is the worst possible answer to "which decision is this".
    """
    return await conn.fetchrow(
        "SELECT id, node_id, iteration FROM node_executions "
        "WHERE run_id = $1 AND status = 'running' "
        "ORDER BY started_at DESC LIMIT 1",
        run_id,
    )


async def waiting_gates(conn, scope_ids: list[UUID], keep_days: list[int]) -> list:
    """Gates nobody has decided that are due: past their time limit, or past the
    content period of their workflow's scope since the run reached them (ADR-050).

    `scope_ids` and `keep_days` are the `run_content` periods, as for the purge.
    A scope that keeps without limit has no entry, and its gates expire only by
    their own time limit. Oldest first, so a backlog clears in the order it grew.
    """
    return await conn.fetch(
        "SELECT r.id AS run_id, e.id AS execution_id, e.node_id, n.node_ref, "
        "       n.review_timeout, n.on_timeout, e.started_at, "
        "       (p.keep_days IS NOT NULL "
        "        AND e.started_at < now() - make_interval(days => p.keep_days)) AS content_due, "
        "       (n.review_timeout IS NOT NULL "
        "        AND e.started_at + n.review_timeout < now()) AS timed_out "
        "FROM workflow_runs r "
        "JOIN node_executions e ON e.run_id = r.id AND e.status = 'running' "
        "JOIN workflow_nodes n ON n.id = e.node_id AND n.node_type = 'human_review' "
        "JOIN workflow_definitions d ON d.id = r.workflow_id "
        "LEFT JOIN unnest($1::uuid[], $2::int[]) AS p(scope_id, keep_days) "
        "  ON p.scope_id = d.scope_id "
        "WHERE r.status = 'awaiting_oversight' "
        "  AND ((p.keep_days IS NOT NULL "
        "        AND e.started_at < now() - make_interval(days => p.keep_days)) "
        "       OR (n.review_timeout IS NOT NULL AND e.started_at + n.review_timeout < now())) "
        "ORDER BY e.started_at",
        scope_ids, keep_days,
    )


async def stale_runs(conn, older_than: timedelta, scope_ids: list[UUID],
                     keep_days: list[int]) -> list:
    """Runs at `running` with no sign of life for longer than `older_than` (CHY-326).

    The last sign of life is the newest start or end of any of the run's
    executions, or the run's own start, whichever came last. GREATEST skips
    NULLs: a run that never started a node counts from when it started, one
    from before `started_at` existed from its creation. `still_stale` asks the
    same under the lock; the expression is written out in both, not assembled
    (see the module docstring), and a test holds the two to each other.

    `running` only: a run at a gate waits for a person and is ended by
    `waiting_gates`; one waiting for documents runs nothing and is the purge's
    (ADR-049). `scope_ids` and `keep_days` are the `run_content` periods, as for
    the purge: `content_due` says whether the period, counted from the last
    sign of life, has passed. Oldest first, as for the gates.
    """
    return await conn.fetch(
        "SELECT r.id AS run_id, s.last_seen, "
        "       (p.keep_days IS NOT NULL "
        "        AND s.last_seen < now() - make_interval(days => p.keep_days)) AS content_due "
        "FROM workflow_runs r "
        "CROSS JOIN LATERAL ("
        "    SELECT GREATEST(r.created_at, r.started_at, "
        "                    (SELECT max(GREATEST(e.started_at, e.completed_at)) "
        "                     FROM node_executions e WHERE e.run_id = r.id)) AS last_seen) s "
        "JOIN workflow_definitions d ON d.id = r.workflow_id "
        "LEFT JOIN unnest($2::uuid[], $3::int[]) AS p(scope_id, keep_days) "
        "  ON p.scope_id = d.scope_id "
        "WHERE r.status = 'running' AND s.last_seen < now() - $1::interval "
        "ORDER BY s.last_seen",
        older_than, scope_ids, keep_days,
    )


async def still_stale(conn, run_id: UUID, older_than: timedelta) -> bool:
    """Whether the run is still `running` without a sign of life — asked again
    under the run's lock, because a late process may have recorded since."""
    return await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM workflow_runs r WHERE r.id = $1 "
        "AND r.status = 'running' "
        "AND GREATEST(r.created_at, r.started_at, "
        "             (SELECT max(GREATEST(e.started_at, e.completed_at)) "
        "              FROM node_executions e WHERE e.run_id = r.id)) "
        "    < now() - $2::interval)",
        run_id, older_than,
    )


async def fail_open_executions(conn, run_id: UUID, message: str) -> list[str]:
    """End every execution of the run still in flight as `failed`; their node_refs.

    The counterpart of cancel_open_executions for a run nobody stopped: its
    process died (CHY-326). Usually one, several after a fork.
    """
    rows = await conn.fetch(
        "WITH ended AS ("
        "    UPDATE node_executions SET status = 'failed', error_message = $2, "
        "           completed_at = now() "
        "    WHERE run_id = $1 AND status IN ('pending', 'running') "
        "    RETURNING node_id) "
        "SELECT n.node_ref FROM ended s JOIN workflow_nodes n ON n.id = s.node_id "
        "ORDER BY n.node_ref",
        run_id, message,
    )
    return [row["node_ref"] for row in rows]


async def execution_running(conn, execution_id: UUID) -> bool:
    """Whether this execution is still `running` — nobody ended it meanwhile."""
    return await conn.fetchval(
        "SELECT status = 'running' FROM node_executions WHERE id = $1", execution_id,
    ) is True


async def expire_execution(conn, execution_id: UUID, message: str) -> None:
    """A gate nobody decided: `expired`, with why — never a decision (ADR-050)."""
    await conn.execute(
        "UPDATE node_executions SET status = 'expired', error_message = $2, "
        "       completed_at = now() WHERE id = $1",
        execution_id, message,
    )


async def review_role(conn, node_id: UUID) -> str | None:
    """Who the gate asks for: `approver`, `four_eyes`, or nothing set.

    Read at the decision, not carried in the graph. `graph.Node` holds what
    traversal needs, and who may release a gate is not a traversal question.
    """
    return await conn.fetchval(
        "SELECT review_role FROM workflow_nodes WHERE id = $1", node_id
    )


@dataclass(frozen=True)
class Signer:
    """Who signed, as they were at the vote — in GxP mode only (CHY-281, E6).

    Copied into the vote because the actors row holds today's username and
    role, and after an erasure (ADR-016) neither.
    """

    name: str
    username: str
    role: str


@dataclass(frozen=True)
class Reauthentication:
    """The sign-in a signature was given with, and the request it was made for
    (CHY-280). In GxP mode only, with the signer — migration 054 refuses a
    signature without it and any other vote with it.
    """

    signing_request_id: UUID
    #: auth_time; at or after the request (trigger of 054).
    at: datetime
    #: amr and acr as the identity provider said them, or None.
    methods: tuple[str, ...] | None
    context: str | None


@dataclass(frozen=True)
class Vote:
    """One person's decision at a gate, as `review_votes` keeps it.

    `area` is the area's id and name at a gate with areas (CHY-180), None at
    one without. `content_sha256` is the checksum of the gate's input the vote
    was cast on (CHY-282), `meaning` the gate's (CHY-281), and `signer` set
    exactly when the vote is an electronic signature, in GxP mode — the CHECK
    of migration 053 refuses a plain name on any other vote. `reauthentication`
    is set with `signer` and only with it (CHY-280, migration 054).
    """

    actor_id: UUID
    decision: str
    reason: str | None
    area: tuple[UUID, str] | None = None
    meaning: str | None = None
    content_sha256: str | None = None
    signer: Signer | None = None
    reauthentication: Reauthentication | None = None


#: The refusals of migration 054, by constraint name, and what each says about
#: the sign-in (kernel.signatures.SignInShortfall). The service checks the
#: others first; the database is the last wall. A second use of one sign-in
#: reaches only the database: checking it first would be a round trip and a race.
_SIGN_IN_REFUSALS: dict[str, str] = {
    "review_votes_one_signature_per_sign_in": signatures.SIGN_IN_USED,
    "review_votes_signed_as_requested": signatures.SIGNING_REQUEST_UNKNOWN,
    "review_votes_signed_in_after_request": signatures.SIGNED_IN_BEFORE_REQUEST,
    "review_votes_signed_before_expiry": signatures.SIGNING_REQUEST_EXPIRED,
}


async def record_vote(conn, execution_id: UUID, vote: Vote) -> None:
    """One person's decision at one gate execution (CHY-176, migration 027).

    The primary key refuses a second decision by the same person. Checking
    first would be a second round trip and a race; the constraint is the rule
    and this only translates it — the same call kernel/scopes.py makes for
    memberships.

    At a gate with areas, `area` is the area's id and name (CHY-180). Three
    more refusals of migration 043, translated the same way: a second vote for
    the area, and a vote without a current membership in it — the foreign key,
    or the trigger for a revoked one, which raises under the same name.
    """
    area_id, area_name = vote.area if vote.area is not None else (None, None)
    signer = vote.signer
    sign_in = vote.reauthentication
    try:
        await conn.execute(
            "INSERT INTO review_votes (execution_id, actor_id, decision, reason, area_id, "
            "                          meaning, content_sha256, is_electronic_signature, "
            "                          signer_name, signer_username, signer_role, "
            "                          signing_request_id, authenticated_at, "
            "                          authentication_methods, authentication_context) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)",
            execution_id, vote.actor_id, vote.decision, vote.reason, area_id,
            vote.meaning, vote.content_sha256, signer is not None,
            *((signer.name, signer.username, signer.role) if signer else (None, None, None)),
            *((sign_in.signing_request_id, sign_in.at,
               list(sign_in.methods) if sign_in.methods is not None else None, sign_in.context)
              if sign_in else (None, None, None, None)),
        )
    except (UniqueViolationError, ForeignKeyViolationError, CheckViolationError) as exc:
        # A sign-in that does not count (054) — by name, before the others,
        # because a second use of a sign-in is a unique violation too.
        if exc.constraint_name in _SIGN_IN_REFUSALS:
            raise FreshSignInRequired(_SIGN_IN_REFUSALS[exc.constraint_name]) from None
        if isinstance(exc, UniqueViolationError):
            if exc.constraint_name == "review_votes_one_per_area":
                raise AreaAlreadyVoted(area_name or "") from None
            raise ReviewerAlreadyDecided(vote.actor_id) from None
        if (isinstance(exc, ForeignKeyViolationError)
                and exc.constraint_name == "review_votes_area_membership"):
            raise NotInReviewArea(area_name) from None
        raise


async def open_signing_request(conn, execution_id: UUID, vote: Vote, lifetime: timedelta):
    """A person's request to sign one decision at one gate pass (CHY-280, 054).

    `vote` is the decision as it would be cast — whose, which, on which
    checksum — and the request is for exactly that. Both times from the
    database's clock, the one the decision is checked against later; the
    trigger of 054 sets the request's time whatever this sends. Returns the
    request with the gate's ref.
    """
    return await conn.fetchrow(
        "WITH r AS ("
        "  INSERT INTO signing_requests (execution_id, actor_id, decision, content_sha256, "
        "                                expires_at) "
        "  VALUES ($1, $2, $3, $4, clock_timestamp() + make_interval(secs => $5)) "
        "  RETURNING id, execution_id, requested_at, expires_at) "
        "SELECT r.id, r.requested_at, r.expires_at, n.node_ref "
        "FROM r JOIN node_executions e ON e.id = r.execution_id "
        "JOIN workflow_nodes n ON n.id = e.node_id",
        execution_id, vote.actor_id, vote.decision, vote.content_sha256,
        lifetime.total_seconds(),
    )


async def signing_request(conn, request_id: UUID):
    """A signing request as the decision checks it, with the database's time now.

    Read in the decision's own context: a request on a gate pass the person
    does not see is not found, like the run. `now` comes from the same clock
    as the request's times, so the expiry is one clock's comparison.
    """
    return await conn.fetchrow(
        "SELECT id, execution_id, actor_id, decision, content_sha256, requested_at, "
        "       expires_at, clock_timestamp() AS now "
        "FROM signing_requests WHERE id = $1",
        request_id,
    )


async def gate_to_sign(conn, execution_id: UUID):
    """What a vote at this gate pass is cast on: the input the run stored when
    it reached the gate, and the meaning the gate fixes (CHY-281, CHY-282) —
    with the gate's ref, for a refusal that has to name it.

    Read in the vote's transaction, after the run's lock, so the checksum is of
    the input as it stands when the vote is written.
    """
    return await conn.fetchrow(
        "SELECT e.input_data, n.signature_meaning, n.node_ref "
        "FROM node_executions e JOIN workflow_nodes n ON n.id = e.node_id "
        "WHERE e.id = $1",
        execution_id,
    )


async def gate_signatures(conn_or_pool, run_id: UUID) -> list:
    """Every vote at every gate pass of a run, with the input it was cast on as
    that input is now (CHY-281, CHY-282) — and for a signature, the sign-in it
    was given with and when its request was made (CHY-280).

    The input and whether the run's content was purged come along, so whoever
    reads a signature can say whether it still holds (kernel/signatures.py):
    a reading that only showed the stored checksum would show a signature of a
    changed input as if nothing had happened. The area by its name, as the
    competence order calls it.
    """
    return await conn_or_pool.fetch(
        "SELECT v.execution_id, v.actor_id, v.decision, v.reason, a.name AS area, "
        "       v.cast_at, v.meaning, v.is_electronic_signature, v.signer_name, "
        "       v.signer_username, v.signer_role, v.content_sha256, "
        "       v.signing_request_id, s.requested_at AS signing_requested_at, "
        "       v.authenticated_at, v.authentication_methods, v.authentication_context, "
        "       e.input_data, r.content_purged_at IS NOT NULL AS content_purged "
        "FROM review_votes v "
        "JOIN node_executions e ON e.id = v.execution_id "
        "JOIN workflow_runs r ON r.id = e.run_id "
        "LEFT JOIN review_areas a ON a.id = v.area_id "
        "LEFT JOIN signing_requests s ON s.id = v.signing_request_id "
        "WHERE e.run_id = $1 ORDER BY v.cast_at, v.actor_id",
        run_id,
    )


async def area_votes(conn, execution_id: UUID) -> dict[UUID, str]:
    """The decision cast for each area at this gate execution (CHY-180)."""
    rows = await conn.fetch(
        "SELECT area_id, decision FROM review_votes "
        "WHERE execution_id = $1 AND area_id IS NOT NULL",
        execution_id,
    )
    return {row["area_id"]: row["decision"] for row in rows}


async def set_review_level(conn, execution_id: UUID, level: str) -> None:
    """The level that applies at this gate execution, fixed when the run reached
    it (CHY-223, migration 044)."""
    await conn.execute(
        "UPDATE node_executions SET review_level = $2 WHERE id = $1", execution_id, level)


async def review_level(conn, execution_id: UUID) -> str | None:
    """The level fixed when the run reached this gate; None before migration 044."""
    return await conn.fetchval(
        "SELECT review_level FROM node_executions WHERE id = $1", execution_id)


async def data_class(conn, scope_id: UUID) -> str:
    """The effective data class of a workflow's scope (ADR-041), from the kernel.

    Here rather than called from the service directly, so a test double of this
    module answers it with the rest of the database.
    """
    return scopes.effective_privacy_level(await scopes.ancestor_chain(conn, scope_id))


async def gxp_mode(conn, scope_id: UUID) -> bool:
    """Whether a scope is in GxP mode right now (CHY-279), from the kernel.

    On the connection of the decision, so a switch set while a run waited
    applies to it (E5). Here for the reason `data_class` is: a test double of
    this module answers it with the rest of the database.
    """
    return await gxp_mode_of(conn, scope_id)


async def review_sample_rate(conn, node_id: UUID):
    """The share of passes a sample gate draws for review; None elsewhere (CHY-223)."""
    return await conn.fetchval(
        "SELECT review_sample_rate FROM workflow_nodes WHERE id = $1", node_id)


async def insert_sample(conn, execution_id: UUID, run_id: UUID) -> None:
    """A pass of a sample gate drawn into the review queue (CHY-223)."""
    await conn.execute(
        "INSERT INTO review_samples (execution_id, run_id) VALUES ($1, $2)",
        execution_id, run_id)


async def samples(conn, *, open_only: bool) -> list:
    """The review queue as the caller may see it — RLS decides (CHY-92) — oldest first.

    Both sources in one list (CHY-269): the passes of sample gates and the
    direct calls drawn. Each row carries what its source has and NULL for the
    rest, so one shape serves both.
    """
    return await conn.fetch(
        "SELECT s.execution_id AS sample_id, 'workflow' AS source, d.scope_id, "
        "       s.drawn_at, s.verdict, s.reviewed_by, s.reviewed_at, "
        "       s.run_id, n.node_ref, NULL::text AS task_type, NULL::text AS model_used "
        "FROM review_samples s "
        "JOIN node_executions e ON e.id = s.execution_id "
        "JOIN workflow_nodes n ON n.id = e.node_id "
        "JOIN workflow_runs r ON r.id = s.run_id "
        "JOIN workflow_definitions d ON d.id = r.workflow_id "
        "WHERE NOT $1::bool OR s.verdict IS NULL "
        "UNION ALL "
        "SELECT c.id, 'direct_call', c.scope_id, "
        "       c.drawn_at, c.verdict, c.reviewed_by, c.reviewed_at, "
        "       NULL::uuid, NULL::text, c.task_type, c.model_used "
        "FROM direct_call_samples c "
        "WHERE NOT $1::bool OR c.verdict IS NULL "
        "ORDER BY drawn_at",
        open_only,
    )


async def workflow_sample(conn, execution_id: UUID):
    """A drawn pass, or None if there is none the caller sees."""
    return await conn.fetchrow(
        "SELECT s.execution_id AS sample_id, 'workflow' AS source, d.scope_id, "
        "       s.drawn_at, s.verdict, s.reviewed_by, s.reviewed_at, s.run_id, n.node_ref "
        "FROM review_samples s "
        "JOIN node_executions e ON e.id = s.execution_id "
        "JOIN workflow_nodes n ON n.id = e.node_id "
        "JOIN workflow_runs r ON r.id = s.run_id "
        "JOIN workflow_definitions d ON d.id = r.workflow_id "
        "WHERE s.execution_id = $1",
        execution_id,
    )


async def lock_workflow_sample(conn, execution_id: UUID):
    """A drawn pass, locked for its verdict; None if there is none the caller sees."""
    return await conn.fetchrow(
        "SELECT s.execution_id AS sample_id, 'workflow' AS source, d.scope_id, "
        "       s.drawn_at, s.verdict, s.reviewed_by, s.reviewed_at, s.run_id, n.node_ref "
        "FROM review_samples s "
        "JOIN node_executions e ON e.id = s.execution_id "
        "JOIN workflow_nodes n ON n.id = e.node_id "
        "JOIN workflow_runs r ON r.id = s.run_id "
        "JOIN workflow_definitions d ON d.id = r.workflow_id "
        "WHERE s.execution_id = $1 FOR UPDATE OF s",
        execution_id,
    )


async def record_verdict(conn, execution_id: UUID, verdict: str,
                         reason: str | None, reviewer_id: UUID):
    """The verdict on a drawn pass, once (CHY-223)."""
    return await conn.fetchrow(
        "UPDATE review_samples SET verdict = $2, reason = $3, reviewed_by = $4, "
        "       reviewed_at = clock_timestamp() "
        "WHERE execution_id = $1 AND verdict IS NULL "
        "RETURNING execution_id AS sample_id, drawn_at, verdict, reviewed_by, reviewed_at",
        execution_id, verdict, reason, reviewer_id,
    )


# ── direct calls drawn for review (CHY-269, ADR-050) ──────────────────────────

async def insert_direct_sample(conn, sample_id: UUID, call, sample_rate) -> None:
    """A direct call drawn into the review queue, with placeholders only.

    `call` is a service.DirectCall: what the call keeps, as one value rather
    than seven arguments that could be passed in the wrong order.
    """
    await conn.execute(
        "INSERT INTO direct_call_samples (id, scope_id, called_by, sample_rate, task_type, "
        "                                 model_used, block_versions, prompt, answer) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
        sample_id, call.scope_id, call.called_by, sample_rate, call.task_type,
        call.model_used, dict(call.block_versions), call.prompt, call.answer,
    )


async def direct_sample_visible(conn, sample_id: UUID) -> bool:
    """Whether the drawn direct call exists for whoever `conn` acts for (CHY-269)."""
    return await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM direct_call_samples WHERE id = $1)", sample_id)


async def direct_sample(conn, sample_id: UUID):
    """A drawn direct call with its content, or None if there is none the caller sees."""
    return await conn.fetchrow(
        "SELECT id AS sample_id, 'direct_call' AS source, scope_id, drawn_at, verdict, "
        "       reviewed_by, reviewed_at, task_type, model_used, prompt, answer, "
        "       block_versions, content_purged_at "
        "FROM direct_call_samples WHERE id = $1",
        sample_id,
    )


async def lock_direct_sample(conn, sample_id: UUID):
    """A drawn direct call, locked for its verdict; None if there is none the caller sees."""
    return await conn.fetchrow(
        "SELECT id AS sample_id, 'direct_call' AS source, scope_id, drawn_at, verdict, "
        "       reviewed_by, reviewed_at, task_type, model_used, content_purged_at, called_by "
        "FROM direct_call_samples WHERE id = $1 FOR UPDATE",
        sample_id,
    )


async def record_direct_verdict(conn, sample_id: UUID, verdict: str,
                                reason: str | None, reviewer_id: UUID):
    """The verdict on a drawn direct call, once (CHY-269)."""
    return await conn.fetchrow(
        "UPDATE direct_call_samples SET verdict = $2, reason = $3, reviewed_by = $4, "
        "       reviewed_at = clock_timestamp() "
        "WHERE id = $1 AND verdict IS NULL "
        "RETURNING id AS sample_id, drawn_at, verdict, reviewed_by, reviewed_at",
        sample_id, verdict, reason, reviewer_id,
    )


async def review_areas(conn, node_id: UUID) -> list[str] | None:
    """The areas a gate asks for, by name — or None for a gate without (CHY-180).

    Read at the decision, like `review_role`: who may release a gate is not a
    traversal question.
    """
    return await conn.fetchval(
        "SELECT review_areas FROM workflow_nodes WHERE id = $1", node_id
    )


async def approvals(conn, execution_id: UUID) -> int:
    """How many different people have approved this gate execution."""
    return await conn.fetchval(
        "SELECT count(*) FROM review_votes "
        "WHERE execution_id = $1 AND decision = 'approved'",
        execution_id,
    )


async def node_details(conn, workflow_id: UUID) -> list:
    """Per-node configuration, context requirements, task type and input mapping.

    Loaded separately from the graph on purpose. `graph.Node` carries what
    traversal needs — id, ref, type, join policy — and nothing else. Putting a
    node's configuration there would let a future routing rule quietly start
    depending on it, and routing belongs to the state machine, which must stay
    testable without any of this.
    """
    return await conn.fetch(
        "SELECT id, config, context_requirements, task_type, output_schema, "
        "       function, function_version, document_name, document_max_bytes, "
        "       document_max_pages, input_mapping, review_role, review_timeout, on_timeout, "
        "       review_areas, review_sample_rate, signature_meaning "
        "FROM workflow_nodes WHERE workflow_id = $1",
        workflow_id,
    )


async def predecessor_outputs(conn, run_id: UUID, node_ids: list[UUID]) -> list:
    """The latest completed output of each named node in this run.

    `DISTINCT ON (node_id)` with the ordering below picks the **most recent
    pass**, which is what a node inside a loop needs: on iteration three it
    reads what its predecessor produced on iteration three, not on the first.
    Reading "the" output of a node is only unambiguous outside a loop, and the
    runner exists to support loops.

    Only `complete`. A failed pass has no output worth passing on, and a
    running one has none yet — either would hand a node the leftovers of the
    previous iteration while looking exactly like a fresh value.
    """
    return await conn.fetch(
        "SELECT DISTINCT ON (node_id) node_id, output_data "
        "FROM node_executions "
        "WHERE run_id = $1 AND node_id = ANY($2::uuid[]) AND status = 'complete' "
        "ORDER BY node_id, iteration DESC, completed_at DESC",
        run_id, node_ids,
    )


# ── retention (CHY-17, ADR-046) ───────────────────────────────────────────────

_CLEAR_NODE_EXECUTIONS = (
    "UPDATE node_executions SET input_data = NULL, output_data = NULL, error_message = NULL "
    "WHERE run_id = ANY($1::uuid[])"
)
_CLEAR_REVIEW_VOTES = (
    "UPDATE review_votes SET reason = NULL "
    "WHERE execution_id IN (SELECT id FROM node_executions WHERE run_id = ANY($1::uuid[]))"
)
_CLEAR_REVIEW_SAMPLES = (
    "UPDATE review_samples SET reason = NULL WHERE run_id = ANY($1::uuid[])"
)
_CLEAR_PII_MAPPINGS = (
    "UPDATE pii_mappings SET nonce = NULL, ciphertext = NULL "
    "WHERE run_id = ANY($1::uuid[])"
)
_CLEAR_WORKFLOW_RUNS = (
    "UPDATE workflow_runs SET input_data = '{}'::jsonb, result = NULL, error_message = NULL, "
    "content_purged_at = now() WHERE id = ANY($1::uuid[])"
)
_CLEAR_WORKFLOW_RUN_DOCUMENTS = (
    "UPDATE workflow_run_documents SET text = NULL WHERE run_id = ANY($1::uuid[])"
)
_CLEAR_DIRECT_CALL_SAMPLES = (
    "UPDATE direct_call_samples SET prompt = NULL, answer = NULL, reason = NULL, "
    "content_purged_at = now() WHERE id = ANY($1::uuid[])"
)

#: Runs the periods apply to: the finished ones, and those waiting for
#: documents. A run that waits for documents does no work — no node runs — and
#: one whose documents never come would otherwise keep its input and what did
#: arrive for good (ADR-049, decided 08.11.2026). It counts from its creation.
#: A running run, or one waiting at a gate, is not touched here: its content is
#: the work in progress, or what a reviewer has to read (CHY-254). Neither stays
#: for good — `waiting_gates` finds the gate nobody decides, `stale_runs` the run
#: whose process died (CHY-326); both end as runs the periods apply to.
_RETAINED_RUN_STATES: list[str] = [
    "complete", "failed", "rejected", "cancelled", "expired", "awaiting_documents",
]


async def runs_past_period(conn, scope_ids: list[UUID], keep_days: list[int], *,
                           only_uncleared: bool) -> list[UUID]:
    """Runs the periods apply to whose period, in their workflow's scope, has passed.

    `scope_ids` and `keep_days` are parallel arrays — one period per scope, as
    kernel.retention.Periods.finite gives them. A run that never completed
    counts from its creation, so a run that failed before starting expires too,
    and so does one that waited for documents that never came.

    The rows are locked until the purge commits. A document arriving for a
    waiting run at that moment then waits for the purge, finds the run cleared,
    and is refused — instead of starting a run whose input is being cleared.
    """
    rows = await conn.fetch(
        "SELECT r.id FROM workflow_runs r "
        "JOIN workflow_definitions d ON d.id = r.workflow_id "
        "JOIN unnest($1::uuid[], $2::int[]) AS p(scope_id, keep_days) "
        "  ON p.scope_id = d.scope_id "
        "WHERE r.status = ANY($3::text[]) "
        "  AND COALESCE(r.completed_at, r.created_at) "
        "      < now() - make_interval(days => p.keep_days) "
        "  AND (NOT $4::bool OR r.content_purged_at IS NULL) "
        "FOR UPDATE OF r",
        scope_ids, keep_days, _RETAINED_RUN_STATES, only_uncleared,
    )
    return [row["id"] for row in rows]


async def clear_run_content(conn, run_ids: list[UUID]) -> None:
    """Clear what went into these runs and came out; their trace stays.

    The statements are below, static. What they clear is decided by the
    inventory (kernel/retention.py): tests/test_retention_purge.py holds each
    SET clause to kernel.retention.clear_assignments, so a column added there
    fails a test until it is cleared here too. Assembling the clause at run
    time would say the same, and S608 would count it as an assembled query.
    """
    await conn.execute(_CLEAR_NODE_EXECUTIONS, run_ids)
    await conn.execute(_CLEAR_REVIEW_VOTES, run_ids)
    await conn.execute(_CLEAR_REVIEW_SAMPLES, run_ids)
    await conn.execute(_CLEAR_PII_MAPPINGS, run_ids)
    await conn.execute(_CLEAR_WORKFLOW_RUN_DOCUMENTS, run_ids)
    await conn.execute(_CLEAR_WORKFLOW_RUNS, run_ids)


async def delete_runs(conn, run_ids: list[UUID]) -> tuple[list[UUID], int]:
    """Delete runs leaf first. Returns the ids that went and how many are held.

    A run that started a sub-workflow is the parent of that run's row, and the
    sub-run may live in a scope that keeps longer. It is not deleted out from
    under it: the parent waits, counted as held, until its last sub-run has
    gone. Node executions, loop counters, the mapping and the documents go
    with their run (ON DELETE CASCADE); votes refer to executions without a
    cascade, deliberately (migration 027), so they are deleted here first, by
    name. Signing requests go with their gate pass (054) — after the votes,
    which hold the used ones.
    """
    remaining = set(run_ids)
    deleted: list[UUID] = []
    while remaining:
        leaves = [row["id"] for row in await conn.fetch(
            "SELECT r.id FROM workflow_runs r WHERE r.id = ANY($1::uuid[]) "
            "AND NOT EXISTS (SELECT 1 FROM workflow_runs c WHERE c.parent_run_id = r.id)",
            list(remaining))]
        if not leaves:
            break
        await conn.execute(
            "DELETE FROM review_votes WHERE execution_id IN "
            "(SELECT id FROM node_executions WHERE run_id = ANY($1::uuid[]))", leaves)
        await conn.execute("DELETE FROM review_samples WHERE run_id = ANY($1::uuid[])", leaves)
        await conn.execute("DELETE FROM workflow_runs WHERE id = ANY($1::uuid[])", leaves)
        deleted.extend(leaves)
        remaining -= set(leaves)
    return deleted, len(remaining)


async def direct_samples_past_period(conn, scope_ids: list[UUID], keep_days: list[int], *,
                                     only_uncleared: bool) -> list[UUID]:
    """Drawn direct calls whose period, in their scope, has passed since they were drawn.

    Parallel arrays as for runs_past_period. A sample does not wait for its
    verdict: the period applies whether anyone judged it or not, as it does to
    a finished run whose sample nobody looked at.
    """
    rows = await conn.fetch(
        "SELECT c.id FROM direct_call_samples c "
        "JOIN unnest($1::uuid[], $2::int[]) AS p(scope_id, keep_days) "
        "  ON p.scope_id = c.scope_id "
        "WHERE c.drawn_at < now() - make_interval(days => p.keep_days) "
        "  AND (NOT $3::bool OR c.content_purged_at IS NULL) "
        "FOR UPDATE OF c",
        scope_ids, keep_days, only_uncleared,
    )
    return [row["id"] for row in rows]


async def clear_direct_samples(conn, sample_ids: list[UUID]) -> None:
    """Clear what the model was asked and answered, and the reason; the verdict stays."""
    await conn.execute(_CLEAR_DIRECT_CALL_SAMPLES, sample_ids)


async def delete_direct_samples(conn, sample_ids: list[UUID]) -> None:
    """Delete drawn direct calls whose trace period has passed."""
    await conn.execute("DELETE FROM direct_call_samples WHERE id = ANY($1::uuid[])", sample_ids)


async def workflow_scopes(conn) -> dict[UUID, UUID]:
    """Each workflow's scope — for contexts that hold rows per workflow."""
    return {row["id"]: row["scope_id"]
            for row in await conn.fetch("SELECT id, scope_id FROM workflow_definitions")}


# ── finding runs (CHY-286) ────────────────────────────────────────────────────

async def workflow_labels(conn_or_pool, workflow_ids: list[UUID]) -> dict[UUID, str]:
    """`name vN` per workflow id — how an audit entry about a workflow names it."""
    rows = await conn_or_pool.fetch(
        "SELECT id, name, version FROM workflow_definitions WHERE id = ANY($1::uuid[])",
        workflow_ids)
    return {row["id"]: f"{row['name']} v{row['version']}" for row in rows}


async def run_position(conn, run_id: UUID):
    """(created_at, id) of a run the caller sees — row security decides — or None."""
    return await conn.fetchrow("SELECT created_at, id FROM workflow_runs WHERE id = $1", run_id)


async def runs(conn, filters, *, position, limit: int) -> list:
    """A page of runs, newest first, as row security shows them to `conn`'s actor.

    Without content: no input, result or error text — a list is for finding a
    run, and its content is read on the run itself, where it is one request
    and one decision to read it. `filters` is a schema.RunFilter; `position`
    is (created_at, id) of the run the page continues after.

    The WHERE clause is assembled, which S608 counts. Every value is a bound
    parameter; what the f-strings put in are placeholder numbers and column
    names written here (compare contexts/repository/store.py, count_and_page).
    """
    clauses: list[str] = []
    params: list = []

    def bind(value) -> str:
        params.append(value)
        return f"${len(params)}"

    if filters.statuses:
        clauses.append(f"r.status = ANY({bind(list(filters.statuses))}::text[])")
    if filters.workflow_id is not None:
        clauses.append(f"r.workflow_id = {bind(filters.workflow_id)}")
    if filters.started_by is not None:
        clauses.append(f"r.actor_id = {bind(filters.started_by)}")
    if filters.since is not None:
        clauses.append(f"r.created_at >= {bind(filters.since)}")
    if filters.until is not None:
        clauses.append(f"r.created_at < {bind(filters.until)}")
    if position is not None:
        clauses.append(
            f"(r.created_at, r.id) < ({bind(position['created_at'])}::timestamptz, "
            f"{bind(position['id'])}::uuid)")
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    return await conn.fetch(
        "SELECT r.id, r.workflow_id, w.name AS workflow_name, r.workflow_version, r.status, "
        "       r.actor_id, r.created_at, r.started_at, r.completed_at, r.parent_run_id, "
        "       r.content_purged_at "
        "FROM workflow_runs r JOIN workflow_definitions w ON w.id = r.workflow_id "
        f"{where}ORDER BY r.created_at DESC, r.id DESC LIMIT {bind(limit)}",
        *params,
    )


# ── CHY-290: the record of a finished run, as it is sealed ────────────────────
#
# Every column contexts/orchestration/seal.py seals, read with jsonb as text: the
# checksum is taken of what PostgreSQL writes, so it is the same on a connection
# with the application's JSON codec (the API, the engine) and one without. A
# column seal.py names and these statements do not read fails the first seal in
# tests/integration/test_run_seal_db.py with a KeyError.

_RECORD_RUN = (
    "SELECT id, workflow_id, workflow_version, status, actor_id, started_at, completed_at, "
    "       created_at, parent_run_id, parent_node_id, content_purged_at, "
    "       input_data::text AS input_data, result::text AS result, error_message "
    "FROM workflow_runs WHERE id = $1"
)
_RECORD_NODES = (
    "SELECT id, node_id, iteration, status, model_used, started_at, completed_at, "
    "       consumed_edges, review_level, input_data::text AS input_data, "
    "       output_data::text AS output_data, error_message "
    "FROM node_executions WHERE run_id = $1"
)
_RECORD_VOTES = (
    "SELECT v.execution_id, v.actor_id, v.decision, v.cast_at, v.area_id, v.reason, "
    "       v.meaning, v.content_sha256, v.is_electronic_signature, v.signer_name, "
    "       v.signer_username, v.signer_role, v.authenticated_at, "
    "       v.authentication_methods, v.authentication_context, v.signing_request_id "
    "FROM review_votes v JOIN node_executions e ON e.id = v.execution_id "
    "WHERE e.run_id = $1"
)
_RECORD_SIGNING_REQUESTS = (
    "SELECT r.id, r.execution_id, r.actor_id, r.decision, r.content_sha256, "
    "       r.requested_at, r.expires_at "
    "FROM signing_requests r JOIN node_executions e ON e.id = r.execution_id "
    "WHERE e.run_id = $1"
)
_RECORD_DOCUMENTS = (
    "SELECT name, media_type, bytes, pages, characters, findings::text AS findings, "
    "       received_at, text "
    "FROM workflow_run_documents WHERE run_id = $1"
)
_RECORD_LOOPS = "SELECT connection_id, traversals FROM loop_counters WHERE run_id = $1"

_FINISHED_RUNS = (
    "SELECT id FROM workflow_runs "
    "WHERE status IN ('complete', 'failed', 'rejected', 'cancelled', 'expired') ORDER BY id"
)


async def run_record(conn, run_id: UUID) -> dict[str, list] | None:
    """A run's record, table by table, as contexts/orchestration/seal.py seals it.

    None if the run's row is gone. Read on the caller's connection: at the end,
    inside the transaction that ended the run; in `cc verify`, inside its
    snapshot. Row security applies — the caller sees the run, or nothing.
    """
    run = await conn.fetchrow(_RECORD_RUN, run_id)
    if run is None:
        return None
    return {
        "workflow_runs": [dict(run)],
        "node_executions": [dict(r) for r in await conn.fetch(_RECORD_NODES, run_id)],
        "review_votes": [dict(r) for r in await conn.fetch(_RECORD_VOTES, run_id)],
        "signing_requests": [dict(r) for r in await conn.fetch(_RECORD_SIGNING_REQUESTS, run_id)],
        "workflow_run_documents": [dict(r) for r in await conn.fetch(_RECORD_DOCUMENTS, run_id)],
        "loop_counters": [dict(r) for r in await conn.fetch(_RECORD_LOOPS, run_id)],
    }


async def finished_run_ids(conn) -> AsyncIterator[UUID]:
    """Every run that has ended, streamed in the caller's transaction.

    For `cc verify`: a finished run without a seal ended before migration 055.
    """
    async for row in conn.cursor(_FINISHED_RUNS, prefetch=2000):
        yield row["id"]
