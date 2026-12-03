"""
tests/integration/test_scope_membership_revocation_db.py

A scope membership ends by revocation, never by deletion (CHY-256), on a real
PostgreSQL — because the claim is about the database: from the moment a
membership is revoked, the row security of migration 035 no longer counts it,
and the person who left a scope no longer reads its runs.

Until this, the application held SELECT and INSERT on `scope_memberships` and
no code path ended one. Whoever left a project kept reading its runs (CHY-92),
and a lock at the identity provider does not help while the person still signs
in for the rest of their work. For a regulated operator this is the access
review that could not be done (EU GMP Annex 11 §12, GAMP: periodic review of
accounts); the user report of CHY-288 will read "revoked when, by whom" from
the rows these tests leave behind.

The pattern is the one review_area_members has had since 043 (Thomas,
09.11.2026) — revoked with a date and a person, the row stays — with one
departure: granted again is a new row, so every period of a person in a scope
is a row of its own. The database holds that:

- one *current* membership per person and scope (partial unique index)
- an UPDATE may only revoke; nothing else moves, and a revocation is not undone
- the application cannot delete a row at all

Where the people come from: `caller()` provisions an actor per call, as the
first login does. The organisation has a project below it; the run lives in the
project and the membership on the organisation, so the chain is under test too.
"""
from __future__ import annotations

import asyncio
import json
from uuid import UUID, uuid4

import asyncpg
import pytest

from contexts.orchestration import service as orchestration
from contexts.orchestration.errors import RunNotFound
from kernel import scopes
from kernel.errors import (
    AccessDenied,
    MemberManagementDenied,
    MembershipExists,
    MembershipNotFound,
    ScopeNotFound,
)
from kernel.identity import resolve_actor
from kernel.schema import ScopeMemberCreate, scope_label
from tests.integration._callers import caller

pytestmark = pytest.mark.integration

ADMIN = caller("admin")


async def _child(pool, parent: UUID, node_type: str = "project") -> UUID:
    child = uuid4()
    path = await pool.fetchval("SELECT scope_path::text FROM scope_nodes WHERE id = $1", parent)
    await pool.execute(
        "INSERT INTO scope_nodes (id, scope_path, node_type, name, parent_id) "
        "VALUES ($1, $2::ltree, $4, 'it', $3)",
        child, f"{path}.{scope_label(node_type, child)}", parent, node_type)
    return child


async def _run_in(pool, system_pool, scope_id: UUID) -> UUID:
    """A run somebody else started in this scope, waiting at its gate."""
    workflow = await pool.fetchval(
        "INSERT INTO workflow_definitions (scope_id, name) VALUES ($1, 'it') RETURNING id",
        scope_id)
    starter = await resolve_actor(pool, caller("contributor"))
    return await system_pool.fetchval(
        "INSERT INTO workflow_runs (workflow_id, workflow_version, actor_id, input_data, status) "
        "VALUES ($1, 1, $2, '{\"patient\": \"Ms Mustermann\"}', 'awaiting_oversight') RETURNING id",
        workflow, starter.id)


async def _audit(pool, action: str, scope_id: UUID) -> list[dict]:
    rows = await pool.fetch(
        "SELECT actor_id, payload::text AS payload FROM audit_log "
        "WHERE action = $1 AND target_ref = $2 ORDER BY created_at",
        action, f"scope:{scope_id}")
    return [{"actor_id": r["actor_id"], "payload": json.loads(r["payload"])} for r in rows]


async def _rows(pool, scope_id: UUID, actor_id: UUID) -> list:
    return await pool.fetch(
        "SELECT role, granted_at, granted_by, revoked_at, revoked_by FROM scope_memberships "
        "WHERE scope_id = $1 AND actor_id = $2 ORDER BY granted_at", scope_id, actor_id)


class _Member:
    def __init__(self, who, actor_id: UUID):
        self.caller, self.id = who, actor_id


@pytest.fixture
async def member(pool, scope) -> _Member:
    """A reviewer granted the organisation through the service, as an admin would."""
    who = caller("reviewer")
    actor = await resolve_actor(pool, who)
    await scopes.add_member(pool, ADMIN, scope, ScopeMemberCreate(actor_id=actor.id, role="reviewer"))
    return _Member(who, actor.id)


# ── the runs are gone ─────────────────────────────────────────────────────────

