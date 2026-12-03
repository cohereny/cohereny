"""
tests/integration/test_gxp_reasons_db.py

In GxP mode nothing is decided or changed without a reason, on a real
PostgreSQL (CHY-283).

Six writers, each shown three ways: without a reason in a GxP scope it is
refused and has written nothing; with one it goes through; and outside GxP
mode the same call without a reason is taken as before — the counter-probe
that the refusal is the mode's and not something else's.

  a decision at a gate            approved or rejected
  stopping a run
  a verdict on a sample           a workflow pass, and a direct call
  superseding a published block   `change_reason`
  a change of a retention period  set, and removed
  a new version of a workflow

Where the reason ends up differs, and the tests hold both halves (E3, decided
11.11.2026). At a gate, on a stop and on a sample it is the run's content:
stored with the run, cleared with it — the audit entry says `reason_given` and
names the row, never the text. For a block, a period and a version it is the
audit entry itself, so it is refused where the shipped redaction rules find an
identifier in it.

The mode is read when the decision is made (E5): the runs here reach their
gate first, and the scope is switched on while they wait.
"""
from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest

from contexts.orchestration import service as orchestration
from contexts.orchestration.schema import (
    OversightDecision,
    ReviewSampleVerdict,
    RunCancelRequest,
    WorkflowVersionCreate,
)
from contexts.repository import service as repository
from contexts.repository.schema import BlockCreate, BlockPatch
from kernel import gxp_mode, signatures
from kernel.errors import ReasonCarriesIdentifiers, ReasonRequiredInGxpMode
from kernel.schema import RetentionPolicySet
from tests.integration import _gxp
from tests.integration._callers import caller
from tests.integration._signing import sign
from tests.integration.test_direct_call_samples_db import _draw
from tests.integration.test_high_risk_retention_db import _child
from tests.integration.test_review_samples_db import drawn  # noqa: F401 -- fixture
from tests.integration.test_run_placeholders_db import (  # noqa: F401 -- fixtures
    _engine,
    _start,
    echo,
    people,
)
from tests.integration.test_workflow_versions_db import _released

pytestmark = [pytest.mark.integration, pytest.mark.req("REQ-GXP-004")]

ADMIN = caller("admin")
REASON = "figures checked against the batch record"
WITH_AN_ADDRESS = "as agreed with erika.probe@example.de"


async def _into_gxp_mode(pool, scope: UUID) -> None:
    """Switch a scope on that already holds an active workflow.

    The content period first, by an admin — otherwise the switch is refused
    (CHY-302, test_gxp_periods_db.py); set before the scope is in GxP mode, so
    it needs no reason yet. The reasons under test are the ones given after.
    """
    await _gxp.into_gxp_mode(pool, scope)


async def _audit(system_pool, action: str, target: str) -> list[dict]:
    rows = await system_pool.fetch(
        "SELECT payload::text AS payload FROM audit_log WHERE action = $1 AND target_ref = $2 "
        "ORDER BY created_at, id", action, target)
    return [json.loads(row["payload"]) for row in rows]


async def _refused(what: str, call) -> ReasonRequiredInGxpMode:
    """The refusal of `call`, checked for its cause: the same 422 could come
    from another rule, and the sentence is what tells them apart."""
    with pytest.raises(ReasonRequiredInGxpMode) as refused:
        await call
    assert refused.value.what == what
    return refused.value


# ── a decision at a gate ──────────────────────────────────────────────────────

async def _at_the_gate(pool, system_pool, scope, echo, people) -> UUID:  # noqa: F811
    """A run at a gate whose decision is a signature in GxP mode: the gate
    carries the meaning one needs (CHY-281)."""
    advance = await _start(pool, system_pool, scope, echo,
                           email=f"erika.{uuid4().hex[:8]}@example.de", starter=people.starter,
                           signature_meaning="approval")
    assert advance.run.status == "awaiting_oversight", advance.run
    return advance.run.id


async def _decide(pool, system_pool, who, run_id: UUID, decision: str, reason: str | None = None):
    """A decision as a client sends it under the rules of chains A and B
    together: naming the input it is given on (CHY-282) and, in GxP mode,
    asked for and signed in for (CHY-280). Complete but for what the test
    varies — the reason — so that a refusal is the reason's and no other rule's.
    """
    gate = await system_pool.fetchrow(
        "SELECT e.input_data, d.scope_id FROM node_executions e "
        "JOIN workflow_runs r ON r.id = e.run_id "
        "JOIN workflow_definitions d ON d.id = r.workflow_id "
        "WHERE e.run_id = $1 AND e.status = 'running'", run_id)
    gate_input = gate["input_data"]
    body = OversightDecision(decision=decision, reason=reason,
                             content_sha256=signatures.content_checksum(
                                 json.loads(gate_input) if isinstance(gate_input, str)
                                 else gate_input))
    engine = _engine(pool, system_pool)
    if await gxp_mode.gxp_mode_of(system_pool, gate["scope_id"]):
        return await sign(pool, who, run_id, body, engine=engine)
    return await orchestration.record_oversight(pool, who, run_id, body, engine=engine)


