"""The scope hierarchy can be built through its own API (CHY-86).

Until now it could not. `api/v1/scopes.py` answered 501, CHY-59 had built the
table and the ltree path, and core/compose.py walked the tree at runtime — but
the only way to put a scope into the system was an INSERT.
scripts/e2e_context_lifecycle.py carried a --database-url flag for exactly that
reason, which meant the end-to-end check needed database credentials to test an
HTTP API.

The sharpest of these tests is the one about the path: a client-supplied ltree
path is the failure that does not announce itself. A typo does not raise — the
lookup simply returns nothing, and "no context here" is a plausible answer.
"""
from __future__ import annotations

import json
import pathlib
import sys
from datetime import datetime, UTC
from uuid import UUID, uuid4

import asyncpg
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from kernel.access import ResolvedActor  # noqa: E402
from kernel.audit import ACTION_SCOPE_CREATED, ACTION_SCOPE_MEMBER_REVOKED  # noqa: E402
from kernel.roles import MembershipRole, Role  # noqa: E402
from kernel.schema import ScopeMemberCreate, scope_label  # noqa: E402
from kernel.scopes import may_manage_members  # noqa: E402
from tests.conftest import actor_row, client_for, make_pool  # noqa: E402

_SCOPE = UUID("11111111-1111-1111-1111-111111111111")
_PARENT = UUID("22222222-2222-2222-2222-222222222222")
_ACTOR = UUID("33333333-3333-3333-3333-333333333333")
_ELSEWHERE = UUID("55555555-5555-5555-5555-555555555555")
_NOW = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)


def _tree(*memberships: dict):
    """Answers the two set-returning queries a member write makes inside its
    transaction: the ancestor chain of _SCOPE (parent, then the scope), and the
    caller's current memberships — the rows given here."""
    def answer(sql, *args):
        if "FROM scope_nodes s" in sql:
            return [{"id": _PARENT}, {"id": _SCOPE}]
        if "FROM scope_memberships" in sql:
            return list(memberships)
        raise AssertionError(f"unexpected set query: {sql}")
    return answer


def _no_scope(sql, *args):
    """The chain of a scope that does not exist: no rows."""
    return []


def _membership(scope_id: UUID, role: str, revoked: bool = False) -> dict:
    return {"scope_id": scope_id, "role": role, "revoked_at": _NOW if revoked else None}


def _node(**over) -> dict:
    base = {"id": _SCOPE, "scope_path": "org_x", "node_type": "org", "name": "Acme",
            "description": None, "parent_id": None, "created_by": _ACTOR,
            "created_at": _NOW}
    return {**base, **over}


