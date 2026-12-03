"""
tests/test_decider.py

Who may decide at a gate or judge a sample — the rule, the service that
applies it, and the response that reports it (CHY-275 part 2, CHY-284).

Three layers, each with the failure it catches shown first:

  the rule       contexts/orchestration/decider.py, pure: built from values, no
                 database. Every refusal has its counterpart that must pass —
                 a rule that refuses everyone passes every refusal test
  the service    `record_oversight` against the store that remembers
                 (tests/test_workflow_advance.py): a refusal leaves the gate
                 waiting with nothing written, a self-approval is in the audit
                 entry, in the log and in what the service returns
  the response   the two routes put `Cohereny-Notice` on the answer exactly
                 when the service says so

What this file cannot see: row security on the line of runs, and the mode read
from a real scope chain. tests/integration/test_who_decides_db.py shows both.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from contexts.orchestration import decider, service
from contexts.orchestration.errors import (
    AdminMayNotDecide,
    ServiceAccountMayNotDecide,
    StarterMayNotDecide,
    StarterNotEstablished,
)
from contexts.orchestration.schema import OversightDecision, ReviewSampleOut, WorkflowRunOut
from kernel import signatures
from kernel.audit import ACTION_RUN_OVERSIGHT
from tests.conftest import client_for, make_pool
from tests.test_workflow_advance import (
    _at_the_gate,
    _caller,
    _engine,
    _NullPool,
    _resolved,
    _signed,
)


def _person(role: str = "reviewer", **kw) -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), role=role, is_service_account=False, **kw)


def _run_row(starter=None, parent=None) -> dict:
    return {"id": uuid4(), "actor_id": starter, "parent_run_id": parent}


SOMEONE_ELSE = decider.Starters(ids=frozenset({uuid4()}))


# ── the rule ──────────────────────────────────────────────────────────────────

class TestTheStartersOfARun:
    def test_a_run_nothing_called_has_one_starter(self):
        me = uuid4()
        assert decider.starters_of([_run_row(me)]) == decider.Starters(frozenset({me}), True)

    def test_the_starters_of_the_runs_above_count_as_well(self):
        """E4: for a sub-workflow the starter of the parent run counts."""
        top = _run_row(uuid4())
        middle = _run_row(uuid4(), parent=top["id"])
        bottom = _run_row(uuid4(), parent=middle["id"])
        found = decider.starters_of([bottom, top, middle])  # order does not matter
        assert found.ids == {top["actor_id"], middle["actor_id"], bottom["actor_id"]}
        assert found.established

    def test_a_parent_that_could_not_be_read_leaves_them_unestablished(self):
        """Row security hid the run above: its starter, and whatever is above
        it, is not known — and the answer must not look as if it were."""
        child = _run_row(uuid4(), parent=uuid4())
        found = decider.starters_of([child])
        assert found.ids == {child["actor_id"]}
        assert not found.established

    def test_a_run_that_names_nobody_leaves_them_unestablished(self):
        assert not decider.starters_of([_run_row(None)]).established

    def test_no_rows_establish_nothing(self):
        """Counter-probe to `all()` over an empty list, which is True."""
        assert not decider.starters_of([]).established

    def test_a_direct_call_has_its_caller_and_nothing_above(self):
        me = uuid4()
        assert decider.caller_of_direct_call(me) == decider.Starters(frozenset({me}), True)


class TestATechnicalAccount:
    def test_it_is_refused(self):
        account = SimpleNamespace(id=uuid4(), role="architect", is_service_account=True)
        with pytest.raises(ServiceAccountMayNotDecide):
            decider.require_person(account)

    def test_a_person_is_not(self):
        decider.require_person(_person("architect"))


@pytest.mark.req("REQ-GXP-006")
class TestAnAdminInGxpMode:
    """Administration apart from review (CHY-284, decided 12.11.2026)."""

    @pytest.mark.parametrize("approves", [True, False])
    def test_it_does_not_decide_whatever_the_decision(self, approves):
        with pytest.raises(AdminMayNotDecide):
            decider.judge_decision(_person("admin"), starters=SOMEONE_ELSE,
                                   gxp_mode=True, approves=approves)

    @pytest.mark.parametrize("role", ["reviewer", "architect"])
    def test_the_roles_below_decide(self, role):
        """Counter-probe: the rule names `admin`, not "everyone above reviewer"."""
        assert decider.judge_decision(_person(role), starters=SOMEONE_ELSE,
                                      gxp_mode=True, approves=True) is False

    def test_outside_gxp_mode_an_admin_decides(self):
        """Counter-probe: the mode switches the rule on, the role alone does not."""
        assert decider.judge_decision(_person("admin"), starters=SOMEONE_ELSE,
                                      gxp_mode=False, approves=True) is False

    def test_an_admin_who_also_started_it_is_told_about_the_role(self):
        """The coarser rule first: its sentence is the one that cannot be
        worked around by letting somebody else start the run."""
        admin = _person("admin")
        with pytest.raises(AdminMayNotDecide):
            decider.judge_decision(admin, starters=decider.Starters(frozenset({admin.id})),
                                   gxp_mode=True, approves=True)


@pytest.mark.req("REQ-GXP-003")
class TestTheStarter:
    """E4: refused in GxP mode, marked outside it."""

    @pytest.mark.parametrize("approves", [True, False])
    def test_in_gxp_mode_they_do_not_decide_whatever_the_decision(self, approves):
        me = _person()
        with pytest.raises(StarterMayNotDecide):
            decider.judge_decision(me, starters=decider.Starters(frozenset({me.id})),
                                   gxp_mode=True, approves=approves)

    def test_in_gxp_mode_the_starter_of_a_run_above_does_not_decide_either(self):
        me = _person()
        top = _run_row(me.id)
        child = _run_row(uuid4(), parent=top["id"])
        with pytest.raises(StarterMayNotDecide):
            decider.judge_decision(me, starters=decider.starters_of([child, top]),
                                   gxp_mode=True, approves=True)

    def test_in_gxp_mode_somebody_else_decides(self):
        """Counter-probe: the rule must not close the gate to everyone."""
        assert decider.judge_decision(_person(), starters=SOMEONE_ELSE,
                                      gxp_mode=True, approves=True) is False

    def test_outside_gxp_mode_their_approval_is_a_self_approval(self):
        me = _person()
        assert decider.judge_decision(me, starters=decider.Starters(frozenset({me.id})),
                                      gxp_mode=False, approves=True) is True

    def test_outside_gxp_mode_their_rejection_is_not(self):
        """Saying no to one's own result releases nothing unchecked."""
        me = _person()
        assert decider.judge_decision(me, starters=decider.Starters(frozenset({me.id})),
                                      gxp_mode=False, approves=False) is False

    def test_outside_gxp_mode_somebody_elses_approval_is_not(self):
        assert decider.judge_decision(_person(), starters=SOMEONE_ELSE,
                                      gxp_mode=False, approves=True) is False