async def _votes(system_pool, run_id: UUID) -> list:
    return await system_pool.fetch(
        "SELECT v.execution_id, v.actor_id, v.decision, v.reason FROM review_votes v "
        "JOIN node_executions e ON e.id = v.execution_id WHERE e.run_id = $1", run_id)


@pytest.mark.parametrize("decision", ["approved", "rejected"])
@pytest.mark.parametrize("reason", [None, "", "   "])
async def test_a_decision_at_a_gate_in_gxp_mode_is_refused_without_a_reason(
        pool, system_pool, scope, echo, people, decision, reason):  # noqa: F811
    """Approval and rejection alike; whitespace is not a reason. The run was
    waiting when the scope was switched on, and is held to the rule (E5).
    Signed as GxP mode asks, so only the reason is missing. Nothing of the
    decision is written: no vote, no entry, the run still waits."""
    run_id = await _at_the_gate(pool, system_pool, scope, echo, people)
    await _into_gxp_mode(pool, scope)

    await _refused("a decision at a gate",
                   _decide(pool, system_pool, people.reviewer, run_id, decision, reason))

    assert await _votes(system_pool, run_id) == []
    assert await _audit(system_pool, "workflow.run_oversight_decided",
                        f"workflow_run:{run_id}") == []
    assert await system_pool.fetchval(
        "SELECT status FROM workflow_runs WHERE id = $1", run_id) == "awaiting_oversight"


async def test_with_a_reason_the_decision_is_taken_and_the_entry_points_at_the_vote(
        pool, system_pool, scope, echo, people):  # noqa: F811
    """The reason is the vote's, not the log's (E3): the entry says that there
    is one and carries the key of the row that holds it."""
    run_id = await _at_the_gate(pool, system_pool, scope, echo, people)
    await _into_gxp_mode(pool, scope)

    advance = await _decide(pool, system_pool, people.reviewer, run_id, "rejected", REASON)

    assert advance.run.status == "rejected"
    [vote] = await _votes(system_pool, run_id)
    assert (vote["decision"], vote["reason"]) == ("rejected", REASON)
    [entry] = await _audit(system_pool, "workflow.run_oversight_decided", f"workflow_run:{run_id}")
    assert entry["reason_given"] is True
    assert entry["execution_id"] == str(vote["execution_id"])
    assert REASON not in json.dumps(entry)


async def test_outside_gxp_mode_a_decision_needs_no_reason(
        pool, system_pool, scope, echo, people):  # noqa: F811
    """Counter-probe: the same gate, the same call, no GxP mode. The vote is
    taken — the first of the two this unclassified workflow's gate asks for."""
    run_id = await _at_the_gate(pool, system_pool, scope, echo, people)

    await _decide(pool, system_pool, people.reviewer, run_id, "approved")

    [vote] = await _votes(system_pool, run_id)
    assert (vote["decision"], vote["reason"]) == ("approved", None)
    [entry] = await _audit(system_pool, "workflow.run_oversight_decided", f"workflow_run:{run_id}")
    assert entry["reason_given"] is False


# ── stopping a run ────────────────────────────────────────────────────────────

async def _cancel(pool, system_pool, who, run_id: UUID, reason: str | None = None):
    return await orchestration.cancel_run(pool, who, run_id, RunCancelRequest(reason=reason),
                                          engine=_engine(pool, system_pool))


async def test_stopping_a_run_in_gxp_mode_is_refused_without_a_reason_and_taken_with_one(
        pool, system_pool, scope, echo, people):  # noqa: F811
    run_id = await _at_the_gate(pool, system_pool, scope, echo, people)
    await _into_gxp_mode(pool, scope)

    await _refused("stopping a run", _cancel(pool, system_pool, people.starter, run_id))
    assert await system_pool.fetchval(
        "SELECT status FROM workflow_runs WHERE id = $1", run_id) == "awaiting_oversight"
    assert await _audit(system_pool, "workflow.run_cancelled", f"workflow_run:{run_id}") == []

    out = await _cancel(pool, system_pool, people.starter, run_id, REASON)
    assert out.status == "cancelled"
    [entry] = await _audit(system_pool, "workflow.run_cancelled", f"workflow_run:{run_id}")
    assert entry["reason_given"] is True
    assert REASON not in json.dumps(entry)
    assert await system_pool.fetchval(
        "SELECT error_message FROM workflow_runs WHERE id = $1", run_id) == REASON