class TestCreatingAScope:
    def test_a_root_scope_gets_a_single_label_path(self):
        pool = make_pool(actor=actor_row(_ACTOR, role="architect"),
                         conn_fetchrow=_node())
        with client_for(pool) as client:
            resp = client.post("/v1/scopes", json={"name": "Acme", "node_type": "org"})
            assert resp.status_code == 201, resp.text

        sql, args = pool.conn.fetchrow.await_args_list[-1].args[0], \
            pool.conn.fetchrow.await_args_list[-1].args[1:]
        assert "INSERT INTO scope_nodes" in sql
        path = args[1]
        assert "." not in path, f"a root scope has one label, got {path!r}"

    def test_a_child_scope_is_appended_to_its_parent(self):
        """The whole point of deriving rather than accepting."""
        pool = make_pool(
            actor=actor_row(_ACTOR, role="architect"),
            conn_fetchval="org_acme",                       # the parent's path
            conn_fetchrow=_node(parent_id=_PARENT, node_type="team"),
        )
        with client_for(pool) as client:
            resp = client.post("/v1/scopes", json={
                "name": "IT", "node_type": "team", "parent_id": str(_PARENT),
            })
            assert resp.status_code == 201, resp.text

        path = pool.conn.fetchrow.await_args_list[-1].args[2]
        assert path.startswith("org_acme."), path
        assert path.count(".") == 1, path

    def test_the_caller_cannot_supply_a_path(self):
        """A wrong ltree path does not fail loudly — it returns nothing.

        Pydantic ignores unknown fields, so the danger is not an error but a
        caller believing the field did something.
        """
        pool = make_pool(actor=actor_row(_ACTOR, role="architect"), conn_fetchrow=_node())
        with client_for(pool) as client:
            client.post("/v1/scopes", json={
                "name": "Acme", "node_type": "org", "scope_path": "totally.made.up",
            })
        path = pool.conn.fetchrow.await_args_list[-1].args[2]
        assert path != "totally.made.up"
        assert path == scope_label("org", path.split("_", 1)[1].replace("_", "-"))

    def test_an_unknown_parent_is_404_not_a_broken_tree(self):
        pool = make_pool(actor=actor_row(_ACTOR, role="architect"), conn_fetchval=None)
        with client_for(pool) as client:
            resp = client.post("/v1/scopes", json={
                "name": "IT", "node_type": "team", "parent_id": str(uuid4()),
            })
            assert resp.status_code == 404

    def test_a_blank_name_is_refused(self):
        pool = make_pool(actor=actor_row(_ACTOR, role="architect"))
        with client_for(pool) as client:
            assert client.post(
                "/v1/scopes", json={"name": "   ", "node_type": "org"}
            ).status_code == 422

    def test_an_unknown_node_type_is_refused(self):
        pool = make_pool(actor=actor_row(_ACTOR, role="architect"))
        with client_for(pool) as client:
            assert client.post(
                "/v1/scopes", json={"name": "X", "node_type": "galaxy"}
            ).status_code == 422

    def test_a_contributor_may_not_create_scopes(self):
        """Unlike the pilot endpoints, the role gate is real here.

        There it would have made an Article 14 decision unreachable in
        production. Structural work has no such problem: refusing until the
        chy-* groups exist (INFRA-92) is correct, not a gap.
        """
        pool = make_pool(actor=actor_row(_ACTOR, role="contributor"))
        with client_for(pool) as client:
            assert client.post(
                "/v1/scopes", json={"name": "Acme", "node_type": "org"}
            ).status_code == 403

    def test_creation_is_audited(self):
        """Same shape as _audit_payload in test_block_review.py.

        The first version of this test was an `or` chain across three call
        lists — one branch empty, one unfalsifiable. It passed for the wrong
        reason until the assertion was written the way the rest of the suite
        already does it.
        """
        pool = make_pool(actor=actor_row(_ACTOR, role="architect"), conn_fetchrow=_node())
        with client_for(pool) as client:
            client.post("/v1/scopes", json={"name": "Acme", "node_type": "org"})

        entry = next(c for c in pool.conn.fetchval.call_args_list
                     if "audit_log" in c.args[0])
        assert entry.args[2] == ACTION_SCOPE_CREATED
        assert entry.args[1] == _ACTOR, "the record has to name who created it"


_GRANTED = {"actor_id": _ACTOR, "role": "reviewer", "granted_at": _NOW,
            "granted_by": _ACTOR, "revoked_at": None, "revoked_by": None}


class TestMembership:
    def test_admin_may_grant_a_role(self):
        pool = make_pool(
            actor=actor_row(_ACTOR, role="admin"),
            conn_fetch=_tree(), conn_fetchval=1, conn_fetchrow=_GRANTED,
        )
        with client_for(pool) as client:
            resp = client.post(f"/v1/scopes/{_SCOPE}/members",
                               json={"actor_id": str(_ACTOR), "role": "reviewer"})
            assert resp.status_code == 201, resp.text

    def test_a_reviewer_without_a_scope_admin_membership_may_not_grant_roles(self):
        pool = make_pool(actor=actor_row(_ACTOR, role="reviewer"), conn_fetch=_tree())
        with client_for(pool) as client:
            resp = client.post(f"/v1/scopes/{_SCOPE}/members",
                               json={"actor_id": str(_ACTOR), "role": "reviewer"})
        assert resp.status_code == 403
        assert "scope_admin" in resp.json()["detail"], "the refusal names the whole rule"

    def test_a_second_membership_for_the_same_actor_is_409(self):
        """One current membership per person and scope — the partial unique
        index of migration 051 (UNIQUE from 001 before it) is the rule.

        Checking first would be a second round trip and a race; this only
        translates the constraint into an explanation.
        """
        pool = make_pool(actor=actor_row(_ACTOR, role="admin"), conn_fetch=_tree(), conn_fetchval=1)
        pool.conn.fetchrow.side_effect = asyncpg.UniqueViolationError("duplicate key")
        with client_for(pool) as client:
            resp = client.post(f"/v1/scopes/{_SCOPE}/members",
                               json={"actor_id": str(_ACTOR), "role": "reviewer"})
            assert resp.status_code == 409

    def test_an_unknown_role_is_refused_before_it_reaches_the_database(self):
        """The CHECK on scope_memberships.role lists the same six values as
        MembershipRole (migration 051).

        Two places, one vocabulary — kernel/roles.py (INFRA-92). This asserts
        the application half; tests/test_status_vocabularies.py guards the pair.
        """
        pool = make_pool(actor=actor_row(_ACTOR, role="admin"))
        with client_for(pool) as client:
            assert client.post(
                f"/v1/scopes/{_SCOPE}/members",
                json={"actor_id": str(_ACTOR), "role": "overlord"},
            ).status_code == 422

    def test_scope_admin_is_a_membership_role_and_not_an_installation_role(self):
        """CHY-256: the sixth value exists in the membership and nowhere else.
        A token's groups cannot make anybody `scope_admin` of the installation."""
        assert ScopeMemberCreate(actor_id=_ACTOR, role="scope_admin").role == MembershipRole.SCOPE_ADMIN
        assert "scope_admin" not in {r.value for r in Role}
        assert {r.value for r in MembershipRole} == {r.value for r in Role} | {"scope_admin"}

    @pytest.mark.parametrize("missing", ["scope", "actor"])
    def test_granting_into_nothing_is_404(self, missing):
        pool = make_pool(
            actor=actor_row(_ACTOR, role="admin"),
            conn_fetch=_no_scope if missing == "scope" else _tree(),
            conn_fetchval=None,
        )
        with client_for(pool) as client:
            assert client.post(
                f"/v1/scopes/{_SCOPE}/members",
                json={"actor_id": str(uuid4()), "role": "reviewer"},
            ).status_code == 404