async def test_after_the_revocation_the_runs_of_the_scope_and_below_are_gone(
        pool, system_pool, scope, member):
    """The acceptance of CHY-256. Before: a member of the organisation reads the
    run of its project (CHY-92). After: the same query, the same person, 404 —
    the row security asks `cc_acting_member_of`, and it counts current
    memberships only (migration 051)."""
    run_id = await _run_in(pool, system_pool, await _child(pool, scope))
    assert (await orchestration.get_run(pool, member.caller, run_id)).id == run_id

    revoked = await scopes.revoke_member(pool, ADMIN, scope, member.id)

    assert revoked.revoked_at is not None and revoked.revoked_by is not None
    with pytest.raises(RunNotFound):
        await orchestration.get_run(pool, member.caller, run_id)


async def test_the_row_stays_with_date_and_revoker(pool, scope, member):
    """Revoked, not deleted: what the member saw and decided under the
    membership stays provable, and the account review reads when it ended."""
    await scopes.revoke_member(pool, ADMIN, scope, member.id)

    [row] = await _rows(pool, scope, member.id)
    assert row["revoked_at"] >= row["granted_at"]
    assert row["revoked_by"] == (await resolve_actor(pool, ADMIN)).id


async def test_granted_again_is_a_new_row_and_the_runs_come_back(pool, system_pool, scope, member):
    """Each period a row of its own: the first stays revoked, the second is
    current. The audit log says `again` on the second grant."""
    run_id = await _run_in(pool, system_pool, scope)
    await scopes.revoke_member(pool, ADMIN, scope, member.id)

    again = await scopes.add_member(
        pool, ADMIN, scope, ScopeMemberCreate(actor_id=member.id, role="contributor"))

    assert again.revoked_at is None and again.role == "contributor"
    first, second = await _rows(pool, scope, member.id)
    assert first["revoked_at"] is not None and first["role"] == "reviewer"
    assert second["revoked_at"] is None
    assert (await orchestration.get_run(pool, member.caller, run_id)).id == run_id
    added = await _audit(pool, "scope.member_added", scope)
    assert [e["payload"]["again"] for e in added
            if e["payload"]["member_id"] == str(member.id)] == [False, True]


# ── where memberships are read ────────────────────────────────────────────────

async def test_me_lists_current_only_and_the_scope_lists_the_history(pool, scope, member):
    assert [m.scope_id for m in (await scopes.me(pool, member.caller)).memberships] == [scope]

    await scopes.revoke_member(pool, ADMIN, scope, member.id)

    assert (await scopes.me(pool, member.caller)).memberships == []
    [listed] = [m for m in await scopes.list_members(pool, ADMIN, scope, include_revoked=True)
                if m.actor_id == member.id]
    assert listed.revoked_at is not None, "kept with its date, not hidden from admin"


async def test_the_history_is_for_admin_of_the_installation_only(pool, scope, member):
    """Who had access where and when, and who took it away, is personal data
    (Thomas, 11.11.2026). Everyone reads the current members, as before; the
    revoked ones only `admin`, and only on request."""
    await scopes.revoke_member(pool, ADMIN, scope, member.id)
    again = await scopes.add_member(pool, ADMIN, scope,
                                    ScopeMemberCreate(actor_id=member.id, role="consumer"))

    for who in (member.caller, caller("architect"), caller("reviewer")):
        with pytest.raises(AccessDenied):
            await scopes.list_members(pool, who, scope, include_revoked=True)
        current = [m for m in await scopes.list_members(pool, who, scope) if m.actor_id == member.id]
        assert [m.revoked_at for m in current] == [None], "the default list shows no revoked row"
        assert current[0].granted_at == again.granted_at

    history = [m for m in await scopes.list_members(pool, ADMIN, scope, include_revoked=True)
               if m.actor_id == member.id]
    assert [m.revoked_at is not None for m in history] == [True, False]


# ── who may revoke ────────────────────────────────────────────────────────────