async def test_outside_gxp_mode_a_run_is_stopped_without_a_reason(
        pool, system_pool, scope, echo, people):  # noqa: F811
    """Counter-probe."""
    run_id = await _at_the_gate(pool, system_pool, scope, echo, people)
    assert (await _cancel(pool, system_pool, people.starter, run_id)).status == "cancelled"
    [entry] = await _audit(system_pool, "workflow.run_cancelled", f"workflow_run:{run_id}")
    assert entry["reason_given"] is False


# ── a verdict on a sample ─────────────────────────────────────────────────────

async def _judge(pool, system_pool, who, sample_id: UUID, verdict: str, reason: str | None = None):
    """The judged sample; whether its originator judged it (`self_approved`,
    CHY-275) is tests/integration/test_who_decides_db.py's."""
    return (await orchestration.judge_sample(
        pool, who, sample_id, ReviewSampleVerdict(verdict=verdict, reason=reason),
        placeholders=_engine(pool, system_pool).placeholders)).sample


@pytest.mark.parametrize("verdict", ["confirmed", "objected"])
async def test_a_verdict_on_a_workflow_pass_in_gxp_mode_needs_a_reason(
        pool, system_pool, scope, people, drawn, verdict):  # noqa: F811
    run_id, execution_id = drawn
    await _into_gxp_mode(pool, scope)

    await _refused("a verdict on a sample",
                   _judge(pool, system_pool, people.reviewer, execution_id, verdict))
    assert await system_pool.fetchval(
        "SELECT verdict FROM review_samples WHERE execution_id = $1", execution_id) is None

    out = await _judge(pool, system_pool, people.reviewer, execution_id, verdict, REASON)
    assert out.verdict == verdict
    [entry] = await _audit(system_pool, "workflow.sample_reviewed", f"workflow_run:{run_id}")
    assert (entry["reason_given"], entry["sample_id"]) == (True, str(execution_id))
    assert REASON not in json.dumps(entry)
    assert await system_pool.fetchval(
        "SELECT reason FROM review_samples WHERE execution_id = $1", execution_id) == REASON


async def test_a_verdict_on_a_direct_call_in_gxp_mode_needs_a_reason(
        pool, system_pool, scope, people):  # noqa: F811
    sample_id = await _draw(pool, scope, people.starter)
    await _gxp.switch_on(pool, scope)

    await _refused("a verdict on a sample",
                   _judge(pool, system_pool, people.reviewer, sample_id, "objected"))
    assert await system_pool.fetchval(
        "SELECT verdict FROM direct_call_samples WHERE id = $1", sample_id) is None

    out = await _judge(pool, system_pool, people.reviewer, sample_id, "objected", REASON)
    assert out.verdict == "objected"
    [entry] = await _audit(system_pool, "direct_call.sample_reviewed",
                           f"direct_call_sample:{sample_id}")
    assert entry["reason_given"] is True
    assert REASON not in json.dumps(entry)


async def test_outside_gxp_mode_a_verdict_needs_no_reason(
        pool, system_pool, scope, people):  # noqa: F811
    """Counter-probe, on the direct call; the workflow pass has its own in
    test_review_samples_db.py."""
    sample_id = await _draw(pool, scope, people.starter)
    out = await _judge(pool, system_pool, people.reviewer, sample_id, "confirmed")
    assert out.verdict == "confirmed"


# ── superseding a published block ─────────────────────────────────────────────

async def _published(pool, redis, scope: UUID):
    """An active block in a strict scope: written, submitted, approved."""
    author = caller("contributor")
    block = await repository.create_block(pool, redis, author, BlockCreate(
        scope_id=scope, block_type="system_prompt", content="Answer briefly."))
    await repository.transition(pool, redis, author, block.block_id, "submit", expected_version=1)
    await repository.approve(pool, redis, caller("reviewer"), block.block_id, expected_version=1)
    return author, block.block_id


async def _versions(pool, block_id: UUID) -> int:
    return await pool.fetchval(
        "SELECT count(*) FROM context_blocks WHERE block_id = $1", block_id)


