"""
tests/test_gate_sign_in.py

A sign-in of its own for every signature at a gate, without a database
(CHY-280, REQ-GATE-006).

In GxP mode a decision at a gate is an electronic signature, and every one has
to be given with an authentication at the identity provider made for it — not
the session's sign-in (Thomas, 12.11.2026). The API knows the order from a
signing request made before the sign-in. Five layers, each with the case it
has to catch:

  the rule        kernel/signatures.py: a sign-in from before the request,
                  in the same second, without a time, from the future, after
                  expiry
  the token       api/deps.py: auth_time, amr and acr read as what they are,
                  and anything else as none
  the service     `request_signature` and `record_oversight` against the store
                  that remembers: the session's sign-in does not sign, and a
                  refusal writes nothing
  the answer      401 with the challenge of RFC 9470, and a body a client can
                  tell from an expired token
  the dev issuer  every token a sign-in of its own, as prompt=login makes one

What only PostgreSQL shows — the clock of the request, a sign-in used twice,
the trigger and the foreign key past the service — is in
tests/integration/test_gate_sign_in_db.py.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from contexts.orchestration import service
from contexts.orchestration.errors import (
    AdminMayNotDecide,
    FreshSignInRequired,
    GateContentDiffers,
    GateMeaningMissing,
    RunNotAwaitingOversight,
    ServiceAccountMayNotDecide,
    SignerNameMissing,
    SigningRequestOutsideGxpMode,
)
from contexts.orchestration.schema import (
    OversightDecision,
    SigningRequestCreate,
    SigningRequestOut,
)
from kernel import signatures
from kernel.audit import ACTION_RUN_OVERSIGHT, ACTION_RUN_SIGNING_REQUESTED
from kernel.identity import SignIn, sign_in_of
from api.v1._responses import SignInRequiredDetail
from tests.conftest import client_for, make_pool
from tests.test_deps_claims import _auth_with
from tests.test_workflow_advance import _at_the_gate, _caller, _engine, _NullPool, _signed

pytestmark = pytest.mark.req("REQ-GATE-006")

# ── the rule ──────────────────────────────────────────────────────────────────

_REQUESTED = datetime(2026, 11, 18, 10, 0, 0, 400_000, tzinfo=UTC)
_EXPIRES = _REQUESTED + signatures.SIGNING_REQUEST_LIFETIME
_NOW = _REQUESTED + timedelta(seconds=30)


def _shortfall(signed_in_at, *, now=_NOW):
    return signatures.sign_in_shortfall(signed_in_at, requested_at=_REQUESTED,
                                        expires_at=_EXPIRES, now=now)


class TestTheRule:
    @pytest.mark.parametrize(("signed_in_at", "shortfall"), [
        (_REQUESTED - timedelta(hours=1), "signed_in_before_request"),
        # The case auth_time's whole seconds make: 10:00:00 is before 10:00:00.4.
        (_REQUESTED.replace(microsecond=0), "signed_in_before_request"),
        (None, "no_sign_in_time"),
        (_NOW + signatures.SIGN_IN_CLOCK_TOLERANCE + timedelta(seconds=1),
         "sign_in_in_the_future"),
    ], ids=["session-sign-in", "same-second-before", "no-auth-time", "from-the-future"])
    def test_a_sign_in_not_made_for_the_request_does_not_count(self, signed_in_at, shortfall):
        assert _shortfall(signed_in_at) == shortfall

    @pytest.mark.parametrize("signed_in_at", [
        _REQUESTED,
        _REQUESTED.replace(microsecond=0) + timedelta(seconds=1),
        _NOW,
        _NOW + signatures.SIGN_IN_CLOCK_TOLERANCE,
    ], ids=["at-the-request", "next-second", "just-now", "within-the-tolerance"])
    def test_a_sign_in_after_the_request_counts(self, signed_in_at):
        """The positive cases: a rule that refused everything passes the above."""
        assert _shortfall(signed_in_at) is None

    def test_an_expired_request_counts_for_nothing(self):
        """Whatever the sign-in: the request is over."""
        assert _shortfall(_EXPIRES, now=_EXPIRES + timedelta(microseconds=1)) == \
            "signing_request_expired"

    def test_every_shortfall_has_its_sentence(self):
        """One vocabulary, two places: the rule's words and the error's sentences."""
        assert set(FreshSignInRequired._WHY) == set(signatures.SIGN_IN_SHORTFALLS)
        for shortfall in signatures.SIGN_IN_SHORTFALLS:
            assert "prompt=login" in str(FreshSignInRequired(shortfall))


class TestTheCallersSignIn:
    def test_an_aware_time_is_a_sign_in(self):
        at = datetime(2026, 11, 18, 9, 31, 2, tzinfo=UTC)
        assert sign_in_of(SimpleNamespace(authenticated_at=at, authentication_methods=["pwd"],
                                          authentication_context="ctx")) == \
            SignIn(at=at, methods=("pwd",), context="ctx")

    @pytest.mark.parametrize("at", [
        None, datetime(2026, 11, 18, 9, 31, 2, tzinfo=UTC).replace(tzinfo=None), "2026-11-18",
    ], ids=["none", "without-zone", "text"])
    def test_anything_else_is_none(self, at):
        assert sign_in_of(SimpleNamespace(authenticated_at=at)) is None

    def test_a_caller_without_the_attribute_has_none(self):
        """A command line or a job: no sign-in, and none of them signs."""
        assert sign_in_of(SimpleNamespace(sub="s", username="u", groups=None)) is None

    def test_methods_and_context_only_as_their_types(self):
        at = datetime(2026, 11, 18, tzinfo=UTC)
        sign_in = sign_in_of(SimpleNamespace(authenticated_at=at, authentication_methods=["pwd", 1],
                                             authentication_context=""))
        assert (sign_in.methods, sign_in.context) == (None, None)


# ── the token ─────────────────────────────────────────────────────────────────

class TestTheClaims:
    @pytest.mark.asyncio
    async def test_auth_time_amr_and_acr_are_read(self):
        """As Authentik's access token carries them (measured 17.11.2026)."""
        user = await _auth_with({"sub": "s1", "auth_time": 1_763_454_662, "amr": ["pwd"],
                                 "acr": "goauthentik.io/providers/oauth2/default"})
        assert user.authenticated_at == datetime.fromtimestamp(1_763_454_662, UTC)
        assert user.authenticated_at.tzinfo is not None
        assert (user.authentication_methods, user.authentication_context) == (
            ["pwd"], "goauthentik.io/providers/oauth2/default")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", [None, True, "1763454662", 10**20, [1]],
                             ids=["missing", "bool", "text", "out-of-range", "list"])
    async def test_an_auth_time_that_is_no_time_is_none(self, value):
        """Not a refusal of the token — it is valid for everything else — but
        no sign-in for a signature."""
        claims = {"sub": "s1"} if value is None else {"sub": "s1", "auth_time": value}
        assert (await _auth_with(claims)).authenticated_at is None

    @pytest.mark.asyncio
    async def test_amr_and_acr_of_another_type_are_none(self):
        user = await _auth_with({"sub": "s1", "amr": "pwd", "acr": 1})
        assert (user.authentication_methods, user.authentication_context) == (None, None)


