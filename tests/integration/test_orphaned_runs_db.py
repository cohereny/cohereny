"""
tests/integration/test_orphaned_runs_db.py

A run whose process ended while a step was running, on a real PostgreSQL
(CHY-326, R3-01, R2-06 of the code review).

The claim of a node is committed before the node runs. If the process dies
before the result is recorded — a deploy during a model call — the run stays
`running`: nothing calls `advance_run` for it again, `cc oversight expire`
reads only runs at a gate, and the purge leaves running runs alone. Its input,
outputs and mapping outlived every period. The process death is staged the way
a deploy delivers it to the API: the task is cancelled during the model call,
and `asyncio.CancelledError` is not an `Exception` — no handler records it.

What only the database shows:

- that `cc runs reap` finds such a run by its last sign of life — the newest
  start or end of any of its executions, the run's own start — and leaves one
  alone that is younger, at a gate, or waiting for documents
- that the run and the execution in flight end as `failed`, the audit entry
  naming no person, and that past the content period, counted from the last
  sign of life, the content goes in the same step: the purge would count the
  run from its new `completed_at` and keep it a whole period more
- that a process taken for dead which answers after all changes nothing: the
  execution stays `failed`, the answer is not written

Ages are set by moving the timestamps of run and executions into the past, as
the owner.
"""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from uuid import UUID

import pytest

from cli.retention import purge
from cli.runs import reap
from contexts.orchestration.execution import NodeContext, NodeResult
from tests.integration.conftest import _database_url
from tests.integration.test_gate_expiry_db import _at_the_gate
from tests.integration.test_gate_expiry_db import _workflow as _gate_workflow
from tests.integration.test_retention_purge_db import _assert_cleared, _scope
from tests.integration.test_retention_purge_db import _run as _stored_run
from tests.integration.test_retention_purge_db import _workflow as _purgeable_workflow
from tests.integration.test_run_failures_db import _node, _only_run, _release, _start, _state
from tests.integration.test_run_failures_db import _workflow as _bare_workflow

pytestmark = pytest.mark.integration

LIMIT = timedelta(hours=6)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
_CONTENT_DAYS = 10


async def _dying(_ctx: NodeContext) -> NodeResult:
    """The model call during which the process is ended."""
    raise asyncio.CancelledError


async def _asking_workflow(pool, scope: UUID) -> UUID:
    """One model step, `ask`. Nothing after it: the run ends with it."""
    workflow = await _bare_workflow(pool, scope)
    await _node(pool, workflow, "ask", "llm_call", task_type="extract")
    return await _release(pool, workflow)


async def _orphan(pool, system_pool, scope: UUID) -> UUID:
    """A run left at `running` with `ask` in flight, as a deploy leaves it."""
    workflow = await _asking_workflow(pool, scope)
    with pytest.raises(asyncio.CancelledError):
        await _start(pool, system_pool, workflow, {"llm_call": _dying})
    run_id = await _only_run(system_pool, workflow)
    assert (await _state(system_pool, run_id))[0::2] == ("running", ["running"]), (
        "the process died between claim and record")
    return run_id


async def _age(owner_pool, run_id: UUID, by: timedelta) -> None:
    """Move every timestamp of the run and its executions `by` into the past."""
    await owner_pool.execute(
        "UPDATE workflow_runs SET created_at = created_at - $2::interval, "
        "       started_at = started_at - $2::interval WHERE id = $1", run_id, by)
    await owner_pool.execute(
        "UPDATE node_executions SET started_at = started_at - $2::interval, "
        "       completed_at = completed_at - $2::interval WHERE run_id = $1", run_id, by)


async def _failures(system_pool, run_id: UUID) -> list[dict]:
    rows = await system_pool.fetch(
        "SELECT actor_id, payload::text AS payload FROM audit_log "
        "WHERE action = 'workflow.run_failed' AND target_ref = $1", f"workflow_run:{run_id}")
    return [{"actor_id": r["actor_id"], **json.loads(r["payload"])} for r in rows]


async def _executions(system_pool, run_id: UUID) -> list[dict]:
    rows = await system_pool.fetch(
        "SELECT status, error_message, output_data, completed_at FROM node_executions "
        "WHERE run_id = $1", run_id)
    return [dict(r) for r in rows]


async def _reap() -> dict[str, int]:
    return await reap(_database_url(), older_than=LIMIT, dry_run=False)


# ── the run whose process died ────────────────────────────────────────────────

