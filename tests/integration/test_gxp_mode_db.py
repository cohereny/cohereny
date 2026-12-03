"""
tests/integration/test_gxp_mode_db.py

The GxP mode of a scope, on a real PostgreSQL (CHY-279).

What the unit tests cannot show: that migration 049 and the kernel agree. The
database refuses the person who asked as the approver (CHECK), a second switch
for a scope (UNIQUE), and every change to the rows (no UPDATE or DELETE for the
application) — the last wall behind the rules in kernel/gxp_mode.py. And the
chain query carries the switch down the tree, so a scope below a GxP scope is
in GxP mode without a row of its own. And the way back before the switch: a
withdrawal with a reason, once per request, and a withdrawn request that is
never approved — that last rule held by the kernel under the scope's lock, not
by the database (migration 049 says why), so the tests at the end show the
lock itself: every writer waits for it. The grants themselves are held
against the inventory in test_app_role_db.py like every table's.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import asyncpg
import pytest

from kernel import gxp_mode
from kernel.errors import (
    AccessDenied,
    GxpModeAlreadyOn,
    GxpModeRequestNotFound,
    GxpModeRequestPending,
    GxpModeRequestWithdrawn,
    GxpModeSecondPersonRequired,
    ReasonCarriesIdentifiers,
    ServiceAccountMayNotSwitchGxpMode,
)
from kernel.identity import resolve_actor
from kernel.schema import GxpModeWithdrawal
from tests.integration import _gxp
from tests.integration._callers import Caller, caller

pytestmark = pytest.mark.integration

#: The approval with `before_switch` as the transport composes it (CHY-302);
#: the scopes of this file hold no workflow, so it finds nothing to refuse.
_approve = _gxp.approve
_STEPS = {"request": gxp_mode.request, "approve": _approve}


def _technical_architect() -> Caller:
    """A CI account with the switching role — marked by its group (ADR-045)."""
    return Caller(sub=f"it-ci-{uuid4().hex}", username="it ci",
                  groups=["chy-architects", "chy-service-accounts"])


async def _child(pool, parent: UUID) -> UUID:
    child = uuid4()
    path = await pool.fetchval("SELECT scope_path::text FROM scope_nodes WHERE id = $1", parent)
    await pool.execute(
        "INSERT INTO scope_nodes (id, scope_path, node_type, name, parent_id) "
        "VALUES ($1, $2::ltree, 'project', 'it', $3)",
        child, f"{path}.project_{child.hex}", parent,
    )
    return child


async def _switch_on(pool, scope: UUID, *, asker=None, approver=None):
    await gxp_mode.request(pool, asker or caller("architect"), scope)
    return await _approve(pool, approver or caller("admin"), scope)


async def _approvals(pool, scope: UUID) -> int:
    return await pool.fetchval("SELECT count(*) FROM gxp_mode_approvals WHERE scope_id = $1", scope)


async def _requests(pool, scope: UUID) -> int:
    return await pool.fetchval("SELECT count(*) FROM gxp_mode_requests WHERE scope_id = $1", scope)


async def _withdrawals(pool, scope: UUID) -> int:
    return await pool.fetchval("SELECT count(*) FROM gxp_mode_withdrawals WHERE scope_id = $1", scope)


REASON = GxpModeWithdrawal(reason="project cancelled before it started")


# ── the two steps ─────────────────────────────────────────────────────────────

@pytest.mark.req("REQ-GXP-002")
async def test_one_person_asks_another_approves_and_both_are_audited(pool, scope):
    asker, approver = caller("architect"), caller("admin")
    asked = await gxp_mode.request(pool, asker, scope)
    assert asked.enabled is False
    assert asked.pending_request is not None

    switched = await _approve(pool, approver, scope)
    assert (switched.enabled, switched.inherited, switched.enabled_by_scope_id) == (True, False, scope)
    assert switched.pending_request is None
    assert (await gxp_mode.read(pool, scope)).model_dump() == switched.model_dump()

    asker_id, approver_id = (await resolve_actor(pool, asker)).id, (await resolve_actor(pool, approver)).id
    rows = await pool.fetch(
        "SELECT action, actor_id, payload FROM audit_log WHERE target_ref = $1 "
        "AND action LIKE 'scope.gxp_mode_%' ORDER BY created_at", f"scope:{scope}")
    assert [(r["action"], r["actor_id"]) for r in rows] == [
        ("scope.gxp_mode_requested", asker_id), ("scope.gxp_mode_enabled", approver_id)]
    assert rows[1]["payload"]["requested_by"] == str(asker_id)
    assert rows[1]["payload"]["request_id"] == str(asked.pending_request.id)


async def test_gxp_mode_of_answers_the_question_other_contexts_ask(pool, scope):
    async with pool.acquire() as conn:
        assert await gxp_mode.gxp_mode_of(conn, scope) is False
    await _switch_on(pool, scope)
    async with pool.acquire() as conn:
        assert await gxp_mode.gxp_mode_of(conn, scope) is True


# ── four eyes ─────────────────────────────────────────────────────────────────

@pytest.mark.req("REQ-GXP-002")
async def test_the_person_who_asked_cannot_approve_and_the_request_stays_open(pool, scope):
    same = caller("architect")
    await gxp_mode.request(pool, same, scope)
    with pytest.raises(GxpModeSecondPersonRequired):
        await _approve(pool, same, scope)
    assert await _approvals(pool, scope) == 0
    state = await gxp_mode.read(pool, scope)
    assert state.enabled is False
    assert state.pending_request is not None


@pytest.mark.req("REQ-GXP-002")
async def test_the_database_itself_refuses_the_same_person(pool, scope):
    """The last wall: an approval row that names the requester as approver is a
    CHECK violation, whatever the application forgot to ask."""
    person = await resolve_actor(pool, caller("architect"))
    request_id = await pool.fetchval(
        "INSERT INTO gxp_mode_requests (scope_id, requested_by) VALUES ($1, $2) RETURNING id",
        scope, person.id)
    with pytest.raises(asyncpg.CheckViolationError) as refused:
        await pool.execute(
            "INSERT INTO gxp_mode_approvals (request_id, scope_id, requested_by, approved_by) "
            "VALUES ($1, $2, $3, $4)", request_id, scope, person.id, person.id)
    assert refused.value.constraint_name == "gxp_mode_approvals_second_person"


async def test_the_approval_cannot_claim_another_requester(pool, scope):
    """The composite foreign key: scope and requester on the approval are the
    request's own. A row that names somebody else as the requester — which
    would let the CHECK pass — does not reference a request and is refused."""
    asker = await resolve_actor(pool, caller("architect"))
    other = await resolve_actor(pool, caller("architect"))
    request_id = await pool.fetchval(
        "INSERT INTO gxp_mode_requests (scope_id, requested_by) VALUES ($1, $2) RETURNING id",
        scope, asker.id)
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await pool.execute(
            "INSERT INTO gxp_mode_approvals (request_id, scope_id, requested_by, approved_by) "
            "VALUES ($1, $2, $3, $4)", request_id, scope, other.id, asker.id)


@pytest.mark.req("REQ-GXP-002")
@pytest.mark.parametrize("step", ["request", "approve"])
async def test_a_technical_account_neither_asks_nor_approves(pool, scope, step):
    if step == "approve":
        await gxp_mode.request(pool, caller("architect"), scope)
    with pytest.raises(ServiceAccountMayNotSwitchGxpMode):
        await _STEPS[step](pool, _technical_architect(), scope)
    assert await _approvals(pool, scope) == 0
    assert await _requests(pool, scope) == (1 if step == "approve" else 0)


@pytest.mark.req("REQ-GXP-002")
@pytest.mark.parametrize("step", ["request", "approve"])
async def test_below_architect_is_refused(pool, scope, step):
    if step == "approve":
        await gxp_mode.request(pool, caller("architect"), scope)
    with pytest.raises(AccessDenied):
        await _STEPS[step](pool, caller("reviewer"), scope)
    assert await _approvals(pool, scope) == 0


async def test_one_open_request_at_a_time_and_nothing_to_approve_without_one(pool, scope):
    with pytest.raises(GxpModeRequestNotFound):
        await _approve(pool, caller("admin"), scope)
    await gxp_mode.request(pool, caller("architect"), scope)
    with pytest.raises(GxpModeRequestPending):
        await gxp_mode.request(pool, caller("architect"), scope)
    assert await _requests(pool, scope) == 1


# ── inherited, never loosened below ───────────────────────────────────────────

@pytest.mark.req("REQ-GXP-001")
async def test_a_scope_below_is_in_gxp_mode_without_a_row_of_its_own(pool, scope):
    child = await _child(pool, scope)
    assert (await gxp_mode.read(pool, child)).enabled is False

    switched = await _switch_on(pool, scope)
    below = await gxp_mode.read(pool, child)
    assert (below.enabled, below.inherited, below.enabled_by_scope_id) == (True, True, scope)
    assert below.enabled_since == switched.enabled_since
    assert await _approvals(pool, child) == 0
    async with pool.acquire() as conn:
        assert await gxp_mode.gxp_mode_of(conn, child) is True


async def test_below_a_gxp_scope_there_is_nothing_to_request_or_approve(pool, scope):
    """The ratchet: a child cannot get out, and the API says so instead of
    taking a request it could never act on."""
    child = await _child(pool, scope)
    await _switch_on(pool, scope)
    with pytest.raises(GxpModeAlreadyOn) as refused:
        await gxp_mode.request(pool, caller("architect"), child)
    assert refused.value.enabled_by_scope_id == scope
    assert await _requests(pool, child) == 0


async def test_a_request_open_below_is_moot_once_the_scope_above_switches_on(pool, scope):
    child = await _child(pool, scope)
    await gxp_mode.request(pool, caller("architect"), child)
    await _switch_on(pool, scope)
    below = await gxp_mode.read(pool, child)
    assert (below.enabled, below.inherited, below.pending_request) == (True, True, None)
    with pytest.raises(GxpModeAlreadyOn):
        await _approve(pool, caller("admin"), child)


@pytest.mark.req("REQ-GXP-001")
async def test_a_scope_below_may_switch_on_while_the_scope_above_is_off(pool, scope):
    """Stricter below is allowed — the counter-probe to the refusal above. And
    the organisation switching on afterwards changes the source, not the fact."""
    child = await _child(pool, scope)
    own = await _switch_on(pool, child)
    assert (own.enabled, own.inherited, own.enabled_by_scope_id) == (True, False, child)
    assert (await gxp_mode.read(pool, scope)).enabled is False

    await _switch_on(pool, scope)
    both = await gxp_mode.read(pool, child)
    assert (both.enabled, both.inherited, both.enabled_by_scope_id) == (True, True, scope)


# ── once on, always on ────────────────────────────────────────────────────────

@pytest.mark.req("REQ-GXP-001")
async def test_the_switch_is_on_for_good(pool, scope):
    """There is no off: no second switch for the scope (UNIQUE), and the
    application's role can neither change nor remove the rows that say on."""
    await _switch_on(pool, scope)
    with pytest.raises(GxpModeAlreadyOn):
        await gxp_mode.request(pool, caller("architect"), scope)

    person = await resolve_actor(pool, caller("architect"))
    another = await resolve_actor(pool, caller("architect"))
    request_id = await pool.fetchval(
        "INSERT INTO gxp_mode_requests (scope_id, requested_by) VALUES ($1, $2) RETURNING id",
        scope, person.id)
    with pytest.raises(asyncpg.UniqueViolationError) as refused:
        await pool.execute(
            "INSERT INTO gxp_mode_approvals (request_id, scope_id, requested_by, approved_by) "
            "VALUES ($1, $2, $3, $4)", request_id, scope, person.id, another.id)
    assert refused.value.constraint_name == "gxp_mode_approvals_one_per_scope"

    for statement in (
        "UPDATE gxp_mode_approvals SET approved_at = now() WHERE scope_id = $1",
        "DELETE FROM gxp_mode_approvals WHERE scope_id = $1",
        "UPDATE gxp_mode_requests SET requested_at = now() WHERE scope_id = $1",
        "DELETE FROM gxp_mode_requests WHERE scope_id = $1",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await pool.execute(statement, scope)
    assert (await gxp_mode.read(pool, scope)).enabled is True


# ── withdrawing the request ───────────────────────────────────────────────────

@pytest.mark.parametrize("who", ["asker", "another architect"])
async def test_whoever_asked_or_an_architect_withdraws_with_a_reason_audited(pool, scope, who):
    asker = caller("architect")
    asked = await gxp_mode.request(pool, asker, scope)
    withdrawer = asker if who == "asker" else caller("architect")

    state = await gxp_mode.withdraw(pool, withdrawer, scope, REASON)
    assert (state.enabled, state.pending_request) == (False, None)
    assert await _withdrawals(pool, scope) == 1
    assert (await gxp_mode.read(pool, scope)).pending_request is None

    withdrawer_id = (await resolve_actor(pool, withdrawer)).id
    row = await pool.fetchrow(
        "SELECT actor_id, payload FROM audit_log WHERE target_ref = $1 "
        "AND action = 'scope.gxp_mode_withdrawn'", f"scope:{scope}")
    assert row["actor_id"] == withdrawer_id
    assert row["payload"] == {"request_id": str(asked.pending_request.id),
                              "requested_by": str((await resolve_actor(pool, asker)).id),
                              "reason": REASON.reason}


async def test_a_technical_account_and_a_bystander_below_architect_are_refused(pool, scope):
    await gxp_mode.request(pool, caller("architect"), scope)
    with pytest.raises(ServiceAccountMayNotSwitchGxpMode):
        await gxp_mode.withdraw(pool, _technical_architect(), scope, REASON)
    with pytest.raises(AccessDenied):
        await gxp_mode.withdraw(pool, caller("contributor"), scope, REASON)
    assert await _withdrawals(pool, scope) == 0
    assert (await gxp_mode.read(pool, scope)).pending_request is not None


async def test_withdrawn_once_is_closed_for_withdrawal_and_approval_but_open_for_a_new_request(
        pool, scope):
    await gxp_mode.request(pool, caller("architect"), scope)
    await gxp_mode.withdraw(pool, caller("architect"), scope, REASON)
    with pytest.raises(GxpModeRequestWithdrawn):
        await gxp_mode.withdraw(pool, caller("architect"), scope, REASON)
    with pytest.raises(GxpModeRequestWithdrawn):
        await _approve(pool, caller("admin"), scope)
    assert await _withdrawals(pool, scope) == 1
    assert await _approvals(pool, scope) == 0

    again = await gxp_mode.request(pool, caller("architect"), scope)
    assert again.pending_request is not None
    assert await _requests(pool, scope) == 2
    switched = await _approve(pool, caller("admin"), scope)
    assert switched.enabled is True


async def test_nothing_to_withdraw_without_a_request_or_once_switched_on(pool, scope):
    with pytest.raises(GxpModeRequestNotFound):
        await gxp_mode.withdraw(pool, caller("architect"), scope, REASON)
    await _switch_on(pool, scope)
    with pytest.raises(GxpModeAlreadyOn):
        await gxp_mode.withdraw(pool, caller("architect"), scope, REASON)


async def test_the_database_itself_refuses_a_second_withdrawal_and_a_blank_or_overlong_reason(
        pool, scope):
    """The last wall for what the database can hold: one withdrawal per
    request (PRIMARY KEY), and a reason that is there and bounded (CHECK)."""
    person = await resolve_actor(pool, caller("architect"))
    request_id = await pool.fetchval(
        "INSERT INTO gxp_mode_requests (scope_id, requested_by) VALUES ($1, $2) RETURNING id",
        scope, person.id)
    insert = ("INSERT INTO gxp_mode_withdrawals (request_id, scope_id, withdrawn_by, reason) "
              "VALUES ($1, $2, $3, $4)")
    for reason in ("", "   ", "x" * 501):
        with pytest.raises(asyncpg.CheckViolationError) as refused:
            await pool.execute(insert, request_id, scope, person.id, reason)
        assert refused.value.constraint_name == "gxp_mode_withdrawals_reason_given"
    await pool.execute(insert, request_id, scope, person.id, "x" * 500)
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(insert, request_id, scope, person.id, "again")
    for statement in ("UPDATE gxp_mode_withdrawals SET reason = 'x' WHERE scope_id = $1",
                      "DELETE FROM gxp_mode_withdrawals WHERE scope_id = $1"):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await pool.execute(statement, scope)


@pytest.mark.parametrize(("reason", "found"), [
    ("Rückfragen an erika.mustermann@example.de", "an e-mail address"),
    ("Konto DE89 3704 0044 0532 0130 00 geschlossen", "an IBAN"),
])
async def test_a_reason_that_looks_like_personal_data_is_refused_and_nothing_is_written(
        pool, scope, reason, found):
    await gxp_mode.request(pool, caller("architect"), scope)
    with pytest.raises(ReasonCarriesIdentifiers) as refused:
        await gxp_mode.withdraw(pool, caller("architect"), scope, GxpModeWithdrawal(reason=reason))
    assert f"what looks like {found}" in str(refused.value)
    assert await _withdrawals(pool, scope) == 0
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE target_ref = $1 AND action = 'scope.gxp_mode_withdrawn'",
        f"scope:{scope}") == 0
    assert (await gxp_mode.read(pool, scope)).pending_request is not None


