"""
tests/integration/test_gate_sign_in_db.py

A sign-in of its own for every signature at a gate, on a real PostgreSQL
(CHY-280, REQ-GATE-006).

The rule and the service's refusals are tested without a database
(tests/test_gate_sign_in.py). What only the database shows:

- the whole way through HTTP with real tokens from scripts/dev_issuer.py:
  the session's token is refused with RFC 9470's challenge, a token from a
  sign-in after the request signs
- one sign-in signs once, also across two requests opened before it — only
  the database sees the second use
- the request's time is the database's, whatever the INSERT says
- past the service, the trigger, the foreign key and the CHECK of 054 refuse
  what the service refuses, and the store translates each by its name
- requests are seen only by whoever sees the gate pass, are written once,
  and go with their run

The run is the one of test_gate_signatures_db.py: a gate whose signature
means `approval`, a scope switched into GxP mode, a reviewer with a membership.
"""
from __future__ import annotations

import json
import math
import threading
import time
from datetime import timedelta
from uuid import UUID

import asyncpg
import httpx
import pytest

from api import deps
from api.config import settings
from api.main import app
from api.v1.workflows import get_engine
from contexts.orchestration import service as orchestration
from contexts.orchestration import store
from contexts.orchestration.errors import (
    FreshSignInRequired,
    SigningRequestOutsideGxpMode,
    StarterMayNotDecide,
)
from contexts.orchestration.schema import OversightDecision
from core.db import get_pool
from core.redis import get_redis
from kernel import acting, signatures
from kernel.identity import resolve_actor
from scripts import dev_issuer
from tests.conftest import make_redis
from tests.integration._callers import Caller
from tests.integration._signing import ask, sign, signed_in
from tests.integration.test_gate_signatures_db import (
    _at_the_gate,
    _gate,
    _gate_execution,
    _vote_row,
)
from tests.integration._gxp import REASON, into_gxp_mode
from tests.integration.test_run_placeholders_db import (  # noqa: F401 -- fixtures
    _engine,
    echo,
)
from tests.integration.test_who_decides_db import _at_the_gate as _started_by
from tests.integration.test_who_decides_db import _member

pytestmark = [pytest.mark.integration, pytest.mark.req("REQ-GATE-006")]

#: httpx's client as it is before the `echo` fixture replaces it with the
#: model's double — module-wide, which would answer the JWKS fetch as well.
_REAL_CLIENT = httpx.AsyncClient

GATE_DECIDED = "workflow.run_oversight_decided"
SIGNING_REQUESTED = "workflow.signing_requested"


async def _signable(pool, system_pool, owner_pool, scope: UUID, echo_model):  # noqa: F811
    """A run at an `approval` gate in a GxP scope, a reviewer who sees it, and
    the decision they would send — with the reason GxP mode asks for (CHY-283),
    so that what refuses it here is the sign-in."""
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo_model)
    await into_gxp_mode(pool, scope)
    reviewer = await _member(pool, scope)
    checksum = (await _gate(pool, reviewer, run_id)).input_sha256
    return run_id, reviewer, OversightDecision(decision="approved", content_sha256=checksum,
                                               reason=REASON)


async def _decide(pool, system_pool, who, run_id, body, request):
    return await orchestration.record_oversight(
        pool, who, run_id, body.model_copy(update={"signing_request": request.id}),
        engine=_engine(pool, system_pool))


