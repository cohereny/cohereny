"""
tests/integration/test_who_decides_db.py

Who is too close to a result to decide on it, on a real PostgreSQL
(CHY-275 part 2, CHY-284).

The rule itself is pure and has its tests without a database
(tests/test_decider.py). What only the database shows:

- the mode is read from the real scope chain, at the moment of the decision:
  a run that reached its gate before the switch is decided under it (E5), and
  a workflow in a scope below a GxP scope is in GxP mode without a row of its own
- a refusal writes nothing: no vote, no verdict, no audit entry, and the gate
  or the sample stays open for a person who may decide
- the line of runs above a sub-workflow run is read under row security
  (migration 035): the starter of the parent run is found, and a parent the
  person deciding may not see is reported as not established — not read around
- the mark lands in the audit entry as written: `self_approved` true, false or
  null, on all three actions

The gate workflow and the echo model are those of test_run_placeholders_db.py,
the sample gate that of test_review_samples_db.py, the direct call that of
test_direct_call_samples_db.py.
"""
from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest

from contexts.orchestration import service as orchestration
from contexts.orchestration.errors import (
    AdminMayNotDecide,
    StarterMayNotDecide,
    StarterNotEstablished,
)
from contexts.orchestration.schema import (
    OversightDecision,
    ReviewSampleVerdict,
    WorkflowRunStart,
)
from kernel import signatures
from kernel.identity import resolve_actor
from tests.integration._callers import Caller, caller
from tests.integration._signing import sign
from tests.integration.test_direct_call_risk_db import _child
from tests.integration.test_direct_call_samples_db import _draw
from tests.integration._gxp import REASON, into_gxp_mode
from tests.integration.test_review_samples_db import _classify
from tests.integration.test_review_samples_db import _start as _start_sampled
from tests.integration.test_review_samples_db import _workflow as _sample_workflow
from tests.integration.test_run_placeholders_db import (  # noqa: F401 -- fixtures
    _engine,
    _workflow,
    echo,
)

pytestmark = pytest.mark.integration

GATE_DECIDED = "workflow.run_oversight_decided"
PASS_REVIEWED = "workflow.sample_reviewed"  # noqa: S105 -- an audit action, not a secret
CALL_REVIEWED = "direct_call.sample_reviewed"


# ── who is asking ─────────────────────────────────────────────────────────────

async def _member(pool, scope: UUID, role: str = "reviewer", groups=None) -> Caller:
    """A new person with a current membership in `scope`."""
    who = caller(role) if groups is None else Caller(
        sub=f"it-{uuid4().hex}", username="it both", groups=groups)
    actor = await resolve_actor(pool, who)
    await pool.execute(
        "INSERT INTO scope_memberships (id, scope_id, actor_id, role) VALUES ($1, $2, $3, $4)",
        uuid4(), scope, actor.id, "reviewer")
    return who


async def _root_scope(pool) -> UUID:
    scope_id = uuid4()
    await pool.execute(
        "INSERT INTO scope_nodes (id, scope_path, node_type, name) "
        "VALUES ($1, $2::ltree, 'org', 'it')", scope_id, f"org_{scope_id.hex}")
    return scope_id


# ── a run at its gate ─────────────────────────────────────────────────────────

async def _at_the_gate(pool, system_pool, owner_pool, scope: UUID, echo_model, starter) -> UUID:
    """A run of draft → revise → approve, waiting at `approve`.

    Classified so that one approval closes the gate: what is shown here is who
    may give it, not how many are needed.
    """
    await _classify(owner_pool, scope, "internal")
    # A meaning on the gate, so that in GxP mode a decision there can be the
    # signature it then is (CHY-281).
    workflow = await _workflow(pool, scope, risk_class="limited", signature_meaning="approval")
    advance = await orchestration.start_workflow_run(
        pool, starter, workflow,
        WorkflowRunStart(input_data={"letter": f"Bitte an {echo_model.name} schreiben.",
                                     "identifiers_to_redact": {"PERSON": [echo_model.name]}}),
        engine=_engine(pool, system_pool))
    assert advance.run.status == "awaiting_oversight", advance.run
    return advance.run.id