@pytest.mark.req("REQ-RUN-005")
async def test_a_run_whose_process_died_mid_step_ends_failed_after_the_limit(
        pool, system_pool, owner_pool):
    """The failing case of CHY-326: before it, this run stayed `running` for good."""
    scope = await _scope(system_pool, content_days=_CONTENT_DAYS, trace_days=10 * _CONTENT_DAYS)
    run_id = await _orphan(pool, system_pool, scope)
    await _age(owner_pool, run_id, LIMIT + HOUR)

    counts = await _reap()

    status, error, _ = await _state(system_pool, run_id)
    assert status == "failed" and "did not return" in error
    [execution] = await _executions(system_pool, run_id)
    assert execution["status"] == "failed" and execution["completed_at"] is not None
    assert "did not return" in execution["error_message"]
    [entry] = await _failures(system_pool, run_id)
    assert entry["actor_id"] is None, "no person acted"
    assert (entry["cause"], entry["node_ref"], entry["from_status"]) == (
        "process_lost", "ask", "running")
    assert counts["runs_reaped"] >= 1
    # Within its content period the content stays; the purge counts the run
    # from now on, like every failed one.
    assert (await system_pool.fetchval(
        "SELECT content_purged_at FROM workflow_runs WHERE id = $1", run_id)) is None


@pytest.mark.req("REQ-RUN-005")
async def test_past_the_content_period_its_content_goes_at_once(pool, system_pool, owner_pool):
    """Counted from the last sign of life, the period has passed: left to the
    purge, the content would stay a whole period more."""
    scope = await _scope(system_pool, content_days=_CONTENT_DAYS, trace_days=10 * _CONTENT_DAYS)
    run_id = await _orphan(pool, system_pool, scope)
    await _age(owner_pool, run_id, (_CONTENT_DAYS + 1) * DAY)

    counts = await _reap()

    assert (await _state(system_pool, run_id))[0] == "failed"
    await _assert_cleared(system_pool, run_id)
    assert counts["runs_cleared"] >= 1
    # Why it ended stays in the log; the message went with the content.
    assert [e["cause"] for e in await _failures(system_pool, run_id)] == ["process_lost"]


@pytest.mark.req("REQ-RUN-005")
async def test_a_run_whose_process_died_between_steps_is_reaped_too(system_pool, owner_pool):
    """No execution in flight: the last one finished, the process died before
    the next round claimed anything. Nothing would advance this run either."""
    scope = await _scope(system_pool, content_days=_CONTENT_DAYS, trace_days=10 * _CONTENT_DAYS)
    workflow, node = await _purgeable_workflow(system_pool, scope)
    run_id = await _stored_run(system_pool, workflow, node, days_ago=1, status="running")
    await owner_pool.execute(
        "UPDATE node_executions SET started_at = now() - interval '1 day', "
        "       completed_at = now() - interval '1 day' WHERE run_id = $1", run_id)

    await _reap()

    assert (await _state(system_pool, run_id))[0] == "failed"
    [entry] = await _failures(system_pool, run_id)
    assert entry["cause"] == "process_lost" and entry["node_ref"] is None


# ── what is left alone ────────────────────────────────────────────────────────

async def test_within_the_limit_a_run_is_left_alone(pool, system_pool, owner_pool):
    """Counter-probe: a step may take long — a model that answers slowly, a
    fallback chain. Younger than the limit, the run may still be alive."""
    scope = await _scope(system_pool, content_days=_CONTENT_DAYS, trace_days=10 * _CONTENT_DAYS)
    run_id = await _orphan(pool, system_pool, scope)
    await _age(owner_pool, run_id, LIMIT - HOUR)

    await _reap()

    assert (await _state(system_pool, run_id))[0::2] == ("running", ["running"])
    assert await _failures(system_pool, run_id) == []


async def test_a_recent_sign_of_life_counts_not_the_start_of_the_run(system_pool, owner_pool):
    """The run is old, but a step finished an hour ago: the process lives."""
    scope = await _scope(system_pool, content_days=_CONTENT_DAYS, trace_days=10 * _CONTENT_DAYS)
    workflow, node = await _purgeable_workflow(system_pool, scope)
    run_id = await _stored_run(system_pool, workflow, node, days_ago=3, status="running")
    await owner_pool.execute(
        "UPDATE node_executions SET started_at = now() - interval '2 hours', "
        "       completed_at = now() - interval '1 hour' WHERE run_id = $1", run_id)

    await _reap()

    assert (await _state(system_pool, run_id))[0] == "running"