async def _entries(system_pool, action: str, run_id: UUID) -> list[dict]:
    rows = await system_pool.fetch(
        "SELECT actor_id, payload FROM audit_log WHERE action = $1 AND target_ref = $2 "
        "ORDER BY created_at", action, f"workflow_run:{run_id}")
    return [{"actor_id": r["actor_id"],
             "payload": r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"])}
            for r in rows]


async def _votes(system_pool, run_id: UUID) -> int:
    return await system_pool.fetchval(
        "SELECT count(*) FROM review_votes v JOIN node_executions e ON e.id = v.execution_id "
        "WHERE e.run_id = $1", run_id)


# ── through HTTP, with the dev issuer's tokens ────────────────────────────────

@pytest.fixture
def issuer(monkeypatch):
    """scripts/dev_issuer.py on a free port, and the API trusting it."""
    server = dev_issuer.serve("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(settings, "oidc_base_url", server.issuer.base_url)
    deps._jwks_cache.clear()
    yield server.issuer
    server.shutdown()
    server.server_close()
    deps._jwks_cache.clear()


def _token(issuer, username: str) -> dict:
    """A sign-in at the dev issuer: every token is one (scripts/dev_issuer.py)."""
    response = httpx.post(f"{issuer.base_url}/token/", data={
        "grant_type": "client_credentials", "client_id": "cohereny.author",
        "username": username, "password": "x"})
    response.raise_for_status()
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def test_through_http_the_sessions_token_is_refused_and_a_new_sign_in_signs(
        pool, system_pool, owner_pool, scope, echo, issuer, monkeypatch):  # noqa: F811
    """The acceptance criterion, with real tokens from the dev issuer.

    The person works with the token of their session. They ask to sign; the
    decision with that token is refused with 401 and the challenge of RFC
    9470. They sign in again — at the dev issuer every token is a sign-in —
    and the decision with the new token is signed and keeps the sign-in.
    """
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    await into_gxp_mode(pool, scope)
    # The run waits at its last node: no more model calls. From here httpx is
    # httpx again, and require_auth fetches the dev issuer's keys over HTTP.
    monkeypatch.setattr(httpx, "AsyncClient", _REAL_CLIENT)
    # The dev issuer's reviewer, with a membership in the scope (CHY-92).
    person = Caller(sub="dev-issuer:reviewer", username="reviewer", groups=["chy-reviewers"])
    actor = await resolve_actor(pool, person)
    await pool.execute(
        "INSERT INTO scope_memberships (id, scope_id, actor_id, role) "
        "VALUES (gen_random_uuid(), $1, $2, 'reviewer')", scope, actor.id)

    app.dependency_overrides[get_pool] = lambda: pool
    app.dependency_overrides[get_engine] = lambda: _engine(pool, system_pool)
    app.dependency_overrides[get_redis] = make_redis
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://api") as client:
            session = _token(issuer, "reviewer")
            nodes = await client.get(f"/v1/workflows/runs/{run_id}/nodes", headers=session)
            assert nodes.status_code == 200, nodes.text
            [gate] = [n for n in nodes.json()["nodes"] if n["node_type"] == "human_review"]
            decision = {"decision": "approved", "content_sha256": gate["input_sha256"]}

            asked = await client.post(f"/v1/workflows/runs/{run_id}/signing-requests",
                                      json=decision, headers=session)
            assert asked.status_code == 201, asked.text
            request = asked.json()
            assert (request["prompt"], request["max_age"]) == ("login", 0)

            # With the reason GxP mode asks for (CHY-283): what refuses is the sign-in.
            refused = await client.post(
                f"/v1/workflows/runs/{run_id}/oversight",
                json={**decision, "reason": REASON, "signing_request": request["id"]},
                headers=session)
            assert refused.status_code == 401, refused.text
            assert 'error="insufficient_user_authentication"' in refused.headers["WWW-Authenticate"]
            assert refused.json()["shortfall"] == "signed_in_before_request"
            assert await _votes(system_pool, run_id) == 0
            assert await _entries(system_pool, GATE_DECIDED, run_id) == []

            # Sign in again: a token from a later second than the request.
            requested_at = (await system_pool.fetchval(
                "SELECT extract(epoch FROM requested_at) FROM signing_requests WHERE id = $1",
                UUID(request["id"])))
            time.sleep(max(0.0, math.ceil(float(requested_at)) - time.time()) + 0.05)
            fresh = _token(issuer, "reviewer")

            signed = await client.post(
                f"/v1/workflows/runs/{run_id}/oversight",
                json={**decision, "reason": REASON, "signing_request": request["id"]},
                headers=fresh)
            assert signed.status_code == 200, signed.text
            assert signed.json()["status"] == "complete"
    finally:
        for dependency in (get_pool, get_engine, get_redis):
            app.dependency_overrides.pop(dependency, None)

    vote = await _vote_row(system_pool, run_id)
    assert vote["signing_request_id"] == UUID(request["id"])
    assert vote["authenticated_at"].timestamp() >= float(requested_at)
    assert (vote["authentication_methods"], vote["authentication_context"]) == (
        ["pwd"], "dev-issuer")


# ── the service, on the database ──────────────────────────────────────────────

async def test_a_new_sign_in_signs_and_the_vote_the_log_and_the_reading_keep_it(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    run_id, reviewer, body = await _signable(pool, system_pool, owner_pool, scope, echo)
    request = await ask(pool, reviewer, run_id, body)
    who = signed_in(reviewer, request)
    await _decide(pool, system_pool, who, run_id, body, request)

    vote = await _vote_row(system_pool, run_id)
    assert (vote["signing_request_id"], vote["authenticated_at"]) == (
        request.id, who.authenticated_at)
    assert (vote["authentication_methods"], vote["authentication_context"]) == (
        ["pwd"], "it-acr")

    [asked] = await _entries(system_pool, SIGNING_REQUESTED, run_id)
    [decided] = await _entries(system_pool, GATE_DECIDED, run_id)
    assert asked["actor_id"] == decided["actor_id"] == vote["actor_id"]
    assert asked["payload"]["signing_request"] == decided["payload"]["signing_request"] == \
        str(request.id)
    assert decided["payload"]["authenticated_at"] == who.authenticated_at.isoformat()
    assert "It Person" not in json.dumps([asked, decided], default=str)

    [shown] = (await _gate(pool, reviewer, run_id)).signatures
    assert (shown.signing_request_id, shown.signing_requested_at, shown.authenticated_at) == (
        request.id, request.requested_at, who.authenticated_at)
    assert shown.signed is True


async def test_the_sessions_sign_in_does_not_sign_and_nothing_is_written(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    run_id, reviewer, body = await _signable(pool, system_pool, owner_pool, scope, echo)
    request = await ask(pool, reviewer, run_id, body)
    with pytest.raises(FreshSignInRequired) as excinfo:
        await _decide(pool, system_pool, signed_in(reviewer, request, after=-timedelta(minutes=5)),
                      run_id, body, request)
    assert excinfo.value.shortfall == "signed_in_before_request"
    assert await _votes(system_pool, run_id) == 0
    assert await _entries(system_pool, GATE_DECIDED, run_id) == []
    assert await system_pool.fetchval(
        "SELECT status FROM workflow_runs WHERE id = $1", run_id) == "awaiting_oversight"


async def test_one_sign_in_signs_once_also_for_two_requests_made_before_it(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """Two gates, two requests, one sign-in after both: it signs the first only.

    Each request alone is satisfied — the sign-in is after it. What refuses
    the second is the database's unique index over the person and auth_time.
    """
    first, reviewer, first_body = await _signable(pool, system_pool, owner_pool, scope, echo)
    second = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    second_body = OversightDecision(
        decision="approved", content_sha256=(await _gate(pool, reviewer, second)).input_sha256,
        reason=REASON)
    first_request = await ask(pool, reviewer, first, first_body)
    second_request = await ask(pool, reviewer, second, second_body)
    who = signed_in(reviewer, second_request)

    await _decide(pool, system_pool, who, first, first_body, first_request)
    with pytest.raises(FreshSignInRequired) as excinfo:
        await _decide(pool, system_pool, who, second, second_body, second_request)
    assert excinfo.value.shortfall == "sign_in_used"
    assert await _votes(system_pool, second) == 0
    assert await _entries(system_pool, GATE_DECIDED, second) == []

    # The positive case: a sign-in of its own signs the second as well.
    await _decide(pool, system_pool, signed_in(reviewer, second_request, after=timedelta(seconds=2)),
                  second, second_body, second_request)
    assert await _votes(system_pool, second) == 1


async def test_asking_to_sign_follows_who_may_decide_and_writes_nothing_when_refused(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """The starter in GxP mode (CHY-275): refused before the sign-in, as at the
    decision itself."""
    starter = await _member(pool, scope)
    run_id = await _started_by(pool, system_pool, owner_pool, scope, echo, starter)
    await into_gxp_mode(pool, scope)
    gate = await _gate(pool, starter, run_id)
    with pytest.raises(StarterMayNotDecide):
        await ask(pool, starter, run_id,
                  OversightDecision(decision="approved", content_sha256=gate.input_sha256))
    assert await system_pool.fetchval(
        "SELECT count(*) FROM signing_requests s JOIN node_executions e ON e.id = s.execution_id "
        "WHERE e.run_id = $1", run_id) == 0
    assert await _entries(system_pool, SIGNING_REQUESTED, run_id) == []


async def test_outside_gxp_mode_there_is_nothing_to_sign(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    reviewer = await _member(pool, scope)
    body = OversightDecision(decision="approved",
                             content_sha256=(await _gate(pool, reviewer, run_id)).input_sha256)
    with pytest.raises(SigningRequestOutsideGxpMode):
        await ask(pool, reviewer, run_id, body)
    # The positive case: there a decision is a vote, signed by nobody.
    await orchestration.record_oversight(pool, reviewer, run_id, body,
                                         engine=_engine(pool, system_pool))
    vote = await _vote_row(system_pool, run_id)
    assert (vote["is_electronic_signature"], vote["authenticated_at"],
            vote["signing_request_id"]) == (False, None, None)


# ── the request itself ────────────────────────────────────────────────────────

async def test_the_requests_time_is_the_databases_whatever_the_insert_says(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """A backdated request would make the session's sign-in count."""
    run_id, reviewer, body = await _signable(pool, system_pool, owner_pool, scope, echo)
    actor = await resolve_actor(pool, reviewer)
    requested_at = await system_pool.fetchval(
        "INSERT INTO signing_requests (execution_id, actor_id, decision, content_sha256, "
        "  requested_at, expires_at) "
        "VALUES ($1, $2, 'approved', $3, '2000-01-01T00:00:00Z', now() + interval '5 minutes') "
        "RETURNING requested_at",
        await _gate_execution(system_pool, run_id), actor.id, body.content_sha256)
    database_now = await system_pool.fetchval("SELECT clock_timestamp()")
    assert database_now - requested_at < timedelta(seconds=5)


@pytest.mark.parametrize("statement", [
    "UPDATE signing_requests SET requested_at = requested_at - interval '1 hour' WHERE id = $1",
    "DELETE FROM signing_requests WHERE id = $1",
], ids=["update", "delete"])
async def test_the_application_writes_a_request_once_and_never_changes_it(
        pool, system_pool, owner_pool, scope, echo, statement):  # noqa: F811
    run_id, reviewer, body = await _signable(pool, system_pool, owner_pool, scope, echo)
    request = await ask(pool, reviewer, run_id, body)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await system_pool.execute(statement, request.id)


async def test_a_request_is_seen_by_whoever_sees_the_gate_and_by_nobody_else(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    run_id, reviewer, body = await _signable(pool, system_pool, owner_pool, scope, echo)
    request = await ask(pool, reviewer, run_id, body)
    outsider = await resolve_actor(pool, Caller(sub="it-outsider-" + str(request.id),
                                                username="it outsider",
                                                groups=["chy-reviewers"]))
    insider = await resolve_actor(pool, reviewer)
    for actor_id, seen in ((outsider.id, 0), (insider.id, 1)):
        async with acting.acting_as(pool, actor_id) as conn:
            assert await conn.fetchval(
                "SELECT count(*) FROM signing_requests WHERE id = $1", request.id) == seen


async def test_requests_go_with_their_run_the_used_one_after_its_vote(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """The trace period deletes the run: the unused request by the cascade, the
    used one too, once store.delete_runs has deleted the vote holding it."""
    run_id, reviewer, body = await _signable(pool, system_pool, owner_pool, scope, echo)
    await ask(pool, reviewer, run_id, body.model_copy(update={"decision": "rejected"}))
    await sign(pool, reviewer, run_id, body, engine=_engine(pool, system_pool))
    execution = await _gate_execution(system_pool, run_id)
    assert await system_pool.fetchval(
        "SELECT count(*) FROM signing_requests WHERE execution_id = $1", execution) == 2

    async with system_pool.acquire() as conn, conn.transaction():
        deleted, held = await store.delete_runs(conn, [run_id])
    assert (deleted, held) == ([run_id], 0)
    assert await owner_pool.fetchval(
        "SELECT count(*) FROM signing_requests WHERE execution_id = $1", execution) == 0


# ── past the service: the database's own refusals ─────────────────────────────

async def _past_the_service(pool, system_pool, owner_pool, scope, echo_model):  # noqa: F811
    """A request made the proper way, and what a vote under it needs."""
    run_id, reviewer, body = await _signable(pool, system_pool, owner_pool, scope, echo_model)
    request = await ask(pool, reviewer, run_id, body)
    actor = await resolve_actor(pool, reviewer)
    return request, actor.id, await _gate_execution(system_pool, run_id), body.content_sha256


_SIGNATURE = (
    "INSERT INTO review_votes (execution_id, actor_id, decision, meaning, content_sha256, "
    "  is_electronic_signature, signer_name, signer_username, signer_role, "
    "  signing_request_id, authenticated_at) "
    "VALUES ($1, $2, $3, 'approval', $4, true, 'Somebody', 'u', 'reviewer', $5, $6)"
)


async def test_the_database_refuses_a_sign_in_from_before_the_request(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    request, actor_id, execution, checksum = await _past_the_service(
        pool, system_pool, owner_pool, scope, echo)
    with pytest.raises(asyncpg.CheckViolationError) as excinfo:
        await system_pool.execute(_SIGNATURE, execution, actor_id, "approved", checksum,
                                  request.id, request.requested_at - timedelta(seconds=1))
    assert excinfo.value.constraint_name == "review_votes_signed_in_after_request"
    # The positive case: at the request's time exactly, it goes in.
    await system_pool.execute(_SIGNATURE, execution, actor_id, "approved", checksum,
                              request.id, request.requested_at)


async def test_the_database_refuses_a_vote_after_the_request_expired(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    request, actor_id, execution, checksum = await _past_the_service(
        pool, system_pool, owner_pool, scope, echo)
    await owner_pool.execute(
        "UPDATE signing_requests SET requested_at = requested_at - interval '10 minutes', "
        "  expires_at = requested_at - interval '5 minutes' WHERE id = $1", request.id)
    with pytest.raises(asyncpg.CheckViolationError) as excinfo:
        await system_pool.execute(_SIGNATURE, execution, actor_id, "approved", checksum,
                                  request.id, request.requested_at)
    assert excinfo.value.constraint_name == "review_votes_signed_before_expiry"


async def test_the_database_binds_the_signature_to_the_request_it_names(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """A request to approve does not carry a rejection."""
    request, actor_id, execution, checksum = await _past_the_service(
        pool, system_pool, owner_pool, scope, echo)
    with pytest.raises(asyncpg.ForeignKeyViolationError) as excinfo:
        await system_pool.execute(_SIGNATURE, execution, actor_id, "rejected", checksum,
                                  request.id, request.requested_at)
    assert excinfo.value.constraint_name == "review_votes_signed_as_requested"


@pytest.mark.parametrize(("signature", "with_sign_in"), [(True, False), (False, True)],
                         ids=["signature-without-sign-in", "sign-in-without-signature"])
async def test_the_check_keeps_sign_ins_on_signatures_and_only_there(
        pool, system_pool, owner_pool, scope, echo, signature, with_sign_in):  # noqa: F811
    """NULL says "not checked" (053), and outside GxP mode nothing is."""
    request, actor_id, execution, checksum = await _past_the_service(
        pool, system_pool, owner_pool, scope, echo)
    names = ("Somebody", "u", "reviewer") if signature else (None, None, None)
    with pytest.raises(asyncpg.CheckViolationError) as excinfo:
        await owner_pool.execute(
            "INSERT INTO review_votes (execution_id, actor_id, decision, meaning, content_sha256, "
            "  is_electronic_signature, signer_name, signer_username, signer_role, "
            "  signing_request_id, authenticated_at) "
            "VALUES ($1, $2, 'approved', 'approval', $3, $4, $5, $6, $7, $8, $9)",
            execution, actor_id, checksum, signature, *names,
            request.id if with_sign_in else None,
            request.requested_at if with_sign_in else None)
    assert excinfo.value.constraint_name == "review_votes_signature_reauthenticated"


@pytest.mark.parametrize(("vote", "shortfall"), [
    ({"at": -1}, "signed_in_before_request"),
    ({"decision": "rejected"}, "signing_request_unknown"),
    ({"expired": True}, "signing_request_expired"),
], ids=["before", "other-decision", "expired"])
async def test_the_store_translates_each_refusal_by_its_name(
        pool, system_pool, owner_pool, scope, echo, vote, shortfall):  # noqa: F811
    """What PostgreSQL sends, not what a double says it sends (CONVENTIONS §9)."""
    request, actor_id, execution, checksum = await _past_the_service(
        pool, system_pool, owner_pool, scope, echo)
    if vote.get("expired"):
        await owner_pool.execute(
            "UPDATE signing_requests SET requested_at = requested_at - interval '10 minutes', "
            "  expires_at = requested_at - interval '5 minutes' WHERE id = $1", request.id)
    requested_at = await owner_pool.fetchval(
        "SELECT requested_at FROM signing_requests WHERE id = $1", request.id)
    with pytest.raises(FreshSignInRequired) as excinfo:
        async with system_pool.acquire() as conn, conn.transaction():
            await store.record_vote(conn, execution, store.Vote(
                actor_id, vote.get("decision", "approved"), None, meaning="approval",
                content_sha256=checksum, signer=store.Signer("Somebody", "u", "reviewer"),
                reauthentication=store.Reauthentication(
                    request.id, requested_at + timedelta(seconds=vote.get("at", 1)),
                    ("pwd",), None)))
    assert excinfo.value.shortfall == shortfall
    assert shortfall in signatures.SIGN_IN_SHORTFALLS