@pytest.mark.req("REQ-GXP-003")
class TestStartersThatCannotBeEstablished:
    UNSEEN = decider.Starters(ids=frozenset({uuid4()}), established=False)

    def test_in_gxp_mode_nobody_decides_on_an_assumption(self):
        with pytest.raises(StarterNotEstablished):
            decider.judge_decision(_person(), starters=self.UNSEEN,
                                   gxp_mode=True, approves=True)

    def test_a_known_starter_is_still_told_that_they_are_one(self):
        me = _person()
        with pytest.raises(StarterMayNotDecide):
            decider.judge_decision(
                me, starters=decider.Starters(frozenset({me.id}), established=False),
                gxp_mode=True, approves=True)

    def test_outside_gxp_mode_the_answer_is_that_it_is_not_known(self):
        """None, not False: the audit entry must not claim a check nobody made."""
        assert decider.judge_decision(_person(), starters=self.UNSEEN,
                                      gxp_mode=False, approves=True) is None

    def test_a_rejection_is_no_self_approval_whoever_started_it(self):
        assert decider.judge_decision(_person(), starters=self.UNSEEN,
                                      gxp_mode=False, approves=False) is False


# ── the service, at a gate ────────────────────────────────────────────────────

def _as(monkeypatch, actor) -> None:
    monkeypatch.setattr(service, "resolve_actor", lambda _pool, _caller: _resolved(actor))


