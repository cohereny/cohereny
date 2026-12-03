"""
tests/test_gxp_reasons.py

In GxP mode a decision comes with its reason, without a database (CHY-283).

The integration suite shows all six writers against PostgreSQL
(tests/integration/test_gxp_reasons_db.py), where the mode is read off a real
scope chain. Held here: the rule itself, the order it is asked in at the gate —
before anything is written — and the status codes the API answers with.

Every unit test starts outside GxP mode (the `scopes_outside_gxp_mode` fixture
of tests/conftest.py); the tests below that need the mode on say so by
replacing `gxp_mode.gxp_mode_of`, the one question the rule asks.
"""
from __future__ import annotations

import json
from uuid import uuid4

import pytest

from api.main import _KERNEL_STATUS
from contexts.orchestration import service
from contexts.orchestration.schema import OversightDecision, RunCancelRequest
from kernel import gxp_mode
from kernel.errors import (
    GxpContentPeriodNotSet,
    GxpPeriodShortened,
    GxpTraceShorterThanContent,
    ReasonCarriesIdentifiers,
    ReasonRequiredInGxpMode,
)
from kernel.redaction import refuse_identifiers_in
from tests.conftest import client_for
from tests.test_retention import _TEAM, _audit, _pool, _stored
from tests.test_workflow_advance import _at_the_gate, _caller, _engine, _NullPool

pytestmark = pytest.mark.req("REQ-GXP-004")


@pytest.fixture
def in_gxp_mode(monkeypatch) -> list:
    """Every scope is in GxP mode; the list records which scopes were asked about."""
    asked: list = []

    async def on(_conn, scope_id):
        asked.append(scope_id)
        return True

    monkeypatch.setattr(gxp_mode, "gxp_mode_of", on)
    return asked


# ── the rule ──────────────────────────────────────────────────────────────────

class TestTheRule:
    @pytest.mark.parametrize(("reason", "given"), [
        (None, False), ("", False), ("   ", False), ("\n\t", False),
        ("x", True), ("  figures checked  ", True),
    ])
    def test_whitespace_is_not_a_reason(self, reason, given):
        assert gxp_mode.reason_given(reason) is given

    @pytest.mark.parametrize("reason", [None, "", "  "])
    async def test_in_gxp_mode_no_reason_is_refused_and_says_where_to_send_it(
            self, in_gxp_mode, reason):
        scope = uuid4()
        with pytest.raises(ReasonRequiredInGxpMode) as refused:
            await gxp_mode.require_reason(None, scope, reason, what="stopping a run",
                                          field="change_reason")
        assert in_gxp_mode == [scope]
        assert (refused.value.what, refused.value.field) == ("stopping a run", "change_reason")
        assert "stopping a run needs a reason" in str(refused.value)
        assert "`change_reason`" in str(refused.value)

    async def test_in_gxp_mode_a_reason_goes_through(self, in_gxp_mode):
        await gxp_mode.require_reason(None, uuid4(), "figures checked", what="this")

    async def test_outside_gxp_mode_no_reason_goes_through(self):
        """Counter-probe: the fixture's default — not in GxP mode."""
        await gxp_mode.require_reason(None, uuid4(), None, what="this")

    def test_the_refusals_are_the_callers_to_fix_or_the_installations_state(self):
        """422 where the body lacks something, 409 where the periods refuse."""
        assert _KERNEL_STATUS[ReasonRequiredInGxpMode] == 422
        assert {_KERNEL_STATUS[error] for error in (
            GxpContentPeriodNotSet, GxpTraceShorterThanContent, GxpPeriodShortened)} == {409}


class TestAReasonForTheLog:
    def test_no_reason_is_nothing_to_read(self):
        refuse_identifiers_in(None)
        refuse_identifiers_in("")

    def test_an_identifier_is_refused_by_its_category_never_its_value(self):
        with pytest.raises(ReasonCarriesIdentifiers) as refused:
            refuse_identifiers_in("as agreed with erika.probe@example.de")
        assert refused.value.categories == ("EMAIL",)
        assert "example.de" not in str(refused.value)

    def test_an_administrative_note_passes(self):
        refuse_identifiers_in("retention schedule 2027, batch records")


# ── at the gate, before anything is written ───────────────────────────────────

