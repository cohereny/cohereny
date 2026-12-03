"""
tests/integration/test_audit_completeness_db.py

The audit entries the GxP review found missing, on a real PostgreSQL (CHY-285).

What only the database shows: that the trigger of migration 050 fills
`actor_role` from the actors table at the moment of the insert — for an entry
the kernel writes, for one SQL writes, and not for one without a person —, and
that a value a caller passes does not survive it. Then every new entry through
the service it belongs to: the graph of a draft, the end of a run by the
engine's hand, the old value of a role set from the command line, and the ids a
purge touched.

The workflow, the echo model and the people are those of
test_run_placeholders_db.py; the purge fixtures those of
test_retention_purge_db.py.
"""
from __future__ import annotations

import json
from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from cli.retention import purge
from contexts.orchestration import service as orchestration
from contexts.orchestration.schema import (
    ConnectionCreate,
    NodeCreate,
    OversightDecision,
    WorkflowCreate,
    WorkflowRunStart,
)
from kernel import audit, identity
from kernel.audit import target_ref, write_audit
from kernel.identity import resolve_actor
from tests.integration._callers import caller
from tests.integration.conftest import _database_url
from tests.integration.test_retention_purge_db import (
    _CONTENT_DAYS,
    _TRACE_DAYS,
    _run as _old_run,
    _scope as _scope_with_periods,
    _workflow as _purgeable_workflow,
)
from tests.integration.test_run_placeholders_db import (  # noqa: F401 -- fixtures
    _engine,
    _workflow as _gated_workflow,
    echo,
    people,
)

pytestmark = pytest.mark.integration


async def _entries(pool, target: str, action: str | None = None) -> list[dict]:
    """The entries of one target, oldest first, as the table holds them."""
    rows = await pool.fetch(
        "SELECT actor_id, actor_role, action, payload::text AS payload FROM audit_log "
        "WHERE target_ref = $1 AND ($2::text IS NULL OR action = $2) "
        "ORDER BY created_at, id", target, action)
    return [{"actor_id": r["actor_id"], "actor_role": r["actor_role"], "action": r["action"],
             "payload": json.loads(r["payload"])} for r in rows]


# ── 050: the role at the time ─────────────────────────────────────────────────

@pytest.mark.usefixtures("it_probe_action")
class TestTheRoleAtTheTime:
    async def test_an_entry_carries_the_role_its_actor_held(self, pool):
        reviewer = await resolve_actor(pool, caller("reviewer"))
        target = target_ref("it", uuid4())
        await write_audit(pool, action="it.probe", actor_id=reviewer.id, target=target)

        [entry] = await _entries(pool, target)
        assert entry["actor_role"] == "reviewer"

    async def test_an_entry_without_a_person_has_no_role(self, pool):
        target = target_ref("it", uuid4())
        await write_audit(pool, action="it.probe", actor_id=None, target=target)

        [entry] = await _entries(pool, target)
        assert entry["actor_id"] is None and entry["actor_role"] is None

    async def test_a_value_the_caller_passes_is_overwritten(self, pool):
        """One source: the SQL path of cc_supersede_block names no role either,
        and a caller that claimed one would make the column a second answer."""
        contributor = await resolve_actor(pool, caller("contributor"))
        target = target_ref("it", uuid4())
        await pool.execute(
            "INSERT INTO audit_log (actor_id, actor_role, action, target_ref) "
            "VALUES ($1, 'admin', 'it.probe', $2)", contributor.id, target)

        [entry] = await _entries(pool, target)
        assert entry["actor_role"] == "contributor"

    async def test_the_role_stays_what_it_was_when_the_actor_changes_role(self, pool):
        """The point of the column: today's role must not rewrite yesterday's entry."""
        who = caller("contributor")
        actor = await resolve_actor(pool, who)
        target = target_ref("it", uuid4())
        await write_audit(pool, action="it.probe", actor_id=actor.id, target=target)

        who.groups = ["chy-reviewers"]
        assert (await resolve_actor(pool, who)).role == "reviewer"

        [entry] = await _entries(pool, target)
        assert entry["actor_role"] == "contributor"
        changed = await _entries(pool, target_ref("actor", actor.id), "actor.role_changed")
        assert changed[-1]["payload"] == {"from": "contributor", "to": "reviewer",
                                          "source": "oidc_groups"}
        # Written after the actors row changed: the new role, the payload says from what.
        assert changed[-1]["actor_role"] == "reviewer"

    async def test_the_read_path_returns_the_role(self, pool):
        admin = await resolve_actor(pool, caller("admin"))
        target = target_ref("it", uuid4())
        await write_audit(pool, action="it.probe", actor_id=admin.id, target=target)

        [entry] = await audit.read_entries(pool, target=target)
        assert entry.actor_role == "admin"


