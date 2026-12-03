"""
tests/integration/test_release_four_eyes_db.py

Who may release a workflow version in GxP mode, on a real PostgreSQL (CHY-338).

The rule itself is pure and has its tests without a database
(tests/test_release_four_eyes.py). What only the database shows:

- the authors come from what the editing endpoints really write: the version
  row's `created_by` and the entries `workflow.created`, `version_created`,
  `node_added`, `node_changed`, `node_removed`, `connection_added`,
  `connection_removed` on the version's own target
- the entries of one version do not speak for another: whoever wrote version 1
  may release version 2 they did not touch
- the mode is read from the real scope chain at the moment of the activation:
  a scope below a GxP scope is in GxP mode without a row of its own
- a refusal writes nothing: the version stays a draft, no entry is written, and
  the active version of the line stays active
- the mark lands in `workflow.activated` as written

The workflow is built through the service, like test_workflow_versions_db.py:
`limited`, so the release needs no six-month periods (CHY-266), and the gate is
`four_eyes` because the scope is unclassified and counts as critical.
"""
from __future__ import annotations

from uuid import UUID

import pytest

from contexts.orchestration import service as orchestration
from contexts.orchestration import store
from contexts.orchestration.errors import (
    AdminMayNotRelease,
    AuthorMayNotRelease,
    AuthorsNotEstablished,
)
from contexts.orchestration.schema import (
    ConnectionCreate,
    NodeCreate,
    NodeUpdate,
    WorkflowCreate,
    WorkflowStatusPut,
    WorkflowVersionCreate,
)
from kernel.identity import resolve_actor
from tests.integration._callers import Caller, caller
from tests.integration.test_direct_call_risk_db import _child
from tests.integration._gxp import REASON, into_gxp_mode

pytestmark = pytest.mark.integration

LIMITS = orchestration.DocumentLimits(max_bytes=10 * 1024 * 1024, max_pages=200)
ACTIVATED = "workflow.activated"


async def _draft(pool, scope: UUID, author: Caller, *, editor: Caller | None = None) -> UUID:
    """compose → draft → review, created by `author`; `editor`, if given, adds
    the last edge — the smallest change a second person can make."""
    workflow = await orchestration.create_workflow(
        pool, author, WorkflowCreate(scope_id=scope, name="it", risk_class="limited"))
    for body in (
        NodeCreate(node_ref="compose", node_type="context_compose",
                   context_requirements={"block_types": ["system_prompt"]}),
        NodeCreate(node_ref="draft", node_type="llm_call", task_type="draft_reply",
                   input_mapping={"system": "compose.prompt"}),
        # With the meaning of its signature: GxP mode asks for one (CHY-281).
        NodeCreate(node_ref="review", node_type="human_review", review_role="four_eyes",
                   review_timeout="PT2H", on_timeout="reject", signature_meaning="approval"),
    ):
        await orchestration.add_node(pool, author, workflow.id, body)
    await orchestration.add_connection(pool, author, workflow.id, ConnectionCreate(
        source_node_ref="compose", target_node_ref="draft"))
    await orchestration.add_connection(pool, editor or author, workflow.id, ConnectionCreate(
        source_node_ref="draft", target_node_ref="review"))
    return workflow.id


async def _activate(pool, who: Caller, workflow_id: UUID):
    return await orchestration.set_workflow_status(
        pool, who, workflow_id, WorkflowStatusPut(status="active"), limits=LIMITS)


async def _status(pool, workflow_id: UUID) -> str:
    return await pool.fetchval("SELECT status FROM workflow_definitions WHERE id = $1",
                               workflow_id)


async def _entries(pool, action: str, workflow_id: UUID) -> list[dict]:
    rows = await pool.fetch(
        "SELECT actor_id, payload FROM audit_log WHERE action = $1 AND target_ref = $2 "
        "ORDER BY created_at", action, f"workflow:{workflow_id}")
    return [{"actor_id": r["actor_id"],
             "payload": store.row_to_dict({"config": r["payload"]})["config"]} for r in rows]


async def _refused_and_untouched(pool, workflow_id: UUID) -> bool:
    return (await _status(pool, workflow_id) == "draft"
            and not await _entries(pool, ACTIVATED, workflow_id))


# ── in GxP mode ───────────────────────────────────────────────────────────────

@pytest.mark.req("REQ-GXP-007")
async def test_in_gxp_mode_the_author_is_refused_and_a_second_person_releases(pool, scope):
    author = caller("reviewer")
    workflow_id = await _draft(pool, scope, author)
    await into_gxp_mode(pool, scope)

    with pytest.raises(AuthorMayNotRelease):
        await _activate(pool, author, workflow_id)
    assert await _refused_and_untouched(pool, workflow_id)

    second = caller("reviewer")
    released = await _activate(pool, second, workflow_id)
    assert released.status == "active"
    [entry] = await _entries(pool, ACTIVATED, workflow_id)
    assert entry["actor_id"] == (await resolve_actor(pool, second)).id
    assert entry["payload"]["self_approved"] is False