# ── the service ───────────────────────────────────────────────────────────────

_NAME = "Rita Reviewer"


def _as(monkeypatch, role="reviewer", *, service_account=False) -> SimpleNamespace:
    person = SimpleNamespace(id=uuid4(), role=role, is_service_account=service_account)

    async def resolved(_pool, _caller):
        return person
    monkeypatch.setattr(service, "resolve_actor", resolved)
    return person


async def _signable(monkeypatch, *, gxp_mode=True):
    """A run at an `approval` gate in a GxP scope, and the checksum of its input."""
    db, run_id, gate = await _at_the_gate(monkeypatch)
    db.gxp_mode = gxp_mode
    gate["signature_meaning"] = "approval"
    [execution] = [e for e in db.executions if e["node_id"] == gate["id"]]
    return db, run_id, signatures.content_checksum(execution["input_data"])


def _person(**fields):
    """The caller with a full name, and whatever sign-in `fields` give it."""
    return replace(_caller(), **{"full_name": _NAME, **fields})


async def _ask(run_id, checksum, decision="approved", who=None):
    return await service.request_signature(
        _NullPool(), who or _person(), run_id,
        SigningRequestCreate(decision=decision, content_sha256=checksum))


async def _decide(run_id, checksum, *, request_id=None, decision="approved", **sign_in):
    return await service.record_oversight(
        _NullPool(), _person(**sign_in), run_id,
        OversightDecision(decision=decision, content_sha256=checksum,
                          signing_request=request_id),
        engine=_engine())