async def _decide(pool, system_pool, who, run_id: UUID, decision: str = "approved", *,
                  signed: bool = False):
    """A decision naming the input it is given on, as GxP mode asks (CHY-282),
    with a reason, as GxP mode asks as well (CHY-283) — given in both modes,
    so that a refusal here is the rule of who decides and nothing it lacks.

    `signed`: asked for and signed in for, as a signature in GxP mode has to
    be (CHY-280). Without, the decision goes to record_oversight as it is —
    which is where the refusals of who decides are asked, before the reason
    and the sign-in.
    """
    gate_input = await system_pool.fetchval(
        "SELECT input_data FROM node_executions WHERE run_id = $1 AND status = 'running'",
        run_id)
    body = OversightDecision(decision=decision, reason=REASON,
                             content_sha256=signatures.content_checksum(
                                 json.loads(gate_input) if isinstance(gate_input, str)
                                 else gate_input))
    if signed:
        return await sign(pool, who, run_id, body, engine=_engine(pool, system_pool))
    return await orchestration.record_oversight(pool, who, run_id, body,
                                                engine=_engine(pool, system_pool))


async def _entries(system_pool, action: str, target: str) -> list[dict]:
    rows = await system_pool.fetch(
        "SELECT actor_id, payload FROM audit_log WHERE action = $1 AND target_ref = $2 "
        "ORDER BY created_at", action, target)
    return [dict(row) for row in rows]


async def _gate_is_untouched(system_pool, run_id: UUID) -> bool:
    """Still waiting, and nothing recorded about a decision."""
    status = await system_pool.fetchval("SELECT status FROM workflow_runs WHERE id = $1", run_id)
    votes = await system_pool.fetchval(
        "SELECT count(*) FROM review_votes v JOIN node_executions e ON e.id = v.execution_id "
        "WHERE e.run_id = $1", run_id)
    entries = await _entries(system_pool, GATE_DECIDED, f"workflow_run:{run_id}")
    return (status, votes, entries) == ("awaiting_oversight", 0, [])


async def _under_a_parent(system_pool, run_id: UUID, *, workflow: UUID, started_by: UUID) -> UUID:
    """Make `run_id` the run of a sub-workflow: a parent run of `workflow`
    started by `started_by`, as a sub_workflow node would leave the two rows.

    Written as the engine would write them — the executor that does is not
    built yet (arc42 §5.6); the columns have been there since migration 018.
    """
    parent = await system_pool.fetchval(
        "INSERT INTO workflow_runs (workflow_id, workflow_version, actor_id, status) "
        "VALUES ($1, 1, $2, 'running') RETURNING id", workflow, started_by)
    await system_pool.execute(
        "UPDATE workflow_runs SET parent_run_id = $2 WHERE id = $1", run_id, parent)
    return parent


# ── the starter at the gate (E4) ──────────────────────────────────────────────

@pytest.mark.req("REQ-GXP-003")
async def test_in_gxp_mode_the_starter_is_refused_also_for_a_run_already_waiting(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """E5: the run reached the gate before the scope was switched on."""
    starter, reviewer = await _member(pool, scope), await _member(pool, scope)
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo, starter)
    await into_gxp_mode(pool, scope)

    for decision in ("approved", "rejected"):
        with pytest.raises(StarterMayNotDecide):
            await _decide(pool, system_pool, starter, run_id, decision)
    assert await _gate_is_untouched(system_pool, run_id)

    advance = await _decide(pool, system_pool, reviewer, run_id, signed=True)
    assert advance.run.status == "complete", "somebody else still can"
    assert advance.self_approved is False
    [entry] = await _entries(system_pool, GATE_DECIDED, f"workflow_run:{run_id}")
    assert entry["payload"]["self_approved"] is False


