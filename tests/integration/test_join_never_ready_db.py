"""
tests/integration/test_join_never_ready_db.py

A run with tokens left at a join ends as `failed`, on a real PostgreSQL
(CHY-325, R2-01 of the code review).

What only the database shows: the tokens are not held anywhere, they are
rebuilt from `loop_counters` and the consumed edges of `node_executions` on
every advance (`runner.rebuild_state`). The fake store of
tests/test_workflow_advance.py keeps the same dictionaries; here the rows are
the real ones, and the end and its audit entry are committed with the advance.
"""
from __future__ import annotations

import json
from uuid import UUID

import pytest

from tests.integration.test_run_failures_db import (
    _edge,
    _node,
    _ok,
    _release,
    _start,
    _state,
    _workflow,
)

pytestmark = pytest.mark.integration

#: The start's output is `{"node": "start"}`; this guard never holds.
NEVER = {"field": "node", "op": "eq", "value": "never"}


async def _split_then_join(pool, scope: UUID, policy: str) -> UUID:
    workflow = await _workflow(pool, scope)
    start = await _node(pool, workflow, "start", "tool_call")
    left = await _node(pool, workflow, "left", "tool_call")
    right = await _node(pool, workflow, "right", "tool_call")
    join = await _node(pool, workflow, "join", "tool_call", join_policy=policy)
    review = await _node(pool, workflow, "review", "human_review")
    await _edge(pool, workflow, start, left, condition=NEVER)
    await _edge(pool, workflow, start, right, label="default")
    await _edge(pool, workflow, left, join)
    await _edge(pool, workflow, right, join)
    await _edge(pool, workflow, join, review)
    return await _release(pool, workflow)


async def _ends(system_pool, run_id: UUID) -> list[dict]:
    rows = await system_pool.fetch(
        "SELECT action, payload::text AS payload FROM audit_log "
        "WHERE action IN ('workflow.run_failed', 'workflow.run_completed') AND target_ref = $1",
        f"workflow_run:{run_id}")
    return [{"action": r["action"], **json.loads(r["payload"])} for r in rows]


@pytest.mark.req("REQ-RUN-008")
async def test_a_run_left_waiting_at_a_join_ends_failed_and_says_where(
        pool, system_pool, scope):
    workflow = await _split_then_join(pool, scope, "wait_all")

    advance = await _start(pool, system_pool, workflow, {"tool_call": _ok})

    assert advance.run.status == "failed"
    assert "join" not in advance.executed
    status, message, executions = await _state(system_pool, advance.run.id)
    assert status == "failed"
    assert "right → join" in message and "left → join" in message
    assert "running" not in executions
    [entry] = await _ends(system_pool, advance.run.id)
    assert entry["action"] == "workflow.run_failed"
    assert (entry["node_ref"], entry["cause"], entry["waiting"]) == (
        "join", "join_never_ready", ["join"])


async def test_the_same_shape_with_wait_any_reaches_the_gate(pool, system_pool, scope):
    """Counter-probe: the failure is about the join's policy, not the split."""
    workflow = await _split_then_join(pool, scope, "wait_any")

    advance = await _start(pool, system_pool, workflow, {"tool_call": _ok})

    assert advance.run.status == "awaiting_oversight", advance.run.error_message
    assert await _ends(system_pool, advance.run.id) == []