def _after(request, seconds=1):
    return {"authenticated_at": request.requested_at.replace(microsecond=0)
            + timedelta(seconds=seconds),
            "authentication_methods": ["pwd"], "authentication_context": "test-acr"}


def _no_decision(db, run_id) -> bool:
    """The gate as it was: waiting, no vote, no decision in the log."""
    return (db.runs[run_id]["status"] == "awaiting_oversight" and not db.votes
            and not [a for a in db.audits if a["action"] == ACTION_RUN_OVERSIGHT])


def _refused(excinfo, shortfall):
    assert excinfo.value.shortfall == shortfall, excinfo.value


class TestASignatureNeedsASignInOfItsOwn:
    async def test_the_sessions_sign_in_does_not_sign(self, monkeypatch):
        """The case of the ticket: the token the person was already working with.

        Measured at Authentik on 17.11.2026: a token renewed in the session
        keeps the old auth_time. The request comes after it, so it is refused.
        """
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        request = await _ask(run_id, checksum)
        session = {"authenticated_at": request.requested_at - timedelta(minutes=20)}
        with pytest.raises(FreshSignInRequired) as excinfo:
            await _decide(run_id, checksum, request_id=request.id, **session)
        _refused(excinfo, "signed_in_before_request")
        assert _no_decision(db, run_id)

    async def test_a_sign_in_after_the_request_signs_and_is_kept(self, monkeypatch):
        """The positive case: and the vote keeps which sign-in and which request."""
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        request = await _ask(run_id, checksum)
        signed_in = _after(request)
        result = await _decide(run_id, checksum, request_id=request.id, **signed_in)
        assert result.run.status == "complete"
        [vote] = db.votes
        assert vote["reauthentication"] == service.store.Reauthentication(
            request.id, signed_in["authenticated_at"], ("pwd",), "test-acr")
        [entry] = [a for a in db.audits if a["action"] == ACTION_RUN_OVERSIGHT]
        assert entry["payload"]["signing_request"] == str(request.id)
        assert entry["payload"]["authenticated_at"] == signed_in["authenticated_at"].isoformat()

    async def test_without_a_signing_request_it_is_refused(self, monkeypatch):
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        with pytest.raises(FreshSignInRequired) as excinfo:
            await _decide(run_id, checksum, authenticated_at=datetime.now(UTC))
        _refused(excinfo, "no_signing_request")
        assert _no_decision(db, run_id)

    async def test_a_token_without_auth_time_is_refused(self, monkeypatch):
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        request = await _ask(run_id, checksum)
        with pytest.raises(FreshSignInRequired) as excinfo:
            await _decide(run_id, checksum, request_id=request.id)
        _refused(excinfo, "no_sign_in_time")
        assert _no_decision(db, run_id)

    async def test_a_sign_in_from_the_future_is_refused(self, monkeypatch):
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        request = await _ask(run_id, checksum)
        with pytest.raises(FreshSignInRequired) as excinfo:
            await _decide(run_id, checksum, request_id=request.id, **_after(request, 600))
        _refused(excinfo, "sign_in_in_the_future")
        assert _no_decision(db, run_id)

    async def test_an_expired_request_is_refused(self, monkeypatch):
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        request = await _ask(run_id, checksum)
        [row] = db.signing_requests
        row["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)
        with pytest.raises(FreshSignInRequired) as excinfo:
            await _decide(run_id, checksum, request_id=request.id, **_after(request))
        _refused(excinfo, "signing_request_expired")
        assert _no_decision(db, run_id)


class TestTheRequestIsForThisDecisionOnly:
    async def test_a_request_to_approve_does_not_sign_a_rejection(self, monkeypatch):
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        request = await _ask(run_id, checksum, decision="approved")
        with pytest.raises(FreshSignInRequired) as excinfo:
            await _decide(run_id, checksum, request_id=request.id, decision="rejected",
                          **_after(request))
        _refused(excinfo, "signing_request_unknown")
        assert _no_decision(db, run_id)

    async def test_someone_elses_request_does_not_sign(self, monkeypatch):
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        request = await _ask(run_id, checksum)
        _as(monkeypatch)  # a second reviewer, with a sign-in of their own
        with pytest.raises(FreshSignInRequired) as excinfo:
            await _decide(run_id, checksum, request_id=request.id, **_after(request))
        _refused(excinfo, "signing_request_unknown")
        assert _no_decision(db, run_id)

    async def test_a_request_made_on_another_input_does_not_sign(self, monkeypatch):
        """The input changed after the request: the sign-in was for the old one."""
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        request = await _ask(run_id, checksum)
        [execution] = [e for e in db.executions if e["status"] == "running"]
        execution["input_data"] = {**execution["input_data"], "added": "later"}
        now = signatures.content_checksum(execution["input_data"])
        with pytest.raises(FreshSignInRequired) as excinfo:
            await _decide(run_id, now, request_id=request.id, **_after(request))
        _refused(excinfo, "signing_request_unknown")
        assert _no_decision(db, run_id)

    async def test_an_unknown_request_does_not_sign(self, monkeypatch):
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        with pytest.raises(FreshSignInRequired) as excinfo:
            await _decide(run_id, checksum, request_id=uuid4(),
                          authenticated_at=datetime.now(UTC))
        _refused(excinfo, "signing_request_unknown")
        assert _no_decision(db, run_id)


class TestAskingToSign:
    async def test_the_request_names_what_is_signed_and_what_to_ask_for(self, monkeypatch):
        db, run_id, checksum = await _signable(monkeypatch)
        person = _as(monkeypatch)
        request = await _ask(run_id, checksum)
        assert (request.decision, request.content_sha256, request.meaning, request.node_ref) == (
            "approved", checksum, "approval", "approve")
        assert (request.prompt, request.max_age) == ("login", 0)
        assert request.expires_at - request.requested_at == signatures.SIGNING_REQUEST_LIFETIME
        [row] = db.signing_requests
        assert (row["id"], row["actor_id"], row["decision"]) == (request.id, person.id, "approved")
        [entry] = [a for a in db.audits if a["action"] == ACTION_RUN_SIGNING_REQUESTED]
        assert entry["actor_id"] == person.id
        assert entry["payload"]["signing_request"] == str(request.id)
        assert (entry["payload"]["decision"], entry["payload"]["content_sha256"]) == (
            "approved", checksum)
        assert _NAME not in repr(entry["payload"])
        assert _no_decision(db, run_id), "asking to sign decides nothing"

    @pytest.mark.parametrize(("setup", "error"), [
        ("service_account", ServiceAccountMayNotDecide),
        ("admin", AdminMayNotDecide),
        ("other_checksum", GateContentDiffers),
        ("no_name", SignerNameMissing),
        ("no_meaning", GateMeaningMissing),
        ("not_waiting", RunNotAwaitingOversight),
    ])
    async def test_what_the_decision_would_refuse_is_refused_before_the_sign_in(
            self, monkeypatch, setup, error):
        """Nobody signs in again to be turned away — and nothing is kept."""
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch, "admin" if setup == "admin" else "reviewer",
            service_account=setup == "service_account")
        who = _person(full_name=None) if setup == "no_name" else None
        if setup == "other_checksum":
            checksum = signatures.content_checksum({"other": 1})
        if setup == "no_meaning":
            next(n for n in db.nodes if n["node_type"] == "human_review")[
                "signature_meaning"] = None
        if setup == "not_waiting":
            db.runs[run_id]["status"] = "complete"
        with pytest.raises(error):
            await _ask(run_id, checksum, who=who)
        assert not db.signing_requests
        assert not [a for a in db.audits if a["action"] == ACTION_RUN_SIGNING_REQUESTED]

    async def test_outside_gxp_mode_there_is_nothing_to_sign(self, monkeypatch):
        """Refused, not kept for nothing (CONVENTIONS §5)."""
        db, run_id, checksum = await _signable(monkeypatch, gxp_mode=False)
        _as(monkeypatch)
        with pytest.raises(SigningRequestOutsideGxpMode):
            await _ask(run_id, checksum)
        assert not db.signing_requests

    async def test_outside_gxp_mode_a_decision_naming_a_request_is_refused(self, monkeypatch):
        db, run_id, checksum = await _signable(monkeypatch, gxp_mode=False)
        _as(monkeypatch)
        with pytest.raises(SigningRequestOutsideGxpMode):
            await _decide(run_id, checksum, request_id=uuid4())
        assert _no_decision(db, run_id)

    async def test_outside_gxp_mode_a_decision_needs_no_sign_in(self, monkeypatch):
        """The positive case: a vote there is no signature (E6)."""
        db, run_id, checksum = await _signable(monkeypatch, gxp_mode=False)
        _as(monkeypatch)
        assert (await _decide(run_id, checksum)).run.status == "complete"
        [vote] = db.votes
        assert (vote["signer"], vote["reauthentication"]) == (None, None)

    async def test_the_shared_helper_signs_as_a_client_would(self, monkeypatch):
        """tests/test_workflow_advance._signed, which other tests rely on."""
        db, run_id, checksum = await _signable(monkeypatch)
        _as(monkeypatch)
        advance, request = await _signed(
            run_id, OversightDecision(decision="approved", content_sha256=checksum))
        assert advance.run.status == "complete"
        assert db.votes[0]["reauthentication"].signing_request_id == request.id