async def test_strangers_do_not_revoke_and_an_admin_may_revoke_themselves(pool, scope, member):
    """Who may grant may revoke: admin of the installation, or a scope admin
    here or above (below). Anyone else, 403 — not even the architect who
    creates the scopes. Admin's own membership included — nothing is lost
    but their own view of the runs."""
    for role in ("reviewer", "architect"):
        with pytest.raises(MemberManagementDenied):
            await scopes.revoke_member(pool, caller(role), scope, member.id)
    assert (await _rows(pool, scope, member.id))[0]["revoked_at"] is None

    admin = await resolve_actor(pool, ADMIN)
    await scopes.add_member(pool, ADMIN, scope, ScopeMemberCreate(actor_id=admin.id, role="admin"))
    own = await scopes.revoke_member(pool, ADMIN, scope, admin.id)

    assert own.revoked_by == admin.id
    [entry] = [e for e in await _audit(pool, "scope.member_revoked", scope)
               if e["payload"]["member_id"] == str(admin.id)]
    assert entry["actor_id"] == admin.id
    assert entry["payload"] == {"member_id": str(admin.id), "role": "admin", "self": True}


async def test_a_member_without_scope_admin_revokes_only_themselves(pool, system_pool, scope, member):
    """A plain member cannot end another's membership — and ends their own
    without any role (Thomas, 11.11.2026): leaving only takes access away."""
    other = await resolve_actor(pool, caller("consumer"))
    await scopes.add_member(pool, ADMIN, scope, ScopeMemberCreate(actor_id=other.id, role="consumer"))
    run_id = await _run_in(pool, system_pool, scope)
    with pytest.raises(MemberManagementDenied):
        await scopes.revoke_member(pool, member.caller, scope, other.id)

    left = await scopes.revoke_member(pool, member.caller, scope, member.id)

    assert left.revoked_by == member.id
    assert (await scopes.me(pool, member.caller)).memberships == []
    with pytest.raises(RunNotFound):
        await orchestration.get_run(pool, member.caller, run_id)
    [entry] = [e for e in await _audit(pool, "scope.member_revoked", scope)
               if e["payload"]["member_id"] == str(member.id)]
    assert entry["payload"]["self"] is True
    assert (await _rows(pool, scope, other.id))[0]["revoked_at"] is None, "the other one stays"


# ── who manages members: scope admins (Thomas, 11.11.2026) ────────────────────

class _Tree:
    """org (scope) → team → project → sub_project, and a neighbour project."""

    def __init__(self, org, team, project, sub_project, neighbour):
        self.org, self.team, self.project = org, team, project
        self.sub_project, self.neighbour = sub_project, neighbour


@pytest.fixture
async def tree(pool, scope) -> _Tree:
    team = await _child(pool, scope, "team")
    project = await _child(pool, team)
    return _Tree(scope, team, project, await _child(pool, project, "sub_project"),
                 await _child(pool, team))


async def _person(pool, role: str = "contributor") -> _Member:
    who = caller(role)
    return _Member(who, (await resolve_actor(pool, who)).id)


async def _grant(pool, by, scope_id: UUID, member: _Member, role: str = "consumer"):
    return await scopes.add_member(pool, by, scope_id, ScopeMemberCreate(actor_id=member.id, role=role))


@pytest.fixture
async def lead(pool, tree) -> _Member:
    """The project lead: a contributor of the installation, scope_admin of the project."""
    lead = await _person(pool)
    await _grant(pool, ADMIN, tree.project, lead, "scope_admin")
    return lead


async def test_a_scope_admin_manages_the_project_and_its_sub_project(pool, tree, lead):
    """"As a project lead I have to manage the members of my project" — and name
    a sub-project lead, who then manages the sub-project."""
    member = await _person(pool)
    granted = await _grant(pool, lead.caller, tree.project, member, "reviewer")
    assert granted.granted_by == lead.id
    sub_lead = await _person(pool)
    assert (await _grant(pool, lead.caller, tree.sub_project, sub_lead, "scope_admin")).role == "scope_admin"
    await _grant(pool, sub_lead.caller, tree.sub_project, member)

    revoked = await scopes.revoke_member(pool, lead.caller, tree.project, member.id)

    assert revoked.revoked_by == lead.id
    entries = await _audit(pool, "scope.member_added", tree.sub_project)
    assert [e["actor_id"] for e in entries] == [lead.id, sub_lead.id]


async def test_but_nothing_above_and_nothing_beside(pool, tree, lead):
    """Scope admin of the project: not of the team over it, not of the project
    next to it. And the sub-project lead manages nothing of the project."""
    member = await _person(pool)
    for where in (tree.team, tree.neighbour, tree.org):
        with pytest.raises(MemberManagementDenied):
            await _grant(pool, lead.caller, where, member)
    await _grant(pool, ADMIN, tree.team, member)
    with pytest.raises(MemberManagementDenied):
        await scopes.revoke_member(pool, lead.caller, tree.team, member.id)

    sub_lead = await _person(pool)
    await _grant(pool, lead.caller, tree.sub_project, sub_lead, "scope_admin")
    with pytest.raises(MemberManagementDenied):
        await _grant(pool, sub_lead.caller, tree.project, member)
    assert (await _rows(pool, tree.team, member.id))[0]["revoked_at"] is None


