"""
tests/integration/test_workflow_versions_db.py

Versions of a workflow against a real PostgreSQL (CHY-291, migration 052).

What no pool double can show: that the copy carries every column the table
has, that the triggers freeze a released graph against the owner of the tables,
that one activation retires the version before it inside one transaction, and
that the digest in the audit entry is the digest of the rows.

The workflow is built through the service — create, nodes, edges, release — so
each step passes the guards the way a client's would. `four_eyes` at the gate
because the scope is unclassified and counts as critical; `limited` so the
release needs no six-month periods (CHY-266).
"""
from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import asyncpg
import pytest

from contexts.orchestration import definition
from contexts.orchestration import service as orchestration
from contexts.orchestration import store
from contexts.orchestration.errors import (
    NodeNotFound,
    NodeNotStorable,
    WorkflowInvalid,
    WorkflowNotEditable,
    WorkflowVersionInProgress,
    WorkflowVersionRetired,
    WorkflowVersionSourceIsDraft,
)
from contexts.orchestration.schema import (
    ConnectionCreate,
    NodeCreate,
    NodeUpdate,
    WorkflowCreate,
    WorkflowStatusPut,
    WorkflowVersionCreate,
)
from kernel.errors import ReasonCarriesIdentifiers
from tests.integration._callers import caller

pytestmark = pytest.mark.integration

LIMITS = orchestration.DocumentLimits(max_bytes=10 * 1024 * 1024, max_pages=200)
FROZEN = asyncpg.exceptions.IntegrityConstraintViolationError
#: How long a writer must stay blocked to count as waiting for a lock.
BLOCKED_FOR = 0.3


async def _draft(pool, scope: UUID) -> UUID:
    """compose → draft → review, every node with something in its optional columns."""
    workflow = await orchestration.create_workflow(
        pool, caller("contributor"),
        WorkflowCreate(scope_id=scope, name="it", description="Antwort entwerfen",
                       risk_class="limited"))
    for body in (
        NodeCreate(node_ref="compose", node_type="context_compose", name="Kontext",
                   context_requirements={"block_types": ["system_prompt"], "tags": ["it"]}),
        NodeCreate(node_ref="draft", node_type="llm_call", task_type="draft_reply",
                   description="Der Entwurf", config={"prompt": "Antworte knapp."},
                   input_mapping={"system": "compose.prompt"},
                   output_schema={"type": "object", "properties": {"text": {"type": "string"}}}),
        NodeCreate(node_ref="review", node_type="human_review", review_role="four_eyes",
                   review_timeout="PT2H", on_timeout="reject", join_policy="wait_all"),
    ):
        await orchestration.add_node(pool, caller("contributor"), workflow.id, body)
    await orchestration.add_connection(pool, caller("contributor"), workflow.id, ConnectionCreate(
        source_node_ref="compose", target_node_ref="draft", label="weiter"))
    await orchestration.add_connection(pool, caller("contributor"), workflow.id, ConnectionCreate(
        source_node_ref="draft", target_node_ref="review",
        condition={"field": "content", "op": "exists"}))
    return workflow.id


async def _release(pool, workflow_id: UUID):
    return await orchestration.set_workflow_status(
        pool, caller("reviewer"), workflow_id, WorkflowStatusPut(status="active"), limits=LIMITS)


async def _released(pool, scope: UUID) -> UUID:
    workflow_id = await _draft(pool, scope)
    await _release(pool, workflow_id)
    return workflow_id


async def _new_version(pool, source: UUID, reason: str | None = None):
    return await orchestration.create_version(
        pool, caller("contributor"), source, WorkflowVersionCreate(reason=reason))


async def _nodes_by_ref(pool, workflow_id: UUID) -> dict[str, dict]:
    return {row["node_ref"]: definition.node_content(row)
            for row in await store.nodes(pool, workflow_id)}