async def test_superseding_a_published_block_in_gxp_mode_needs_a_reason(pool, redis, scope):
    author, block_id = await _published(pool, redis, scope)
    await _gxp.switch_on(pool, scope)

    refusal = await _refused("a change to a published block", repository.patch_block(
        pool, redis, author, block_id, BlockPatch(content="Answer at length.")))
    assert refusal.field == "change_reason"
    assert await _versions(pool, block_id) == 1

    out, superseded = await repository.patch_block(
        pool, redis, author, block_id,
        BlockPatch(content="Answer at length.", change_reason=REASON))
    assert (superseded, out.version) == (True, 2)
    [entry] = await _audit(pool, "block.superseded", f"block:{block_id}")
    assert entry["change_reason"] == REASON


async def test_editing_a_draft_in_gxp_mode_takes_no_reason(pool, redis, scope):
    """Positive case: a draft was never published, so there is no record that
    changed and nothing to explain — in GxP mode as outside it."""
    await _gxp.switch_on(pool, scope)
    author = caller("contributor")
    block = await repository.create_block(pool, redis, author, BlockCreate(
        scope_id=scope, block_type="system_prompt", content="Answer briefly."))
    out, superseded = await repository.patch_block(
        pool, redis, author, block.block_id, BlockPatch(content="Answer at length."))
    assert (superseded, out.version, out.content) == (False, 1, "Answer at length.")


async def test_outside_gxp_mode_a_published_block_is_superseded_without_a_reason(
        pool, redis, scope):
    """Counter-probe."""
    author, block_id = await _published(pool, redis, scope)
    _, superseded = await repository.patch_block(
        pool, redis, author, block_id, BlockPatch(content="Answer at length."))
    assert superseded is True


async def test_a_blocks_reason_that_carries_an_identifier_is_refused_in_any_scope(
        pool, redis, scope):
    """Both reasons of a block land in the audit log for good: the one of a
    superseding change and the one of a rejection. Neither scope is in GxP
    mode — the log is kept for good everywhere."""
    author, block_id = await _published(pool, redis, scope)
    with pytest.raises(ReasonCarriesIdentifiers) as refused:
        await repository.patch_block(
            pool, redis, author, block_id,
            BlockPatch(content="Answer at length.", change_reason=WITH_AN_ADDRESS))
    assert refused.value.categories == ("EMAIL",)
    assert await _versions(pool, block_id) == 1

    draft = await repository.create_block(pool, redis, author, BlockCreate(
        scope_id=scope, block_type="system_prompt", content="Another one."))
    await repository.transition(pool, redis, author, draft.block_id, "submit", expected_version=1)
    with pytest.raises(ReasonCarriesIdentifiers):
        await repository.transition(pool, redis, caller("reviewer"), draft.block_id, "reject",
                                    expected_version=1, reason=WITH_AN_ADDRESS)
    assert await pool.fetchval(
        "SELECT status FROM context_blocks WHERE block_id = $1", draft.block_id) == "pending_review"

    rejected = await repository.transition(
        pool, redis, caller("reviewer"), draft.block_id, "reject",
        expected_version=1, reason="too vague to review")
    assert rejected.status == "rejected"


# ── a change of a retention period ────────────────────────────────────────────

async def _own_period(pool, scope: UUID, retention_class: str = "run_trace") -> int | None:
    """The scope's own period, or -1 where it has none."""
    row = await pool.fetchrow(
        "SELECT keep_days FROM retention_policies WHERE retention_class = $1 AND scope_id = $2",
        retention_class, scope)
    return -1 if row is None else row["keep_days"]


async def _set(pool, scope: UUID | None, days: int, reason: str | None = None):
    return await _gxp.set_policy(pool, ADMIN, "run_trace",
                                 RetentionPolicySet(scope_id=scope, keep_days=days, reason=reason))


@pytest.mark.parametrize("declared", ["on the GxP scope", "on the scope above it"])
async def test_a_period_that_reaches_a_gxp_scope_is_not_changed_without_a_reason(
        pool, scope, declared):
    """Which mode counts is decided by what the period reaches: set on the
    organisation, it applies in the project below, which is in GxP mode."""
    project = await _child(pool, scope)
    await _gxp.switch_on(pool, project)
    target = project if declared == "on the GxP scope" else scope

    await _refused("a change of a retention period", _set(pool, target, 400))
    assert await _own_period(pool, target) == -1

    await _set(pool, target, 400, REASON)
    assert await _own_period(pool, target) == 400
    [entry] = [e for e in await _audit(pool, "retention.policy_changed", "retention:run_trace")
               if e["scope_id"] == str(target)]
    assert (entry["to_keep_days"], entry["reason"]) == (400, REASON)