async def _decide(run_id, decision="approved", *, content_sha256: str | None = None):
    """A decision by a caller with a full name, so that in GxP mode it can be a
    signature (CHY-281) — given the checksum of the gate's input. With the
    checksum, it is signed as a client signs in GxP mode: asked for, signed in
    for (CHY-280); without, it is refused before either matters."""
    body = OversightDecision(decision=decision, content_sha256=content_sha256)
    if content_sha256 is not None:
        advance, _request = await _signed(run_id, body)
        return advance
    return await service.record_oversight(
        _NullPool(), replace(_caller(), full_name="Rita Reviewer"), run_id, body,
        engine=_engine())


def _signable(db, gate) -> str:
    """What GxP mode asks of a gate before anyone signs there (CHY-281, CHY-282):
    a meaning on the gate, and the checksum of its input to name."""
    gate["signature_meaning"] = "approval"
    [execution] = [e for e in db.executions if e["node_id"] == gate["id"]]
    return signatures.content_checksum(execution["input_data"])


def _starter_of(db, run_id, role="reviewer") -> SimpleNamespace:
    return SimpleNamespace(id=db.runs[run_id]["actor_id"], role=role, is_service_account=False)


def _untouched(db, run_id, gate) -> bool:
    """The gate still waits and nothing was recorded about a decision."""
    claimed = [e for e in db.executions if e["node_id"] == gate["id"]]
    return (claimed[0]["status"] == "running"
            and db.runs[run_id]["status"] == "awaiting_oversight"
            and not db.votes
            and not [a for a in db.audits if a["action"] == ACTION_RUN_OVERSIGHT])


def _oversight_entry(db) -> dict:
    [entry] = [a for a in db.audits if a["action"] == ACTION_RUN_OVERSIGHT]
    return entry["payload"]