async def _edges_by_refs(pool, workflow_id: UUID) -> dict[tuple[str, str], dict]:
    refs = {row["id"]: row["node_ref"] for row in await store.nodes(pool, workflow_id)}
    return {(refs[row["source_node_id"]], refs[row["target_node_id"]]):
            {k: v for k, v in dict(row).items()
             if k not in ("id", "workflow_id", "source_node_id", "target_node_id")}
            for row in await store.connections(pool, workflow_id)}


async def _audit(pool, action: str, target: UUID) -> list[dict]:
    rows = await pool.fetch(
        "SELECT payload FROM audit_log WHERE action = $1 AND target_ref = $2 ORDER BY created_at",
        action, f"workflow:{target}")
    return [store.row_to_dict({"config": r["payload"]})["config"] for r in rows]


async def _digest_of(pool, workflow_id: UUID) -> str:
    return definition.definition_digest(definition.canonical_definition(
        await store.workflow(pool, workflow_id),
        await store.nodes(pool, workflow_id),
        await store.connections(pool, workflow_id)))


# ── the copy ──────────────────────────────────────────────────────────────────

async def test_a_new_version_copies_the_definition_and_the_whole_graph(pool, scope):
    v1 = await _released(pool, scope)
    v2 = await _new_version(pool, v1, reason="anderer Prompt")

    assert (v2.version, v2.status, v2.lineage_id) == (2, "draft", v1)
    assert v2.id != v1
    first = await store.workflow(pool, v1)
    assert (v2.name, v2.description, v2.scope_id, v2.risk_class) == (
        first["name"], first["description"], first["scope_id"], first["risk_class"])

    assert await _nodes_by_ref(pool, v2.id) == await _nodes_by_ref(pool, v1)
    assert await _edges_by_refs(pool, v2.id) == await _edges_by_refs(pool, v1)
    assert {n.node_ref for n in v2.nodes} == {"compose", "draft", "review"}
    assert len(v2.connections) == 2
    assert {n.id for n in v2.nodes}.isdisjoint({r["id"] for r in await store.nodes(pool, v1)})

    assert await _audit(pool, "workflow.version_created", v2.id) == [{
        "lineage_id": str(v1), "from_workflow_id": str(v1), "from_version": 1,
        "to_version": 2, "nodes": 3, "connections": 2, "reason": "anderer Prompt"}]
    assert await _digest_of(pool, v2.id) == await _digest_of(pool, v1)


async def test_the_copy_names_every_column_of_the_table(pool):
    """The guard this file exists for: a column a later migration adds to
    workflow_nodes and nobody adds to the copy would be missing, silently, from
    every new version. Here it fails a test instead."""
    async def columns(table: str) -> set[str]:
        return {r["column_name"] for r in await pool.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = $1", table)}

    assert set(store.copied_node_columns()) | {"id", "workflow_id"} == await columns("workflow_nodes")
    assert set(store.copied_connection_columns()) | {
        "id", "workflow_id", "source_node_id", "target_node_id",
    } == await columns("workflow_connections")
    assert store.copied_node_columns() == store.selected_node_columns()


async def test_a_direct_insert_gets_its_own_line(pool, scope):
    """The fixtures of this suite insert definitions without a lineage_id, as
    every installation's rows were before 052: each is its own line."""
    workflow = await pool.fetchrow(
        "INSERT INTO workflow_definitions (scope_id, name) VALUES ($1, 'it') "
        "RETURNING id, lineage_id, version", scope)
    assert workflow["lineage_id"] == workflow["id"]
    assert workflow["version"] == 1


async def test_a_reason_that_looks_like_personal_data_is_refused_and_nothing_is_written(pool, scope):
    """The same wall as for the withdrawal of a GxP request (CHY-279): the
    reason is read before the line is locked, and the line stays as it was."""
    v1 = await _released(pool, scope)
    with pytest.raises(ReasonCarriesIdentifiers) as refused:
        await _new_version(pool, v1, reason="Rückfragen an erika@example.de")
    assert "what looks like an e-mail address" in str(refused.value)
    assert [row["version"] for row in await store.lineage(pool, v1)] == [1]
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action = 'workflow.version_created' "
        "AND payload->>'lineage_id' = $1", str(v1)) == 0


