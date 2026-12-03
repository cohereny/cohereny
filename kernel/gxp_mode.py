"""
kernel/gxp_mode.py

The GxP mode of a scope: the switch, and the question every measure that
follows from it asks (CHY-279).

A scope in GxP mode is one whose runs are evidence in a regulated process —
GMP, GLP, GCP; 21 CFR Part 11 for the signatures. What that changes is built
one measure at a time, each in its own change: a reason at every decision
(CHY-283), the approval at a gate as an electronic signature (CHY-280 to
CHY-282), no self-approval by the starter (CHY-275), administration apart from
review (CHY-284), minimum periods (CHY-302). This module is what they all hang
on, and it does one thing: it knows whether a scope is in GxP mode, and how a
scope gets there.

Decided by Thomas, 11.11.2026 — four rules, and where each is held:

  inherited      a scope below a GxP scope is a GxP scope. Below, the mode
                 can be switched on, never off: the ratchet of the data class
                 (ADR-041). Held by `effective_gxp_mode`, which reads the whole
                 chain, so there is no row a lower scope could write to escape
  four eyes      `architect` or `admin` requests, a *different* person of that
                 role approves. Held here (`check_may_request`,
                 `check_may_approve`) and by a CHECK in migration 049 — the
                 database is the last wall, this module gives the sentence
  no technical   a service account (chy-service-accounts, ADR-045 point 6)
  accounts       neither requests, approves nor withdraws. Held here; the
                 database does not know the flag at the moment of the write
  once on,       there is no function, no route and no grant that switches off.
  always on      Migration 049 gives the application SELECT and INSERT; the
                 approval row is the switch, and a scope has one at most

And one way back before the switch: an open request can be withdrawn, with a
reason, by the person who asked or by anyone of the switching role — a person,
again (Thomas, 11.11.2026). A withdrawn request is never approved, and a new
request may follow. "Open" means neither approved nor withdrawn. The database
cannot exclude an approval and a withdrawal of one request from each other by
constraint; a trigger could, serialising on the request row, but only with
raised rights (SECURITY DEFINER — the application may not lock rows it may not
update). Every writer goes through this module and takes the scope's advisory
lock, so the check lives here under it; decided by Thomas, 11.11.2026, to
leave it at that (migration 049 says the same).

The reason of a withdrawal is kept for good, in the table and in the audit
log. Before it is stored it is read with the shipped redaction rules
(`kernel.redaction.identifier_categories_in`), and a reason that looks like it
carries an identifier is refused with `ReasonCarriesIdentifiers`. What the
rules do not find — a name nobody lists (CHY-235) — is not found; the model
and the column say so to whoever writes.

Applies at once. A run waiting at a gate when the mode is switched on is in it:
a gate reads the scope at the moment of the decision, not at the start, which
is why `gxp_mode_of` takes the caller's connection.

Why two tables and not an `enabled` column on the request: the request and the
approval are two decisions by two people, each with its own who and when, and
appending a second row keeps the first exactly as it was. A column filled in
later would need UPDATE, and UPDATE on the switch is what this module must not
have.

The first measure that hangs on it is the reason (CHY-283): `require_reason`
is the one sentence every decision in a GxP scope goes through, asked inside
the transaction that decides. The second is the periods (CHY-302), which live
in kernel/retention.py and reach the switch through `before_switch` — handed
in by the transport, because retention reads this module and this module must
not read it back.

Called by:
  - api/v1/scopes.py (read, request, approve, withdraw)
  - contexts/orchestration/service.py (`require_reason`: gate, cancel, sample
    verdict, new version)
  - contexts/repository/service.py (`require_reason`: superseding a block)
  - kernel/retention.py (`require_reason` for a period change,
    `scopes_in_gxp_mode` and `effective_gxp_mode` for the period rules)
  - contexts/orchestration/store.py (`gxp_mode_of`), for the scope of a run's
    workflow or of a direct call, inside the transaction of the decision: who
    may decide at a gate and judge a sample (CHY-275 part 2, CHY-284), and
    who may activate a workflow version (CHY-338)

Depends on:
  - kernel.scopes.ancestor_chain, which carries `gxp_mode_since` per row
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

import asyncpg

from kernel import redaction, scopes
from kernel.access import ResolvedActor, require
from kernel.audit import (
    ACTION_SCOPE_GXP_MODE_ENABLED,
    ACTION_SCOPE_GXP_MODE_REQUESTED,
    ACTION_SCOPE_GXP_MODE_WITHDRAWN,
    target_ref,
    write_audit,
)
from kernel.errors import (
    GxpModeAlreadyOn,
    GxpModeRequestNotFound,
    GxpModeRequestPending,
    GxpModeRequestWithdrawn,
    GxpModeSecondPersonRequired,
    ReasonCarriesIdentifiers,
    ReasonRequiredInGxpMode,
    ScopeNotFound,
    ServiceAccountMayNotSwitchGxpMode,
)
from kernel.identity import Caller, resolve_actor
from kernel.schema import GxpModeRequest, GxpModeState, GxpModeWithdrawal

#: Who may request and who may approve: the role that creates scopes and
#: classifies their data, and above. `admin` is included on purpose — in a
#: small installation the two people of the four eyes may well be one
#: architect and one admin.
SWITCHING_ROLE = "architect"


# ── reading the mode off a chain ──────────────────────────────────────────────

def _source(chain):
    """The highest scope on the chain with an approval, or None.

    One reading for the yes/no and for the state: the first version had two,
    and the counter-probe that broke the yes/no left the state intact — two
    places for one truth, which is how they drift (CONVENTIONS.md §3).
    """
    return next((row for row in chain if row["gxp_mode_since"] is not None), None)


def effective_gxp_mode(chain) -> bool:
    """Whether the scope at the end of `chain` is in GxP mode.

    On where any scope on the chain, root to leaf, has an approval. Any, not
    the deepest: a project below a GxP organisation is in GxP mode, and no
    setting of its own can say otherwise, because there is no setting that
    says "off" — `gxp_mode_since` is a time or None. The empty chain is off;
    callers that need a 404 check for emptiness first.
    """
    return _source(chain) is not None


def gxp_mode(chain, pending: GxpModeRequest | None = None) -> GxpModeState:
    """Read the state off a loaded chain; the last row is the scope.

    `enabled_by_scope_id` is the highest scope with an approval, not the
    nearest: where an organisation and a project below it both switched on,
    the organisation's switch is the one the project could not have escaped,
    and the one an auditor asks about. The pending request is reported only
    while the mode is off; on, there is nothing left to decide.
    """
    scope = chain[-1]
    source = _source(chain)
    enabled = source is not None
    return GxpModeState(
        scope_id=scope["id"],
        enabled=enabled,
        enabled_since=source["gxp_mode_since"] if enabled else None,
        enabled_by_scope_id=source["id"] if enabled else None,
        inherited=enabled and source["id"] != scope["id"],
        pending_request=None if enabled else pending,
    )


async def gxp_mode_of(conn, scope_id: UUID) -> bool:
    """The question the measures ask: is this scope in GxP mode?

    On the caller's connection, so that a gate deciding inside its transaction
    reads the mode as it is at that moment — a switch set while the run waited
    applies to the decision. Unknown scope: ScopeNotFound, not False. A False
    for a scope that does not exist would read as "no GxP rules here", which is
    the wrong answer to a question that was asked about nothing.
    """
    chain = await scopes.ancestor_chain(conn, scope_id)
    if not chain:
        raise ScopeNotFound(scope_id)
    return effective_gxp_mode(chain)


def scopes_in_gxp_mode(scope_rows) -> set[UUID]:
    """Every scope in GxP mode, its own or inherited, off the whole tree.

    `scope_rows` are those of `kernel.scopes.all_paths`. For the rules that
    judge a change by every scope it reaches: a retention period set on a
    scope applies below it, the installation-wide one everywhere (CHY-283,
    CHY-302). Each scope's chain is derived from its path and read by
    `effective_gxp_mode`, the reading `gxp_mode_of` uses — one place decides
    what "in GxP mode" means, whoever asks and for how many.
    """
    return {scope_id for scope_id, chain in scopes.chains_from_paths(scope_rows).items()
            if effective_gxp_mode(chain)}


# ── the reason (CHY-283) ──────────────────────────────────────────────────────

def reason_given(reason: str | None) -> bool:
    """Whether a reason says anything. Whitespace does not."""
    return bool(reason and reason.strip())


async def require_reason(conn, scope_id: UUID, reason: str | None, *,
                         what: str, field: str = "reason") -> None:
    """In a GxP scope, refuse `what` without a reason (`ReasonRequiredInGxpMode`).

    Annex 11 §9: the reason of a GMP-relevant change is documented. Outside
    GxP mode a reason stays an offer. Asked on the caller's connection, inside
    the transaction that decides, so a run that waited at its gate while the
    scope was switched on is held to it (E5) — the mode is read when the
    decision is made, not when the run began.

    A reason that was given is not judged here: whether it may be kept for
    good is `kernel.redaction.refuse_identifiers_in`'s question, and only
    where it goes into the audit log.
    """
    if reason_given(reason):
        return
    if await gxp_mode_of(conn, scope_id):
        raise ReasonRequiredInGxpMode(what, field=field)


async def read(pool, scope_id: UUID) -> GxpModeState:
    """The state of one scope: on or off, own or inherited, open request."""
    chain = await scopes.ancestor_chain(pool, scope_id)
    if not chain:
        raise ScopeNotFound(scope_id)
    return gxp_mode(chain, _open(await _latest(pool, scope_id)))


# ── the rules, without a database ─────────────────────────────────────────────

def check_may_request(actor: ResolvedActor) -> ResolvedActor:
    """Refuse unless the actor is a person of the switching role.

    The role first, because it is the coarser rule and its refusal names what
    is missing; a technical account with the role is refused second, as a
    person it is not. Both are pure, so tests/test_gxp_mode.py exercises them
    by constructing a ResolvedActor.
    """
    require(actor, SWITCHING_ROLE)
    if actor.is_service_account:
        raise ServiceAccountMayNotSwitchGxpMode
    return actor


def check_may_approve(approver: ResolvedActor, *, requested_by: UUID,
                      scope_id: UUID) -> ResolvedActor:
    """Refuse unless the approver is a person of the switching role who did not ask.

    The order matters for the sentence a caller reads: a technical account is
    told it is one before it is told anything about whose request it is.
    """
    check_may_request(approver)
    if approver.id == requested_by:
        raise GxpModeSecondPersonRequired(scope_id)
    return approver


def check_may_withdraw(actor: ResolvedActor, *, requested_by: UUID) -> ResolvedActor:
    """Refuse unless the actor is a person who asked, or a person of the switching role.

    Whoever asked may take it back at any role — it is their request. Anyone
    else needs the role that could have asked. A technical account is refused
    first, as on the other two steps: a withdrawal is a decision with a
    reason, and a reason is a person's.
    """
    if actor.is_service_account:
        raise ServiceAccountMayNotSwitchGxpMode
    if actor.id != requested_by:
        require(actor, SWITCHING_ROLE)
    return actor


# ── writing ───────────────────────────────────────────────────────────────────

#: What has to hold before a scope enters GxP mode, checked inside the
#: switching transaction and raising to refuse it. The mode applies at once
#: and to everything below (E5), so a measure that would be violated the
#: moment the switch lands has to be asked first — today the periods of the
#: active workflows there (CHY-302, kernel/retention.py). Handed in by the
#: transport, as the repository gets `before_activation`: this module is read
#: by the modules that own those measures and must not import them.
BeforeSwitch = Callable[[asyncpg.Connection, UUID], Awaitable[None]]

async def request(pool, caller: Caller, scope_id: UUID) -> GxpModeState:
    """Ask for GxP mode on a scope: the first of two decisions. Audited.

    Refused where the mode is on already — itself or inherited — and where a
    request is open; after a withdrawal a new one is taken. The chain and the
    newest request are read inside the transaction, under an advisory lock on
    the scope, so two requests arriving together do not both find nothing
    open; the lock is advisory because the application may not lock
    `scope_nodes` rows (SELECT FOR UPDATE needs the UPDATE right, which
    migration 033 withholds on purpose).
    """
    requester = check_may_request(await resolve_actor(pool, caller))

    async with pool.acquire() as conn, conn.transaction():
        chain = await _locked_chain(conn, scope_id)
        state = gxp_mode(chain)
        if state.enabled:
            raise GxpModeAlreadyOn(scope_id, state.enabled_by_scope_id)
        pending = _open(await _latest(conn, scope_id))
        if pending is not None:
            raise GxpModeRequestPending(scope_id, pending.id, pending.requested_by)

        row = await conn.fetchrow(
            "INSERT INTO gxp_mode_requests (scope_id, requested_by) VALUES ($1, $2) "
            "RETURNING id, requested_by, requested_at",
            scope_id, requester.id,
        )
        opened = GxpModeRequest(**dict(row))
        await write_audit(
            conn,
            action=ACTION_SCOPE_GXP_MODE_REQUESTED,
            actor_id=requester.id,
            target=target_ref("scope", scope_id),
            payload={"request_id": str(opened.id)},
        )

    return gxp_mode(chain, opened)


async def approve(pool, caller: Caller, scope_id: UUID, *,
                  before_switch: BeforeSwitch) -> GxpModeState:
    """Approve the open request: the second decision, by a second person. Audited.

    `before_switch` runs under the scope's lock, after the approver is known
    to be allowed and before the row that switches is written: a refusal
    there — an active workflow below still on the shipped content period
    (CHY-302) — leaves the request open, to be approved once that is settled.

    From here the scope and every scope below it are in GxP mode, for good.
    The approval row names the request's requester again (migration 049), so
    the database refuses the same person even if this module did not; the
    unique switch per scope makes two approvals racing for one request end in
    one row and one `GxpModeAlreadyOn`. A withdrawn request is refused here,
    under the lock — the database has no wall for that one (module docstring).

    The lock is the scope's own, not the chain's. Where a scope above is
    switched on in the very moment this approval is given, both land: the
    state stays right — on, `enabled_by_scope_id` the highest scope — and the
    log holds one approval more than was needed. Locking the whole chain
    would buy nothing beyond that row.
    """
    approver = check_may_request(await resolve_actor(pool, caller))

    async with pool.acquire() as conn, conn.transaction():
        chain = await _locked_chain(conn, scope_id)
        state = gxp_mode(chain)
        if state.enabled:
            raise GxpModeAlreadyOn(scope_id, state.enabled_by_scope_id)
        pending = _open_or_refuse(await _latest(conn, scope_id), scope_id)
        check_may_approve(approver, requested_by=pending.requested_by, scope_id=scope_id)
        await before_switch(conn, scope_id)

        try:
            approved_at = await conn.fetchval(
                "INSERT INTO gxp_mode_approvals (request_id, scope_id, requested_by, approved_by) "
                "VALUES ($1, $2, $3, $4) RETURNING approved_at",
                pending.id, scope_id, pending.requested_by, approver.id,
            )
        except asyncpg.UniqueViolationError:
            # gxp_mode_approvals_one_per_scope, or the primary key: another
            # approval landed between our read and our write. The lock makes
            # this unreachable on one database; the constraint is the rule.
            raise GxpModeAlreadyOn(scope_id, scope_id) from None
        await write_audit(
            conn,
            action=ACTION_SCOPE_GXP_MODE_ENABLED,
            actor_id=approver.id,
            target=target_ref("scope", scope_id),
            payload={"request_id": str(pending.id), "requested_by": str(pending.requested_by),
                     "requested_at": pending.requested_at.isoformat()},
        )

    switched = [*chain[:-1], {**dict(chain[-1]), "gxp_mode_since": approved_at}]
    return gxp_mode(switched)


async def withdraw(pool, caller: Caller, scope_id: UUID,
                   body: GxpModeWithdrawal) -> GxpModeState:
    """Drop the open request, with a reason. Audited, reason included.

    By the person who asked, or by anyone of the switching role; a person in
    either case. Only an open request: one approved has switched the scope on
    (`GxpModeAlreadyOn`), one withdrawn is closed (`GxpModeRequestWithdrawn`),
    none at all is a 404. After this a new request may be made.

    The reason goes into the audit log, which is kept for good. It is an
    administrative note — "project cancelled", "wrong scope" — and no place
    for personal data. Before anything is read or written it is checked with
    the shipped redaction rules and refused where they find an e-mail address,
    an IBAN, a phone number, a tax id, an insurance number or a labelled date
    of birth (`ReasonCarriesIdentifiers`); a name without a list they do not
    find (CHY-235), and the API model and the column say so to whoever writes.
    """
    categories = redaction.identifier_categories_in(body.reason)
    if categories:
        raise ReasonCarriesIdentifiers(categories, redaction.describe_categories(categories))
    actor = await resolve_actor(pool, caller)

    async with pool.acquire() as conn, conn.transaction():
        chain = await _locked_chain(conn, scope_id)
        state = gxp_mode(chain)
        if state.enabled:
            raise GxpModeAlreadyOn(scope_id, state.enabled_by_scope_id)
        pending = _open_or_refuse(await _latest(conn, scope_id), scope_id)
        check_may_withdraw(actor, requested_by=pending.requested_by)

        await conn.execute(
            "INSERT INTO gxp_mode_withdrawals (request_id, scope_id, withdrawn_by, reason) "
            "VALUES ($1, $2, $3, $4)",
            pending.id, scope_id, actor.id, body.reason,
        )
        await write_audit(
            conn,
            action=ACTION_SCOPE_GXP_MODE_WITHDRAWN,
            actor_id=actor.id,
            target=target_ref("scope", scope_id),
            payload={"request_id": str(pending.id), "requested_by": str(pending.requested_by),
                     "reason": body.reason},
        )

    return gxp_mode(chain)


def _lock_key(scope_id: UUID) -> str:
    """The name of a scope's advisory lock, hashed by the database. One place,
    so that tests/integration/test_gxp_mode_db.py holds the very lock the
    three writers take."""
    return f"cohereny:gxp-mode:{scope_id}"


async def _locked_chain(conn, scope_id: UUID) -> list:
    """The chain of a scope, after taking the scope's advisory lock for this
    transaction. Empty chain: the scope does not exist."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _lock_key(scope_id))
    chain = await scopes.ancestor_chain(conn, scope_id)
    if not chain:
        raise ScopeNotFound(scope_id)
    return chain