# ── the answer ────────────────────────────────────────────────────────────────

class TestTheAnswer:
    @pytest.mark.parametrize("shortfall", signatures.SIGN_IN_SHORTFALLS)
    def test_401_with_the_challenge_of_rfc_9470(self, monkeypatch, shortfall):
        """A client must be able to tell this from an expired token: renewing
        it would keep the old sign-in."""
        async def record_oversight(*_a, **_k):
            raise FreshSignInRequired(shortfall)

        monkeypatch.setattr(service, "record_oversight", record_oversight)
        with client_for(make_pool()) as client:
            response = client.post(f"/v1/workflows/runs/{uuid4()}/oversight",
                                   json={"decision": "approved"})
        assert response.status_code == 401, response.text
        challenge = response.headers["WWW-Authenticate"]
        assert challenge.startswith("Bearer ")
        assert 'error="insufficient_user_authentication"' in challenge
        assert 'max_age="0"' in challenge
        assert f"({shortfall})" in challenge
        body = response.json()
        assert (body["error"], body["shortfall"]) == ("insufficient_user_authentication",
                                                      shortfall)
        assert body["detail"] == str(FreshSignInRequired(shortfall))

    def test_the_declared_401_also_fits_a_missing_token(self):
        """One slot per status code: the 401 of a missing token at /oversight has
        only `detail`, and the contract must not promise more (found by the
        contract fuzz on 18.11.2026)."""
        from api.main import app
        spec = app.openapi()
        declared = spec["paths"]["/v1/workflows/runs/{run_id}/oversight"]["post"][
            "responses"]["401"]["content"]["application/json"]["schema"]
        name = declared["$ref"].rsplit("/", 1)[1]
        assert spec["components"]["schemas"][name]["required"] == ["detail"]
        SignInRequiredDetail.model_validate({"detail": "Bearer token required"})

    def test_a_request_outside_gxp_mode_is_409(self, monkeypatch):
        async def request_signature(*_a, **_k):
            raise SigningRequestOutsideGxpMode

        monkeypatch.setattr(service, "request_signature", request_signature)
        with client_for(make_pool()) as client:
            response = client.post(f"/v1/workflows/runs/{uuid4()}/signing-requests",
                                   json={"decision": "approved", "content_sha256": "a" * 64})
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == str(SigningRequestOutsideGxpMode())

    def test_a_request_is_created_with_201(self, monkeypatch):
        now = datetime.now(UTC)
        made = SigningRequestOut(
            id=uuid4(), run_id=uuid4(), node_ref="approve", decision="approved",
            content_sha256="a" * 64, meaning="approval", requested_at=now,
            expires_at=now + signatures.SIGNING_REQUEST_LIFETIME)

        async def request_signature(*_a, **_k):
            return made

        monkeypatch.setattr(service, "request_signature", request_signature)
        with client_for(make_pool()) as client:
            response = client.post(f"/v1/workflows/runs/{made.run_id}/signing-requests",
                                   json={"decision": "approved", "content_sha256": "a" * 64})
        assert response.status_code == 201, response.text
        assert (response.json()["prompt"], response.json()["max_age"]) == ("login", 0)

    @pytest.mark.parametrize("body", [{"decision": "approved"},
                                      {"decision": "approved", "content_sha256": "abc"}],
                             ids=["no-checksum", "malformed-checksum"])
    def test_a_request_names_the_checksum(self, body):
        """Required by the contract: a request for no particular input is none."""
        with client_for(make_pool()) as client:
            response = client.post(f"/v1/workflows/runs/{uuid4()}/signing-requests", json=body)
        assert response.status_code == 422, response.text