# ── one line, one draft, no copy of a draft ───────────────────────────────────

async def test_a_draft_is_edited_not_copied_and_a_line_has_one_draft(pool, owner_pool, scope):
    draft = await _draft(pool, scope)
    with pytest.raises(WorkflowVersionSourceIsDraft):
        await _new_version(pool, draft)

    v1 = await _released(pool, scope)
    v2 = await _new_version(pool, v1)
    with pytest.raises(WorkflowVersionInProgress) as refused:
        await _new_version(pool, v1)
    assert (refused.value.version, refused.value.workflow_id) == (2, v2.id)

    # The last wall, for a row that does not pass through the service.
    with pytest.raises(asyncpg.exceptions.UniqueViolationError, match="one_draft_per_lineage"):
        await owner_pool.execute(
            "INSERT INTO workflow_definitions (lineage_id, version, scope_id, name) "
            "VALUES ($1, 3, $2, 'it')", v1, scope)
    with pytest.raises(asyncpg.exceptions.UniqueViolationError, match="one_row_per_version"):
        await owner_pool.execute(
            "INSERT INTO workflow_definitions (lineage_id, version, scope_id, name, status) "
            "VALUES ($1, 2, $2, 'it', 'deprecated')", v1, scope)
    with pytest.raises(asyncpg.exceptions.UniqueViolationError, match="one_active_per_lineage"):
        await owner_pool.execute(
            "INSERT INTO workflow_definitions (lineage_id, version, scope_id, name, status) "
            "VALUES ($1, 3, $2, 'it', 'active')", v1, scope)


# ── frozen in the database ────────────────────────────────────────────────────

