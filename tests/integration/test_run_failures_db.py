"""
tests/integration/test_run_failures_db.py

Every failure after the claim ends the run in a recorded state, on a real
PostgreSQL (CHY-327, R2-04, R2-05, R2-07 of the code review).

The claim is committed in its own transaction before a node runs. Until
CHY-327 only an executor's exception was written down after that; these four
cases answered 500 and left run and execution at `running`, with nothing that
would ever advance them again. What only the database shows:

- PostgreSQL refuses `Infinity` and `\\u0000` in JSONB: the refusal happens
  while the result is recorded, in `_record`, and a fake store accepts both
- the run that does not settle is ended inside the advance's transaction and
  then raised — the end has to be committed, not rolled back with the raise
- a loop of three nodes with `loop_limit: 70` takes more than the 200 rounds
  that were fixed before, against the real tables and their counters
"""
from __future__ import annotations

import json
from functools import partial
from uuid import UUID

import asyncpg
import pytest

from api.v1._redaction import mapping_keys, policy_or_shipped
from contexts.orchestration import service as orchestration
from contexts.orchestration.errors import RunDidNotSettle
from contexts.orchestration.execution import ExecutorRegistry, NodeContext, NodeResult
from contexts.orchestration.schema import WorkflowRunStart
from tests.integration._callers import caller

pytestmark = pytest.mark.integration

FIGURES = {
    "bilanzsumme_current": 1e308, "eigenkapital_current": -1e308,
    "umlaufvermoegen_current": 1_500_000, "kurzfristige_verbindlichkeiten_current": 2_200_000,
    "kurzfristige_verbindlichkeiten_prior": 1_400_000, "umsatz_current": 6_000_000,
    "ebit_current": 150_000, "abschreibungen_current": 200_000,
}
WANTS_MORE = {"field": "node", "op": "eq", "value": "check"}


def _answering(output: dict):
    async def answer(_ctx: NodeContext) -> NodeResult:
        return NodeResult(output=output)
    return answer


async def _ok(ctx: NodeContext) -> NodeResult:
    return NodeResult(output={"node": ctx.node_ref})


async def _workflow(pool, scope: UUID) -> UUID:
    return await pool.fetchval(
        "INSERT INTO workflow_definitions (scope_id, name) VALUES ($1, 'it') RETURNING id", scope)


async def _node(pool, workflow: UUID, ref: str, node_type: str, **columns) -> UUID:
    names = ["workflow_id", "node_ref", "node_type", *columns]
    casts = ["", "", "", *("::text::jsonb" if k == "input_mapping" else "" for k in columns)]
    placeholders = ", ".join(f"${i}{cast}" for i, cast in enumerate(casts, start=1))
    return await pool.fetchval(
        f"INSERT INTO workflow_nodes ({', '.join(names)}) VALUES ({placeholders}) RETURNING id",
        workflow, ref, node_type, *columns.values())


async def _edge(pool, workflow: UUID, source: UUID, target: UUID, *,
                condition: dict | None = None, label: str | None = None,
                loop_limit: int | None = None) -> None:
    await pool.execute(
        "INSERT INTO workflow_connections (workflow_id, source_node_id, target_node_id, "
        "condition, label, loop_limit) VALUES ($1, $2, $3, $4::text::jsonb, $5, $6)",
        workflow, source, target, json.dumps(condition) if condition else None, label, loop_limit)


async def _release(pool, workflow: UUID) -> UUID:
    # Built as a draft and released afterwards: since 052 the database refuses
    # a node on a released workflow, also from a fixture. Released by SQL, not
    # by the activator — two of these graphs are ones it would refuse.
    await pool.execute("UPDATE workflow_definitions SET status = 'active' WHERE id = $1", workflow)
    return workflow


async def _start(pool, system_pool, workflow: UUID, executors: dict):
    engine = orchestration.Engine(
        registry=ExecutorRegistry(executors), pool=system_pool,
        placeholders=orchestration.Placeholders(
            policy_for=partial(policy_or_shipped, pool), keys=mapping_keys()),
    )
    return await orchestration.start_workflow_run(
        pool, caller("contributor"), workflow, WorkflowRunStart(input_data={}), engine=engine)


async def _state(system_pool, run_id: UUID) -> tuple[str, str | None, list[str]]:
    row = await system_pool.fetchrow(
        "SELECT status, error_message FROM workflow_runs WHERE id = $1", run_id)
    executions = await system_pool.fetch(
        "SELECT status FROM node_executions WHERE run_id = $1 ORDER BY started_at", run_id)
    return row["status"], row["error_message"], [e["status"] for e in executions]


async def _ended(system_pool, run_id: UUID) -> list[dict]:
    rows = await system_pool.fetch(
        "SELECT payload::text AS payload FROM audit_log "
        "WHERE action = 'workflow.run_failed' AND target_ref = $1", f"workflow_run:{run_id}")
    return [{k: v for k, v in json.loads(r["payload"]).items() if k in ("node_ref", "cause")}
            for r in rows]


async def _only_run(system_pool, workflow: UUID) -> UUID:
    return await system_pool.fetchval(
        "SELECT id FROM workflow_runs WHERE workflow_id = $1", workflow)


