"""A decision in GxP mode as a client makes it, on a real database (CHY-280).

Ask to sign, sign in again at the identity provider, decide with the new
token and the request. The new sign-in is the caller with `authenticated_at`
set, as `api.deps.CurrentUser` carries a token's `auth_time`: in whole
seconds, a second after the request by default.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from contexts.orchestration import service as orchestration
from contexts.orchestration.schema import OversightDecision, SigningRequestCreate


def signed_in(who, request, *, after: timedelta = timedelta(seconds=1)):
    """`who` after signing in again, `after` the request's time, as a token says it."""
    return replace(who, authenticated_at=request.requested_at.replace(microsecond=0) + after,
                   authentication_methods=["pwd"], authentication_context="it-acr")


async def ask(pool, who, run_id, body: OversightDecision):
    """The signing request for `body`'s decision and checksum."""
    return await orchestration.request_signature(
        pool, who, run_id,
        SigningRequestCreate(decision=body.decision, content_sha256=body.content_sha256))


async def sign(pool, who, run_id, body: OversightDecision, *, engine):
    """Ask, sign in again, decide. Returns the advance."""
    request = await ask(pool, who, run_id, body)
    return await orchestration.record_oversight(
        pool, signed_in(who, request), run_id,
        body.model_copy(update={"signing_request": request.id}), engine=engine)