class TestMayManageMembers:
    """The rule itself, without a database (CHY-256, Thomas 11.11.2026).

    `admin` of the installation, or a current membership `scope_admin` in the
    scope or one above it. The chain is parent → scope; a membership is a row
    with scope_id, role and revoked_at.
    """

    _CHAIN = [{"id": _PARENT}, {"id": _SCOPE}]

    def _actor(self, role: str) -> ResolvedActor:
        return ResolvedActor(_ACTOR, role)

    def test_admin_of_the_installation_manages_every_scope(self):
        assert may_manage_members(self._actor("admin"), self._CHAIN, [])

    def test_a_scope_admin_in_the_scope_or_above_manages_it(self):
        for where in (_SCOPE, _PARENT):
            assert may_manage_members(
                self._actor("consumer"), self._CHAIN, [_membership(where, "scope_admin")])

    def test_a_scope_admin_elsewhere_manages_nothing_here(self):
        """Neither beside the scope nor below it: the right inherits downward only."""
        assert not may_manage_members(
            self._actor("architect"), self._CHAIN, [_membership(_ELSEWHERE, "scope_admin")])
        assert not may_manage_members(
            self._actor("architect"), [{"id": _PARENT}], [_membership(_SCOPE, "scope_admin")])

    def test_a_membership_with_role_admin_manages_nothing(self):
        """The value existed before the right did (migrations 001 to 050);
        nobody is handed a right in silence. Only `scope_admin` manages."""
        assert not may_manage_members(
            self._actor("reviewer"), self._CHAIN, [_membership(_SCOPE, "admin")])
        for role in ("architect", "reviewer", "contributor", "consumer"):
            assert not may_manage_members(
                self._actor("architect"), self._CHAIN, [_membership(_SCOPE, role)])

    def test_a_revoked_scope_admin_manages_nothing(self):
        """The query filters current rows; the function does not trust it."""
        assert not may_manage_members(
            self._actor("reviewer"), self._CHAIN, [_membership(_SCOPE, "scope_admin", revoked=True)])


