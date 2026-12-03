"""
tests/integration/test_gxp_periods_db.py

What GxP mode asks of the retention periods, on a real PostgreSQL (CHY-302).

Decided by Thomas, 11.11.2026 (E3): no fixed number of days. The regulated
user decides how long a record is kept; the product prevents that nobody did.
Three rules, each with the case it refuses and the case it must let through:

- no workflow is activated in a GxP scope while its content period is the one
  Cohereny shipped — and the same 30 days are taken once somebody set them
- the run trace is never kept for less time than the run content
- while a workflow is active there, neither period is shortened; lengthening
  is always taken

And the other side of each: a scope is not switched into GxP mode over an
active workflow that would break the first two the moment the switch lands
(E5: the mode applies at once), and the request stays open until that is
settled.

All workflows here are `limited`, so the six months of a high-risk workflow
(CHY-266, test_high_risk_retention_db.py) never answer in place of the rule
under test. Periods are set on the test's own scopes only: the integration
database is shared, and its installation-wide rows are the shipped ones — the
state these tests need, and the one test_retention_db.py asserts.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

import pytest

from kernel import gxp_mode, retention
from kernel.errors import (
    GxpContentPeriodNotSet,
    GxpPeriodShortened,
    GxpTraceShorterThanContent,
)
from kernel.schema import RetentionPolicySet
from tests.integration import _gxp
from tests.integration._callers import caller
from tests.integration.test_high_risk_retention_db import _activate, _child
from tests.integration.test_release_four_eyes_db import _draft

pytestmark = [pytest.mark.integration, pytest.mark.req("REQ-GXP-005")]

ADMIN = caller("admin")
#: Every change here carries a reason, so the reason rule of CHY-283
#: (test_gxp_reasons_db.py) never answers in place of a period rule.
REASON = "retention schedule for batch records"
#: How long a writer must stay blocked to count as waiting for the lock.
BLOCKED_FOR = 0.3


async def _period(pool, scope: UUID, retention_class: str, days: int | None):
    return await _gxp.set_policy(
        pool, ADMIN, retention_class,
        RetentionPolicySet(scope_id=scope, keep_days=days, reason=REASON))


async def _keep(pool, scope: UUID, days: int | None) -> None:
    """Both periods; the trace first, so it is never the shorter one on the way."""
    await _period(pool, scope, "run_trace", days)
    await _period(pool, scope, "run_content", days)


async def _stored(pool, scope: UUID, retention_class: str) -> int | None:
    """The scope's own period, or -1 where it has none."""
    row = await pool.fetchrow(
        "SELECT keep_days FROM retention_policies WHERE retention_class = $1 AND scope_id = $2",
        retention_class, scope)
    return -1 if row is None else row["keep_days"]


async def _workflow(pool, scope: UUID, *, status: str = "draft") -> UUID:
    """A `limited` workflow made through the API by an author of its own.

    In GxP mode a version is released by somebody else, and only one whose
    creator is on record (CHY-338); `_activate` releases it as another
    reviewer. Its gate carries the meaning GxP mode asks for (CHY-281). A row
    written past the API would be refused for that before any period rule is
    asked. `status` is set afterwards, for a version that is not active.
    """
    workflow = await _draft(pool, scope, caller("contributor"))
    if status != "draft":
        await pool.execute("UPDATE workflow_definitions SET status = $2 WHERE id = $1",
                           workflow, status)
    return workflow


async def _status(pool, workflow: UUID) -> str:
    return await pool.fetchval("SELECT status FROM workflow_definitions WHERE id = $1", workflow)


# ── activating a workflow ─────────────────────────────────────────────────────

async def test_no_workflow_goes_live_in_gxp_mode_on_the_shipped_content_period(pool, scope):
    """Refused, the workflow stays a draft — and the same 30 days are enough
    once somebody set them: the rule asks for a decision, not for a number."""
    await _gxp.switch_on(pool, scope)
    workflow = await _workflow(pool, scope)

    with pytest.raises(GxpContentPeriodNotSet) as refused:
        await _activate(pool, workflow)
    assert (refused.value.occasion, refused.value.scope_ids) == ("activating", [scope])
    assert await _status(pool, workflow) == "draft"

    await _period(pool, scope, "run_content", 30)
    assert (await _activate(pool, workflow)).status == "active"


async def test_outside_gxp_mode_the_shipped_period_is_enough(pool, scope):
    """Counter-probe: the same workflow, the same default, no GxP mode."""
    assert (await _activate(pool, await _workflow(pool, scope))).status == "active"