async def test_runs_at_a_gate_or_waiting_for_documents_are_not_reaped(
        pool, system_pool, owner_pool):
    """Neither has a process to lose: a gate is ended by `cc oversight expire`
    (CHY-254), a run waiting for documents by the purge (ADR-049)."""
    scope = await _scope(system_pool, content_days=_CONTENT_DAYS, trace_days=10 * _CONTENT_DAYS)
    at_gate = await _at_the_gate(pool, system_pool, await _gate_workflow(pool, scope),
                                 waited=2 * DAY, owner_pool=owner_pool)
    await _age(owner_pool, at_gate, 2 * DAY)
    workflow, node = await _purgeable_workflow(system_pool, scope)
    waiting = await _stored_run(system_pool, workflow, node, days_ago=2,
                                status="awaiting_documents")

    await _reap()

    assert (await _state(system_pool, at_gate))[0] == "awaiting_oversight"
    assert (await _state(system_pool, waiting))[0] == "awaiting_documents"


async def test_a_dry_run_counts_and_changes_nothing(pool, system_pool, owner_pool):
    scope = await _scope(system_pool, content_days=_CONTENT_DAYS, trace_days=10 * _CONTENT_DAYS)
    run_id = await _orphan(pool, system_pool, scope)
    await _age(owner_pool, run_id, (_CONTENT_DAYS + 1) * DAY)

    counts = await reap(_database_url(), older_than=LIMIT, dry_run=True)

    assert counts["runs_reaped"] >= 1 and counts["runs_cleared"] >= 1
    assert (await _state(system_pool, run_id))[0::2] == ("running", ["running"])
    assert await _failures(system_pool, run_id) == []


# ── a process taken for dead that answers after all ───────────────────────────

@pytest.mark.req("REQ-RUN-006")
async def test_the_late_answer_of_a_process_taken_for_dead_is_dropped(
        pool, system_pool, owner_pool):
    """The model answered after the limit, and the reaper came first. The
    answer is not written: the execution stays `failed`, the run stays
    `failed`, and it fails once — one entry, not a second for the same end."""
    scope = await _scope(system_pool, content_days=_CONTENT_DAYS, trace_days=10 * _CONTENT_DAYS)
    workflow = await _asking_workflow(pool, scope)

    async def slow(ctx: NodeContext) -> NodeResult:
        await _age(owner_pool, ctx.run_id, LIMIT + HOUR)
        await _reap()
        return NodeResult(output={"answer": "too late"})

    advance = await _start(pool, system_pool, workflow, {"llm_call": slow})

    assert advance.run.status == "failed"
    [execution] = await _executions(system_pool, advance.run.id)
    assert execution["status"] == "failed" and execution["output_data"] is None
    assert [e["cause"] for e in await _failures(system_pool, advance.run.id)] == ["process_lost"]


async def test_a_reaped_run_is_purged_with_its_period_like_a_failed_one(
        pool, system_pool, owner_pool):
    """After the reaper the run is `failed` and the purge applies to it."""
    scope = await _scope(system_pool, content_days=_CONTENT_DAYS, trace_days=10 * _CONTENT_DAYS)
    run_id = await _orphan(pool, system_pool, scope)
    await _age(owner_pool, run_id, LIMIT + HOUR)
    await _reap()
    await owner_pool.execute(
        "UPDATE workflow_runs SET completed_at = now() - make_interval(days => $2) "
        "WHERE id = $1", run_id, _CONTENT_DAYS + 1)

    await purge(_database_url(), dry_run=False)

    await _assert_cleared(system_pool, run_id)


@pytest.mark.req("REQ-RUN-005")
async def test_a_run_that_showed_life_after_it_was_found_is_left_alone(
        pool, system_pool, owner_pool, monkeypatch):
    """Found stale, then a step ended before the reaper took the lock — the
    process lived after all. Asked again under the lock, the run is not
    ended. Staged by handing the reaper a run as found that is fresh by now."""
    from contexts.orchestration import store

    scope = await _scope(system_pool, content_days=_CONTENT_DAYS, trace_days=10 * _CONTENT_DAYS)
    run_id = await _orphan(pool, system_pool, scope)
    found = store.stale_runs

    async def found_before_it_moved(conn, older_than, scope_ids, keep_days):
        rows = await found(conn, older_than, scope_ids, keep_days)
        last_seen = await system_pool.fetchval("SELECT now() - interval '7 hours'")
        return [*rows, {"run_id": run_id, "last_seen": last_seen, "content_due": False}]

    monkeypatch.setattr(store, "stale_runs", found_before_it_moved)

    await _reap()

    assert (await _state(system_pool, run_id))[0::2] == ("running", ["running"])
    assert await _failures(system_pool, run_id) == []