class TestWhoManagesMembersOverHttp:
    """The same rule where it meets a request."""

    def test_a_scope_admin_above_grants_here_scope_admin_included(self):
        """A project lead names a sub-project lead."""
        pool = make_pool(
            actor=actor_row(_ACTOR, role="contributor"),
            conn_fetch=_tree(_membership(_PARENT, "scope_admin")),
            conn_fetchval=1, conn_fetchrow={**_GRANTED, "role": "scope_admin"},
        )
        with client_for(pool) as client:
            resp = client.post(f"/v1/scopes/{_SCOPE}/members",
                               json={"actor_id": str(uuid4()), "role": "scope_admin"})
        assert resp.status_code == 201, resp.text
        assert resp.json()["role"] == "scope_admin"

    @pytest.mark.parametrize("memberships", [
        [_membership(_ELSEWHERE, "scope_admin")],
        [_membership(_SCOPE, "admin")],
        [_membership(_SCOPE, "scope_admin", revoked=True)],
    ], ids=["elsewhere", "role-admin", "revoked"])
    def test_otherwise_403_and_nothing_is_written(self, memberships):
        pool = make_pool(actor=actor_row(_ACTOR, role="architect"), conn_fetch=_tree(*memberships))
        with client_for(pool) as client:
            resp = client.post(f"/v1/scopes/{_SCOPE}/members",
                               json={"actor_id": str(uuid4()), "role": "reviewer"})
        assert resp.status_code == 403, resp.text
        assert not pool.conn.fetchrow.await_args_list

    def test_a_scope_admin_above_revokes_here(self):
        pool = make_pool(
            actor=actor_row(_ACTOR, role="consumer"),
            conn_fetch=_tree(_membership(_PARENT, "scope_admin")),
            conn_fetchrow={**_GRANTED, "actor_id": _ELSEWHERE, "revoked_at": _NOW, "revoked_by": _ACTOR},
        )
        with client_for(pool) as client:
            assert client.delete(f"/v1/scopes/{_SCOPE}/members/{_ELSEWHERE}").status_code == 200


class TestRevokingAMembership:
    """A membership ends by revocation, with a date and a person (CHY-256).

    The HTTP half: who may call it, what the answer carries, what nothing-to-
    revoke looks like. Whether the person really stops seeing the runs is a
    question for the database and is asked in
    tests/integration/test_scope_membership_revocation_db.py.
    """

    _MEMBER = UUID("44444444-4444-4444-4444-444444444444")

    def _revoked(self) -> dict:
        return {"actor_id": self._MEMBER, "role": "reviewer", "granted_at": _NOW,
                "granted_by": _ACTOR, "revoked_at": _NOW, "revoked_by": _ACTOR}

    def test_admin_revokes_and_the_answer_carries_date_and_revoker(self):
        pool = make_pool(actor=actor_row(_ACTOR, role="admin"),
                         conn_fetch=_tree(), conn_fetchrow=self._revoked())
        with client_for(pool) as client:
            resp = client.delete(f"/v1/scopes/{_SCOPE}/members/{self._MEMBER}")
            assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["revoked_at"] is not None
        assert body["revoked_by"] == str(_ACTOR), "the account review asks who revoked"

        sql = pool.conn.fetchrow.await_args_list[-1].args[0]
        assert sql.startswith("UPDATE scope_memberships"), "revoked, never deleted"
        assert "revoked_at IS NULL" in sql, "only a current membership is revoked"

    def test_it_is_audited_with_the_revoker_and_the_member(self):
        pool = make_pool(actor=actor_row(_ACTOR, role="admin"),
                         conn_fetch=_tree(), conn_fetchrow=self._revoked())
        with client_for(pool) as client:
            client.delete(f"/v1/scopes/{_SCOPE}/members/{self._MEMBER}")

        entry = next(c for c in pool.conn.fetchval.call_args_list
                     if "audit_log" in c.args[0])
        assert entry.args[2] == ACTION_SCOPE_MEMBER_REVOKED
        assert entry.args[1] == _ACTOR, "the record has to name who revoked"
        payload = json.loads(entry.args[4])
        assert payload["member_id"] == str(self._MEMBER)
        assert payload["self"] is False

    @pytest.mark.parametrize("role", ["admin", "consumer"])
    def test_anyone_ends_their_own_membership_and_it_is_marked(self, role):
        """Whatever the role (Thomas, 11.11.2026): leaving can only take access
        away. No membership is read for it — the rule is not asked."""
        own = {**self._revoked(), "actor_id": _ACTOR}
        pool = make_pool(actor=actor_row(_ACTOR, role=role), conn_fetch=_tree(), conn_fetchrow=own)
        with client_for(pool) as client:
            assert client.delete(f"/v1/scopes/{_SCOPE}/members/{_ACTOR}").status_code == 200
        entry = next(c for c in pool.conn.fetchval.call_args_list
                     if "audit_log" in c.args[0])
        assert json.loads(entry.args[4])["self"] is True
        assert all("FROM scope_memberships" not in c.args[0]
                   for c in pool.conn.fetch.await_args_list)

    @pytest.mark.parametrize("role", ["reviewer", "architect"])
    def test_below_admin_without_scope_admin_it_is_403_and_nothing_is_written(self, role):
        """Who may grant may revoke, and nobody else — not even the architect
        who creates the scopes, and not a plain member of the scope."""
        pool = make_pool(actor=actor_row(_ACTOR, role=role),
                         conn_fetch=_tree(_membership(_SCOPE, "reviewer")))
        with client_for(pool) as client:
            assert client.delete(
                f"/v1/scopes/{_SCOPE}/members/{self._MEMBER}").status_code == 403
        assert not pool.conn.fetchrow.await_args_list

    def test_nothing_to_revoke_is_404(self):
        """Not a member, or revoked already: the UPDATE touches no row.

        A 404 and not a quiet 200 — revoking somebody who does not belong
        usually means the wrong scope or the wrong person."""
        pool = make_pool(actor=actor_row(_ACTOR, role="admin"), conn_fetch=_tree(), conn_fetchrow=None)
        with client_for(pool) as client:
            resp = client.delete(f"/v1/scopes/{_SCOPE}/members/{self._MEMBER}")
        assert resp.status_code == 404
        assert "no current membership" in resp.json()["detail"]

    def test_an_unknown_scope_is_404_before_any_update(self):
        pool = make_pool(actor=actor_row(_ACTOR, role="admin"), conn_fetch=_no_scope)
        with client_for(pool) as client:
            assert client.delete(
                f"/v1/scopes/{_SCOPE}/members/{self._MEMBER}").status_code == 404
        assert not pool.conn.fetchrow.await_args_list