class TestFrozen:
    async def test_a_released_graph_is_frozen_in_the_database(self, pool, owner_pool, scope):
        """Against the owner, who is not bound by any grant: the trigger is the
        line. Until 052 only the application refused this, and the application
        role holds INSERT on the nodes and DELETE on the edges."""
        v1 = await _released(pool, scope)
        nodes = {r["node_ref"]: r["id"] for r in await store.nodes(pool, v1)}
        edge = (await store.connections(pool, v1))[0]["id"]

        with pytest.raises(FROZEN, match="workflow_nodes: the graph of a active workflow is frozen"):
            await owner_pool.execute(
                "INSERT INTO workflow_nodes (workflow_id, node_ref, node_type) "
                "VALUES ($1, 'extra', 'tool_call')", v1)
        with pytest.raises(FROZEN, match="frozen, UPDATE"):
            await owner_pool.execute(
                "UPDATE workflow_nodes SET config = '{\"prompt\": \"anders\"}' WHERE id = $1",
                nodes["draft"])
        with pytest.raises(FROZEN, match="workflow_connections: the graph of a active"):
            await owner_pool.execute("DELETE FROM workflow_connections WHERE id = $1", edge)
        with pytest.raises(FROZEN, match="frozen, DELETE"):
            await owner_pool.execute("DELETE FROM workflow_nodes WHERE id = $1", nodes["review"])

        # And through the service, with the sentence: unchanged since CHY-248.
        with pytest.raises(WorkflowNotEditable):
            await orchestration.remove_connection(pool, caller("contributor"), v1, edge)
        assert await pool.fetchval(
            "SELECT count(*) FROM workflow_connections WHERE workflow_id = $1", v1) == 2

    async def test_a_draft_still_changes(self, pool, owner_pool, scope):
        """Counter-probe: a trigger that refuses everything passes the test above."""
        draft = await _draft(pool, scope)
        node = (await store.nodes(pool, draft))[0]["id"]
        await owner_pool.execute(
            "UPDATE workflow_nodes SET description = 'geändert' WHERE id = $1", node)
        await pool.execute(
            "INSERT INTO workflow_nodes (workflow_id, node_ref, node_type) "
            "VALUES ($1, 'extra', 'tool_call')", draft)
        assert await pool.fetchval(
            "SELECT count(*) FROM workflow_nodes WHERE workflow_id = $1", draft) == 4

    async def test_a_released_definition_is_frozen_too(self, pool, owner_pool, scope):
        v1 = await _released(pool, scope)
        for column, value in (("name", "anders"), ("risk_class", "high"), ("description", "x")):
            with pytest.raises(FROZEN, match="a active version is immutable"):
                await owner_pool.execute(
                    f"UPDATE workflow_definitions SET {column} = $2 WHERE id = $1",  # noqa: S608 -- test, column from a fixed tuple
                    v1, value)
        with pytest.raises(FROZEN, match="identity columns are immutable"):
            await owner_pool.execute(
                "UPDATE workflow_definitions SET lineage_id = $2 WHERE id = $1", v1, uuid4())
        with pytest.raises(FROZEN, match="active → draft is not a valid transition"):
            await owner_pool.execute(
                "UPDATE workflow_definitions SET status = 'draft' WHERE id = $1", v1)
        with pytest.raises(FROZEN, match="only when an active version is retired"):
            await owner_pool.execute(
                "UPDATE workflow_definitions SET superseded_by_version = 2 WHERE id = $1", v1)
        with pytest.raises(FROZEN, match="append-only"):
            await owner_pool.execute("DELETE FROM workflow_definitions WHERE id = $1", v1)

        await owner_pool.execute(
            "UPDATE workflow_definitions SET status = 'deprecated' WHERE id = $1", v1)
        with pytest.raises(FROZEN, match="deprecated → active is not a valid transition"):
            await owner_pool.execute(
                "UPDATE workflow_definitions SET status = 'active' WHERE id = $1", v1)

    async def test_superseded_by_version_names_a_version_of_the_line(self, pool, owner_pool, scope):
        v1 = await _released(pool, scope)
        with pytest.raises(FROZEN, match="no version 7 in this line"):
            await owner_pool.execute(
                "UPDATE workflow_definitions SET status = 'deprecated', "
                "superseded_by_version = 7 WHERE id = $1", v1)

    async def test_superseded_by_version_is_a_later_version(self, pool, owner_pool, scope):
        """A version of the line that exists is not enough: version 1 is never
        superseded by itself or an earlier one (decided by Thomas, 12.11.2026)."""
        v1 = await _released(pool, scope)
        with pytest.raises(FROZEN, match="only be superseded by a later version, not 1"):
            await owner_pool.execute(
                "UPDATE workflow_definitions SET status = 'deprecated', "
                "superseded_by_version = 1 WHERE id = $1", v1)


class TestLine:
    async def test_a_version_joins_a_line_only_in_its_scope(self, pool, owner_pool, scope):
        """The application copies line and scope from the source; a direct insert
        into another scope's line is refused (decided by Thomas, 12.11.2026)."""
        v1 = await _released(pool, scope)
        other = uuid4()
        await owner_pool.execute(
            "INSERT INTO scope_nodes (id, scope_path, node_type, name) "
            "VALUES ($1, $2::ltree, 'org', 'it')", other, f"org_{other.hex}")
        with pytest.raises(FROZEN, match="joins its line only in the scope of that line"):
            await owner_pool.execute(
                "INSERT INTO workflow_definitions (scope_id, name, lineage_id, version) "
                "VALUES ($1, 'it', $2, 2)", other, v1)
        # the same insert in the line's own scope is what create_version does
        await owner_pool.execute(
            "INSERT INTO workflow_definitions (scope_id, name, lineage_id, version) "
            "VALUES ($1, 'it', $2, 2)", scope, v1)

    async def test_a_line_is_the_id_of_a_first_version_even_without_the_trigger(
            self, owner_pool, scope):
        """The trigger refuses an unknown line first; the foreign key is the second
        hold for an owner who switches the trigger off. Shown in a transaction that
        is rolled back, so the trigger is on again for every other test."""
        async with owner_pool.acquire() as conn:
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute(
                    "ALTER TABLE workflow_definitions DISABLE TRIGGER workflow_definitions_guard")
                with pytest.raises(asyncpg.exceptions.ForeignKeyViolationError,
                                   match="workflow_definitions_lineage_fk"):
                    await conn.execute(
                        "INSERT INTO workflow_definitions (id, scope_id, name, lineage_id, version) "
                        "VALUES ($1, $2, 'it', $3, 2)", uuid4(), scope, uuid4())
            finally:
                await tx.rollback()


