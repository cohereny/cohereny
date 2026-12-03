"""
tests/test_account_report.py

The account report (CHY-288): who may take it, what it holds, how a change
finds its account, the record of every retrieval, and the CSV.

What a mock can show is shown here. That the queries find the memberships,
periods and changes in real tables, in one snapshot, under the application
role: tests/integration/test_account_report_db.py.

Mocks: asyncpg pool. No PostgreSQL needed.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import kernel.audit as audit
from api.deps import CurrentUser, require_auth
from api.main import app
from core.db import get_pool
from kernel import account_report
from kernel.access import AccessDenied
from kernel.account_report import ACCOUNT_ACTIONS, MEMBERSHIP_ACTIONS, account_of, assemble
from kernel.audit import ACTION_ACCOUNT_REPORT_EXPORTED
from kernel.audit_search import AuditTrailEntry
from kernel.errors import ServiceAccountMayNotReviewAccounts
from tests.conftest import actor_row, as_caller, make_pool

_NOW = datetime(2026, 11, 18, 9, 0, tzinfo=UTC)
_stub_user = CurrentUser(sub="caller-sub", username="caller")

_PERSON, _ROBOT, _ERASED, _ADMIN = uuid4(), uuid4(), uuid4(), uuid4()
_SCOPE, _AREA_SCOPE, _AREA = uuid4(), uuid4(), uuid4()


def _account(actor_id, name, *, role="reviewer", service=False, erased=False,
             seen=None) -> dict:
    # last_seen_at: an erased row has none — migration 056 refuses one (CHY-288).
    return {"id": actor_id, "display_name": "[anonym]" if erased else name, "role": role,
            "is_service_account": service, "is_anonymized": erased,
            "created_at": _NOW - timedelta(days=30),
            "anonymized_at": _NOW - timedelta(days=1) if erased else None,
            "last_seen_at": seen}


def _period(actor_id, *, revoked: bool, days_ago: int) -> dict:
    return {"actor_id": actor_id, "scope_id": _SCOPE, "scope_name": "Projekt A",
            "scope_path": "org_x.project_a", "role": "reviewer",
            "granted_at": _NOW - timedelta(days=days_ago), "granted_by": _ADMIN,
            "revoked_at": _NOW - timedelta(days=days_ago - 1) if revoked else None,
            "revoked_by": _ADMIN if revoked else None}


def _area_row(actor_id) -> dict:
    return {"actor_id": actor_id, "area_id": _AREA, "area_name": "qa", "scope_id": _AREA_SCOPE,
            "granted_at": _NOW - timedelta(days=5), "granted_by": _ADMIN,
            "revoked_at": _NOW - timedelta(days=2), "revoked_by": _ADMIN}


def _change(action: str, target: str, payload: dict | None = None, *, by=_ADMIN,
            days_ago: int = 3) -> dict:
    return {"id": uuid4(), "actor_id": by, "actor_role": "admin", "action": action,
            "target_ref": target, "payload": payload or {},
            "created_at": _NOW - timedelta(days=days_ago)}


_SEEN = _NOW - timedelta(hours=2)
_ACCOUNTS = [_account(_PERSON, "erika", seen=_SEEN),
             _account(_ROBOT, "ci", role="admin", service=True),
             _account(_ERASED, "gone", erased=True), _account(_ADMIN, "root", role="admin")]
_SCOPE_ROWS = [_period(_PERSON, revoked=True, days_ago=20), _period(_PERSON, revoked=False, days_ago=10)]
_AREA_ROWS = [_area_row(_PERSON)]
_CHANGES = [
    _change(audit.ACTION_ACTOR_PROVISIONED, f"actor:{_PERSON}", by=_PERSON, days_ago=30),
    _change(audit.ACTION_SCOPE_MEMBER_ADDED, f"scope:{_SCOPE}", {"member_id": str(_PERSON)},
            days_ago=20),
    _change(audit.ACTION_ACTOR_ROLE_CHANGED, f"actor:{_PERSON}", {"from": "consumer",
                                                                  "to": "reviewer"}, days_ago=15),
    _change(audit.ACTION_ACTOR_ANONYMIZED, f"actor:{_ERASED}", days_ago=1),
]


def _dispatch(sql: str, *args):
    """Answer each query of the report by what it reads."""
    if "ORDER BY is_anonymized" in sql:
        return _ACCOUNTS
    if "FROM scope_memberships" in sql:
        return _SCOPE_ROWS
    if "FROM review_area_members" in sql:
        return _AREA_ROWS
    if "LEFT JOIN gxp_mode_approvals" in sql:
        return [{"id": _SCOPE, "scope_path": "org_x.project_a", "gxp_mode_since": None}]
    if "FROM audit_log" in sql and "target_ref = ANY" in sql:
        return _CHANGES
    if "unnest" in sql:
        return [{"actor_id": _PERSON, "last_action_at": _NOW - timedelta(days=4)}]
    if "display_name FROM actors" in sql:
        names = {_ADMIN: "root", _PERSON: "erika", _ERASED: "[anonym]"}
        return [{"id": i, "display_name": names[i]} for i in args[0] if i in names]
    if "name FROM scope_nodes" in sql:
        return [{"id": _AREA_SCOPE, "name": "Team QA"}]
    raise AssertionError(f"unexpected query: {sql}")


def _pool(role: str = "admin", *, service: bool = False):
    return make_pool(actor=actor_row(role=role, is_service_account=service),
                     conn_fetch=_dispatch, conn_fetchval=_NOW)


def _records(pool) -> list:
    """The audit entries the report wrote."""
    return [c for c in pool.conn.fetchval.call_args_list
            if "INSERT INTO audit_log" in c.args[0]]


# ── the lists stay complete ───────────────────────────────────────────────────

class TestEveryChangeHasItsPlace:
    """A new action about an account, or a new kind of membership, must not drop
    out of the history unseen (CONVENTIONS §3)."""

    _ACTIONS = {name: value for name, value in vars(audit).items()
                if name.startswith("ACTION_") and isinstance(value, str)}

    def test_the_constants_are_found(self):
        """Counter-probe: an empty scan would make the two tests below true of nothing."""
        assert len(self._ACTIONS) >= 40

    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_every_action_about_an_account_is_in_its_history(self):
        about_accounts = {v for n, v in self._ACTIONS.items() if n.startswith("ACTION_ACTOR_")}
        assert about_accounts == set(ACCOUNT_ACTIONS)

    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_every_membership_action_is_in_its_history(self):
        memberships = {v for n, v in self._ACTIONS.items()
                       if n.endswith(("_MEMBER_ADDED", "_MEMBER_REVOKED"))}
        assert memberships == set(MEMBERSHIP_ACTIONS)


class TestAChangeFindsItsAccount:
    def _entry(self, **row) -> AuditTrailEntry:
        return AuditTrailEntry(**_change(row.pop("action"), row.pop("target"), row.pop("payload", {})))

    def test_an_entry_about_an_account_names_it_as_target(self):
        entry = self._entry(action=audit.ACTION_ACTOR_ROLE_CHANGED, target=f"actor:{_PERSON}")
        assert account_of(entry) == _PERSON

    @pytest.mark.req("REQ-ACCOUNT-001")
    @pytest.mark.parametrize("action", MEMBERSHIP_ACTIONS)
    def test_a_membership_entry_names_the_person_in_its_payload(self, action):
        """The target is the scope; it is the member the change is about."""
        entry = self._entry(action=action, target=f"scope:{_SCOPE}",
                            payload={"member_id": str(_PERSON)})
        assert account_of(entry) == _PERSON

    @pytest.mark.parametrize("action,target,payload", [
        (audit.ACTION_SCOPE_CREATED, f"scope:{_SCOPE}", {"member_id": str(_PERSON)}),
        (audit.ACTION_AUDIT_LOG_EXPORTED, f"actor:{_PERSON}", {}),
        (audit.ACTION_SCOPE_MEMBER_ADDED, f"scope:{_SCOPE}", {"member_id": "not-an-id"}),
        (audit.ACTION_SCOPE_MEMBER_ADDED, f"scope:{_SCOPE}", {}),
        (audit.ACTION_ACTOR_ROLE_CHANGED, f"scope:{_SCOPE}", {}),
    ])
    def test_anything_else_is_nobodys_change(self, action, target, payload):
        """An export of a person's history is not a change to their access; a
        malformed entry is skipped, not a reason to stop the review."""
        assert account_of(self._entry(action=action, target=target, payload=payload)) is None


# ── what the report holds ─────────────────────────────────────────────────────

class TestAssemble:
    def _built(self):
        changes = [AuditTrailEntry(**row) for row in _CHANGES]
        accounts = assemble(_ACCOUNTS, _SCOPE_ROWS, _AREA_ROWS, changes,
                            names={_ADMIN: "root"}, scope_names={_AREA_SCOPE: "Team QA"},
                            last_actions={_PERSON: _NOW})
        return {a.actor_id: a for a in accounts}

    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_an_erased_account_is_listed_without_a_name(self):
        erased = self._built()[_ERASED]
        assert erased.name is None and erased.is_anonymized
        assert erased.anonymized_at is not None
        assert [c.action for c in erased.changes] == [audit.ACTION_ACTOR_ANONYMIZED]

    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_a_technical_account_is_marked(self):
        built = self._built()
        assert built[_ROBOT].is_service_account is True
        assert built[_PERSON].is_service_account is False

    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_every_period_is_listed_revoked_ones_with_date_and_revoker(self):
        person = self._built()[_PERSON]
        revoked, current = person.scope_memberships
        assert (revoked.is_current, current.is_current) == (False, True)
        assert revoked.revoked_by == _ADMIN and revoked.revoked_by_name == "root"
        assert revoked.revoked_at is not None and current.revoked_at is None
        assert current.granted_by_name == "root"
        area = person.review_areas[0]
        assert (area.area_name, area.scope_name, area.is_current) == ("qa", "Team QA", False)

    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_the_changes_go_to_the_account_they_are_about(self):
        built = self._built()
        assert [c.action for c in built[_PERSON].changes] == [
            audit.ACTION_ACTOR_PROVISIONED, audit.ACTION_SCOPE_MEMBER_ADDED,
            audit.ACTION_ACTOR_ROLE_CHANGED]
        # The admin who granted is not the one whose access changed.
        assert built[_ADMIN].changes == []
        assert built[_PERSON].last_action_at == _NOW and built[_ADMIN].last_action_at is None

    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_the_last_request_stands_next_to_the_last_action(self):
        """CHY-288: an account that only reads has no recent action, and is still in use."""
        built = self._built()
        assert built[_PERSON].last_seen_at == _SEEN and built[_PERSON].last_action_at == _NOW
        assert built[_ADMIN].last_seen_at is None and built[_ERASED].last_seen_at is None

    def test_a_membership_of_an_unknown_account_is_left_out(self):
        stray = {**_SCOPE_ROWS[0], "actor_id": uuid4()}
        accounts = assemble(_ACCOUNTS, [stray], [], [], names={}, scope_names={},
                            last_actions={})
        assert all(not a.scope_memberships for a in accounts)


# ── who may take it, and the record ───────────────────────────────────────────

class TestReport:
    @pytest.mark.req("REQ-ACCOUNT-002")
    async def test_an_admin_takes_it_and_it_is_recorded_before_it_is_returned(self):
        pool = _pool("admin")
        built = await account_report.report(pool, _stub_user, report_format="csv",
                                            changes_since=_NOW - timedelta(days=7))
        assert len(built.accounts) == 4 and built.generated_at == _NOW
        (record,) = _records(pool)
        sql, actor_id, action, target, payload = record.args
        assert action == ACTION_ACCOUNT_REPORT_EXPORTED and target is None
        assert json.loads(payload) == {"format": "csv", "accounts": 4,
                                       "changes_since": (_NOW - timedelta(days=7)).isoformat()}

    @pytest.mark.req("REQ-ACCOUNT-002")
    async def test_without_the_record_nothing_goes_out(self):
        pool = _pool("admin")
        real_fetchval = pool.conn.fetchval

        async def refuse_the_record(sql, *args):
            if "INSERT INTO audit_log" in sql:
                raise RuntimeError("audit log unavailable")
            return await real_fetchval(sql, *args)

        pool.conn.fetchval = AsyncMock(side_effect=refuse_the_record)
        with pytest.raises(RuntimeError):
            await account_report.report(pool, _stub_user)

    @pytest.mark.req("REQ-ACCOUNT-002")
    @pytest.mark.parametrize("role", ["architect", "reviewer", "contributor", "consumer"])
    async def test_below_admin_it_is_refused_before_anything_is_read(self, role):
        pool = _pool(role)
        with pytest.raises(AccessDenied):
            await account_report.report(pool, _stub_user)
        pool.acquire.assert_not_called()

    @pytest.mark.req("REQ-ACCOUNT-002")
    async def test_a_technical_account_is_refused_even_as_admin(self):
        pool = _pool("admin", service=True)
        with pytest.raises(ServiceAccountMayNotReviewAccounts):
            await account_report.report(pool, _stub_user)
        pool.acquire.assert_not_called()

    async def test_it_is_read_in_one_read_only_snapshot(self):
        """Memberships and changes of the same moment, or the report contradicts itself."""
        pool = _pool("admin")
        await account_report.report(pool, _stub_user)
        assert pool.conn.transaction.call_args_list[0].kwargs == {
            "isolation": "repeatable_read", "readonly": True}

    async def test_changes_are_found_by_target_with_the_index(self):
        pool = _pool("admin")
        await account_report.report(pool, _stub_user)
        (call,) = [c for c in pool.conn.fetch.call_args_list
                   if "FROM audit_log" in c.args[0] and "target_ref = ANY" in c.args[0]]
        targets, actions, since = call.args[1:]
        assert f"actor:{_PERSON}" in targets and f"scope:{_SCOPE}" in targets
        assert set(actions) == {*ACCOUNT_ACTIONS, *MEMBERSHIP_ACTIONS} and since is None


# ── the route and the CSV ─────────────────────────────────────────────────────

@pytest.fixture
def client_as():
    def build(pool) -> TestClient:
        app.dependency_overrides[require_auth] = as_caller(_stub_user)
        app.dependency_overrides[get_pool] = lambda: pool
        return TestClient(app)
    yield build
    app.dependency_overrides.pop(require_auth, None)
    app.dependency_overrides.pop(get_pool, None)


class TestRoute:
    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_json_by_default(self, client_as):
        resp = client_as(_pool("admin")).get("/v1/admin/accounts")
        assert resp.status_code == 200, resp.text
        accounts = {a["actor_id"]: a for a in resp.json()["accounts"]}
        assert accounts[str(_ERASED)]["name"] is None
        assert accounts[str(_ROBOT)]["is_service_account"] is True
        person = accounts[str(_PERSON)]
        assert [p["is_current"] for p in person["scope_memberships"]] == [False, True]
        assert person["changes"][1]["actor_name"] == "root"
        assert person["last_seen_at"] == _SEEN.isoformat().replace("+00:00", "Z")
        assert accounts[str(_ERASED)]["last_seen_at"] is None

    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_the_contract_says_what_last_seen_is_not(self):
        """The field description travels with the report: the last request to
        Cohereny, not the last sign-in at the identity provider (CHY-288)."""
        field = account_report.AccountReportEntry.model_fields["last_seen_at"]
        assert "last request to Cohereny" in field.description
        assert "Not the last sign-in at the identity provider" in field.description

    @pytest.mark.req("REQ-ACCOUNT-002")
    def test_a_reviewer_gets_403(self, client_as):
        resp = client_as(_pool("reviewer")).get("/v1/admin/accounts")
        assert resp.status_code == 403
        assert "admin" in resp.json()["detail"]

    @pytest.mark.req("REQ-ACCOUNT-002")
    def test_a_technical_account_gets_403_with_the_reason(self, client_as):
        resp = client_as(_pool("admin", service=True)).get("/v1/admin/accounts")
        assert resp.status_code == 403
        assert "technical account" in resp.json()["detail"]

    @pytest.mark.parametrize("params", [{"format": "xlsx"},
                                        {"changes_since": "2026-11-01T00:00:00"}])
    def test_a_question_that_cannot_be_answered_is_refused(self, client_as, params):
        """A time without a zone names no instant; a format nobody writes is no answer."""
        pool = _pool("admin")
        resp = client_as(pool).get("/v1/admin/accounts", params=params)
        assert resp.status_code == 422, resp.text
        pool.acquire.assert_not_called()

    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_csv_has_a_line_per_account_period_and_change(self, client_as):
        resp = client_as(_pool("admin")).get("/v1/admin/accounts", params={"format": "csv"})
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("text/csv")
        assert "accounts.csv" in resp.headers["content-disposition"]
        rows = list(csv.DictReader(io.StringIO(resp.text)))
        assert list(rows[0]) == list(account_report.CSV_COLUMNS)
        person = [r for r in rows if r["actor_id"] == str(_PERSON)]
        assert [r["record"] for r in person] == [
            "account", "scope_membership", "scope_membership", "review_area_membership",
            "change", "change", "change"]
        # Whose a line is stays on it when it is filtered out of its neighbours.
        assert {r["name"] for r in person} == {"erika"}
        assert person[0]["last_seen_at"] == _SEEN.isoformat()
        assert all(r["last_seen_at"] == "" for r in person[1:])
        assert person[1]["revoked_by_name"] == "root" and person[1]["is_current"] == "False"
        assert person[3]["review_area"] == "qa"
        assert person[6]["change_action"] == audit.ACTION_ACTOR_ROLE_CHANGED
        assert json.loads(person[6]["change_payload"]) == {"from": "consumer", "to": "reviewer"}
        erased = [r for r in rows if r["actor_id"] == str(_ERASED)]
        assert {r["name"] for r in erased} == {""}


class TestCsvCells:
    @pytest.mark.req("REQ-ACCOUNT-001")
    def test_a_name_from_the_identity_provider_cannot_run_as_a_formula(self):
        built = account_report.AccountReport(generated_at=_NOW, accounts=assemble(
            [_account(_PERSON, '=HYPERLINK("http://x","y")')], [], [], [],
            names={}, scope_names={}, last_actions={}))
        lines = list(account_report.csv_lines(built))
        (row,) = csv.DictReader(io.StringIO("".join(lines)))
        assert row["name"] == "'=HYPERLINK(\"http://x\",\"y\")"