async def test_a_period_set_further_up_counts(pool, scope):
    """The nearest declaration applies, wherever on the chain somebody made it."""
    project = await _child(pool, scope)
    await _gxp.switch_on(pool, project)
    await _keep(pool, scope, 400)
    assert (await _activate(pool, await _workflow(pool, project))).status == "active"


async def test_gxp_mode_inherited_from_above_holds_the_workflow_below(pool, scope):
    """The mode is the organisation's, the workflow the project's."""
    project = await _child(pool, scope)
    await _gxp.switch_on(pool, scope)
    with pytest.raises(GxpContentPeriodNotSet) as refused:
        await _activate(pool, await _workflow(pool, project))
    assert refused.value.scope_ids == [project]


async def test_no_workflow_goes_live_where_the_trace_ends_before_the_content(pool, scope):
    """A state the API does not let anyone reach in GxP mode — both the switch
    and a period change refuse it (below) — so it is written here as a row, the
    way a scope configured by hand would have it. The activation is the last
    place that looks."""
    await _gxp.switch_on(pool, scope)
    await pool.execute(
        "INSERT INTO retention_policies (retention_class, scope_id, keep_days) "
        "VALUES ('run_content', $1, 400)", scope)
    workflow = await _workflow(pool, scope)

    with pytest.raises(GxpTraceShorterThanContent) as refused:
        await _activate(pool, workflow)
    assert (refused.value.occasion, refused.value.shortfalls) == ("activating", {scope: (183, 400)})
    assert await _status(pool, workflow) == "draft"


# ── the trace is never shorter than the content ───────────────────────────────

async def test_a_trace_below_the_content_is_refused_in_gxp_mode_and_kept_nowhere(pool, scope):
    await _gxp.switch_on(pool, scope)

    with pytest.raises(GxpTraceShorterThanContent) as refused:
        await _period(pool, scope, "run_content", 400)
    assert (refused.value.occasion, refused.value.shortfalls) == ("changing", {scope: (183, 400)})
    assert await _stored(pool, scope, "run_content") == -1

    await _period(pool, scope, "run_trace", 400)
    await _period(pool, scope, "run_content", 400)
    with pytest.raises(GxpTraceShorterThanContent):
        await _period(pool, scope, "run_trace", 399)
    assert await _stored(pool, scope, "run_trace") == 400


async def test_a_trace_without_limit_is_never_the_shorter_one(pool, scope):
    """Positive case: unlimited is the longest period there is, on either side
    — and a content without limit under a limited trace is refused."""
    await _gxp.switch_on(pool, scope)
    await _period(pool, scope, "run_trace", None)
    await _period(pool, scope, "run_content", None)
    with pytest.raises(GxpTraceShorterThanContent) as refused:
        await _period(pool, scope, "run_trace", 3650)
    assert refused.value.shortfalls == {scope: (3650, None)}


async def test_outside_gxp_mode_the_trace_may_be_the_shorter_one(pool, scope):
    """Counter-probe: no GxP mode, and the content outlives the trace as before."""
    await _period(pool, scope, "run_content", 400)
    assert await _stored(pool, scope, "run_content") == 400


async def test_a_period_set_above_is_refused_for_the_gxp_scope_it_reaches(pool, scope):
    """The organisation is not in GxP mode, the project below it is: the
    organisation's content period is judged by the project it applies to."""
    project = await _child(pool, scope)
    await _gxp.switch_on(pool, project)
    with pytest.raises(GxpTraceShorterThanContent) as refused:
        await _period(pool, scope, "run_content", 400)
    assert refused.value.shortfalls == {project: (183, 400)}
    assert await _stored(pool, scope, "run_content") == -1


# ── no shortening under an active workflow ────────────────────────────────────

async def _in_service(pool, scope: UUID, *, trace: int = 500, content: int = 400) -> UUID:
    """A GxP scope with both periods set and an active workflow."""
    await _gxp.switch_on(pool, scope)
    await _period(pool, scope, "run_trace", trace)
    await _period(pool, scope, "run_content", content)
    await _activate(pool, await _workflow(pool, scope))
    return scope


@pytest.mark.parametrize("retention_class, before, after",
                         [("run_content", 400, 399), ("run_trace", 500, 450)])
async def test_shortening_under_an_active_workflow_is_refused_and_kept_nowhere(
        pool, scope, retention_class, before, after):
    """By one day or by fifty: there is no floor to stay above, the floor is
    the value that was set."""
    await _in_service(pool, scope)
    with pytest.raises(GxpPeriodShortened) as refused:
        await _period(pool, scope, retention_class, after)
    assert refused.value.shortened == {scope: {retention_class: (before, after)}}
    assert await _stored(pool, scope, retention_class) == before