@pytest.mark.parametrize("reason", [
    "Projekt gestoppt, Budget gestrichen",
    # Fits the IBAN pattern and fails its length — the redaction leaves it,
    # so does this; the IBAN check digit is not part of the shipped rule.
    "Artikel AB12 CDEF GHIJ falsch zugeordnet",
])
async def test_an_ordinary_reason_and_a_near_miss_are_taken(pool, scope, reason):
    await gxp_mode.request(pool, caller("architect"), scope)
    state = await gxp_mode.withdraw(pool, caller("architect"), scope, GxpModeWithdrawal(reason=reason))
    assert state.pending_request is None
    assert await pool.fetchval(
        "SELECT reason FROM gxp_mode_withdrawals WHERE scope_id = $1", scope) == reason


# ── the lock: the only wall between an approval and a withdrawal ──────────────
#
# An approval and a withdrawal of one request exclude each other only because
# both writers take the scope's advisory lock and read after it (migration 049,
# kernel/gxp_mode.py). No constraint holds that, so these tests show the lock
# itself: held here, every writer waits; released, they run one after the
# other. The race cannot be staged by chance, the waiting can.

#: How long a writer has to stay blocked to count as waiting. Without the lock
#: a writer is done in a few milliseconds; with it, it waits until released,
#: so the test never depends on this being long enough — only the
#: counter-probe (a writer without the lock) does.
BLOCKED_FOR = 0.3