# ── activation retires the predecessor (E9) ───────────────────────────────────

async def _edit_draft_prompt(pool, v2_id: UUID) -> UUID:
    node = next(r for r in await store.nodes(pool, v2_id) if r["node_ref"] == "draft")
    await orchestration.update_node(pool, caller("contributor"), v2_id, node["id"], NodeUpdate(
        node_type="llm_call", task_type="draft_reply", description="Der Entwurf",
        config={"prompt": "Antworte ausführlich."}, input_mapping={"system": "compose.prompt"},
        output_schema={"type": "object", "properties": {"text": {"type": "string"}}}))
    return node["id"]


async def test_activating_the_new_version_retires_the_old_one_in_the_same_act(
        pool, system_pool, scope):
    v1 = await _released(pool, scope)
    # A run under way on version 1: pinned by foreign key and number.
    run_id = await system_pool.fetchval(
        "INSERT INTO workflow_runs (workflow_id, workflow_version, input_data, status) "
        "VALUES ($1, 1, '{}', 'awaiting_oversight') RETURNING id", v1)
    v2 = await _new_version(pool, v1)
    node_id = await _edit_draft_prompt(pool, v2.id)
    assert await _audit(pool, "workflow.node_changed", v2.id) == [{
        "node_ref": "draft", "node_id": str(node_id), "fields": ["config"]}]

    released = await _release(pool, v2.id)

    assert released.status == "active"
    first = await store.workflow(pool, v1)
    assert (first["status"], first["superseded_by_version"]) == ("deprecated", 2)
    assert await pool.fetchval(
        "SELECT count(*) FROM workflow_definitions WHERE lineage_id = $1 AND status = 'active'",
        v1) == 1
    run = await store.run(system_pool, run_id)
    assert (run["workflow_id"], run["workflow_version"], run["status"]) == (
        v1, 1, "awaiting_oversight")

    retired = await _audit(pool, "workflow.deprecated", v1)
    assert retired == [{"from_status": "active", "to_status": "deprecated", "version": 1,
                        "lineage_id": str(v1), "superseded_by_version": 2,
                        "superseded_by": str(v2.id)}]
    activated = await _audit(pool, "workflow.activated", v2.id)
    assert len(activated) == 1
    assert activated[0]["supersedes_version"] == 1
    assert activated[0]["digest_algorithm"] == "sha256"
    # The evidence: the digest in the entry is the digest of the rows, and it
    # differs from version 1's because the prompt changed.
    assert activated[0]["definition_digest"] == await _digest_of(pool, v2.id)
    assert activated[0]["definition_digest"] != await _digest_of(pool, v1)
    first_release = await _audit(pool, "workflow.activated", v1)
    assert first_release[0]["definition_digest"] == await _digest_of(pool, v1)
    assert first_release[0]["supersedes_version"] is None

    versions = await orchestration.list_versions(pool, caller("consumer"), v1)
    assert [(v.version, v.status, v.superseded_by_version) for v in versions.items] == [
        (1, "deprecated", 2), (2, "active", None)]


async def test_a_retired_version_is_not_reactivated_but_copied(pool, scope):
    v1 = await _released(pool, scope)
    await orchestration.set_workflow_status(
        pool, caller("reviewer"), v1, WorkflowStatusPut(status="deprecated"), limits=LIMITS)
    with pytest.raises(WorkflowVersionRetired):
        await _release(pool, v1)

    v2 = await _new_version(pool, v1)
    released = await _release(pool, v2.id)
    assert (released.version, released.status) == (2, "active")
    first = await store.workflow(pool, v1)
    # Retired before, by nobody: nothing to name.
    assert (first["status"], first["superseded_by_version"]) == ("deprecated", None)
    assert (await _audit(pool, "workflow.activated", v2.id))[0]["supersedes_version"] is None