class TestWhatCountsAsAMembership:
    """Where memberships are read, a revoked one is history (CHY-256)."""

    def test_me_lists_current_memberships_only(self):
        pool = make_pool(fetch=[{"scope_id": _SCOPE, "role": "reviewer"}])
        with client_for(pool) as client:
            assert client.get("/v1/me").status_code == 200
        sql = pool.fetch.await_args_list[-1].args[0]
        assert "FROM scope_memberships" in sql
        assert "revoked_at IS NULL" in sql, "/v1/me says what the caller is, not what they were"

    _ROWS = [
        {"actor_id": _ACTOR, "role": "reviewer", "granted_at": _NOW, "granted_by": None,
         "revoked_at": _NOW, "revoked_by": _ACTOR},
        {"actor_id": _ACTOR, "role": "reviewer", "granted_at": _NOW, "granted_by": _ACTOR,
         "revoked_at": None, "revoked_by": None},
    ]

    def test_the_default_list_asks_for_current_members_only(self):
        pool = make_pool(actor=actor_row(_ACTOR, role="consumer"), fetchval=1, fetch=[self._ROWS[1]])
        with client_for(pool) as client:
            resp = client.get(f"/v1/scopes/{_SCOPE}/members")
        assert resp.status_code == 200
        sql, _scope, include_revoked = pool.fetch.await_args_list[-1].args
        assert "revoked_at IS NULL OR $2" in sql and include_revoked is False

    def test_admin_reads_the_history_with_dates(self):
        pool = make_pool(actor=actor_row(_ACTOR, role="admin"), fetchval=1, fetch=self._ROWS)
        with client_for(pool) as client:
            resp = client.get(f"/v1/scopes/{_SCOPE}/members?include_revoked=true")
        assert resp.status_code == 200
        assert pool.fetch.await_args_list[-1].args[2] is True
        revoked, current = resp.json()
        assert revoked["revoked_at"] and revoked["revoked_by"] == str(_ACTOR)
        assert current["revoked_at"] is None, "granted again is a second row, not the first one revived"

    @pytest.mark.parametrize("role", ["architect", "reviewer"])
    def test_the_history_is_403_below_admin_and_nothing_is_read(self, role):
        """Who had access where and when, and who took it away, is personal
        data (Thomas, 11.11.2026); the list everyone reads stays the current one."""
        pool = make_pool(actor=actor_row(_ACTOR, role=role), fetchval=1, fetch=self._ROWS)
        with client_for(pool) as client:
            resp = client.get(f"/v1/scopes/{_SCOPE}/members?include_revoked=true")
        assert resp.status_code == 403
        assert not pool.fetch.await_args_list


class TestListing:
    def test_scopes_come_back_ordered_by_path(self):
        pool = make_pool(fetch=[_node(scope_path="org_a"), _node(scope_path="org_a.team_b")])
        with client_for(pool) as client:
            resp = client.get("/v1/scopes")
            assert resp.status_code == 200
            assert len(resp.json()) == 2
        assert "ORDER BY scope_path" in pool.fetch.await_args_list[-1].args[0]

    def test_members_of_an_unknown_scope_are_404(self):
        pool = make_pool(fetchval=None)
        with client_for(pool) as client:
            assert client.get(f"/v1/scopes/{_SCOPE}/members").status_code == 404