@pytest.mark.req("REQ-RUN-003")
async def test_a_step_that_overflows_fails_the_run_naming_the_field(pool, system_pool, scope):
    """R2-07: the inputs are finite, the difference is not; PostgreSQL would
    have refused the output. Now a named reason, and no 500."""
    workflow = await _workflow(pool, scope)
    extract = await _node(pool, workflow, "extract", "llm_call", task_type="extract")
    ratios = await _node(pool, workflow, "ratios", "compute", function="banking.ratios",
                         function_version=1, input_mapping=json.dumps({"kpis": "extract.data"}))
    await _edge(pool, workflow, extract, ratios)
    await _release(pool, workflow)

    advance = await _start(pool, system_pool, workflow,
                           {"llm_call": _answering({"data": FIGURES})})

    status, message, executions = await _state(system_pool, advance.run.id)
    assert status == "failed"
    assert "Node ratios failed: data.verschuldungsgrad is not a finite number" in message
    assert executions == ["complete", "failed"]
    assert await _ended(system_pool, advance.run.id) == [
        {"node_ref": "ratios", "cause": "node_failed"}]


@pytest.mark.req("REQ-RUN-001")
async def test_an_output_the_database_refuses_ends_the_run_and_stays_loud(
        pool, system_pool, scope):
    """R2-07, the general case: `_record` caught only a mapping that would not
    open. JSONB refuses `\\u0000` in a string — a byte a model can produce —
    and the refusal came while the result was recorded."""
    workflow = await _workflow(pool, scope)
    await _node(pool, workflow, "ask", "llm_call", task_type="extract")
    await _release(pool, workflow)

    with pytest.raises(asyncpg.PostgresError):
        await _start(pool, system_pool, workflow,
                     {"llm_call": _answering({"text": "before\x00after"})})

    status, message, executions = await _state(system_pool, await _only_run(system_pool, workflow))
    assert status == "failed"
    assert "unexpected error (" in message and "u0000" not in message
    assert executions == ["failed"]


@pytest.mark.req("REQ-RUN-002")
async def test_a_guard_written_as_a_string_takes_the_default(pool, system_pool, scope):
    """R2-04: `in` against `"low,medium"` where a list was meant, and a model
    that answers with a number. The guard does not hold; the default is taken."""
    workflow = await _workflow(pool, scope)
    ask = await _node(pool, workflow, "ask", "llm_call", task_type="extract")
    low = await _node(pool, workflow, "low", "tool_call")
    review = await _node(pool, workflow, "review", "human_review")
    await _edge(pool, workflow, ask, low,
                condition={"field": "data.score", "op": "in", "value": "low,medium"})
    await _edge(pool, workflow, ask, review, label="default")
    await _release(pool, workflow)

    advance = await _start(pool, system_pool, workflow, {
        "llm_call": _answering({"data": {"score": 3}}), "tool_call": _ok})

    assert advance.run.status == "awaiting_oversight", advance.run.error_message
    assert advance.executed == ("ask",)


@pytest.mark.req("REQ-RUN-004")
async def test_a_long_loop_within_its_limit_runs_its_course(pool, system_pool, scope):
    """R2-05, as the review wrote it: three nodes in a loop with `loop_limit:
    70` — 71 laps of three rounds, more than the 200 fixed before."""
    workflow = await _workflow(pool, scope)
    start = await _node(pool, workflow, "start", "tool_call")
    draft = await _node(pool, workflow, "draft", "tool_call")
    refine = await _node(pool, workflow, "refine", "tool_call")
    check = await _node(pool, workflow, "check", "tool_call")
    review = await _node(pool, workflow, "review", "human_review")
    await _edge(pool, workflow, start, draft)
    await _edge(pool, workflow, draft, refine)
    await _edge(pool, workflow, refine, check)
    await _edge(pool, workflow, check, draft, condition=WANTS_MORE, loop_limit=70)
    await _edge(pool, workflow, check, review, label="default")
    await _release(pool, workflow)

    advance = await _start(pool, system_pool, workflow, {"tool_call": _ok})

    assert advance.run.status == "awaiting_oversight", advance.run.error_message
    assert advance.executed.count("check") == 71
    assert advance.rounds > 200


@pytest.mark.req("REQ-RUN-004")
async def test_a_run_that_does_not_settle_is_failed_and_committed(pool, system_pool, scope):
    """A cycle without a limit, which the activator refuses, stands in for a
    bug in the state machine. The end is written in the advance's transaction
    and survives the raise."""
    workflow = await _workflow(pool, scope)
    start = await _node(pool, workflow, "start", "tool_call")
    a = await _node(pool, workflow, "a", "tool_call")
    b = await _node(pool, workflow, "b", "tool_call")
    await _edge(pool, workflow, start, a)
    await _edge(pool, workflow, a, b)
    await _edge(pool, workflow, b, a)
    await _release(pool, workflow)

    with pytest.raises(RunDidNotSettle):
        await _start(pool, system_pool, workflow, {"tool_call": _ok})

    run_id = await _only_run(system_pool, workflow)
    status, message, executions = await _state(system_pool, run_id)
    assert status == "failed"
    assert "after 6 rounds" in message
    assert "running" not in executions
    assert await _ended(system_pool, run_id) == [{"node_ref": None, "cause": "did_not_settle"}]
