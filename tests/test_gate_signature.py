"""
tests/test_gate_signature.py

A decision at a gate as an electronic signature, without a database
(CHY-281, CHY-282).

Three layers, each with the case it has to catch:

  the rule       kernel/signatures.py, pure: when a checksum still holds and
                 when a vote reads as signed
  the service    `record_oversight` against the store that remembers
                 (tests/test_workflow_advance.py): what a vote carries, and
                 what GxP mode refuses before anything is written
  the reading    `GET /runs/{id}/nodes` with the pool doubled: a signature of
                 a changed input reads as unsigned

What only PostgreSQL shows — the CHECK that keeps plain names out of votes that
are no signature, the column grant that keeps a vote from being rewritten, the
owner changing an input under a signature — is in
tests/integration/test_gate_signatures_db.py.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from contexts.orchestration import service
from contexts.orchestration.errors import (
    GateContentDiffers,
    GateMeaningMissing,
    ServiceAccountMayNotDecide,
    SignedContentNotNamed,
    SignerNameMissing,
)
from contexts.orchestration.schema import OversightDecision
from kernel import signatures
from kernel.audit import ACTION_RUN_OVERSIGHT
from kernel.identity import full_name_of
from tests.conftest import client_for, make_pool
from tests.test_run_nodes import _execution, _get, _rows, _run_row
from tests.test_workflow_advance import _at_the_gate, _caller, _engine, _NullPool, _signed

# ── the rule ──────────────────────────────────────────────────────────────────

_INPUT = {"draft": {"content": "Der Kredit über 40.000 EUR wird gewährt."}, "score": 0.5}


class TestTheChecksum:
    @pytest.mark.req("REQ-GATE-008")
    def test_it_is_the_same_whatever_order_the_input_was_built_in(self):
        assert signatures.content_checksum({"score": 0.5, "draft": _INPUT["draft"]}) == \
            signatures.content_checksum(_INPUT)

    @pytest.mark.req("REQ-GATE-008")
    def test_one_changed_character_changes_it(self):
        """The case the checksum exists for: a word changed under a signature."""
        changed = {**_INPUT, "draft": {"content": "Der Kredit über 400.000 EUR wird gewährt."}}
        assert signatures.content_checksum(changed) != signatures.content_checksum(_INPUT)


class TestTheState:
    SIGNED = signatures.content_checksum(_INPUT)

    @pytest.mark.req("REQ-GATE-008")
    def test_the_input_signed_is_valid(self):
        assert signatures.content_state(self.SIGNED, dict(_INPUT), content_purged=False) == "valid"

    @pytest.mark.req("REQ-GATE-008")
    def test_a_changed_input_is_content_changed(self):
        changed = {**_INPUT, "score": 0.9}
        assert signatures.content_state(self.SIGNED, changed,
                                        content_purged=False) == "content_changed"

    @pytest.mark.req("REQ-GATE-008")
    def test_an_input_gone_without_a_purge_is_content_changed(self):
        """Only the purge may remove the input; anything else that did is a change."""
        assert signatures.content_state(self.SIGNED, None,
                                        content_purged=False) == "content_changed"

    def test_an_input_the_purge_removed_is_content_purged(self):
        assert signatures.content_state(self.SIGNED, None,
                                        content_purged=True) == "content_purged"

    def test_a_vote_without_a_checksum_is_not_bound(self):
        """A vote from before migration 053 claims nothing."""
        assert signatures.content_state(None, dict(_INPUT), content_purged=False) == "not_bound"

    @pytest.mark.req("REQ-GATE-008")
    @pytest.mark.parametrize(("is_signature", "state", "signed"), [
        (True, "valid", True),
        (True, "content_changed", False),
        (True, "content_purged", False),
        (True, "not_bound", False),
        (False, "valid", False),
    ])
    def test_only_a_signature_of_the_unchanged_input_reads_as_signed(
            self, is_signature, state, signed):
        assert signatures.counts_as_signed(is_electronic_signature=is_signature,
                                           state=state) is signed


class TestTheFullName:
    @pytest.mark.parametrize(("value", "name"), [
        ("Rita Reviewer", "Rita Reviewer"), ("  Rita  ", "Rita"), ("", None), ("   ", None),
        (None, None),
    ])
    def test_a_blank_name_is_no_name(self, value, name):
        assert full_name_of(SimpleNamespace(sub="s", username="u", groups=None,
                                            full_name=value)) == name

    def test_a_caller_without_the_attribute_has_none(self):
        """A command line or a job is a Caller without a name, and that is no error."""
        assert full_name_of(SimpleNamespace(sub="s", username="u", groups=None)) is None


# ── the service ───────────────────────────────────────────────────────────────

_NAME = "Rita Reviewer"


def _as(monkeypatch, role="reviewer") -> SimpleNamespace:
    person = SimpleNamespace(id=uuid4(), role=role, is_service_account=False)

    async def resolved(_pool, _caller):
        return person
    monkeypatch.setattr(service, "resolve_actor", resolved)
    return person


async def _decide(run_id, *, content_sha256=None, full_name=_NAME, decision="approved"):
    return await service.record_oversight(
        _NullPool(), replace(_caller(), full_name=full_name), run_id,
        OversightDecision(decision=decision, content_sha256=content_sha256),
        engine=_engine())


def _gate_input(db, gate) -> dict:
    [execution] = [e for e in db.executions if e["node_id"] == gate["id"]]
    return execution["input_data"]


def _untouched(db, run_id) -> bool:
    return (db.runs[run_id]["status"] == "awaiting_oversight" and not db.votes
            and not [a for a in db.audits if a["action"] == ACTION_RUN_OVERSIGHT])


def _entry(db) -> dict:
    [entry] = [a for a in db.audits if a["action"] == ACTION_RUN_OVERSIGHT]
    return entry["payload"]


class TestEveryVoteIsBoundToTheInput:
    @pytest.mark.req("REQ-GATE-008")
    async def test_outside_gxp_mode_the_vote_carries_the_checksum_and_no_name(self, monkeypatch):
        db, run_id, gate = await _at_the_gate(monkeypatch)
        gate["signature_meaning"] = "review"
        _as(monkeypatch)
        await _decide(run_id)
        [vote] = db.votes
        assert vote["content_sha256"] == signatures.content_checksum(_gate_input(db, gate))
        assert vote["meaning"] == "review", "the gate's meaning, copied"
        assert vote["signer"] is None, "a plain name only in GxP mode (E6)"
        payload = _entry(db)
        assert {key: payload[key] for key in ("meaning", "content_sha256",
                                              "electronic_signature")} == {
            "meaning": "review", "content_sha256": vote["content_sha256"],
            "electronic_signature": False}

    @pytest.mark.req("REQ-GATE-008")
    async def test_a_checksum_of_another_input_is_refused_and_nothing_written(
            self, monkeypatch):
        """The person read one input and the gate holds another."""
        _db, run_id, _gate = await _at_the_gate(monkeypatch)
        _as(monkeypatch)
        with pytest.raises(GateContentDiffers):
            await _decide(run_id, content_sha256=signatures.content_checksum({"other": 1}))
        assert _untouched(_db, run_id)

    async def test_the_checksum_of_the_input_is_accepted(self, monkeypatch):
        """The positive case to the refusal above."""
        db, run_id, gate = await _at_the_gate(monkeypatch)
        _as(monkeypatch)
        result = await _decide(
            run_id, content_sha256=signatures.content_checksum(_gate_input(db, gate)))
        assert result.run.status == "complete"


class TestInGxpModeADecisionIsASignature:
    async def _signable(self, monkeypatch, *, meaning="approval"):
        db, run_id, gate = await _at_the_gate(monkeypatch)
        db.gxp_mode = True
        gate["signature_meaning"] = meaning
        return db, run_id, signatures.content_checksum(_gate_input(db, gate))

    @pytest.mark.req("REQ-GATE-007")
    async def test_it_carries_name_username_role_meaning_and_checksum(self, monkeypatch):
        db, run_id, checksum = await self._signable(monkeypatch)
        person = _as(monkeypatch, role="architect")
        await _signed(run_id, OversightDecision(decision="approved", content_sha256=checksum))
        [vote] = db.votes
        assert vote["signer"] == service.store.Signer(_NAME, "reviewer", "architect")
        assert (vote["meaning"], vote["content_sha256"]) == ("approval", checksum)
        assert vote["actor_id"] == person.id

    @pytest.mark.req("REQ-GATE-007")
    async def test_the_audit_entry_says_it_is_one_and_never_names_the_signer(self, monkeypatch):
        """The log is kept for good and stays pseudonymous (ADR-016)."""
        db, run_id, checksum = await self._signable(monkeypatch)
        _as(monkeypatch)
        await _signed(run_id, OversightDecision(decision="approved", content_sha256=checksum))
        payload = _entry(db)
        assert payload["electronic_signature"] is True
        assert (payload["meaning"], payload["content_sha256"]) == ("approval", checksum)
        assert _NAME not in repr(payload)

    @pytest.mark.req("REQ-GATE-008")
    @pytest.mark.parametrize("decision", ["approved", "rejected"])
    async def test_without_the_checksum_it_is_refused(self, monkeypatch, decision):
        db, run_id, _checksum = await self._signable(monkeypatch)
        _as(monkeypatch)
        with pytest.raises(SignedContentNotNamed):
            await _decide(run_id, decision=decision)
        assert _untouched(db, run_id)

    @pytest.mark.req("REQ-GATE-007")
    async def test_at_a_gate_without_a_meaning_it_is_refused(self, monkeypatch):
        """A version released before its scope went into GxP mode (E5)."""
        db, run_id, checksum = await self._signable(monkeypatch, meaning=None)
        _as(monkeypatch)
        with pytest.raises(GateMeaningMissing, match="'approve'"):
            await _decide(run_id, content_sha256=checksum)
        assert _untouched(db, run_id)

    @pytest.mark.req("REQ-GATE-007")
    @pytest.mark.parametrize("full_name", [None, "  "])
    async def test_without_a_full_name_it_is_refused(self, monkeypatch, full_name):
        """Never the username in its place: that is not a name (11.50(a)(1))."""
        db, run_id, checksum = await self._signable(monkeypatch)
        _as(monkeypatch)
        with pytest.raises(SignerNameMissing):
            await _decide(run_id, content_sha256=checksum, full_name=full_name)
        assert _untouched(db, run_id)

    async def test_the_who_decides_rule_is_asked_first(self, monkeypatch):
        """A technical account learns that it never decides, not that a name is
        missing: the order of the refusals is part of what they say."""
        db, run_id, _checksum = await self._signable(monkeypatch)
        person = _as(monkeypatch)
        person.is_service_account = True
        with pytest.raises(ServiceAccountMayNotDecide):
            await _decide(run_id, full_name=None)
        assert _untouched(db, run_id)


# ── the reading ───────────────────────────────────────────────────────────────

_GATE_INPUT = {"revise": {"content": "Your parcel ships tomorrow."}}


def _vote(*, signed_input, now_input, purged=False, electronic=True) -> dict:
    """A row of store.gate_signatures: the vote and the input as it is now."""
    return {"execution_id": None, "actor_id": uuid4(), "decision": "approved",
            "reason": None, "area": None, "cast_at": datetime.now(UTC),
            "meaning": "approval", "is_electronic_signature": electronic,
            "signer_name": _NAME if electronic else None,
            "signer_username": "rita" if electronic else None,
            "signer_role": "reviewer" if electronic else None,
            "content_sha256": signatures.content_checksum(signed_input),
            # The sign-in of CHY-280, on a signature only (migration 054).
            "signing_request_id": uuid4() if electronic else None,
            "signing_requested_at": datetime.now(UTC) if electronic else None,
            "authenticated_at": datetime.now(UTC) if electronic else None,
            "authentication_methods": ["pwd"] if electronic else None,
            "authentication_context": "test-acr" if electronic else None,
            "input_data": now_input, "content_purged": purged}


def _read(vote, gate_now):
    gate = _execution("review", "human_review", "complete", {"decision": "approved"},
                      input_data=gate_now)
    vote["execution_id"] = gate["id"]
    body = _get(make_pool(fetchrow=_run_row("complete"), fetch=_rows([gate], votes=[vote])))
    assert body.status_code == 200, body.text
    return body.json()["nodes"][0]


class TestReadingASignature:
    @pytest.mark.req("REQ-GATE-007")
    def test_it_shows_name_username_role_meaning_and_time(self):
        node = _read(_vote(signed_input=_GATE_INPUT, now_input=_GATE_INPUT), _GATE_INPUT)
        [shown] = node["signatures"]
        assert (shown["signer_name"], shown["signer_username"], shown["signer_role"],
                shown["meaning"]) == (_NAME, "rita", "reviewer", "approval")
        assert shown["cast_at"].endswith(("+00:00", "Z")), "time with its zone"
        assert (shown["content_state"], shown["signed"]) == ("valid", True)

    @pytest.mark.req("REQ-GATE-008")
    def test_a_signature_of_a_changed_input_reads_as_unsigned(self):
        changed = {"revise": {"content": "Your parcel never ships."}}
        node = _read(_vote(signed_input=_GATE_INPUT, now_input=changed), changed)
        [shown] = node["signatures"]
        assert (shown["content_state"], shown["signed"]) == ("content_changed", False)

    def test_a_purged_input_reads_as_purged_and_unsigned(self):
        node = _read(_vote(signed_input=_GATE_INPUT, now_input=None, purged=True), None)
        [shown] = node["signatures"]
        assert (shown["content_state"], shown["signed"]) == ("content_purged", False)
        assert node["input"] is None and node["input_sha256"] is None

    def test_a_vote_outside_gxp_mode_is_bound_but_no_signature(self):
        node = _read(_vote(signed_input=_GATE_INPUT, now_input=_GATE_INPUT, electronic=False),
                     _GATE_INPUT)
        [shown] = node["signatures"]
        assert (shown["content_state"], shown["signed"]) == ("valid", False)
        assert shown["signer_name"] is None

    @pytest.mark.req("REQ-GATE-008")
    def test_the_gate_shows_its_input_and_the_checksum_to_send(self):
        node = _read(_vote(signed_input=_GATE_INPUT, now_input=_GATE_INPUT), _GATE_INPUT)
        assert node["input"] == _GATE_INPUT
        assert node["input_sha256"] == signatures.content_checksum(_GATE_INPUT)

    def test_other_nodes_carry_neither(self):
        draft = _execution("draft", "llm_call", "complete", {"content": "x"},
                           input_data={"prompt": "y"})
        body = _get(make_pool(fetchrow=_run_row("complete"), fetch=_rows([draft]))).json()
        [node] = body["nodes"]
        assert (node["input"], node["input_sha256"], node["signatures"]) == (None, None, None)


# ── the answers ───────────────────────────────────────────────────────────────

class TestTheAnswers:
    """Each refusal has its status: without an entry in api/main.py a domain
    error leaves as 500, and nothing else would notice."""

    @pytest.mark.parametrize(("error", "status"), [
        (GateContentDiffers(), 409),
        (GateMeaningMissing("approve"), 409),
        (SignedContentNotNamed(), 422),
        (SignerNameMissing(), 403),
    ], ids=["content-differs", "meaning-missing", "content-not-named", "name-missing"])
    def test_each_refusal_has_its_status_and_says_why(self, monkeypatch, error, status):
        async def record_oversight(*_a, **_k):
            raise error

        monkeypatch.setattr(service, "record_oversight", record_oversight)
        with client_for(make_pool()) as client:
            response = client.post(f"/v1/workflows/runs/{uuid4()}/oversight",
                                   json={"decision": "approved"})
        assert response.status_code == status, response.text
        assert response.json()["detail"] == str(error)

    def test_a_malformed_checksum_is_refused_by_the_contract(self):
        with client_for(make_pool()) as client:
            response = client.post(f"/v1/workflows/runs/{uuid4()}/oversight",
                                   json={"decision": "approved", "content_sha256": "abc"})
        assert response.status_code == 422, response.text