# ── cc actor set-role: from what ──────────────────────────────────────────────

async def test_set_role_records_the_old_value_and_none_for_a_new_subject(pool):
    sub = f"it-cli-{uuid4().hex}"

    actor_id, created = await identity.set_role(_database_url(), sub, "contributor")
    assert created
    _, created_again = await identity.set_role(_database_url(), sub, "reviewer")
    assert not created_again

    entries = await _entries(pool, target_ref("actor", actor_id), "actor.role_changed")
    assert [e["payload"] for e in entries] == [
        {"from": None, "to": "contributor", "source": "cli"},
        {"from": "contributor", "to": "reviewer", "source": "cli"},
    ]
    assert [e["actor_role"] for e in entries] == ["contributor", "reviewer"]


# ── the graph of a draft ──────────────────────────────────────────────────────

_PROMPT = "Fasse den Fall {{case}} in drei Sätzen zusammen."


async def test_every_change_to_a_drafts_graph_is_audited_without_its_text(pool, scope):
    author = caller("contributor")
    workflow = await orchestration.create_workflow(pool, author, WorkflowCreate(
        scope_id=scope, name="it", risk_class="limited"))
    target = target_ref("workflow", workflow.id)

    [created] = await _entries(pool, target, "workflow.created")
    assert created["payload"] == {"name": "it", "scope_id": str(scope), "version": 1,
                                  "risk_class": "limited"}
    assert created["actor_role"] == "contributor"

    await orchestration.add_node(pool, author, workflow.id, NodeCreate(
        node_ref="draft", node_type="llm_call", task_type="draft_reply",
        config={"prompt": _PROMPT}, input_mapping={"case": "run.case"}))
    await orchestration.add_node(pool, author, workflow.id, NodeCreate(
        node_ref="approve", node_type="human_review", review_role="approver",
        review_timeout=timedelta(days=2), on_timeout="reject"))
    edge = await orchestration.add_connection(pool, author, workflow.id, ConnectionCreate(
        source_node_ref="draft", target_node_ref="approve", label="to review",
        condition={"op": "eq", "field": "risk", "value": "high"}))
    await orchestration.remove_connection(pool, author, workflow.id, edge.id)

    nodes = await _entries(pool, target, "workflow.node_added")
    assert [n["payload"]["node_ref"] for n in nodes] == ["draft", "approve"]
    draft, approve = (n["payload"] for n in nodes)
    assert draft["node_type"] == "llm_call" and draft["task_type"] == "draft_reply"
    assert draft["fields"] == ["config", "input_mapping"], "free text by name only"
    assert "prompt" not in json.dumps(draft)
    assert approve["review_role"] == "approver" and approve["on_timeout"] == "reject"
    assert approve["review_timeout"] == 172800, "seconds, as kernel/digest.py writes them"
    assert all(n["payload"]["version"] == 1 for n in nodes)

    [added] = await _entries(pool, target, "workflow.connection_added")
    [removed] = await _entries(pool, target, "workflow.connection_removed")
    expected = {"version": 1, "connection_id": str(edge.id), "source_node_ref": "draft",
                "target_node_ref": "approve", "label": "to review",
                "execution_mode": "sequential", "loop_limit": None,
                "condition": {"op": "eq", "field": "risk", "value": "high"}}
    assert added["payload"] == expected
    assert removed["payload"] == expected, "an edge that is gone is still named"
    assert {e["actor_role"] for e in (*nodes, added, removed)} == {"contributor"}

    # The prompt text is nowhere in the log.
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE payload::text LIKE $1", f"%{_PROMPT[:20]}%") == 0


async def test_a_removed_edge_that_does_not_exist_leaves_no_entry(pool, scope):
    from contexts.orchestration.errors import ConnectionNotFound

    author = caller("contributor")
    workflow = await orchestration.create_workflow(pool, author, WorkflowCreate(
        scope_id=scope, name="it"))
    with pytest.raises(ConnectionNotFound):
        await orchestration.remove_connection(pool, author, workflow.id, uuid4())
    assert await _entries(pool, target_ref("workflow", workflow.id),
                          "workflow.connection_removed") == []


# ── how a run ended ───────────────────────────────────────────────────────────