# ── the comparison ────────────────────────────────────────────────────────────

async def test_the_comparison_names_what_changed(pool, scope):
    v1 = await _released(pool, scope)
    v2 = await _new_version(pool, v1)
    same = await orchestration.compare_versions(pool, caller("consumer"), v1, v2.id)
    assert same.identical is True
    assert (same.nodes, same.connections, same.definition_fields) == ([], [], [])

    await _edit_draft_prompt(pool, v2.id)
    await orchestration.add_node(pool, caller("contributor"), v2.id,
                                 NodeCreate(node_ref="archive", node_type="tool_call"))
    await orchestration.add_connection(pool, caller("contributor"), v2.id, ConnectionCreate(
        source_node_ref="review", target_node_ref="archive"))
    edge = next(c for c in await store.connections(pool, v2.id)
                if c["label"] == "weiter")
    await orchestration.remove_connection(pool, caller("contributor"), v2.id, edge["id"])

    out = await orchestration.compare_versions(pool, caller("consumer"), v1, v2.id)
    assert (out.version, out.other_version, out.same_lineage, out.identical) == (1, 2, True, False)
    assert [(n.node_ref, n.change, n.fields) for n in out.nodes] == [
        ("archive", "added", []), ("draft", "changed", ["config"])]
    assert [(c.source_node_ref, c.target_node_ref, c.change) for c in out.connections] == [
        ("compose", "draft", "removed"), ("review", "archive", "added")]
    assert out.definition_digest == await _digest_of(pool, v1)
    assert out.other_definition_digest == await _digest_of(pool, v2.id)


# ── the update translates the table's refusals (CHY-165) ──────────────────────

async def test_update_node_translates_a_check_violation(pool, scope):
    draft = await _draft(pool, scope)
    node = next(r for r in await store.nodes(pool, draft) if r["node_ref"] == "draft")
    with pytest.raises(NodeNotStorable, match="task_type"):
        await orchestration.update_node(pool, caller("contributor"), draft, node["id"],
                                        NodeUpdate(node_type="llm_call"))


# ── removing a node of a draft (decided 11.11.2026) ───────────────────────────

async def _node_id(pool, workflow_id: UUID, ref: str) -> UUID:
    return next(r["id"] for r in await store.nodes(pool, workflow_id) if r["node_ref"] == ref)