async def test_a_period_that_reaches_no_gxp_scope_needs_no_reason(pool, scope):
    """Counter-probe: a sibling of the GxP scope, under the same organisation."""
    in_gxp, sibling = await _child(pool, scope), await _child(pool, scope)
    await _gxp.switch_on(pool, in_gxp)
    await _set(pool, sibling, 400)
    assert await _own_period(pool, sibling) == 400


async def test_the_installation_wide_period_needs_a_reason_once_any_scope_is_in_gxp_mode(
        pool, scope):
    """It reaches every scope that sets none of its own. Only the refusal is
    shown here: the installation-wide rows are shared by the whole suite, and
    the `finally` puts the shipped row back should the refusal ever fail."""
    await _gxp.switch_on(pool, scope)
    try:
        await _refused("a change of a retention period", _set(pool, None, 183))
    finally:
        await pool.execute(
            "UPDATE retention_policies SET keep_days = 183, set_by = NULL "
            "WHERE retention_class = 'run_trace' AND scope_id IS NULL")
    assert await pool.fetchval(
        "SELECT set_by FROM retention_policies "
        "WHERE retention_class = 'run_trace' AND scope_id IS NULL") is None


async def test_removing_a_period_is_a_change_like_any_other(pool, scope):
    await _gxp.switch_on(pool, scope)
    await _set(pool, scope, 400, REASON)

    await _refused("a change of a retention period",
                   _gxp.remove_override(pool, ADMIN, "run_trace", scope))
    assert await _own_period(pool, scope) == 400

    await _gxp.remove_override(pool, ADMIN, "run_trace", scope, reason=REASON)
    assert await _own_period(pool, scope) == -1
    removal = [e for e in await _audit(pool, "retention.policy_changed", "retention:run_trace")
               if e["scope_id"] == str(scope) and e.get("removed")]
    assert [e["reason"] for e in removal] == [REASON]


async def test_a_periods_reason_that_carries_an_identifier_is_refused_in_any_scope(pool, scope):
    """It goes into the audit log, which is kept for good — GxP mode or not."""
    with pytest.raises(ReasonCarriesIdentifiers) as refused:
        await _set(pool, scope, 400, WITH_AN_ADDRESS)
    assert refused.value.categories == ("EMAIL",)
    assert await _own_period(pool, scope) == -1

    await _set(pool, scope, 400, REASON)
    with pytest.raises(ReasonCarriesIdentifiers):
        await _gxp.remove_override(pool, ADMIN, "run_trace", scope, reason=WITH_AN_ADDRESS)
    assert await _own_period(pool, scope) == 400


# ── a new version of a workflow ───────────────────────────────────────────────

async def _lines(pool, workflow_id: UUID) -> int:
    return await pool.fetchval(
        "SELECT count(*) FROM workflow_definitions WHERE lineage_id = "
        "(SELECT lineage_id FROM workflow_definitions WHERE id = $1)", workflow_id)


async def _new_version(pool, source: UUID, reason: str | None = None):
    return await orchestration.create_version(
        pool, caller("contributor"), source, WorkflowVersionCreate(reason=reason))


async def test_a_new_version_of_a_workflow_in_gxp_mode_needs_a_reason(pool, scope):
    source = await _released(pool, scope)
    await _into_gxp_mode(pool, scope)

    await _refused("a new version of a workflow", _new_version(pool, source))
    assert await _lines(pool, source) == 1

    version = await _new_version(pool, source, REASON)
    assert version.version == 2
    [entry] = await _audit(pool, "workflow.version_created", f"workflow:{version.id}")
    assert entry["reason"] == REASON


async def test_outside_gxp_mode_a_new_version_needs_no_reason(pool, scope):
    """Counter-probe."""
    source = await _released(pool, scope)
    assert (await _new_version(pool, source)).version == 2


# ── the question itself ───────────────────────────────────────────────────────

async def test_the_reason_is_asked_of_the_scope_as_it_is_now(pool, scope):
    """`require_reason` on a connection: off, then on — and inherited below."""
    project = await _child(pool, scope)
    async with pool.acquire() as conn:
        await gxp_mode.require_reason(conn, project, None, what="this")
        await _gxp.switch_on(pool, scope)
        with pytest.raises(ReasonRequiredInGxpMode):
            await gxp_mode.require_reason(conn, project, None, what="this")
        await gxp_mode.require_reason(conn, project, REASON, what="this")