@pytest.mark.req("REQ-GXP-007")
async def test_in_gxp_mode_whoever_changed_the_graph_is_refused(pool, scope):
    """One edge is enough: the editor did not create the version and is still
    one of its authors."""
    editor = caller("reviewer")
    workflow_id = await _draft(pool, scope, caller("contributor"), editor=editor)
    await into_gxp_mode(pool, scope)

    with pytest.raises(AuthorMayNotRelease):
        await _activate(pool, editor, workflow_id)
    assert await _refused_and_untouched(pool, workflow_id)


@pytest.mark.req("REQ-GXP-007")
async def test_in_gxp_mode_an_admin_is_refused(pool, scope):
    workflow_id = await _draft(pool, scope, caller("contributor"))
    await into_gxp_mode(pool, scope)
    with pytest.raises(AdminMayNotRelease):
        await _activate(pool, caller("admin"), workflow_id)
    assert await _refused_and_untouched(pool, workflow_id)


@pytest.mark.req("REQ-GXP-007")
async def test_a_scope_below_a_gxp_scope_is_in_gxp_mode(pool, scope):
    author = caller("architect")
    project = await _child(pool, scope)
    workflow_id = await _draft(pool, project, author)
    await into_gxp_mode(pool, scope)
    with pytest.raises(AuthorMayNotRelease):
        await _activate(pool, author, workflow_id)
    assert await _refused_and_untouched(pool, workflow_id)


@pytest.mark.req("REQ-GXP-007")
async def test_in_gxp_mode_a_version_is_judged_by_its_own_authors(pool, scope):
    """Version 2: whoever copied it and whoever changed a node of the copy are
    refused; the author of version 1, who touched neither, releases it — and
    version 1 stays active until then, also through each refusal."""
    first_author, copier, node_editor = caller("reviewer"), caller("reviewer"), caller("reviewer")
    v1 = await _draft(pool, scope, first_author)
    await _activate(pool, caller("reviewer"), v1)
    await into_gxp_mode(pool, scope)

    # In GxP mode a new version says what is to change (CHY-283).
    v2 = (await orchestration.create_version(pool, copier, v1,
                                             WorkflowVersionCreate(reason=REASON))).id
    node = await store.node_by_ref(pool, v2, "draft")
    await orchestration.update_node(pool, node_editor, v2, node["id"], NodeUpdate(
        node_type="llm_call", task_type="summarize", input_mapping={"system": "compose.prompt"}))

    for who in (copier, node_editor):
        with pytest.raises(AuthorMayNotRelease):
            await _activate(pool, who, v2)
        assert await _refused_and_untouched(pool, v2)
        assert await _status(pool, v1) == "active"

    await _activate(pool, first_author, v2)
    assert (await _status(pool, v1), await _status(pool, v2)) == ("deprecated", "active")
    [entry] = await _entries(pool, ACTIVATED, v2)
    assert entry["payload"]["self_approved"] is False


@pytest.mark.req("REQ-GXP-007")
async def test_in_gxp_mode_a_version_nobody_created_is_refused(pool, scope):
    """A row written past the API names no creator and has no creating entry:
    who wrote it is unknown, and the rule cannot be checked."""
    workflow_id = await pool.fetchval(
        "INSERT INTO workflow_definitions (scope_id, name, risk_class) "
        "VALUES ($1, 'it', 'limited') RETURNING id", scope)
    await into_gxp_mode(pool, scope)
    with pytest.raises(AuthorsNotEstablished):
        await _activate(pool, caller("reviewer"), workflow_id)
    assert await _refused_and_untouched(pool, workflow_id)


# ── outside GxP mode ──────────────────────────────────────────────────────────

@pytest.mark.req("REQ-GXP-007")
async def test_outside_gxp_mode_the_author_releases_and_is_marked(pool, scope):
    author = caller("reviewer")
    workflow_id = await _draft(pool, scope, author)
    released = await _activate(pool, author, workflow_id)
    assert released.status == "active"
    [entry] = await _entries(pool, ACTIVATED, workflow_id)
    assert entry["payload"]["self_approved"] is True


async def test_outside_gxp_mode_an_admin_and_a_second_person_release_unmarked(pool, scope):
    for who in (caller("admin"), caller("reviewer")):
        workflow_id = await _draft(pool, scope, caller("contributor"))
        await _activate(pool, who, workflow_id)
        [entry] = await _entries(pool, ACTIVATED, workflow_id)
        assert entry["payload"]["self_approved"] is False
