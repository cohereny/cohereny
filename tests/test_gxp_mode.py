"""
tests/test_gxp_mode.py

The GxP mode of a scope, without a database (CHY-279).

Four rules, decided by Thomas on 11.11.2026, and each has its refusal here:
inherited and never loosened below; switched on by `architect` or `admin` with
four eyes; no technical account on either side; once on, always on. And the
one way back before the switch: a withdrawal of the open request, with a
reason, by whoever asked or by the switching role. Three layers: reading the mode off a chain, the pure rules over a ResolvedActor, and
the routes through the real app with a pool double. What only PostgreSQL can
show — the CHECK against the same person, the one switch per scope, the grants
that hold no off — is in tests/integration/test_gxp_mode_db.py.
"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import yaml

from kernel import gxp_mode
from kernel.access import ResolvedActor
from kernel.errors import (
    AccessDenied,
    GxpModeSecondPersonRequired,
    ServiceAccountMayNotSwitchGxpMode,
)
from kernel.schema import GxpModeRequest, GxpModeWithdrawal
from tests.conftest import actor_row, client_for, make_pool

ORG, PROJECT = uuid4(), uuid4()
SINCE = datetime(2026, 11, 11, 9, 30, tzinfo=UTC)
LATER = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)


def _row(scope_id, depth, *, since=None) -> dict:
    """A chain row as kernel.scopes.ancestor_chain returns it since CHY-279."""
    return {"id": scope_id, "scope_path": "org" if depth == 1 else "org.project",
            "node_type": "org" if depth == 1 else "project", "name": "x", "depth": depth,
            "privacy_level": None, "direct_call_risk_class": None,
            "direct_call_sample_rate": None, "gxp_mode_since": since}


def _chain(*, org_since=None, project_since=None):
    return [_row(ORG, 1, since=org_since), _row(PROJECT, 2, since=project_since)]


def _person(role="architect", *, actor_id=None, is_service_account=False) -> ResolvedActor:
    return ResolvedActor(actor_id or uuid4(), role, is_service_account)


# ── reading the mode off a chain ──────────────────────────────────────────────

class TestReadingTheChain:
    def test_nobody_switched_on_means_off(self):
        state = gxp_mode.gxp_mode(_chain())
        assert (state.enabled, state.enabled_since, state.enabled_by_scope_id,
                state.inherited) == (False, None, None, False)
        assert gxp_mode.effective_gxp_mode(_chain()) is False

    def test_the_scope_itself_switched_on(self):
        state = gxp_mode.gxp_mode(_chain(project_since=SINCE))
        assert (state.enabled, state.enabled_since, state.enabled_by_scope_id,
                state.inherited) == (True, SINCE, PROJECT, False)

    def test_a_scope_below_a_gxp_scope_is_in_gxp_mode(self):
        """Inherited: the project wrote nothing and is in the mode all the same."""
        state = gxp_mode.gxp_mode(_chain(org_since=SINCE))
        assert (state.enabled, state.enabled_since, state.enabled_by_scope_id,
                state.inherited) == (True, SINCE, ORG, True)
        assert gxp_mode.effective_gxp_mode(_chain(org_since=SINCE)) is True

    @pytest.mark.req("REQ-GXP-001")
    def test_below_it_cannot_be_loosened_because_no_row_can_say_off(self):
        """The ratchet, as a property of the data: every value of the project's
        own column — None or a time — leaves an organisation's switch in force.
        There is no third value, so there is no row a project could write to
        get out, and nothing for a rule to refuse."""
        for own in (None, SINCE, LATER):
            assert gxp_mode.effective_gxp_mode(_chain(org_since=SINCE, project_since=own)) is True

    def test_both_switched_on_names_the_highest_as_the_source(self):
        """The organisation's switch is the one the project could not have
        escaped; its time is the one an auditor asks about."""
        state = gxp_mode.gxp_mode(_chain(org_since=LATER, project_since=SINCE))
        assert (state.enabled_by_scope_id, state.enabled_since, state.inherited) == (ORG, LATER, True)

    def test_a_pending_request_is_shown_only_while_off(self):
        pending = GxpModeRequest(id=uuid4(), requested_by=uuid4(), requested_at=SINCE)
        assert gxp_mode.gxp_mode(_chain(), pending).pending_request == pending
        assert gxp_mode.gxp_mode(_chain(org_since=SINCE), pending).pending_request is None

    def test_a_row_without_the_column_is_loud_not_off(self):
        """A chain double that predates CHY-279 must not read as "off": a
        missing column is a programming error, and `.get` would hide it."""
        with pytest.raises(KeyError):
            gxp_mode.effective_gxp_mode([{"id": ORG}])


# ── the rules, over a ResolvedActor ───────────────────────────────────────────

class TestWhoMayRequest:
    @pytest.mark.parametrize("role", ["architect", "admin"])
    def test_an_architect_or_admin_who_is_a_person_may(self, role):
        person = _person(role)
        assert gxp_mode.check_may_request(person) is person

    @pytest.mark.parametrize("role", ["consumer", "contributor", "reviewer"])
    def test_below_architect_is_refused(self, role):
        with pytest.raises(AccessDenied) as refused:
            gxp_mode.check_may_request(_person(role))
        assert refused.value.required == "architect"

    @pytest.mark.parametrize("role", ["architect", "admin"])
    def test_a_technical_account_is_refused_whatever_its_role(self, role):
        with pytest.raises(ServiceAccountMayNotSwitchGxpMode) as refused:
            gxp_mode.check_may_request(_person(role, is_service_account=True))
        assert "chy-service-accounts" in str(refused.value)


class TestWhoMayApprove:
    def test_a_second_person_of_the_role_may(self):
        approver = _person("admin")
        assert gxp_mode.check_may_approve(
            approver, requested_by=uuid4(), scope_id=PROJECT) is approver

    def test_the_person_who_asked_may_not(self):
        same = _person("architect")
        with pytest.raises(GxpModeSecondPersonRequired) as refused:
            gxp_mode.check_may_approve(same, requested_by=same.id, scope_id=PROJECT)
        assert refused.value.scope_id == PROJECT
        assert "your own" in str(refused.value)

    def test_a_technical_account_is_refused_before_the_question_whose_request_it_is(self):
        """A CI account that did not ask is still not a second person."""
        with pytest.raises(ServiceAccountMayNotSwitchGxpMode):
            gxp_mode.check_may_approve(_person(is_service_account=True),
                                       requested_by=uuid4(), scope_id=PROJECT)

    def test_below_architect_is_refused(self):
        with pytest.raises(AccessDenied):
            gxp_mode.check_may_approve(_person("reviewer"), requested_by=uuid4(), scope_id=PROJECT)


class TestWhoMayWithdraw:
    def test_whoever_asked_may_at_any_role(self):
        asker = _person("contributor")
        assert gxp_mode.check_may_withdraw(asker, requested_by=asker.id) is asker

    @pytest.mark.parametrize("role", ["architect", "admin"])
    def test_anyone_of_the_switching_role_may(self, role):
        other = _person(role)
        assert gxp_mode.check_may_withdraw(other, requested_by=uuid4()) is other

    def test_somebody_else_below_architect_may_not(self):
        with pytest.raises(AccessDenied):
            gxp_mode.check_may_withdraw(_person("reviewer"), requested_by=uuid4())

    def test_a_technical_account_may_not_even_for_its_own_request(self):
        """Marked after it asked, say: still not a person who gives a reason."""
        ci = _person(is_service_account=True)
        with pytest.raises(ServiceAccountMayNotSwitchGxpMode):
            gxp_mode.check_may_withdraw(ci, requested_by=ci.id)


class TestTheReason:
    def test_a_reason_is_taken_as_written(self):
        assert GxpModeWithdrawal(reason="project cancelled").reason == "project cancelled"

    @pytest.mark.parametrize("reason", ["", "   ", "\t\n"])
    def test_blank_is_refused(self, reason):
        with pytest.raises(ValueError, match="reason"):
            GxpModeWithdrawal(reason=reason)

    def test_the_bound_is_the_columns(self):
        assert GxpModeWithdrawal(reason="x" * 500).reason
        with pytest.raises(ValueError):
            GxpModeWithdrawal(reason="x" * 501)


# ── the routes ────────────────────────────────────────────────────────────────

REQUESTER = uuid4()


def _pool(chain, *, role="architect", actor_id=None, is_service_account=False,
          pending=None, inserted=None, approved_at=LATER):
    """A pool whose chain query answers `chain`, and whose transaction answers
    the pending-request lookup with `pending` and the insert with `inserted`."""
    def fetch(sql, *_args):
        return chain if "scope_nodes" in sql else []
    conn_rows = [pending, inserted] if inserted is not None else [pending]
    return make_pool(
        actor=actor_row(actor_id, role=role, is_service_account=is_service_account),
        fetch=fetch, fetchrow=pending, conn_fetchrow=conn_rows, conn_fetchval=approved_at,
    )


def _pending_row(requested_by=REQUESTER, *, withdrawn=False) -> dict:
    """The newest request as kernel.gxp_mode._latest reads it: open unless withdrawn."""
    return {"id": uuid4(), "requested_by": requested_by, "requested_at": SINCE,
            "approved": False, "withdrawn": withdrawn}


class TestTheRoutes:
    _URL = f"/v1/scopes/{PROJECT}/gxp-mode"

    def test_reading_says_off_own_or_inherited(self):
        with client_for(_pool(_chain(org_since=SINCE))) as client:
            response = client.get(self._URL)
        assert response.status_code == 200, response.text
        assert response.json() == {
            "scope_id": str(PROJECT), "enabled": True, "enabled_since": "2026-11-11T09:30:00Z",
            "enabled_by_scope_id": str(ORG), "inherited": True, "pending_request": None,
        }

    def test_reading_shows_the_open_request(self):
        pending = _pending_row()
        with client_for(_pool(_chain(), pending=pending)) as client:
            response = client.get(self._URL)
        assert response.status_code == 200, response.text
        assert response.json()["enabled"] is False
        assert response.json()["pending_request"]["requested_by"] == str(REQUESTER)

    def test_an_unknown_scope_is_a_404_on_every_route(self):
        with client_for(_pool([])) as client:
            assert client.get(self._URL).status_code == 404
            assert client.post(f"{self._URL}/request").status_code == 404
            assert client.post(f"{self._URL}/approval").status_code == 404

    def test_an_architect_requests_and_the_request_is_audited(self):
        inserted = _pending_row(requested_by=actor_row()["id"])
        pool = _pool(_chain(), pending=None, inserted=inserted)
        audit = AsyncMock()
        with patch("kernel.gxp_mode.write_audit", audit), client_for(pool) as client:
            response = client.post(f"{self._URL}/request")
        assert response.status_code == 201, response.text
        assert response.json()["enabled"] is False
        assert response.json()["pending_request"]["id"] == str(inserted["id"])
        [insert] = [c for c in pool.conn.fetchrow.await_args_list
                    if "INSERT INTO gxp_mode_requests" in c.args[0]]
        assert insert.args[1:] == (PROJECT, actor_row()["id"])
        assert audit.await_args.kwargs["action"] == "scope.gxp_mode_requested"
        assert audit.await_args.kwargs["payload"] == {"request_id": str(inserted["id"])}

    def test_a_second_person_approves_and_the_scope_is_on_for_good(self):
        pool = _pool(_chain(), pending=_pending_row(), approved_at=LATER)
        audit = AsyncMock()
        with patch("kernel.gxp_mode.write_audit", audit), client_for(pool) as client:
            response = client.post(f"{self._URL}/approval")
        assert response.status_code == 200, response.text
        assert response.json() == {
            "scope_id": str(PROJECT), "enabled": True, "enabled_since": "2026-11-11T10:00:00Z",
            "enabled_by_scope_id": str(PROJECT), "inherited": False, "pending_request": None,
        }
        [insert] = [c for c in pool.conn.fetchval.await_args_list
                    if "INSERT INTO gxp_mode_approvals" in c.args[0]]
        assert insert.args[2:] == (PROJECT, REQUESTER, actor_row()["id"])
        assert audit.await_args.kwargs["action"] == "scope.gxp_mode_enabled"
        assert audit.await_args.kwargs["payload"]["requested_by"] == str(REQUESTER)

    def test_the_person_who_asked_cannot_approve_and_nothing_is_written(self):
        me = actor_row()["id"]
        pool = _pool(_chain(), pending=_pending_row(requested_by=me))
        with patch("kernel.gxp_mode.write_audit", AsyncMock()) as audit, client_for(pool) as client:
            response = client.post(f"{self._URL}/approval")
        assert response.status_code == 403, response.text
        assert "your own" in response.json()["detail"]
        assert not [c for c in pool.conn.fetchval.await_args_list
                    if "INSERT INTO gxp_mode_approvals" in c.args[0]]
        audit.assert_not_awaited()

    @pytest.mark.parametrize("route", ["request", "approval"])
    def test_a_technical_account_is_refused_on_both_routes(self, route):
        pool = _pool(_chain(), is_service_account=True, pending=_pending_row())
        with client_for(pool) as client:
            response = client.post(f"{self._URL}/{route}")
        assert response.status_code == 403, response.text
        assert "technical account" in response.json()["detail"]

    @pytest.mark.parametrize("route", ["request", "approval"])
    def test_a_reviewer_is_refused_on_both_routes(self, route):
        pool = _pool(_chain(), role="reviewer", pending=_pending_row())
        with client_for(pool) as client:
            assert client.post(f"{self._URL}/{route}").status_code == 403

    def test_below_a_gxp_scope_there_is_nothing_to_request(self):
        """Inherited and never loosened: the project is on through the
        organisation, so a request would promise a decision there is none of."""
        pool = _pool(_chain(org_since=SINCE))
        with client_for(pool) as client:
            response = client.post(f"{self._URL}/request")
        assert response.status_code == 409, response.text
        assert f"scope {ORG} above it" in response.json()["detail"]
        assert "never switched off" in response.json()["detail"]

    def test_a_second_request_while_one_is_open_is_refused(self):
        pool = _pool(_chain(), pending=_pending_row())
        with client_for(pool) as client:
            response = client.post(f"{self._URL}/request")
        assert response.status_code == 409, response.text
        assert "open request" in response.json()["detail"]

    def test_approving_without_a_request_is_a_404(self):
        with client_for(_pool(_chain(), pending=None)) as client:
            response = client.post(f"{self._URL}/approval")
        assert response.status_code == 404, response.text
        assert "no open request" in response.json()["detail"]


class TestWithdrawing:
    _URL = f"/v1/scopes/{PROJECT}/gxp-mode/withdrawal"
    _BODY = {"reason": "project cancelled before it started"}

    def test_whoever_asked_withdraws_and_it_is_audited_with_the_reason(self):
        me = actor_row()["id"]
        pool = _pool(_chain(), role="contributor", pending=_pending_row(requested_by=me))
        audit = AsyncMock()
        with patch("kernel.gxp_mode.write_audit", audit), client_for(pool) as client:
            response = client.post(self._URL, json=self._BODY)
        assert response.status_code == 200, response.text
        assert response.json()["enabled"] is False
        assert response.json()["pending_request"] is None
        [insert] = [c for c in pool.conn.execute.await_args_list
                    if "INSERT INTO gxp_mode_withdrawals" in c.args[0]]
        assert insert.args[2:] == (PROJECT, me, self._BODY["reason"])
        assert audit.await_args.kwargs["action"] == "scope.gxp_mode_withdrawn"
        assert audit.await_args.kwargs["payload"]["reason"] == self._BODY["reason"]
        assert audit.await_args.kwargs["payload"]["requested_by"] == str(me)

    def test_another_architect_withdraws_too(self):
        pool = _pool(_chain(), pending=_pending_row())
        with patch("kernel.gxp_mode.write_audit", AsyncMock()), client_for(pool) as client:
            assert client.post(self._URL, json=self._BODY).status_code == 200

    def test_a_contributor_who_did_not_ask_is_refused(self):
        pool = _pool(_chain(), role="contributor", pending=_pending_row())
        with client_for(pool) as client:
            assert client.post(self._URL, json=self._BODY).status_code == 403

    def test_a_technical_account_is_refused(self):
        pool = _pool(_chain(), is_service_account=True, pending=_pending_row())
        with client_for(pool) as client:
            response = client.post(self._URL, json=self._BODY)
        assert response.status_code == 403, response.text
        assert "technical account" in response.json()["detail"]

    def test_withdrawing_twice_is_a_409_that_points_to_a_new_request(self):
        pool = _pool(_chain(), pending=_pending_row(withdrawn=True))
        with patch("kernel.gxp_mode.write_audit", AsyncMock()) as audit, client_for(pool) as client:
            response = client.post(self._URL, json=self._BODY)
        assert response.status_code == 409, response.text
        assert "was withdrawn" in response.json()["detail"]
        assert f"POST /v1/scopes/{PROJECT}/gxp-mode/request" in response.json()["detail"]
        audit.assert_not_awaited()

    def test_a_withdrawn_request_is_not_approved(self):
        pool = _pool(_chain(), pending=_pending_row(withdrawn=True))
        with patch("kernel.gxp_mode.write_audit", AsyncMock()) as audit, client_for(pool) as client:
            response = client.post(f"/v1/scopes/{PROJECT}/gxp-mode/approval")
        assert response.status_code == 409, response.text
        assert "was withdrawn" in response.json()["detail"]
        assert not [c for c in pool.conn.fetchval.await_args_list
                    if "INSERT INTO gxp_mode_approvals" in c.args[0]]
        audit.assert_not_awaited()

    def test_after_a_withdrawal_a_new_request_is_taken(self):
        """Counter-probe to the pending rule: a withdrawn request is not open."""
        inserted = _pending_row(requested_by=actor_row()["id"])
        pool = _pool(_chain(), pending=_pending_row(withdrawn=True), inserted=inserted)
        with patch("kernel.gxp_mode.write_audit", AsyncMock()), client_for(pool) as client:
            response = client.post(f"/v1/scopes/{PROJECT}/gxp-mode/request")
        assert response.status_code == 201, response.text

    def test_a_withdrawn_request_is_not_shown_as_open(self):
        with client_for(_pool(_chain(), pending=_pending_row(withdrawn=True))) as client:
            assert client.get(f"/v1/scopes/{PROJECT}/gxp-mode").json()["pending_request"] is None

    def test_nothing_to_withdraw_is_a_404(self):
        with client_for(_pool(_chain(), pending=None)) as client:
            assert client.post(self._URL, json=self._BODY).status_code == 404

    @pytest.mark.parametrize("body", [{}, {"reason": ""}, {"reason": "   "}, {"reason": "x" * 501}])
    def test_a_missing_blank_or_overlong_reason_is_a_422_before_anything_is_read(self, body):
        pool = _pool(_chain(), pending=_pending_row())
        with client_for(pool) as client:
            assert client.post(self._URL, json=body).status_code == 422
        pool.acquire.assert_not_called()

    @pytest.mark.parametrize(("reason", "found"), [
        ("Rückfragen an erika@example.de", "an e-mail address"),
        ("Konto DE89 3704 0044 0532 0130 00 geschlossen", "an IBAN"),
        ("erika@example.de, Konto DE89370400440532013000", "an e-mail address and an IBAN"),
    ])
    def test_a_reason_that_looks_like_personal_data_is_refused_before_anything_is_read(
            self, reason, found):
        """The reason lands in the audit log for good; the shipped rules read
        it first. Refused with what was found, in words, and the way out."""
        pool = _pool(_chain(), pending=_pending_row())
        with patch("kernel.gxp_mode.write_audit", AsyncMock()) as audit, client_for(pool) as client:
            response = client.post(self._URL, json={"reason": reason})
        assert response.status_code == 422, response.text
        assert f"what looks like {found}" in response.json()["detail"]
        assert "Remove it and send again" in response.json()["detail"]
        assert "example.de" not in response.json()["detail"]
        pool.acquire.assert_not_called()
        audit.assert_not_awaited()

    def test_a_near_miss_passes(self):
        """An article number that fits the IBAN pattern and fails its length:
        what the redaction would leave standing, this leaves standing too."""
        pool = _pool(_chain(), pending=_pending_row())
        with patch("kernel.gxp_mode.write_audit", AsyncMock()), client_for(pool) as client:
            response = client.post(self._URL, json={"reason": "Artikel AB12 CDEF GHIJ zurückgezogen"})
        assert response.status_code == 200, response.text


# ── once on, always on ────────────────────────────────────────────────────────

@pytest.mark.req("REQ-GXP-001")
def test_the_contract_offers_no_way_off():
    """The routes of the mode are a read, two steps on and one step back before
    the switch. No DELETE, no PUT with a body that could say false — a route
    that is not in the contract cannot be called by a client generated from
    it. Only the withdrawal takes a body: the reason."""
    spec = yaml.safe_load(
        (Path(__file__).resolve().parent.parent / "openapi.yaml").read_text(encoding="utf-8"))
    gxp_paths = {path: sorted(ops) for path, ops in spec["paths"].items() if "gxp-mode" in path}
    assert gxp_paths == {
        "/v1/scopes/{scope_id}/gxp-mode": ["get"],
        "/v1/scopes/{scope_id}/gxp-mode/request": ["post"],
        "/v1/scopes/{scope_id}/gxp-mode/approval": ["post"],
        "/v1/scopes/{scope_id}/gxp-mode/withdrawal": ["post"],
    }
    assert "requestBody" not in spec["paths"]["/v1/scopes/{scope_id}/gxp-mode/request"]["post"]
    assert "requestBody" not in spec["paths"]["/v1/scopes/{scope_id}/gxp-mode/approval"]["post"]
    assert "requestBody" in spec["paths"]["/v1/scopes/{scope_id}/gxp-mode/withdrawal"]["post"]
