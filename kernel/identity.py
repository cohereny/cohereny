"""
kernel/identity.py

Who is calling, and how a caller becomes an actor (ADR-030, CHY-120).

Two things live here because they are the same subject:

  Caller             what the kernel needs to know about whoever is asking
  the lifecycle      resolving that to an actors row, provisioning it on first
                     sight, and keeping the role in step with the IdP

CHY-101 put only the protocol here and left the lifecycle in access.py, which
made a role check need a database. arc42 §5.7 had described this split since
v2.9; CHY-120 implements it.

Why the protocol rather than a class:
  The kernel says what it needs; whoever calls it brings something that fits.
  `api.deps.CurrentUser` already does, without knowing this file exists and
  without a line changed in it — that is what structural typing buys, and it
  is why the inversion costs no runtime indirection. A CLI caller, a background
  job or the workflow runner (ADR-028) satisfy it just as well. None of them
  should have to construct an HTTP concept to ask whether someone may act.

Why the IdP is the authority for roles:
  `actors.role` is a cached projection of the caller's Authentik groups, not an
  independently administered field. Removing someone from chy-admins therefore
  takes effect on their next request rather than requiring a second, manual
  revocation that somebody has to remember.

  The exception is a token with no groups claim at all. That means the IdP has
  nothing to say — not that the caller belongs to nothing — so the stored role
  stands. `Caller.groups` carries that distinction down here, and
  role_from_groups is where it is honoured.

Anonymized actors and re-provisioning:
  An erased actor has `idp_sub = NULL` (ADR-016, migration 010), so neither the
  lookup nor the ON CONFLICT can match it. A person who exercised Art. 17 and
  then keeps working gets a *new* actor row, and their past actions stay
  severed from it. That is the intended reading — erasure applies to what was
  recorded, not to the right to carry on. For a person who leaves, access ends
  at the identity provider, not here: the operator locks the account there
  first and anonymizes afterwards (DATA-PROTECTION.md §6, item 6; CHY-270).
  Every new row is audited as actor.provisioned. See kernel/schema.py.

When an account was last seen (CHY-288, migration 056):
  Every request notes `actors.last_seen_at`, at most once per
  LAST_SEEN_RESOLUTION, for the periodic review of access — an account that
  only reads writes no audit entry, so `last_action_at` alone would call it
  unused. One conditional UPDATE, no read before it and no audit entry: a usage
  datum, not an act. It is the last request to Cohereny, not the last sign-in
  at the identity provider. An erasure clears it.

Called by:
  - api/v1/{admin,audit,blocks,complete,pilots,scopes}.py
  - kernel/account_report.py (accounts, CHY-288)

Dependencies:
  - asyncpg
  - kernel.access (ResolvedActor — the value this produces)
  - kernel.audit  (provisioning and role changes are auditable acts)
  - kernel.errors (domain errors; the HTTP mapping lives in api/main.py)
  - kernel.roles  (the vocabulary and its ranking)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable
from uuid import UUID

import asyncpg

from kernel import current_call, least_privilege
from kernel.access import ResolvedActor, require
from kernel.audit import (
    ACTION_ACTOR_ANONYMIZED,
    ACTION_ACTOR_PROVISIONED,
    ACTION_ACTOR_ROLE_CHANGED,
    ACTION_ACTOR_SERVICE_ACCOUNT_CHANGED,
    target_ref,
    write_audit,
)
from kernel.errors import (
    ActorAnonymized,
    ActorGone,
    ActorNotFound,
    ActorStateInconsistent,
    LastAdminProtected,
    UnknownRole,
)
from kernel.schema import ANONYMIZED_DISPLAY_NAME, AnonymizeResult
from kernel.roles import (
    APPROVING_ROLES,
    DEFAULT_ROLE,
    GROUP_ROLE_MAP,
    ROLE_NAMES,
    ROLE_ORDER,
    SERVICE_ACCOUNT_GROUP,
)


#: How fresh `actors.last_seen_at` is kept (CHY-288). The review it serves asks
#: about weeks ("not used for 90 days") and, after someone leaves, whether the
#: account was still used — an hour answers both. It bounds the writes to one
#: per account and hour however busy a technical account is; within the hour
#: the UPDATE matches no row and writes nothing. Finer would only record more
#: closely when a person works, which the review does not need.
LAST_SEEN_RESOLUTION = timedelta(hours=1)


@runtime_checkable
class Caller(Protocol):
    """The three facts the kernel needs about whoever is asking.

    A fourth is optional and read through `full_name_of`: the full name, which
    only a signature in GxP mode needs (CHY-281). Optional because a command
    line or a job has none and asks nothing that needs it. The same holds for
    the last sign-in, read through `sign_in_of` (CHY-280).
    """

    #: Immutable identity from the identity provider. Maps to actors.idp_sub.
    sub: str

    #: Display name. Never empty — actors.display_name is NOT NULL.
    username: str

    #: Group memberships, or None when the token carried no groups claim.
    #:
    #: The distinction matters and must survive down here: None means the IdP
    #: had nothing to say and the stored role stands; an empty list means the
    #: caller was removed from every group, which is a deprovisioning signal.
    #: Collapsing both to [] made an offboarded admin indistinguishable from a
    #: fresh account (CHY-33).
    groups: list[str] | None


def full_name_of(caller: Caller) -> str | None:
    """The caller's full name from the identity provider, or None.

    The `name` claim, carried by `api.deps.CurrentUser.full_name`; a caller
    that has no such attribute has no name. Not stored on the actor: it is
    read only where a signature in GxP mode shows it in plain text and copied
    into that signature (CHY-281, E6) — everywhere else the actor stays a
    pseudonym (ADR-016). Blank counts as none.
    """
    name = getattr(caller, "full_name", None)
    return name.strip() if isinstance(name, str) and name.strip() else None


@dataclass(frozen=True)
class SignIn:
    """When and how the caller last signed in at the identity provider (CHY-280).

    From the access token: `auth_time`, `amr` and `acr` (OpenID Connect Core
    §2). A token renewed without a new sign-in keeps the old `auth_time` —
    measured at Authentik on 17.11.2026 — so it says when the person last
    proved who they are, not when the token was made.
    """

    #: auth_time, with its zone. Whole seconds, as the claim carries them.
    at: datetime
    #: amr: the methods the identity provider names, e.g. ("pwd",). None when
    #: the token has no such claim. Recorded, not judged: which methods make
    #: two factors is the identity provider's set-up, the customer's (CHY-277).
    methods: tuple[str, ...] | None
    #: acr: the authentication context class, as the identity provider names it.
    context: str | None


def sign_in_of(caller: Caller) -> SignIn | None:
    """The caller's last sign-in, or None when the token does not say.

    Read like `full_name_of`: optional attributes of `api.deps.CurrentUser`,
    which a command line or a job does not have — and none of them signs. Only
    a signature in GxP mode asks (CHY-280). A time without a zone is no time
    to compare with the database's, and counts as none.
    """
    at = getattr(caller, "authenticated_at", None)
    if not isinstance(at, datetime) or at.tzinfo is None:
        return None
    methods = getattr(caller, "authentication_methods", None)
    context = getattr(caller, "authentication_context", None)
    return SignIn(
        at=at,
        methods=(tuple(methods) if isinstance(methods, (list, tuple))
                 and all(isinstance(m, str) for m in methods) else None),
        context=context if isinstance(context, str) and context else None,
    )


def role_from_groups(groups: list[str] | None) -> str | None:
    """Map Authentik groups to a role. None when the token said nothing.

    Returns the *highest* role among the matching groups: being added to a
    group must never take a privilege away, and a caller who is both
    chy-reviewers and chy-admins is an admin.

    An empty list is not the same as None — it means the caller was removed
    from every group, which is a deprovisioning signal and yields the default
    role rather than "leave things as they are".
    """
    if groups is None:
        return None
    matched = [GROUP_ROLE_MAP[g] for g in groups if g in GROUP_ROLE_MAP]
    if not matched:
        return DEFAULT_ROLE
    return max(matched, key=lambda r: ROLE_ORDER.get(r, -1))


def service_account_from_groups(groups: list[str] | None) -> bool | None:
    """Whether the groups mark a technical account (CHY-163). None when silent.

    The same reading of a missing claim as role_from_groups: no groups claim
    means the IdP said nothing, and the stored flag stands. An empty list is an
    answer — not a technical account.
    """
    if groups is None:
        return None
    return SERVICE_ACCOUNT_GROUP in groups


async def resolve_actor(pool: asyncpg.Pool, caller: Caller) -> ResolvedActor:
    """Map the token subject to an actor row, creating or updating it as needed.

    Three paths, in order of how often they run:

      known caller, nothing to change   one SELECT, no write
      known caller, groups moved        role and service flag refreshed, audited
      first sight                       row provisioned, audited