async def test_a_limit_on_what_was_kept_without_limit_is_a_shortening(pool, scope):
    await _in_service(pool, scope, trace=None, content=None)
    with pytest.raises(GxpPeriodShortened) as refused:
        await _period(pool, scope, "run_content", 3650)
    assert refused.value.shortened == {scope: {"run_content": (None, 3650)}}


async def test_lengthening_is_always_taken(pool, scope):
    """Positive case to the refusals: a ratchet that lets nothing through is a wall."""
    await _in_service(pool, scope)
    await _period(pool, scope, "run_trace", 600)
    await _period(pool, scope, "run_content", 600)
    await _period(pool, scope, "run_trace", None)
    assert (await _stored(pool, scope, "run_trace"), await _stored(pool, scope, "run_content")) == (
        None, 600)


async def test_without_an_active_workflow_a_period_may_be_shortened(pool, scope):
    """Counter-probe: GxP mode, periods set, the workflow still a draft."""
    await _gxp.switch_on(pool, scope)
    await _keep(pool, scope, 400)
    await _workflow(pool, scope)
    await _period(pool, scope, "run_content", 200)
    assert await _stored(pool, scope, "run_content") == 200


async def test_outside_gxp_mode_an_active_workflow_does_not_hold_the_period(pool, scope):
    """Counter-probe: an active workflow, periods set, no GxP mode."""
    await _keep(pool, scope, 400)
    await _activate(pool, await _workflow(pool, scope))
    await _period(pool, scope, "run_content", 200)
    assert await _stored(pool, scope, "run_content") == 200


async def test_a_parent_shortened_is_refused_for_the_workflow_below(pool, scope):
    project = await _child(pool, scope)
    await _keep(pool, scope, 400)
    await _gxp.switch_on(pool, project)
    await _activate(pool, await _workflow(pool, project))
    with pytest.raises(GxpPeriodShortened) as refused:
        await _period(pool, scope, "run_content", 200)
    assert refused.value.shortened == {project: {"run_content": (400, 200)}}
    assert await _stored(pool, scope, "run_content") == 400


async def test_removing_an_override_that_hands_down_a_shorter_period_is_refused(pool, scope):
    project = await _in_service(pool, await _child(pool, scope), trace=183, content=100)
    with pytest.raises(GxpPeriodShortened) as refused:
        await _gxp.remove_override(pool, ADMIN, "run_content", project, reason=REASON)
    assert refused.value.shortened == {project: {"run_content": (100, 30)}}
    assert await _stored(pool, project, "run_content") == 100


async def test_removing_an_override_that_hands_back_the_shipped_default_is_refused(pool, scope):
    """Not a shortening — the shipped 30 days are longer than the 20 that were
    set — and refused all the same: the workflow would run on a period nobody
    decided, which is what its activation was refused for."""
    project = await _in_service(pool, await _child(pool, scope), trace=183, content=20)
    with pytest.raises(GxpContentPeriodNotSet) as refused:
        await _gxp.remove_override(pool, ADMIN, "run_content", project, reason=REASON)
    assert (refused.value.occasion, refused.value.scope_ids) == ("changing", [project])
    assert await _stored(pool, project, "run_content") == 20


# ── switching GxP mode on ─────────────────────────────────────────────────────

async def _pending(pool, scope: UUID) -> bool:
    return (await gxp_mode.read(pool, scope)).pending_request is not None


async def test_gxp_mode_is_not_switched_on_over_an_active_workflow_on_the_shipped_period(
        pool, scope):
    """E5: the mode applies at once, also to a workflow that is active already.
    Refused rather than the workflow stopped; the request stays open and is
    approved once somebody set the period."""
    await _activate(pool, await _workflow(pool, scope))
    await gxp_mode.request(pool, caller("architect"), scope)

    with pytest.raises(GxpContentPeriodNotSet) as refused:
        await _gxp.approve(pool, caller("admin"), scope)
    assert (refused.value.occasion, refused.value.scope_ids) == ("switching", [scope])
    assert await pool.fetchval(
        "SELECT count(*) FROM gxp_mode_approvals WHERE scope_id = $1", scope) == 0
    assert await _pending(pool, scope)

    await _period(pool, scope, "run_content", 90)
    assert (await _gxp.approve(pool, caller("admin"), scope)).enabled is True