class TestTheStarterAtTheGate:
    @pytest.mark.req("REQ-GXP-003")
    @pytest.mark.parametrize("decision", ["approved", "rejected"])
    async def test_in_gxp_mode_the_starter_is_refused_and_the_gate_stays(
            self, monkeypatch, decision):
        db, run_id, gate = await _at_the_gate(monkeypatch)
        db.gxp_mode = True
        _as(monkeypatch, _starter_of(db, run_id))
        with pytest.raises(StarterMayNotDecide):
            await _decide(run_id, decision)
        assert _untouched(db, run_id, gate)

    @pytest.mark.req("REQ-GXP-003")
    async def test_the_mode_switched_on_while_the_run_waited_applies(self, monkeypatch):
        """E5. The run reached the gate outside GxP mode; the decision is read
        against the scope as it is when it is taken."""
        db, run_id, gate = await _at_the_gate(monkeypatch)
        assert db.gxp_mode is False, "the run reached the gate outside GxP mode"
        db.gxp_mode = True
        _as(monkeypatch, _starter_of(db, run_id))
        with pytest.raises(StarterMayNotDecide):
            await _decide(run_id)
        assert _untouched(db, run_id, gate)

    @pytest.mark.req("REQ-GXP-003")
    async def test_in_gxp_mode_the_starter_of_the_parent_run_is_refused(self, monkeypatch):
        db, run_id, gate = await _at_the_gate(monkeypatch)
        db.gxp_mode = True
        parent = _run_row(uuid4())
        db.runs[parent["id"]] = parent
        db.runs[run_id]["parent_run_id"] = parent["id"]
        _as(monkeypatch, SimpleNamespace(id=parent["actor_id"], role="reviewer",
                                         is_service_account=False))
        with pytest.raises(StarterMayNotDecide):
            await _decide(run_id)
        assert _untouched(db, run_id, gate)

    @pytest.mark.req("REQ-GXP-003")
    async def test_in_gxp_mode_a_parent_run_out_of_sight_refuses(self, monkeypatch):
        """The parent is not among the rows the reviewer can read."""
        db, run_id, gate = await _at_the_gate(monkeypatch)
        db.gxp_mode = True
        db.runs[run_id]["parent_run_id"] = uuid4()
        _as(monkeypatch, _person())
        with pytest.raises(StarterNotEstablished):
            await _decide(run_id)
        assert _untouched(db, run_id, gate)

    async def test_in_gxp_mode_somebody_else_decides_and_it_is_no_self_approval(
            self, monkeypatch):
        """Counter-probe to the three refusals above."""
        db, run_id, gate = await _at_the_gate(monkeypatch)
        db.gxp_mode = True
        _as(monkeypatch, _person())
        result = await _decide(run_id, content_sha256=_signable(db, gate))
        assert result.run.status == "complete"
        assert result.self_approved is False
        assert _oversight_entry(db)["self_approved"] is False

    @pytest.mark.req("REQ-GXP-003")
    async def test_outside_gxp_mode_the_starters_approval_is_marked_and_warned_about(
            self, monkeypatch, caplog):
        db, run_id, _gate = await _at_the_gate(monkeypatch)
        starter = _starter_of(db, run_id)
        _as(monkeypatch, starter)
        with caplog.at_level(logging.WARNING, logger=service.__name__):
            result = await _decide(run_id)
        assert result.run.status == "complete", "allowed, so one person can work at all"
        assert result.self_approved is True
        assert _oversight_entry(db)["self_approved"] is True
        [warning] = [r for r in caplog.records if "approved by the person who started it"
                     in r.getMessage()]
        # Ids as fields, nothing of the run's content in the sentence (CONVENTIONS §5).
        assert (warning.run_id, warning.actor_id) == (str(run_id), str(starter.id))

    async def test_outside_gxp_mode_somebody_elses_approval_is_not_marked(
            self, monkeypatch, caplog):
        """Counter-probe: the mark must tell the two apart."""
        db, run_id, _gate = await _at_the_gate(monkeypatch)
        _as(monkeypatch, _person())
        with caplog.at_level(logging.WARNING, logger=service.__name__):
            result = await _decide(run_id)
        assert result.self_approved is False
        assert _oversight_entry(db)["self_approved"] is False
        assert not [r for r in caplog.records if "started it" in r.getMessage()]

    async def test_outside_gxp_mode_the_starters_rejection_is_not_marked(self, monkeypatch):
        db, run_id, _gate = await _at_the_gate(monkeypatch)
        _as(monkeypatch, _starter_of(db, run_id))
        result = await _decide(run_id, "rejected")
        assert result.run.status == "rejected"
        assert result.self_approved is False
        assert _oversight_entry(db)["self_approved"] is False

    async def test_the_first_of_four_eyes_by_the_starter_is_marked_and_still_waits(
            self, monkeypatch):
        """The mark belongs to the vote, not to the gate closing."""
        db, run_id, _gate = await _at_the_gate(monkeypatch, "four_eyes")
        _as(monkeypatch, _starter_of(db, run_id))
        result = await _decide(run_id)
        assert result.run.status == "awaiting_oversight"
        assert result.self_approved is True