and on every path the request is noted in `last_seen_at` (`_note_seen`), one
UPDATE that writes at most once per LAST_SEEN_RESOLUTION.

    The read stays a plain pooled SELECT so the common case costs one query.
    Both write paths take a connection and a transaction, because they write an
    audit entry and that entry must not survive a failed write — `write_audit`
    would happily run on a pooled connection and autocommit, which is the exact
    failure its own docstring warns about.

    The result is noted on the open call (CHY-97): the application log names
    the actor of a request by this id, never by the token subject, which an
    identity provider may fill with an e-mail address.
    """
    resolved = await _resolve(pool, caller)
    current_call.note_actor(resolved.id)
    await _note_seen(pool, resolved.id)
    return resolved


async def _note_seen(pool: asyncpg.Pool, actor_id: UUID) -> None:
    """Note that this account made a request, at most once per LAST_SEEN_RESOLUTION.

    One statement, no read before it: the condition is in the WHERE, so within
    the hour the UPDATE finds no row and writes nothing — no new row version,
    no WAL. On the pool, outside any transaction of the request: a lock on the
    actor row must not last as long as the request does.

    No audit entry. A request is not an act on the record, and an entry per
    hour and person would make the log a record of when people work. Neither
    `actors` nor this column is part of the hash chain (migration 055) or of a
    run's seal, so neither sees the write.

    An erased account is never noted (`is_anonymized = FALSE`): a request that
    resolved just before the erasure committed must not put the datum back.
    The CHECK of migration 056 holds the same line in the database.

    If the write fails, the request fails with it — deliberately not caught.
    The failure that matters is a lasting one (a missing column grant after a
    deployment, a read-only database), and swallowed it would leave every
    account looking unused in the review, the wrong answer to the question the
    column exists for. A request whose own write would fail fails anyway.
    """
    await pool.execute(
        "UPDATE actors SET last_seen_at = now() "
        "WHERE id = $1 AND is_anonymized = FALSE "
        "AND (last_seen_at IS NULL OR last_seen_at < now() - $2::interval)",
        actor_id, LAST_SEEN_RESOLUTION,
    )


async def _resolve(pool: asyncpg.Pool, caller: Caller) -> ResolvedActor:
    """The three paths of resolve_actor, without noting the result."""
    row = await pool.fetchrow(
        "SELECT id, role, is_service_account FROM actors "
        "WHERE idp_sub = $1 AND is_anonymized = FALSE",
        caller.sub,
    )
    role_from_token = role_from_groups(caller.groups)
    service_account_from_token = service_account_from_groups(caller.groups)

    if row is None:
        return await _provision(pool, caller, role_from_token or DEFAULT_ROLE,
                                bool(service_account_from_token))

    role = role_from_token if role_from_token is not None else row["role"]
    is_service_account = (service_account_from_token if service_account_from_token is not None
                          else row["is_service_account"])
    if (role, is_service_account) != (row["role"], row["is_service_account"]):
        return await _refresh(pool, row["id"], role, is_service_account)

    return ResolvedActor(row["id"], row["role"], row["is_service_account"])


async def count_people_who_may_approve(conn) -> int:
    """How many people may approve a block in this installation (CHY-163).

    Active actors with an approving role, technical accounts left out. One
    means a single operator, who may approve their own block that lets data
    leave the installation, visibly marked as such (ADR-045). On the caller's
    connection, so the count belongs to the transaction that acts on it.
    """
    return await conn.fetchval(
        "SELECT count(*) FROM actors "
        "WHERE role = ANY($1::text[]) AND is_anonymized = FALSE AND is_service_account = FALSE",
        list(APPROVING_ROLES),
    )


async def _provision(
    pool: asyncpg.Pool, caller: Caller, role: str, is_service_account: bool = False
) -> ResolvedActor:
    """Create the actor row for a caller seen for the first time.

    ON CONFLICT rather than a second SELECT: two parallel first requests from
    the same person would otherwise race on the unique index on idp_sub. DO
    UPDATE rather than DO NOTHING because DO NOTHING returns no row on
    conflict, which would need the extra round trip anyway.

    The WHERE guard keeps an anonymized row out of reach even if one somehow
    still carried an idp_sub — the CHECK in migration 010 says it cannot, and
    this is the cheap belt to that braces.
    """
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "INSERT INTO actors (idp_sub, display_name, role, is_service_account) "
            "VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (idp_sub) DO UPDATE SET display_name = EXCLUDED.display_name "
            "WHERE actors.is_anonymized = FALSE "
            "RETURNING id, role, is_service_account",
            caller.sub,
            # username is preferred_username, falling back to sub in
            # deps.py — never empty, which display_name NOT NULL requires.
            caller.username,
            role,
            is_service_account,
        )
        if row is None:
            # The conflict target existed but the WHERE excluded it. Only
            # reachable if an anonymized row kept its idp_sub, which the
            # CHECK forbids — so this is a corrupted state, not a race.
            raise ActorStateInconsistent
        await write_audit(
            conn,
            action=ACTION_ACTOR_PROVISIONED,
            actor_id=row["id"],
            target=target_ref("actor", row["id"]),
            payload={"role": row["role"], "is_service_account": row["is_service_account"],
                     "source": "oidc"},
        )
    return ResolvedActor(row["id"], row["role"], row["is_service_account"])


async def _refresh(
    pool: asyncpg.Pool, actor_id: UUID, role: str, is_service_account: bool
) -> ResolvedActor:
    """Bring the stored role and service flag in line with the caller's groups.

    FOR UPDATE, and a second comparison inside the lock: a client firing
    several requests in parallel right after a group change would otherwise
    write one identical entry per request, into a table that has been
    append-only since migration 011.

    One entry per fact that changed, under its own action. A role change and a
    change of the service flag answer different questions — what may this
    account do, and is it a person (CHY-163) — and a reader filtering for one
    should not have to unpack the other.
    """
    async with pool.acquire() as conn, conn.transaction():
        current = await conn.fetchrow(
            "SELECT role, is_service_account FROM actors WHERE id = $1 FOR UPDATE", actor_id
        )
        if current is None:
            raise ActorGone
        if (current["role"], current["is_service_account"]) == (role, is_service_account):
            return ResolvedActor(actor_id, role, is_service_account)

        await conn.execute(
            "UPDATE actors SET role = $1, is_service_account = $2 WHERE id = $3",
            role, is_service_account, actor_id,
        )
        if current["role"] != role:
            await write_audit(
                conn,
                action=ACTION_ACTOR_ROLE_CHANGED,
                actor_id=actor_id,
                target=target_ref("actor", actor_id),
                payload={"from": current["role"], "to": role, "source": "oidc_groups"},
            )
        if current["is_service_account"] != is_service_account:
            await write_audit(
                conn,
                action=ACTION_ACTOR_SERVICE_ACCOUNT_CHANGED,
                actor_id=actor_id,
                target=target_ref("actor", actor_id),
                payload={"from": current["is_service_account"], "to": is_service_account,
                         "source": "oidc_groups"},
            )
    return ResolvedActor(actor_id, role, is_service_account)


# ── erasure (GDPR Art. 17) ────────────────────────────────────────────────────

async def anonymize_actor(pool, caller: Caller, actor_ref: UUID) -> AnonymizeResult:
    """Sever an actor's personal identity and keep the record.

    Idempotent. Repeating the request on an already anonymized actor succeeds
    and reports already_anonymized — a requester must not get an error for
    asking twice, and the second call is not a state change.

    Why pseudonymization instead of deletion (ADR-016, ADR-025): deletion would
    make the audit log inconsistent — actions without an actor. Eleven tables
    carry a foreign key to actors(id); dropping the row would break or orphan
    all of them. Clearing the personal attributes removes the personal data
    without removing the record that an action took place.

    Moved out of api/v1/admin.py with CHY-123. An Art. 17 erasure that can only
    be performed by an HTTP client is a legal obligation with one door — the
    same objection as for the Art. 14 decision in CHY-105.
    """
    performer = await resolve_actor(pool, caller)
    require(performer, "admin")

    async with pool.acquire() as conn, conn.transaction():
        # FOR UPDATE: two concurrent requests for the same actor would
        # otherwise both read "not yet anonymized" and both write a timestamp,
        # and the second would overwrite the real erasure date.
        row = await conn.fetchrow(
            "SELECT id, role, is_anonymized, anonymized_at "
            "FROM actors WHERE id = $1 FOR UPDATE",
            actor_ref,
        )
        if row is None:
            raise ActorNotFound

        if row["is_anonymized"]:
            return AnonymizeResult(
                actor_id=row["id"],
                anonymized_at=row["anonymized_at"],
                already_anonymized=True,
            )

        if row["role"] == "admin":
            remaining = await conn.fetchval(
                "SELECT count(*) FROM actors "
                "WHERE role = 'admin' AND is_anonymized = FALSE AND id <> $1",
                actor_ref,
            )
            if remaining == 0:
                raise LastAdminProtected

        now = datetime.now(UTC)
        # last_seen_at goes too (CHY-288): it served the review of an account
        # that can still be used, and an erased one cannot. Migration 056
        # refuses an erased row that keeps it.
        await conn.execute(
            "UPDATE actors SET idp_sub = NULL, display_name = $1, "
            "is_anonymized = TRUE, anonymized_at = $2, last_seen_at = NULL WHERE id = $3",
            ANONYMIZED_DISPLAY_NAME, now, actor_ref,
        )

        # Inside the transaction on purpose: an erasure without a record, or a
        # record without the erasure, would both make the log wrong. The
        # payload deliberately carries no trace of who the person was — that is
        # what was just removed.
        await write_audit(
            conn,
            action=ACTION_ACTOR_ANONYMIZED,
            actor_id=performer.id,
            target=target_ref("actor", actor_ref),
            payload={"legal_basis": "GDPR Art. 17", "previous_role": row["role"]},
        )

    return AnonymizeResult(actor_id=actor_ref, anonymized_at=now)


# ── bootstrap ─────────────────────────────────────────────────────────────────

async def set_role(dsn: str, idp_sub: str, role: str) -> tuple[UUID, bool]:
    """Set an actor's role directly, creating the actor if the subject is new.

    Returns (actor_id, created).

    This is the way the first admin comes into existence, before anyone has
    ever called the API — so it takes a DSN rather than a request-scoped pool
    and opens its own connection. `cc actor set-role` is the only caller.

    Moved out of cli/main.py with CHY-123. The command held the INSERT, the
    audit entry *and* a hand-written copy of the five role names, three years
    of drift waiting to happen: `kernel/roles.py` already publishes ROLE_NAMES,
    and a second list is a second answer to "which roles exist".

    Refuses to reactivate an anonymized identity. The ON CONFLICT clause is
    guarded by `is_anonymized = FALSE`, so the UPDATE matches nothing and the
    row comes back None — an erased subject must not come back through the
    administrative door (GDPR Art. 17, ADR-025).
    """
    if role not in ROLE_NAMES:
        raise UnknownRole(role)

    conn = await asyncpg.connect(dsn)
    try:
        # The same role as the API, and no more (CHY-85): the first admin is
        # written through the triggers like everyone after them.
        await least_privilege.check(conn)
        async with conn.transaction():
            # The old value, locked, before the upsert overwrites it: the entry
            # has to say from what the role changed (CHY-285, EU-105), and after
            # the UPDATE nothing else can. None for a subject that is new.
            previous = await conn.fetchval(
                "SELECT role FROM actors WHERE idp_sub = $1 FOR UPDATE", idp_sub,
            )
            row = await conn.fetchrow(
                "INSERT INTO actors (idp_sub, display_name, role) VALUES ($1, $1, $2) "
                "ON CONFLICT (idp_sub) DO UPDATE SET role = EXCLUDED.role "
                "WHERE actors.is_anonymized = FALSE "
                "RETURNING id, role, (xmax = 0) AS created",
                idp_sub, role,
            )
            if row is None:
                raise ActorAnonymized(idp_sub)

            # Recorded like any other role change: the audit log must not have
            # a hole where the administrative path was used.
            await write_audit(
                conn,
                action=ACTION_ACTOR_ROLE_CHANGED,
                actor_id=row["id"],
                target=target_ref("actor", row["id"]),
                payload={"from": previous, "to": role, "source": "cli"},
            )
        return row["id"], row["created"]
    finally:
        await conn.close()


async def display_names(conn_or_pool, actor_ids) -> dict[UUID, str]:
    """The display name of each actor, by id (CHY-286).

    For readers that show people by name rather than by UUID: the audit search
    and the run list. One query for a page, never one per row. An anonymized
    actor answers with the placeholder its row holds since the erasure — the
    name that was there is gone, and nothing here could bring it back. Ids that
    name no actor are simply absent from the result.

    The display name is the IdP's `preferred_username` from the first sign-in
    (see `_provision`), not a full name: that comes with CHY-281.
    """
    wanted = sorted({actor_id for actor_id in actor_ids if actor_id is not None}, key=str)
    if not wanted:
        return {}
    rows = await conn_or_pool.fetch(
        "SELECT id, display_name FROM actors WHERE id = ANY($1::uuid[])", wanted)
    return {row["id"]: row["display_name"] for row in rows}


async def accounts(conn) -> list:
    """Every account, erased ones included, for the account review (CHY-288).

    Rows, not models: kernel/account_report.py puts them together with the
    memberships and the changes, and the shape it publishes is its own. Names
    as stored — an erased account holds the placeholder since its erasure, and
    the report leaves its name out entirely.

    No `idp_sub`, as ActorOut leaves it out: it is the identity provider's key
    for a person, and a report that is handed on must not carry it further.

    People first, erased accounts after, then by name: the order a reviewer
    works through the list in.
    """
    return await conn.fetch(
        "SELECT id, display_name, role, is_service_account, is_anonymized, created_at, "
        "anonymized_at, last_seen_at FROM actors "
        "ORDER BY is_anonymized, lower(display_name), id"
    )