class TestRemovingANode:
    async def test_the_node_and_its_edges_go_and_the_entry_names_them(self, pool, scope):
        draft = await _draft(pool, scope)
        node_id = await _node_id(pool, draft, "draft")

        await orchestration.remove_node(pool, caller("contributor"), draft, node_id)

        assert set(await _nodes_by_ref(pool, draft)) == {"compose", "review"}
        assert await _edges_by_refs(pool, draft) == {}
        assert await _audit(pool, "workflow.node_removed", draft) == [{
            "node_ref": "draft", "node_type": "llm_call", "node_id": str(node_id),
            "connections_removed": [{"source_node_ref": "compose", "target_node_ref": "draft"},
                                    {"source_node_ref": "draft", "target_node_ref": "review"}]}]

    @pytest.mark.parametrize("retire", [False, True], ids=["active", "deprecated"])
    async def test_a_released_version_keeps_its_nodes(self, pool, owner_pool, scope, retire):
        v1 = await _released(pool, scope)
        if retire:
            await orchestration.set_workflow_status(
                pool, caller("reviewer"), v1, WorkflowStatusPut(status="deprecated"), limits=LIMITS)
        node_id = await _node_id(pool, v1, "draft")
        with pytest.raises(WorkflowNotEditable):
            await orchestration.remove_node(pool, caller("contributor"), v1, node_id)
        # Without the application, as the owner: the trigger holds the same line.
        with pytest.raises(FROZEN, match="frozen, DELETE"):
            await owner_pool.execute("DELETE FROM workflow_nodes WHERE id = $1", node_id)
        assert len(await _nodes_by_ref(pool, v1)) == 3
        assert await _audit(pool, "workflow.node_removed", v1) == []

    async def test_a_node_of_another_workflow_is_not_found(self, pool, scope):
        mine, other = await _draft(pool, scope), await _draft(pool, scope)
        foreign = await _node_id(pool, other, "draft")
        with pytest.raises(NodeNotFound):
            await orchestration.remove_node(pool, caller("contributor"), mine, foreign)
        assert len(await _nodes_by_ref(pool, other)) == 3

    async def test_a_draft_without_its_gate_is_refused_at_activation(self, pool, scope):
        """Why removing in a draft is harmless: the validator judges the result.
        Counter-probe first — a node the rules do not need goes, and the draft
        still releases."""
        draft = await _draft(pool, scope)
        await orchestration.add_node(pool, caller("contributor"), draft,
                                     NodeCreate(node_ref="archive", node_type="tool_call"))
        await orchestration.add_connection(pool, caller("contributor"), draft, ConnectionCreate(
            source_node_ref="review", target_node_ref="archive"))
        await orchestration.remove_node(pool, caller("contributor"), draft,
                                        await _node_id(pool, draft, "archive"))
        assert (await _release(pool, draft)).status == "active"

        v2 = await _new_version(pool, draft)
        await orchestration.remove_node(pool, caller("contributor"), v2.id,
                                        await _node_id(pool, v2.id, "review"))
        with pytest.raises(WorkflowInvalid) as refused:
            await _release(pool, v2.id)
        assert {v.rule for v in refused.value.violations} >= {
            "mandatory_node_missing", "unreviewed_output"}
        assert (await store.workflow(pool, v2.id))["status"] == "draft"


# ── one lock order per line (CHY-291, review 12.11.2026) ─────────────────────

class TestLockOrder:
    """Activating a version and making one lock the line first, by version, and
    their own row only after it. Row first and line second deadlocked: activating
    v2 held v2 and waited for v1 while a new version from v1 held v1 and waited
    for v2. Shown without randomness: another version of the line is held, the
    writer waits for it — and its own row is still free, which with the old order
    it would not be."""

    @staticmethod
    async def _own_row_is_free(owner_pool, workflow_id: UUID) -> bool:
        async with owner_pool.acquire() as conn, conn.transaction():
            try:
                await conn.execute(
                    "SELECT 1 FROM workflow_definitions WHERE id = $1 FOR UPDATE NOWAIT",
                    workflow_id)
            except asyncpg.exceptions.LockNotAvailableError:
                return False
            return True

    async def _while_held(self, owner_pool, held: UUID, own: UUID, writer):
        async with owner_pool.acquire() as conn:
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute(
                    "SELECT 1 FROM workflow_definitions WHERE id = $1 FOR UPDATE", held)
                task = asyncio.create_task(writer)
                await asyncio.sleep(BLOCKED_FOR)
                assert not task.done(), "the writer did not wait for the line"
                free = await self._own_row_is_free(owner_pool, own)
            finally:
                await tx.rollback()
        return free, await task

    async def test_an_activation_takes_the_line_before_its_own_row(self, pool, owner_pool, scope):
        v1 = await _released(pool, scope)
        v2 = (await _new_version(pool, v1)).id
        free, row = await self._while_held(owner_pool, v1, v2, _release(pool, v2))
        assert free, "the activation held its own row while it waited for the line"
        assert row.status == "active"

    async def test_a_new_version_takes_the_line_before_its_source(self, pool, owner_pool, scope):
        v1 = await _released(pool, scope)
        v2 = (await _new_version(pool, v1)).id
        await _release(pool, v2)  # v1 deprecated, v2 active
        free, row = await self._while_held(owner_pool, v1, v2, _new_version(pool, v2))
        assert free, "the new version held its source while it waited for the line"
        assert row.version == 3