class TestAtTheGate:
    @pytest.mark.parametrize("decision", ["approved", "rejected"])
    async def test_a_decision_without_a_reason_writes_nothing(
            self, monkeypatch, in_gxp_mode, decision):
        db, run_id, _gate = await _at_the_gate(monkeypatch)
        audited_before = len(db.audits)

        with pytest.raises(ReasonRequiredInGxpMode) as refused:
            await service.record_oversight(
                _NullPool(), _caller(), run_id, OversightDecision(decision=decision),
                engine=_engine())

        assert refused.value.what == "a decision at a gate"
        assert in_gxp_mode == [db.scope_id], "the mode is the scope's of the run's workflow"
        assert db.votes == []
        assert len(db.audits) == audited_before
        assert db.runs[run_id]["status"] == "awaiting_oversight"

    async def test_with_a_reason_the_entry_says_so_and_names_the_vote(
            self, monkeypatch, in_gxp_mode):
        db, run_id, gate = await _at_the_gate(monkeypatch)

        result = await service.record_oversight(
            _NullPool(), _caller(), run_id,
            OversightDecision(decision="rejected", reason="numbers look wrong"),
            engine=_engine())

        assert result.run.status == "rejected"
        entry = next(a for a in db.audits if a["action"] == "workflow.run_oversight_decided")
        claimed = next(e for e in db.executions if e["node_id"] == gate["id"])
        assert entry["payload"]["reason_given"] is True
        assert entry["payload"]["execution_id"] == str(claimed["id"])
        assert "numbers look wrong" not in json.dumps(entry["payload"])

    async def test_stopping_a_run_without_a_reason_stops_nothing(
            self, monkeypatch, in_gxp_mode):
        db, run_id, _gate = await _at_the_gate(monkeypatch)

        with pytest.raises(ReasonRequiredInGxpMode) as refused:
            await service.cancel_run(_NullPool(), _caller(), run_id, RunCancelRequest(),
                                     engine=_engine())

        assert refused.value.what == "stopping a run"
        assert db.runs[run_id]["status"] == "awaiting_oversight"
        assert not [a for a in db.audits if a["action"] == "workflow.run_cancelled"]


# ── a period change, through the API ──────────────────────────────────────────

class TestAPeriodChange:
    def test_the_reason_is_audited_with_the_change(self):
        pool = _pool("admin", conn_rows=[None, _stored("run_content", _TEAM, 90)])
        with client_for(pool) as client:
            response = client.put(
                "/v1/admin/retention/run_content",
                json={"scope_id": str(_TEAM), "keep_days": 90, "reason": "schedule 2027"})
        assert response.status_code == 200, response.text
        (_, payload), = _audit(pool)
        assert payload["reason"] == "schedule 2027"

    def test_a_reason_with_an_identifier_is_a_422_and_nothing_is_written(self):
        pool = _pool("admin", conn_rows=[None, _stored("run_content", _TEAM, 90)])
        with client_for(pool) as client:
            response = client.put(
                "/v1/admin/retention/run_content",
                json={"scope_id": str(_TEAM), "keep_days": 90,
                      "reason": "as agreed with erika.probe@example.de"})
        assert response.status_code == 422, response.text
        assert "an e-mail address" in response.json()["detail"]
        assert _audit(pool) == []

    def test_a_reason_longer_than_the_column_of_a_note_is_refused(self):
        with client_for(_pool("admin")) as client:
            response = client.put("/v1/admin/retention/run_content",
                                  json={"keep_days": 90, "reason": "x" * 501})
        assert response.status_code == 422

    def test_a_removal_takes_its_reason_as_a_parameter_and_audits_it(self):
        pool = _pool("admin", conn_rows=[{"keep_days": 90}])
        with client_for(pool) as client:
            response = client.delete(
                "/v1/admin/retention/run_content",
                params={"scope_id": str(_TEAM), "reason": "back to the organisation's period"})
        assert response.status_code == 204, response.text
        (_, payload), = _audit(pool)
        assert (payload["removed"], payload["reason"]) == (
            True, "back to the organisation's period")

    def test_a_removal_with_an_identifier_in_its_reason_is_a_422(self):
        pool = _pool("admin", conn_rows=[{"keep_days": 90}])
        with client_for(pool) as client:
            response = client.delete(
                "/v1/admin/retention/run_content",
                params={"scope_id": str(_TEAM), "reason": "erika.probe@example.de asked"})
        assert response.status_code == 422, response.text
        assert _audit(pool) == []