@asynccontextmanager
async def _holding_the_lock(pool, scope: UUID):
    """Hold the scope's advisory lock in an open transaction, as a writer does."""
    async with pool.acquire() as holder:
        transaction = holder.transaction()
        await transaction.start()
        try:
            await holder.execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                                 gxp_mode._lock_key(scope))
            yield
        finally:
            await transaction.rollback()


async def _all_waiting(*tasks: asyncio.Task) -> bool:
    done, _ = await asyncio.wait(tasks, timeout=BLOCKED_FOR)
    return not done


@pytest.mark.parametrize("writer", ["request", "approve", "withdraw"])
async def test_every_writer_waits_for_the_scopes_lock(pool, scope, writer):
    """All three writers take the same lock before they read: none gets past
    while it is held, each goes through once it is free."""
    if writer != "request":
        await gxp_mode.request(pool, caller("architect"), scope)
    write = {
        "request": lambda: gxp_mode.request(pool, caller("architect"), scope),
        "approve": lambda: _approve(pool, caller("admin"), scope),
        "withdraw": lambda: gxp_mode.withdraw(pool, caller("architect"), scope, REASON),
    }[writer]

    async with _holding_the_lock(pool, scope):
        task = asyncio.create_task(write())
        assert await _all_waiting(task), f"{writer} went ahead while the scope's lock was held"
    await task


async def test_an_approval_and_a_withdrawal_of_one_request_never_both_land(pool, scope):
    """The rule the database cannot hold: both queue behind the lock, the first
    decides, the second finds the request closed — on by the approval, or
    withdrawn. Which one comes first does not matter; that only one lands does."""
    await gxp_mode.request(pool, caller("architect"), scope)

    async with _holding_the_lock(pool, scope):
        approving = asyncio.create_task(_approve(pool, caller("admin"), scope))
        withdrawing = asyncio.create_task(
            gxp_mode.withdraw(pool, caller("architect"), scope, REASON))
        assert await _all_waiting(approving, withdrawing)
    results = await asyncio.gather(approving, withdrawing, return_exceptions=True)

    refused = [result for result in results if isinstance(result, BaseException)]
    assert len(refused) == 1, results
    assert isinstance(refused[0], (GxpModeAlreadyOn, GxpModeRequestWithdrawn)), refused[0]
    assert await _approvals(pool, scope) + await _withdrawals(pool, scope) == 1