async def test_a_revoked_scope_admin_manages_nothing(pool, tree, lead):
    member = await _person(pool)
    await _grant(pool, lead.caller, tree.project, member)

    await scopes.revoke_member(pool, ADMIN, tree.project, lead.id)

    with pytest.raises(MemberManagementDenied):
        await scopes.revoke_member(pool, lead.caller, tree.project, member.id)
    with pytest.raises(MemberManagementDenied):
        await _grant(pool, lead.caller, tree.sub_project, await _person(pool))


#: How long a grant has to stay blocked to count as waiting. Without the lock
#: it is done in milliseconds; with it, it waits until the revocation ends, so
#: the test never depends on this being long enough — only the counter-probe
#: (the read without FOR SHARE) does.
BLOCKED_FOR = 0.3


async def test_a_grant_waits_for_a_revocation_of_the_right_it_rests_on(pool, tree, lead):
    """The lead's `scope_admin` is read FOR SHARE. While a revocation of it is
    open in another transaction, a grant by the lead waits; once the
    revocation commits, the grant is refused. Without the lock it would go
    through on a right that was being taken away, and the log would show the
    lead acting after losing it."""
    member = await _person(pool)
    admin_id = (await resolve_actor(pool, ADMIN)).id

    async with pool.acquire() as revoking:
        transaction = revoking.transaction()
        await transaction.start()
        try:
            # The revocation as revoke_member writes it, not yet committed.
            await revoking.execute(
                "UPDATE scope_memberships SET revoked_at = now(), revoked_by = $3 "
                "WHERE scope_id = $1 AND actor_id = $2 AND revoked_at IS NULL",
                tree.project, lead.id, admin_id)
            granting = asyncio.create_task(_grant(pool, lead.caller, tree.project, member))
            done, _ = await asyncio.wait({granting}, timeout=BLOCKED_FOR)
            assert not done, "the grant went ahead while the lead's right was being revoked"
        except BaseException:
            await transaction.rollback()
            raise
        await transaction.commit()

    with pytest.raises(MemberManagementDenied):
        await granting
    assert await _rows(pool, tree.project, member.id) == []


async def test_a_membership_with_role_admin_manages_nothing_scope_admin_does(pool, tree):
    """The value `admin` existed in memberships before any right did; nobody is
    handed one in silence (Thomas, 11.11.2026). The same person, granted
    `scope_admin` instead, manages."""
    person = await _person(pool, "reviewer")
    await _grant(pool, ADMIN, tree.team, person, "admin")
    member = await _person(pool)
    for where in (tree.team, tree.project):
        with pytest.raises(MemberManagementDenied):
            await _grant(pool, person.caller, where, member)

    await scopes.revoke_member(pool, ADMIN, tree.team, person.id)
    await _grant(pool, ADMIN, tree.team, person, "scope_admin")

    assert (await _grant(pool, person.caller, tree.project, member)).granted_by == person.id


async def test_scope_admin_gives_no_installation_right(pool, tree, lead):
    """Not admin of the installation: the history stays closed to a scope admin,
    and the membership did not touch the role the token gives."""
    with pytest.raises(AccessDenied):
        await scopes.list_members(pool, lead.caller, tree.project, include_revoked=True)
    assert (await resolve_actor(pool, lead.caller)).role == "contributor"


async def test_the_database_knows_the_sixth_value_and_no_seventh(pool, scope, member):
    insert = ("INSERT INTO scope_memberships (id, scope_id, actor_id, role) VALUES ($1, $2, $3, $4)")
    other = await _person(pool)
    with pytest.raises(asyncpg.CheckViolationError, match="role_check"):
        await pool.execute(insert, uuid4(), scope, other.id, "overlord")
    await pool.execute(insert, uuid4(), scope, other.id, "scope_admin")