async def test_a_run_the_engine_completes_says_so(
        pool, system_pool, owner_pool, scope, echo, people):  # noqa: F811
    # An internal scope and a limited workflow: one approval releases the gate
    # (CHY-223). Left unclassified, both would ask for four eyes.
    await owner_pool.execute(
        "UPDATE scope_nodes SET privacy_level = 'internal' WHERE id = $1", scope)
    workflow = await _gated_workflow(pool, scope, risk_class="limited")
    advance = await orchestration.start_workflow_run(
        pool, people.starter, workflow,
        WorkflowRunStart(input_data={"letter": f"Bitte an {echo.name} schreiben."}),
        engine=_engine(pool, system_pool))
    run_id = advance.run.id
    assert advance.run.status == "awaiting_oversight"
    target = target_ref("workflow_run", run_id)
    assert await _entries(pool, target, "workflow.run_completed") == []

    out = await orchestration.record_oversight(
        pool, people.reviewer, run_id, OversightDecision(decision="approved"),
        engine=_engine(pool, system_pool))

    assert out.run.status == "complete"
    [ended] = await _entries(system_pool, target, "workflow.run_completed")
    assert ended["actor_id"] is None and ended["actor_role"] is None
    assert ended["payload"] == {"from_status": "running", "workflow_version": 1}
    assert await _entries(system_pool, target, "workflow.run_failed") == []


async def _failing_workflow(pool, scope: UUID) -> UUID:
    """draft → tool: the second node has no executor and fails the run."""
    # Built as a draft and released afterwards: since 052 the database refuses
    # a node on a released workflow, also from a fixture.
    workflow = await pool.fetchval(
        "INSERT INTO workflow_definitions (scope_id, name) VALUES ($1, 'it') RETURNING id", scope)
    draft = await pool.fetchval(
        "INSERT INTO workflow_nodes (workflow_id, node_ref, node_type, task_type, input_mapping) "
        "VALUES ($1, 'draft', 'llm_call', 'draft_reply', $2::text::jsonb) RETURNING id",
        workflow, json.dumps({"prompt": "run.letter"}))
    tool = await pool.fetchval(
        "INSERT INTO workflow_nodes (workflow_id, node_ref, node_type, input_mapping) "
        "VALUES ($1, 'tool', 'tool_call', $2::text::jsonb) RETURNING id",
        workflow, json.dumps({"text": "draft.content"}))
    await pool.execute(
        "INSERT INTO workflow_connections (workflow_id, source_node_id, target_node_id) "
        "VALUES ($1, $2, $3)", workflow, draft, tool)
    await pool.execute("UPDATE workflow_definitions SET status = 'active' WHERE id = $1", workflow)
    return workflow


async def test_a_run_the_engine_fails_names_the_node_and_not_the_message(
        pool, system_pool, scope, echo):  # noqa: F811
    workflow = await _failing_workflow(pool, scope)

    advance = await orchestration.start_workflow_run(
        pool, caller("contributor"), workflow,
        WorkflowRunStart(input_data={"letter": f"Bitte an {echo.name} schreiben."}),
        engine=_engine(pool, system_pool))

    assert advance.run.status == "failed"
    message = await system_pool.fetchval(
        "SELECT error_message FROM workflow_runs WHERE id = $1", advance.run.id)
    assert "tool" in message
    [ended] = await _entries(system_pool, target_ref("workflow_run", advance.run.id),
                             "workflow.run_failed")
    assert ended["actor_id"] is None
    assert ended["payload"] == {"from_status": "running", "workflow_version": 1,
                                "node_ref": "tool", "cause": "node_failed"}
    assert message not in json.dumps(ended["payload"])


# ── which runs a purge touched ────────────────────────────────────────────────

async def _newest_purge(pool) -> dict:
    row = await pool.fetchrow(
        "SELECT payload::text AS payload FROM audit_log WHERE action = 'retention.purged' "
        "ORDER BY created_at DESC, id DESC LIMIT 1")
    return json.loads(row["payload"])


async def test_the_purge_names_the_runs_it_cleared_and_deleted(system_pool):
    scope = await _scope_with_periods(system_pool, content_days=_CONTENT_DAYS,
                                      trace_days=_TRACE_DAYS)
    workflow, node = await _purgeable_workflow(system_pool, scope)
    to_clear = await _old_run(system_pool, workflow, node, days_ago=_CONTENT_DAYS + 1)
    to_delete = await _old_run(system_pool, workflow, node, days_ago=_TRACE_DAYS + 1)
    fresh = await _old_run(system_pool, workflow, node, days_ago=1)

    await purge(_database_url(), dry_run=False)

    affected = (await _newest_purge(system_pool))["affected"]
    assert str(to_clear) in affected["workflow_runs_cleared"]["ids"]
    assert str(to_delete) in affected["workflow_runs_deleted"]["ids"]
    assert str(fresh) not in json.dumps(affected)
    for key, summary in affected.items():
        assert summary["count"] == len(summary["ids"]), key
    assert set(affected) == {"workflow_runs_cleared", "workflow_runs_deleted",
                             "direct_call_samples_cleared", "direct_call_samples_deleted"}