async def test_an_active_workflow_in_a_scope_below_holds_the_switch(pool, scope):
    project = await _child(pool, scope)
    await _activate(pool, await _workflow(pool, project))
    with pytest.raises(GxpContentPeriodNotSet) as refused:
        await _gxp.switch_on(pool, scope)
    assert refused.value.scope_ids == [project]
    assert (await gxp_mode.read(pool, project)).enabled is False


async def test_a_workflow_that_is_not_active_does_not_hold_the_switch(pool, scope):
    """Counter-probe: a draft and a retired workflow, both on the shipped period."""
    await _workflow(pool, scope)
    await _workflow(pool, scope, status="deprecated")
    assert (await _gxp.switch_on(pool, scope)).enabled is True


async def test_gxp_mode_is_not_switched_on_where_the_trace_ends_before_the_content(pool, scope):
    """In the scope itself or below it, with or without a workflow: "never
    shorter" has no exception for a scope whose runs are only kept."""
    project = await _child(pool, scope)
    await _period(pool, project, "run_content", 400)
    with pytest.raises(GxpTraceShorterThanContent) as refused:
        await _gxp.switch_on(pool, scope)
    assert (refused.value.occasion, refused.value.shortfalls) == ("switching", {project: (183, 400)})
    assert (await gxp_mode.read(pool, scope)).enabled is False

    await _period(pool, project, "run_trace", 400)
    assert (await _gxp.approve(pool, caller("admin"), scope)).enabled is True


# ── the switch and the activation take turns ──────────────────────────────────

@asynccontextmanager
async def _holding_the_period_lock(pool):
    """Hold the lock of the period rules in an open transaction, as a writer does."""
    async with pool.acquire() as holder:
        transaction = holder.transaction()
        await transaction.start()
        try:
            await retention.lock_period_rules(holder)
            yield
        finally:
            await transaction.rollback()


async def _all_waiting(*tasks: asyncio.Task) -> bool:
    done, _ = await asyncio.wait(tasks, timeout=BLOCKED_FOR)
    return not done


@pytest.mark.parametrize("side", ["activation", "switch", "period"])
async def test_every_side_of_the_rule_waits_for_the_lock(pool, scope, side):
    """Each side reads what the others write — an activation the mode and the
    periods, the switch the active workflows, a period change both. None gets
    past while the lock is held; each goes through once it is free."""
    workflow = await _workflow(pool, scope)
    await gxp_mode.request(pool, caller("architect"), scope)
    act = {
        "activation": lambda: _activate(pool, workflow),
        "switch": lambda: _gxp.approve(pool, caller("admin"), scope),
        "period": lambda: _period(pool, scope, "run_trace", 400),
    }[side]

    async with _holding_the_period_lock(pool):
        task = asyncio.create_task(act())
        assert await _all_waiting(task), f"the {side} went ahead while the lock was held"
    await task


async def test_a_switch_and_an_activation_that_meet_never_both_land(pool, scope):
    """The property the lock is for. A workflow on the shipped period is being
    activated while the scope is being switched into GxP mode: either alone
    would pass. Both queue behind the lock; whichever comes second sees the
    first and is refused — which one does not matter, that one is does."""
    workflow = await _workflow(pool, scope)
    await gxp_mode.request(pool, caller("architect"), scope)

    async with _holding_the_period_lock(pool):
        activating = asyncio.create_task(_activate(pool, workflow))
        switching = asyncio.create_task(_gxp.approve(pool, caller("admin"), scope))
        assert await _all_waiting(activating, switching)
    results = await asyncio.gather(activating, switching, return_exceptions=True)

    refused = [result for result in results if isinstance(result, BaseException)]
    assert len(refused) == 1, results
    assert isinstance(refused[0], GxpContentPeriodNotSet), refused[0]
    in_gxp_mode = (await gxp_mode.read(pool, scope)).enabled
    active = await _status(pool, workflow) == "active"
    assert in_gxp_mode != active, "an active workflow on the shipped period, in GxP mode"


# ── what a supervisor reads ───────────────────────────────────────────────────

async def test_the_overview_says_whether_the_period_is_the_shipped_one(pool, scope):
    def content(overview):
        return next(c for c in overview.classes if c.retention_class == "run_content")

    assert content(await retention.overview(pool, ADMIN, scope)).effective_is_shipped_default is True
    await _period(pool, scope, "run_content", 30)
    seen = content(await retention.overview(pool, ADMIN, scope))
    assert (seen.effective_keep_days, seen.effective_is_shipped_default) == (30, False)