async def test_the_revocation_is_audited(pool, scope, member):
    await scopes.revoke_member(pool, ADMIN, scope, member.id)

    [entry] = await _audit(pool, "scope.member_revoked", scope)
    assert entry["actor_id"] == (await resolve_actor(pool, ADMIN)).id
    assert entry["payload"] == {"member_id": str(member.id), "role": "reviewer", "self": False}


# ── nothing to revoke ─────────────────────────────────────────────────────────

async def test_a_second_revocation_and_a_stranger_are_404(pool, scope, member):
    """The first revocation ended the membership; the second addresses nothing.
    404 as for a review-area membership, and no second audit entry."""
    await scopes.revoke_member(pool, ADMIN, scope, member.id)

    with pytest.raises(MembershipNotFound):
        await scopes.revoke_member(pool, ADMIN, scope, member.id)
    with pytest.raises(MembershipNotFound):
        await scopes.revoke_member(pool, ADMIN, scope, (await resolve_actor(pool, caller("consumer"))).id)
    with pytest.raises(ScopeNotFound):
        await scopes.revoke_member(pool, ADMIN, uuid4(), member.id)
    assert len(await _audit(pool, "scope.member_revoked", scope)) == 1


async def test_a_current_member_is_not_granted_twice(pool, scope, member):
    with pytest.raises(MembershipExists):
        await scopes.add_member(pool, ADMIN, scope, ScopeMemberCreate(actor_id=member.id, role="admin"))
    assert len(await _rows(pool, scope, member.id)) == 1


# ── the database holds the rule ───────────────────────────────────────────────

async def test_the_application_cannot_delete_a_membership(pool, scope, member):
    """SELECT, INSERT and UPDATE (051) — and no DELETE, as before."""
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await pool.execute("DELETE FROM scope_memberships WHERE actor_id = $1", member.id)


@pytest.mark.parametrize("statement", [
    "UPDATE scope_memberships SET role = 'admin' WHERE actor_id = $1",
    "UPDATE scope_memberships SET granted_at = now() WHERE actor_id = $1",
    "UPDATE scope_memberships SET granted_by = NULL WHERE actor_id = $1",
    "UPDATE scope_memberships SET scope_id = scope_id, actor_id = $1 WHERE actor_id = $1 AND FALSE",
], ids=["role", "granted_at", "granted_by", "noop-is-fine"])
async def test_an_update_may_only_revoke(pool, scope, member, statement):
    """The trigger of 051: identity, role and grant stay as written. The last
    statement touches no row and shows the probe does not fail on its own."""
    if "AND FALSE" in statement:
        await pool.execute(statement, member.id)
        return
    with pytest.raises(asyncpg.exceptions.IntegrityConstraintViolationError, match="not edited"):
        await pool.execute(statement, member.id)


async def test_a_revocation_is_not_undone_not_even_by_the_owner(pool, owner_pool, scope, member):
    """The way back in is a new grant with its own date. The trigger refuses the
    application and the owner of the table alike; only the grant keeps the
    application out of DELETE."""
    await scopes.revoke_member(pool, ADMIN, scope, member.id)

    for p in (pool, owner_pool):
        with pytest.raises(asyncpg.exceptions.IntegrityConstraintViolationError, match="was revoked"):
            await p.execute(
                "UPDATE scope_memberships SET revoked_at = NULL, revoked_by = NULL "
                "WHERE actor_id = $1 AND scope_id = $2", member.id, scope)
    [row] = await _rows(pool, scope, member.id)
    assert row["revoked_at"] is not None


async def test_a_revocation_names_a_person(pool, scope, member):
    """revoked_at without revoked_by is refused: the account review asks who."""
    with pytest.raises(asyncpg.CheckViolationError, match="names_a_person"):
        await pool.execute(
            "UPDATE scope_memberships SET revoked_at = now() WHERE actor_id = $1", member.id)


async def test_one_current_membership_per_person_and_scope(pool, scope, member):
    """The partial unique index of 051, past the service: a second current row
    is refused, a second row after a revocation is taken."""
    insert = ("INSERT INTO scope_memberships (id, scope_id, actor_id, role) "
              "VALUES ($1, $2, $3, 'consumer')")
    with pytest.raises(asyncpg.UniqueViolationError, match="one_current"):
        await pool.execute(insert, uuid4(), scope, member.id)

    await scopes.revoke_member(pool, ADMIN, scope, member.id)
    await pool.execute(insert, uuid4(), scope, member.id)

    assert len(await _rows(pool, scope, member.id)) == 2
