"""
kernel/signatures.py

What a signed decision at a gate means, and whether the signature still holds
(CHY-281, CHY-282; decisions E6 and E7 of 11.11.2026, Thomas 12.11.2026).

In GxP mode a decision at a gate is an electronic signature (21 CFR Part 11,
decided 10.11.2026). Two things make a signature more than a vote:

- **its manifestation** (21 CFR 11.50, Annex 11 draft §13.6): the signer's full
  name, username and role, the time, and what the signature *means*. The
  meaning is fixed per gate by whoever wrote the workflow (E6), not chosen per
  vote: a person deciding at a release gate releases, whatever they would have
  liked to call it. The vocabulary is the one 11.50(a)(3) gives as examples,
  without "authorship" — nobody at a gate wrote what they decide on.
- **its link to what was signed** (21 CFR 11.70, PI 041-1 §9.5 item 4): the
  checksum of the gate's input as the run stored it, with placeholders (E7).
  The input is fixed when the run reaches the gate (`node_executions.input_data`)
  and is what the person read. Once it no longer matches the checksum, the
  signature is **invalid** — wherever it is read, it shows as unsigned
  (Thomas, 12.11.2026). Not "visibly changed": unsigned.

And a third, from CHY-280:

- **a sign-in of its own** (21 CFR 11.200(a)(1), Annex 11 draft §13.3; Thomas,
  12.11.2026; REQ-GATE-006): every signature is given with an authentication at
  the identity provider made for that decision. An earlier sign-in does not
  count, not even in the same session. What shows that a sign-in was made *for*
  a decision is its order: the person first states which decision they are
  about to sign — a signing request, kept by the database with its time — and
  signs in afterwards. `sign_in_shortfall` is that rule; the request, its
  single use and the single use of a sign-in are the database's (migration 054).

Why here and not in the orchestration context: the report (CHY-287) and the
export (CHY-289) read signatures too, and they have to come to the same answer
as the API. The rule is pure; whoever reads the rows applies it. The checksum
itself is `kernel/digest.py`'s, the one CHY-291 and CHY-290 use.

Pure: no I/O, nothing imported from the contexts (ADR-030, zone 3).

Called by:
  - contexts/orchestration/service.py

Dependencies:
  - kernel.digest
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Literal, get_args

from kernel import digest

#: What a signature at a gate states, fixed on the gate (E6). The same words
#: as the CHECKs of migration 053 on `workflow_nodes.signature_meaning` and
#: `review_votes.meaning` (tests/test_status_vocabularies.py holds them).
SignatureMeaning = Literal["review", "approval", "responsibility"]
MEANINGS: tuple[str, ...] = get_args(SignatureMeaning)

#: Where a stored checksum stands against the input as it is now.
#:
#: - `valid`: the input is the one that was signed
#: - `content_changed`: it is not — altered, or removed outside the purge
#: - `content_purged`: the run's content period removed it (ADR-046); nothing
#:   is wrong, and nothing can be checked either
#: - `not_bound`: the vote carries no checksum — cast before migration 053
ContentState = Literal["valid", "content_changed", "content_purged", "not_bound"]
VALID, CONTENT_CHANGED, CONTENT_PURGED, NOT_BOUND = get_args(ContentState)


def content_checksum(gate_input: Mapping[str, Any]) -> str:
    """The checksum a signature carries: of the gate's input, with placeholders (E7).

    Computed on the input as read back from the database, at the vote and at
    every later reading alike, so both pass through the same JSON codec.
    """
    return digest.sha256_hex(gate_input)


def content_state(signed_checksum: str | None, gate_input: Mapping[str, Any] | None, *,
                  content_purged: bool) -> ContentState:
    """Whether the input a vote was cast on is still the input stored.

    An input that is gone is `content_purged` only when the run says its
    content was purged. Gone without that is `content_changed`: the purge is
    the one path that may remove it, and anything else that did is exactly
    what this check exists to show.
    """
    if signed_checksum is None:
        return NOT_BOUND
    if gate_input is None:
        return CONTENT_PURGED if content_purged else CONTENT_CHANGED
    return VALID if content_checksum(gate_input) == signed_checksum else CONTENT_CHANGED


def counts_as_signed(*, is_electronic_signature: bool, state: ContentState) -> bool:
    """Whether a vote reads as a valid electronic signature of the input shown.

    Only one cast as a signature (GxP mode), and only while the input is the
    one signed. A purged input is not a manipulation, but a signature of a
    record nobody can see any more attests nothing that can be checked.
    """
    return is_electronic_signature and state == VALID


# ── a sign-in of its own (CHY-280) ────────────────────────────────────────────

#: How long a signing request may be used. Long enough to sign in again with a
#: password and a second factor, short enough that an open request is one the
#: person is acting on rather than one they forgot. A constant, not a setting:
#: a longer one widens nothing anybody needs, and the rule that matters — the
#: sign-in comes after the request — does not depend on it.
SIGNING_REQUEST_LIFETIME = timedelta(minutes=5)

#: How far a sign-in may lie ahead of the database's clock. auth_time is the
#: identity provider's clock, the request's time the database's; a few seconds
#: apart is a synchronised pair, more is a clock to fix, and a sign-in that
#: claims to come from the future is refused rather than believed. The lower
#: bound has no tolerance at all: a sign-in from before the request is the one
#: thing this rule exists to refuse.
SIGN_IN_CLOCK_TOLERANCE = timedelta(seconds=5)

#: Why a decision in GxP mode was not signed with a sign-in made for it. Every
#: one is answered 401 `insufficient_user_authentication` (RFC 9470), and every
#: one has the same remedy: ask to sign again, sign in again, decide again.
#:
#: - `no_signing_request`: the decision names no signing request
#: - `signing_request_unknown`: none of this person's for this gate pass, this
#:   decision and this checksum — another's, another gate's, or none at all
#: - `signing_request_expired`: older than SIGNING_REQUEST_LIFETIME
#: - `no_sign_in_time`: the access token carries no auth_time
#: - `signed_in_before_request`: the sign-in is older than the request — the
#:   session's sign-in, not one for this decision
#: - `sign_in_in_the_future`: auth_time ahead of the database's clock by more
#:   than SIGN_IN_CLOCK_TOLERANCE
#: - `sign_in_used`: this sign-in signed another decision of this person's
SignInShortfall = Literal[
    "no_signing_request", "signing_request_unknown", "signing_request_expired",
    "no_sign_in_time", "signed_in_before_request", "sign_in_in_the_future",
    "sign_in_used",
]
SIGN_IN_SHORTFALLS: tuple[str, ...] = get_args(SignInShortfall)
(NO_SIGNING_REQUEST, SIGNING_REQUEST_UNKNOWN, SIGNING_REQUEST_EXPIRED, NO_SIGN_IN_TIME,
 SIGNED_IN_BEFORE_REQUEST, SIGN_IN_IN_THE_FUTURE, SIGN_IN_USED) = SIGN_IN_SHORTFALLS


def sign_in_shortfall(signed_in_at: datetime | None, *, requested_at: datetime,
                      expires_at: datetime, now: datetime) -> SignInShortfall | None:
    """What keeps a sign-in from counting for the request it is given under, or None.

    `requested_at`, `expires_at` and `now` are the database's clock;
    `signed_in_at` is the token's auth_time. The sign-in has to come at or
    after the request, exactly: auth_time is in whole seconds, so a sign-in in
    the same second just after the request reads as before it and is refused.
    That costs a retry nobody makes in practice — signing in again takes longer
    than a second — and never lets the session's sign-in through.

    That this request is the person's, for this gate and decision, the caller
    establishes; that the sign-in signed nothing before, the database refuses
    (migration 054), and holds the rest as well.
    """
    if now > expires_at:
        return SIGNING_REQUEST_EXPIRED
    if signed_in_at is None:
        return NO_SIGN_IN_TIME
    if signed_in_at < requested_at:
        return SIGNED_IN_BEFORE_REQUEST
    if signed_in_at > now + SIGN_IN_CLOCK_TOLERANCE:
        return SIGN_IN_IN_THE_FUTURE
    return None