@dataclass(frozen=True)
class _Latest:
    """The newest request of a scope and what became of it."""

    request: GxpModeRequest
    approved: bool
    withdrawn: bool

    @property
    def open(self) -> bool:
        return not (self.approved or self.withdrawn)


async def _latest(conn, scope_id: UUID) -> _Latest | None:
    """The newest request of this scope with its fate, or None where none was made.

    The newest, not "the open one": a withdrawn request has to be told apart
    from no request at all, because the answer differs — 409 with the way to
    a new request, against 404.
    """
    row = await conn.fetchrow(
        "SELECT r.id, r.requested_by, r.requested_at, "
        "       EXISTS (SELECT 1 FROM gxp_mode_approvals a WHERE a.request_id = r.id) AS approved, "
        "       EXISTS (SELECT 1 FROM gxp_mode_withdrawals w WHERE w.request_id = r.id) AS withdrawn "
        "FROM gxp_mode_requests r WHERE r.scope_id = $1 "
        "ORDER BY r.requested_at DESC LIMIT 1",
        scope_id,
    )
    if row is None:
        return None
    return _Latest(
        request=GxpModeRequest(id=row["id"], requested_by=row["requested_by"],
                               requested_at=row["requested_at"]),
        approved=row["approved"], withdrawn=row["withdrawn"],
    )


def _open(latest: _Latest | None) -> GxpModeRequest | None:
    """The open request, or None — for the state, which does not refuse."""
    return latest.request if latest is not None and latest.open else None


def _open_or_refuse(latest: _Latest | None, scope_id: UUID) -> GxpModeRequest:
    """The open request, or the refusal that says what became of the newest one.

    An approved request is never reached here: its approval switched the
    scope on, and the callers refuse `GxpModeAlreadyOn` before they ask.
    """
    if latest is None:
        raise GxpModeRequestNotFound(scope_id)
    if latest.withdrawn:
        raise GxpModeRequestWithdrawn(scope_id, latest.request.id)
    return latest.request