@pytest.mark.req("REQ-GXP-003")
async def test_a_scope_below_a_gxp_scope_refuses_the_starter_too(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """The mode is inherited (REQ-GXP-001); the gate reads the whole chain."""
    project = await _child(pool, scope)
    starter = await _member(pool, project)
    run_id = await _at_the_gate(pool, system_pool, owner_pool, project, echo, starter)
    await into_gxp_mode(pool, scope)
    with pytest.raises(StarterMayNotDecide):
        await _decide(pool, system_pool, starter, run_id)
    assert await _gate_is_untouched(system_pool, run_id)


@pytest.mark.req("REQ-GXP-003")
async def test_outside_gxp_mode_the_starters_approval_goes_through_and_is_marked(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    starter = await _member(pool, scope)
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo, starter)
    advance = await _decide(pool, system_pool, starter, run_id)
    assert advance.run.status == "complete"
    assert advance.self_approved is True
    [entry] = await _entries(system_pool, GATE_DECIDED, f"workflow_run:{run_id}")
    assert entry["actor_id"] == (await resolve_actor(pool, starter)).id
    assert entry["payload"]["self_approved"] is True


async def test_outside_gxp_mode_somebody_elses_approval_is_not_marked(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """Counter-probe: the mark tells the two apart."""
    starter, reviewer = await _member(pool, scope), await _member(pool, scope)
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo, starter)
    advance = await _decide(pool, system_pool, reviewer, run_id)
    assert advance.self_approved is False
    [entry] = await _entries(system_pool, GATE_DECIDED, f"workflow_run:{run_id}")
    assert entry["payload"]["self_approved"] is False


# ── the runs above (E4: the starter of the parent run counts) ─────────────────

@pytest.mark.req("REQ-GXP-003")
async def test_in_gxp_mode_the_starter_of_the_parent_run_is_refused(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    starter, above, reviewer = [await _member(pool, scope) for _ in range(3)]
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo, starter)
    await _under_a_parent(system_pool, run_id, workflow=await _workflow(pool, scope),
                          started_by=(await resolve_actor(pool, above)).id)
    await into_gxp_mode(pool, scope)

    with pytest.raises(StarterMayNotDecide):
        await _decide(pool, system_pool, above, run_id)
    assert await _gate_is_untouched(system_pool, run_id)
    assert (await _decide(pool, system_pool, reviewer, run_id, signed=True)).run.status == "complete"


@pytest.mark.req("REQ-GXP-003")
async def test_outside_gxp_mode_the_starter_of_the_parent_run_is_marked(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    starter, above = await _member(pool, scope), await _member(pool, scope)
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo, starter)
    await _under_a_parent(system_pool, run_id, workflow=await _workflow(pool, scope),
                          started_by=(await resolve_actor(pool, above)).id)
    advance = await _decide(pool, system_pool, above, run_id)
    assert advance.self_approved is True


@pytest.mark.req("REQ-GXP-003")
async def test_in_gxp_mode_a_parent_run_out_of_sight_refuses_until_someone_sees_it(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """The parent runs in another scope. A reviewer of this scope alone cannot
    read it — row security, not this code, hides the row — so who started the
    line is not established for them; a reviewer of both scopes reads it and
    decides."""
    elsewhere = await _root_scope(pool)
    starter, reviewer = await _member(pool, scope), await _member(pool, scope)
    of_both = await _member(pool, scope)
    await pool.execute(
        "INSERT INTO scope_memberships (id, scope_id, actor_id, role) VALUES ($1, $2, $3, $4)",
        uuid4(), elsewhere, (await resolve_actor(pool, of_both)).id, "reviewer")
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo, starter)
    await _under_a_parent(system_pool, run_id, workflow=await _workflow(pool, elsewhere),
                          started_by=(await resolve_actor(pool, caller("contributor"))).id)
    await into_gxp_mode(pool, scope)

    with pytest.raises(StarterNotEstablished):
        await _decide(pool, system_pool, reviewer, run_id)
    assert await _gate_is_untouched(system_pool, run_id)
    assert (await _decide(pool, system_pool, of_both, run_id, signed=True)).run.status == "complete"


async def test_outside_gxp_mode_a_parent_run_out_of_sight_is_recorded_as_not_known(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """null in the entry, not false: nobody checked who started the line."""
    elsewhere = await _root_scope(pool)
    starter, reviewer = await _member(pool, scope), await _member(pool, scope)
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo, starter)
    await _under_a_parent(system_pool, run_id, workflow=await _workflow(pool, elsewhere),
                          started_by=(await resolve_actor(pool, caller("contributor"))).id)
    advance = await _decide(pool, system_pool, reviewer, run_id)
    assert advance.run.status == "complete"
    assert advance.self_approved is False, "no notice for what is not known"
    [entry] = await _entries(system_pool, GATE_DECIDED, f"workflow_run:{run_id}")
    assert entry["payload"]["self_approved"] is None


# ── admin at the gate (CHY-284) ───────────────────────────────────────────────

@pytest.mark.req("REQ-GXP-006")
async def test_in_gxp_mode_an_admin_is_refused_whatever_else_they_are(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """Plain admin, and admin who is also in chy-reviewers and a member of the
    scope as reviewer: the groups collapse to the highest role, and that role
    does not decide here."""
    starter, reviewer = await _member(pool, scope), await _member(pool, scope)
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo, starter)
    await into_gxp_mode(pool, scope)

    plain = caller("admin")
    also_reviewer = await _member(pool, scope, groups=["chy-admins", "chy-reviewers"])
    assert (await resolve_actor(pool, also_reviewer)).role == "admin"
    for admin in (plain, also_reviewer):
        for decision in ("approved", "rejected"):
            with pytest.raises(AdminMayNotDecide):
                await _decide(pool, system_pool, admin, run_id, decision)
    assert await _gate_is_untouched(system_pool, run_id)
    assert (await _decide(pool, system_pool, reviewer, run_id, signed=True)).run.status == "complete"


async def test_outside_gxp_mode_an_admin_decides(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """Counter-probe: the mode switches the rule on."""
    starter = await _member(pool, scope)
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo, starter)
    advance = await _decide(pool, system_pool, caller("admin"), run_id)
    assert advance.run.status == "complete"
    assert advance.self_approved is False


# ── a drawn pass of a sample gate ─────────────────────────────────────────────

async def _drawn_pass(pool, system_pool, owner_pool, scope: UUID, echo_model, starter) -> UUID:
    await _classify(owner_pool, scope, "internal")
    advance = await _start_sampled(pool, system_pool, await _sample_workflow(pool, scope),
                                   starter, echo_model)
    assert advance.run.status == "complete", advance.run
    return await system_pool.fetchval(
        "SELECT execution_id FROM review_samples WHERE run_id = $1", advance.run.id)


async def _judge(pool, system_pool, who, sample_id: UUID, verdict: str = "confirmed"):
    """A verdict with a reason, as GxP mode asks (CHY-283): who may judge is
    refused before the reason is asked, and with one the refusal is theirs."""
    return await orchestration.judge_sample(
        pool, who, sample_id, ReviewSampleVerdict(verdict=verdict, reason=REASON),
        placeholders=_engine(pool, system_pool).placeholders)


@pytest.mark.req("REQ-GXP-003", "REQ-GXP-006")
async def test_in_gxp_mode_neither_the_starter_nor_an_admin_judges_a_drawn_pass(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    starter, reviewer = await _member(pool, scope), await _member(pool, scope)
    sample_id = await _drawn_pass(pool, system_pool, owner_pool, scope, echo, starter)
    run_id = await system_pool.fetchval(
        "SELECT run_id FROM review_samples WHERE execution_id = $1", sample_id)
    await into_gxp_mode(pool, scope)

    for verdict in ("confirmed", "objected"):
        with pytest.raises(StarterMayNotDecide):
            await _judge(pool, system_pool, starter, sample_id, verdict)
        with pytest.raises(AdminMayNotDecide):
            await _judge(pool, system_pool, caller("admin"), sample_id, verdict)
    assert await system_pool.fetchval(
        "SELECT verdict FROM review_samples WHERE execution_id = $1", sample_id) is None
    assert await _entries(system_pool, PASS_REVIEWED, f"workflow_run:{run_id}") == []

    judged = await _judge(pool, system_pool, reviewer, sample_id)
    assert (judged.sample.verdict, judged.self_approved) == ("confirmed", False)
    [entry] = await _entries(system_pool, PASS_REVIEWED, f"workflow_run:{run_id}")
    assert entry["payload"]["self_approved"] is False


@pytest.mark.req("REQ-GXP-003")
async def test_outside_gxp_mode_the_starter_confirming_their_own_pass_is_marked(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    starter = await _member(pool, scope)
    sample_id = await _drawn_pass(pool, system_pool, owner_pool, scope, echo, starter)
    run_id = await system_pool.fetchval(
        "SELECT run_id FROM review_samples WHERE execution_id = $1", sample_id)
    judged = await _judge(pool, system_pool, starter, sample_id)
    assert (judged.sample.verdict, judged.self_approved) == ("confirmed", True)
    [entry] = await _entries(system_pool, PASS_REVIEWED, f"workflow_run:{run_id}")
    assert entry["payload"]["self_approved"] is True


async def test_outside_gxp_mode_the_starter_objecting_to_their_own_pass_is_not(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """Counter-probe: an objection confirms nothing."""
    starter = await _member(pool, scope)
    sample_id = await _drawn_pass(pool, system_pool, owner_pool, scope, echo, starter)
    judged = await _judge(pool, system_pool, starter, sample_id, "objected")
    assert (judged.sample.verdict, judged.self_approved) == ("objected", False)


# ── a drawn direct call ───────────────────────────────────────────────────────

@pytest.mark.req("REQ-GXP-003", "REQ-GXP-006")
async def test_in_gxp_mode_neither_the_caller_nor_an_admin_judges_a_direct_call(
        pool, system_pool, scope):
    made_by, reviewer = await _member(pool, scope), await _member(pool, scope)
    sample_id = await _draw(pool, scope, made_by)
    await into_gxp_mode(pool, scope)

    for verdict in ("confirmed", "objected"):
        with pytest.raises(StarterMayNotDecide):
            await _judge(pool, system_pool, made_by, sample_id, verdict)
        with pytest.raises(AdminMayNotDecide):
            await _judge(pool, system_pool, caller("admin"), sample_id, verdict)
    assert await system_pool.fetchval(
        "SELECT verdict FROM direct_call_samples WHERE id = $1", sample_id) is None
    assert await _entries(system_pool, CALL_REVIEWED, f"direct_call_sample:{sample_id}") == []

    judged = await _judge(pool, system_pool, reviewer, sample_id)
    assert (judged.sample.verdict, judged.self_approved) == ("confirmed", False)


@pytest.mark.req("REQ-GXP-003")
async def test_outside_gxp_mode_the_caller_confirming_their_own_call_is_marked(
        pool, system_pool, scope):
    made_by, reviewer = await _member(pool, scope), await _member(pool, scope)
    own, others = await _draw(pool, scope, made_by), await _draw(pool, scope, made_by)

    judged = await _judge(pool, system_pool, made_by, own)
    assert (judged.sample.verdict, judged.self_approved) == ("confirmed", True)
    [entry] = await _entries(system_pool, CALL_REVIEWED, f"direct_call_sample:{own}")
    assert entry["payload"]["self_approved"] is True

    # Counter-probe: the same call judged by somebody else carries no mark.
    judged = await _judge(pool, system_pool, reviewer, others)
    assert judged.self_approved is False
    [entry] = await _entries(system_pool, CALL_REVIEWED, f"direct_call_sample:{others}")
    assert entry["payload"]["self_approved"] is False