class TestAnAdminAtTheGate:
    @pytest.mark.req("REQ-GXP-006")
    @pytest.mark.parametrize("decision", ["approved", "rejected"])
    async def test_in_gxp_mode_an_admin_is_refused_and_the_gate_stays(
            self, monkeypatch, decision):
        db, run_id, gate = await _at_the_gate(monkeypatch)
        db.gxp_mode = True
        _as(monkeypatch, _person("admin"))
        with pytest.raises(AdminMayNotDecide):
            await _decide(run_id, decision)
        assert _untouched(db, run_id, gate)

    async def test_in_gxp_mode_an_architect_decides(self, monkeypatch):
        """Counter-probe: the rule names admin, not the roles above reviewer."""
        db, run_id, gate = await _at_the_gate(monkeypatch)
        db.gxp_mode = True
        _as(monkeypatch, _person("architect"))
        assert (await _decide(run_id, content_sha256=_signable(db, gate))).run.status == "complete"

    async def test_outside_gxp_mode_an_admin_decides(self, monkeypatch):
        """Counter-probe: without the mode the rule is not there."""
        _db, run_id, _gate = await _at_the_gate(monkeypatch)
        _as(monkeypatch, _person("admin"))
        assert (await _decide(run_id)).run.status == "complete"


# ── the response ──────────────────────────────────────────────────────────────

def _run_out() -> WorkflowRunOut:
    return WorkflowRunOut(id=uuid4(), workflow_id=uuid4(), workflow_version=1,
                          status="complete", created_at=datetime(2026, 11, 17, tzinfo=UTC))


def _sample_out() -> ReviewSampleOut:
    return ReviewSampleOut(sample_id=uuid4(), source="direct_call", scope_id=uuid4(),
                           drawn_at=datetime(2026, 11, 17, tzinfo=UTC), verdict="confirmed")


class TestTheNoticeInTheResponse:
    """`Cohereny-Notice`, as for a self-approved data-flow block (ADR-045)."""

    @staticmethod
    def _decide(monkeypatch, *, self_approved: bool):
        async def record_oversight(*_a, **_k):
            return service.Advance(_run_out(), 0, self_approved=self_approved)

        monkeypatch.setattr(service, "record_oversight", record_oversight)
        with client_for(make_pool()) as client:
            return client.post(f"/v1/workflows/runs/{uuid4()}/oversight",
                               json={"decision": "approved"})

    @staticmethod
    def _judge(monkeypatch, *, self_approved: bool):
        async def judge_sample(*_a, **_k):
            return service.SampleJudged(_sample_out(), self_approved=self_approved)

        monkeypatch.setattr(service, "judge_sample", judge_sample)
        with client_for(make_pool()) as client:
            return client.post(f"/v1/samples/{uuid4()}/verdict", json={"verdict": "confirmed"})

    @pytest.mark.req("REQ-GXP-003")
    def test_a_self_approved_gate_decision_carries_it(self, monkeypatch):
        response = self._decide(monkeypatch, self_approved=True)
        assert response.status_code == 200, response.text
        assert "nobody second reviewed" in response.headers["Cohereny-Notice"]

    def test_any_other_gate_decision_does_not(self, monkeypatch):
        response = self._decide(monkeypatch, self_approved=False)
        assert response.status_code == 200, response.text
        assert "Cohereny-Notice" not in response.headers

    @pytest.mark.req("REQ-GXP-003")
    def test_a_self_approved_sample_carries_it_and_the_body_is_the_sample(self, monkeypatch):
        response = self._judge(monkeypatch, self_approved=True)
        assert response.status_code == 200, response.text
        assert "nobody second reviewed" in response.headers["Cohereny-Notice"]
        assert response.json()["verdict"] == "confirmed"
        assert "self_approved" not in response.json(), "a header, not a field of the sample"

    def test_any_other_verdict_does_not(self, monkeypatch):
        response = self._judge(monkeypatch, self_approved=False)
        assert response.status_code == 200, response.text
        assert "Cohereny-Notice" not in response.headers

    @pytest.mark.parametrize("error", [AdminMayNotDecide, StarterMayNotDecide,
                                       StarterNotEstablished])
    def test_each_refusal_is_a_403_that_says_why(self, monkeypatch, error):
        async def record_oversight(*_a, **_k):
            raise error

        monkeypatch.setattr(service, "record_oversight", record_oversight)
        with client_for(make_pool()) as client:
            response = client.post(f"/v1/workflows/runs/{uuid4()}/oversight",
                                   json={"decision": "approved"})
        assert response.status_code == 403, response.text
        assert "GxP mode" in response.text
