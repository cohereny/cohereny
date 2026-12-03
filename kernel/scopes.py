"""
kernel/scopes.py

The scope tree — the coordinate system everything else is addressed in
(ADR-030, CHY-121).

`scope_nodes` and `scope_memberships` belong to the kernel: a scope is not
content, it is *where* content lives, and every context refers to one without
owning it. Until CHY-121 two zones read the table directly — `api/v1/scopes.py`
with eight statements, and `contexts/repository/` for the ancestor chain a
composition walks. The second was the more telling: a context that knows the
ltree schema of a table it does not own has a dependency nobody declared.

Paths are ltree. `@>` is the ancestor operator and uses idx_scope_nodes_path
(GiST, CHY-59); `nlevel()` gives the depth, which doubles as the composition
order — an org-level block is laid down before the project-level one that
narrows it.

The path is always derived, never accepted from a caller: `scope_label()` in
kernel/schema.py mirrors the SQL function cc_scope_label(), and two spellings
of one path address different rows in a way that is invisible — the lookup
simply returns nothing.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid4

import asyncpg

from kernel.access import ResolvedActor, require
from kernel.audit import (
    ACTION_SCOPE_CREATED,
    ACTION_SCOPE_DIRECT_CALL_RISK_CLASS_SET,
    ACTION_SCOPE_MEMBER_ADDED,
    ACTION_SCOPE_MEMBER_REVOKED,
    target_ref,
    write_audit,
)
from kernel.errors import (
    ActorNotFound,
    MemberManagementDenied,
    MembershipExists,
    MembershipNotFound,
    ParentScopeNotFound,
    ScopeLoosensPrivacy,
    ScopeLoosensRiskClass,
    ScopeLoosensSampleRate,
    ScopeNotFound,
)
from kernel.identity import Caller, resolve_actor
from kernel.roles import MembershipRole
from kernel.schema import (
    PRIVACY_LEVELS,
    RISK_CLASSES,
    MeOut,
    MembershipOut,
    ScopeCreate,
    ScopeMemberCreate,
    ScopeMembership,
    ScopeNode,
    scope_label,
)

# The column list is written out in each query rather than kept in a constant:
# interpolating even a constant into a query string makes it a built query to
# any reader and to S608. Same call as in the two context stores.


# ── reading ───────────────────────────────────────────────────────────────────

async def list_scopes(pool) -> list[ScopeNode]:
    """Every scope, ordered by path so the tree reads top-down.

    No pagination and no filtering by membership. Both are deliberate: the tree
    is a handful of nodes, and filtering by who may see what is the open
    question in CHY-92 — answering it here, quietly, would settle a governance
    decision in a list endpoint.
    """
    rows = await pool.fetch(
        "SELECT id, scope_path::text AS scope_path, node_type, name, description, "
        "parent_id, privacy_level, created_by, created_at "
        "FROM scope_nodes ORDER BY scope_path"
    )
    return [ScopeNode(**dict(r)) for r in rows]


#: The class of a chain on which nobody declared one (CHY-160). The strictest,
#: on purpose: unclassified data goes nowhere a local model does not, and
#: loosening that is a decision somebody writes into a scope — not a default
#: anybody gets by forgetting.
UNCLASSIFIED = "critical"


def effective_privacy_level(chain) -> str:
    """The class of data in the scope at the end of `chain`.

    The strictest class declared anywhere on the chain, root to leaf; the
    UNCLASSIFIED default when nobody declared one. Strictest rather than
    deepest: a project cannot relax what its organisation declared, and taking
    the deepest value would let it — the same direction the privacy ratchet
    enforces for blocks (ADR-017).
    """
    declared = [row["privacy_level"] for row in chain if row["privacy_level"]]
    if not declared:
        return UNCLASSIFIED
    return max(declared, key=PRIVACY_LEVELS.index)


def effective_direct_call_risk_class(chain) -> str | None:
    """How risky direct model calls are in the scope at the end of `chain`.

    The strictest class declared on the chain, for the reason the data class is
    (CHY-199): a project cannot relax what its organisation decided. None when
    nobody classified; the review rule counts that as `high` (ADR-050), and it
    is returned as None rather than `high` so a reader can tell "decided high"
    from "never decided".
    """
    declared = [row["direct_call_risk_class"] for row in chain if row["direct_call_risk_class"]]
    return max(declared, key=RISK_CLASSES.index) if declared else None


def effective_direct_call_sample_rate(chain) -> Decimal | None:
    """The share of direct calls drawn for review in the scope at the end of `chain`.

    The highest share declared on the chain (CHY-269): checking more is the
    stricter setting, and a project cannot check less than its organisation
    decided. Only `minimal` carries a share, the one class that lets a direct
    call through. None when no scope set one — /v1/complete then refuses,
    because a missing share may not read as "no check".
    """
    declared = [row["direct_call_sample_rate"] for row in chain
                if row["direct_call_sample_rate"] is not None]
    return max(declared) if declared else None


@dataclass(frozen=True)
class DirectCallRisk:
    """A scope's classification of direct model calls, and what it adds up to."""

    scope_id: UUID
    #: The scope's own setting; None when it inherits.
    own: str | None
    #: The strictest along the chain; None when nobody classified.
    effective: str | None
    #: The scope's effective data class, the other half of the minimum.
    data_class: str
    #: The share drawn for review, the scope's own; None when it inherits (CHY-269).
    own_sample_rate: Decimal | None = None
    #: The highest share along the chain; None when no scope set one.
    sample_rate: Decimal | None = None


def direct_call_risk(chain) -> DirectCallRisk:
    """Read the classification off a loaded chain; the last row is the scope."""
    scope = chain[-1]
    return DirectCallRisk(
        scope_id=scope["id"],
        own=scope["direct_call_risk_class"],
        effective=effective_direct_call_risk_class(chain),
        data_class=effective_privacy_level(chain),
        own_sample_rate=scope["direct_call_sample_rate"],
        sample_rate=effective_direct_call_sample_rate(chain),
    )


class ReviewMode(StrEnum):
    """How a write to a block in a scope becomes live (ADR-011, ADR-042)."""

    STRICT = "strict"
    """Draft, submit, approval by a reviewer — the lifecycle of CHY-32."""

    DIRECT = "direct"
    """Active at once. The write still passes pending_review, because the
    database refuses draft → active (migration 013), and it is still audited
    and still judged by the privacy ratchet. What it skips is the second
    person."""


#: ADR-011, one entry per node type. Shared context — the organisation, a
#: team, a workspace — goes through review; the places where a domain expert
#: explores go live on write. `workspace` is strict as ADR-011's default; it
#: names the type as configurable, which is not built (CHY-65).
REVIEW_MODES: dict[str, ReviewMode] = {
    "org": ReviewMode.STRICT,
    "team": ReviewMode.STRICT,
    "workspace": ReviewMode.STRICT,
    "project": ReviewMode.DIRECT,
    "sub_project": ReviewMode.DIRECT,
    "personal": ReviewMode.DIRECT,
}


def review_mode(node_type: str | None) -> ReviewMode:
    """The review mode of a scope of this type.

    A type missing from the table is strict. The CHECK on scope_nodes and a
    test keep the table complete, so this is the answer for the case that
    should not happen — and there the safe side is review, not a write that
    goes live because nobody listed its scope type.
    """
    return REVIEW_MODES.get(node_type or "", ReviewMode.STRICT)


async def review_mode_of(conn, scope_id: UUID) -> ReviewMode:
    """The review mode of one scope, read on the caller's connection.

    The connection, not the pool: the repository asks inside the transaction
    that writes the block, so the answer and the write belong together.
    """
    return review_mode(await conn.fetchval(
        "SELECT node_type FROM scope_nodes WHERE id = $1", scope_id
    ))


async def ancestor_chain(pool, scope_id: UUID) -> list:
    """The scope and all its ancestors, root first, each with its depth.

    Published for the repository context, which composes a context out of the
    blocks along this chain. It held the query itself until CHY-121.

    Returns rows, not models: the caller needs `depth` and `scope_path` for
    ordering and cache keys, and wrapping them in ScopeNode would cost a
    conversion for data that is read once and discarded.

    Each row carries the scope's own classification of direct model calls and
    the share drawn for review, both from the newest setting (CHY-199,
    CHY-269): read with the chain, as the data class is, so no caller can check
    one and forget the other.

    And since CHY-279 `gxp_mode_since`: when this scope's own GxP mode was
    approved, None when it was not. A scope has at most one approval (migration
    049), so a plain join does; kernel/gxp_mode.py reads the mode off the chain
    as the data class is read, on the same rows, by the same reading.
    """
    return await pool.fetch(
        "SELECT s.id, s.scope_path, s.node_type, s.name, s.privacy_level, "
        "       r.risk_class AS direct_call_risk_class, "
        "       r.sample_rate AS direct_call_sample_rate, "
        "       g.approved_at AS gxp_mode_since, "
        "       nlevel(s.scope_path) AS depth "
        "FROM scope_nodes s "
        "LEFT JOIN LATERAL (SELECT risk_class, sample_rate FROM direct_call_risk_classes "
        "                   WHERE scope_id = s.id ORDER BY set_at DESC LIMIT 1) r ON TRUE "
        "LEFT JOIN gxp_mode_approvals g ON g.scope_id = s.id "
        "WHERE s.scope_path @> (SELECT scope_path FROM scope_nodes WHERE id = $1) "
        "ORDER BY nlevel(s.scope_path)",
        scope_id,
    )


async def exists(pool, scope_id: UUID) -> bool:
    return bool(await pool.fetchval("SELECT 1 FROM scope_nodes WHERE id = $1", scope_id))


async def direct_call_risk_of(pool, scope_id: UUID) -> DirectCallRisk:
    """A scope's classification of direct model calls (CHY-199)."""
    chain = await ancestor_chain(pool, scope_id)
    if not chain:
        raise ScopeNotFound(scope_id)
    return direct_call_risk(chain)


async def list_members(pool, caller: Caller, scope_id: UUID, *,
                       include_revoked: bool = False) -> list[ScopeMembership]:
    """Who holds which role in this scope — and, for `admin`, who held one.

    Current members by default, for any signed-in role, as before CHY-256.
    With `include_revoked` the revoked ones too, each with its date and
    revoker — for `admin` of the installation only (Thomas, 11.11.2026): a
    list every signed-in person may read must not become a record of who had
    access where and when, and who took it away. That record is personal data;
    the account review (CHY-288) reads it as `admin`.

    Rows, not an effective-permissions answer: a membership grants the runs of
    the scope and the scopes below (CHY-92), and the role `scope_admin` in it
    the management of its members (`may_manage_members`) — nothing about blocks
    yet (CHY-237). Presenting this as "permissions" would promise more.
    """
    actor = await resolve_actor(pool, caller)
    if include_revoked:
        require(actor, "admin")
    if not await exists(pool, scope_id):
        raise ScopeNotFound(scope_id)
    rows = await pool.fetch(
        "SELECT actor_id, role, granted_at, granted_by, revoked_at, revoked_by "
        "FROM scope_memberships WHERE scope_id = $1 "
        "AND (revoked_at IS NULL OR $2) ORDER BY granted_at",
        scope_id, include_revoked,
    )
    return [ScopeMembership(**dict(r)) for r in rows]


# ── who manages members (CHY-256) ─────────────────────────────────────────────

def may_manage_members(actor: ResolvedActor, chain, memberships) -> bool:
    """May this actor add and revoke members of the scope at the end of `chain`?

    Yes for `admin` of the installation, as before. Yes, too, for whoever holds
    a **current** membership with role `scope_admin` in that scope or in any
    scope above it (Thomas, 11.11.2026: "as a project lead I have to manage the
    members of my project"). The rule inherits downward, like a membership's
    view of the runs: a project lead manages the project and its sub-projects,
    and may name a sub-project lead by granting `scope_admin` there. Nothing
    above, nothing beside: whoever is scope admin only in a sub-scope manages
    nothing of the team over it and nothing of the project next to it.

    This is the first thing `scope_memberships.role` does, and `scope_admin`
    is the only value that does it (kernel/roles.py, MembershipRole). It is not
    admin of the installation and gives no other right — gate decisions, roles,
    periods and the audit log stay with the installation roles
    (kernel/access.py). A membership with role `admin` manages nothing: the
    value existed before the right did, and nobody is handed a right in silence.

    Pure: `chain` is the scope's ancestor chain (rows with `id`), `memberships`
    the actor's current memberships (rows with `scope_id` and `role`). A row
    that carries a `revoked_at` is ignored, so a caller that forgot the filter
    does not grant a right that ended.
    """
    if actor.has_at_least("admin"):
        return True
    on_chain = {row["id"] for row in chain}
    return any(
        m["role"] == MembershipRole.SCOPE_ADMIN and m["scope_id"] in on_chain
        and m.get("revoked_at") is None
        for m in memberships
    )


async def _require_member_manager(conn, actor: ResolvedActor, chain) -> None:
    """Refuse unless `may_manage_members`; reads the actor's memberships only
    when the installation role does not already answer.

    The memberships are read FOR SHARE, so the right holds until this
    transaction ends. Without it, a scope admin whose `scope_admin` is revoked
    in the very moment they grant or revoke would get both through, and the
    log would show them acting after their right was gone. With it, a
    revocation of their membership waits for this grant to finish, or — if it
    came first — this read no longer finds the row and the grant is refused.
    Either order reads true in the log. Possible since migration 051 gave the
    application UPDATE, which a row lock needs.
    """
    if actor.has_at_least("admin"):
        return
    memberships = await conn.fetch(
        "SELECT scope_id, role, revoked_at FROM scope_memberships "
        "WHERE actor_id = $1 AND revoked_at IS NULL FOR SHARE",
        actor.id,
    )
    if not may_manage_members(actor, chain, memberships):
        raise MemberManagementDenied(actor.role)


# ── writing ───────────────────────────────────────────────────────────────────

async def me(pool, caller: Caller) -> MeOut:
    """Who the caller is to Cohereny: actor id, role and current memberships (CHY-92).

    The id is what an admin passes to `add_member`. Before this, the API named
    it nowhere, so a membership could not be granted through it at all.

    Current memberships only (CHY-256): what the caller belongs to is what the
    row security grants them today, and a revoked scope listed here would read
    as access the person no longer has.
    """
    actor = await resolve_actor(pool, caller)
    rows = await pool.fetch(
        "SELECT scope_id, role FROM scope_memberships "
        "WHERE actor_id = $1 AND revoked_at IS NULL "
        "ORDER BY granted_at, scope_id",
        actor.id,
    )
    return MeOut(
        actor_id=actor.id, role=actor.role,
        is_service_account=actor.is_service_account,
        memberships=[MembershipOut(**dict(r)) for r in rows],
    )


async def create_scope(pool, caller: Caller, body: ScopeCreate) -> ScopeNode:
    """Create a scope. The path is derived from the parent, never given.

    `architect` and above, unlike the pilot endpoints where a role gate would
    have made an Article 14 decision unreachable in production. Here the
    opposite holds: creating scopes is structural work and should require the
    role, on every stage: the caller needs a token whose groups map to
    architect or admin (the chy-* groups, INFRA-92). There is no stage where
    it passes without one (CHY-192).
    """
    creator = await resolve_actor(pool, caller)
    require(creator, "architect")

    scope_id = uuid4()
    label = scope_label(body.node_type, scope_id)

    async with pool.acquire() as conn, conn.transaction():
        parent_path = None
        if body.parent_id is not None:
            parent_path = await conn.fetchval(
                "SELECT scope_path::text FROM scope_nodes WHERE id = $1", body.parent_id
            )
            if parent_path is None:
                raise ParentScopeNotFound(body.parent_id)
            if body.privacy_level is not None:
                inherited = effective_privacy_level(
                    await ancestor_chain(conn, body.parent_id)
                )
                if PRIVACY_LEVELS.index(body.privacy_level) < PRIVACY_LEVELS.index(inherited):
                    raise ScopeLoosensPrivacy(body.privacy_level, inherited)

        path = f"{parent_path}.{label}" if parent_path else label

        row = await conn.fetchrow(
            "INSERT INTO scope_nodes (id, scope_path, node_type, name, description, "
            "parent_id, privacy_level, created_by) "
            "VALUES ($1, $2::ltree, $3, $4, $5, $6, $7, $8) "
            "RETURNING id, scope_path::text AS scope_path, node_type, name, "
            "description, parent_id, privacy_level, created_by, created_at",
            scope_id, path, body.node_type, body.name, body.description,
            body.parent_id, body.privacy_level, creator.id,
        )
        await write_audit(
            conn,
            action=ACTION_SCOPE_CREATED,
            actor_id=creator.id,
            target=target_ref("scope", scope_id),
            payload={"scope_path": path, "node_type": body.node_type,
                     "parent_id": str(body.parent_id) if body.parent_id else None,
                     "privacy_level": body.privacy_level},
        )

    return ScopeNode(**dict(row))


async def add_member(pool, caller: Caller, scope_id: UUID,
                     body: ScopeMemberCreate) -> ScopeMembership:
    """Grant an actor a role in this scope, or again after a revocation.

    By `admin` of the installation, or by a current `scope_admin` of this
    scope or one above it (`may_manage_members`, CHY-256) — the same rule as
    for revoking, and the same for granting `scope_admin` itself. The member
    sees the runs of this scope's workflows and of every scope below it
    (CHY-92, migration 035). The actor's id comes from `GET /v1/me`.

    A grant after a revocation is a new row (CHY-256), not the old one made
    current again: each period keeps its own dates and people, which is what
    the account review reads. The audit entry says `again` so a reader of the
    log sees the return without joining the table. A current member is refused:
    granting twice usually means the wrong person or the wrong scope.
    """
    granter = await resolve_actor(pool, caller)

    async with pool.acquire() as conn, conn.transaction():
        chain = await ancestor_chain(conn, scope_id)
        if not chain:
            raise ScopeNotFound(scope_id)
        await _require_member_manager(conn, granter, chain)
        if not await conn.fetchval("SELECT 1 FROM actors WHERE id = $1", body.actor_id):
            raise ActorNotFound
        again = bool(await conn.fetchval(
            "SELECT 1 FROM scope_memberships WHERE scope_id = $1 AND actor_id = $2 "
            "AND revoked_at IS NOT NULL LIMIT 1",
            scope_id, body.actor_id,
        ))

        try:
            row = await conn.fetchrow(
                "INSERT INTO scope_memberships (id, scope_id, actor_id, role, granted_by) "
                "VALUES ($1, $2, $3, $4, $5) "
                "RETURNING actor_id, role, granted_at, granted_by, revoked_at, revoked_by",
                uuid4(), scope_id, body.actor_id, str(body.role), granter.id,
            )
        except asyncpg.UniqueViolationError:
            # One current membership per person and scope: the partial unique
            # index of migration 051 (UNIQUE from 001 before it). Checking
            # first would be a second round trip and a race; the index is the
            # rule and this only translates it.
            raise MembershipExists(body.actor_id) from None

        await write_audit(
            conn,
            action=ACTION_SCOPE_MEMBER_ADDED,
            actor_id=granter.id,
            target=target_ref("scope", scope_id),
            payload={"member_id": str(body.actor_id), "role": str(body.role),
                     "again": again},
        )

    return ScopeMembership(**dict(row))


async def revoke_member(pool, caller: Caller, scope_id: UUID,
                        actor_id: UUID) -> ScopeMembership:
    """End an actor's membership in this scope.

    Who may revoke is who may grant (`may_manage_members`): the same decision,
    taken back. And anyone may end their own membership, whatever their role
    (Thomas, 11.11.2026): that can only take access away — their own view of
    the runs — and touches no role. The audit entry marks it as `self`.

    The row stays, with the date and the revoker (migration 051): from this
    moment `cc_acting_member_of` no longer counts it, so the runs of the scope
    and the scopes below are gone for the person on their next query, while
    what they saw and decided before stays provable under the row. Nothing
    to revoke — not a member, or revoked already — is a 404, see
    `MembershipNotFound`.
    """
    revoker = await resolve_actor(pool, caller)

    async with pool.acquire() as conn, conn.transaction():
        chain = await ancestor_chain(conn, scope_id)
        if not chain:
            raise ScopeNotFound(scope_id)
        if actor_id != revoker.id:
            await _require_member_manager(conn, revoker, chain)
        row = await conn.fetchrow(
            "UPDATE scope_memberships SET revoked_at = now(), revoked_by = $3 "
            "WHERE scope_id = $1 AND actor_id = $2 AND revoked_at IS NULL "
            "RETURNING actor_id, role, granted_at, granted_by, revoked_at, revoked_by",
            scope_id, actor_id, revoker.id,
        )
        if row is None:
            raise MembershipNotFound(actor_id)
        await write_audit(
            conn,
            action=ACTION_SCOPE_MEMBER_REVOKED,
            actor_id=revoker.id,
            target=target_ref("scope", scope_id),
            payload={"member_id": str(actor_id), "role": row["role"],
                     "self": actor_id == revoker.id},
        )

    return ScopeMembership(**dict(row))


async def set_direct_call_risk_class(pool, caller: Caller, scope_id: UUID,
                                     risk_class: str | None,
                                     sample_rate: Decimal | None = None) -> DirectCallRisk:
    """Classify direct model calls in a scope (CHY-199). `architect` and above.

    The role that creates scopes and declares their data class, the other half
    of the same decision. A new row, never an update: the newest applies, and
    the table keeps how a scope came to its class. None takes the scope's own
    setting back, so it inherits again.

    A class looser than the ancestors hold is refused: it would be stored and
    have no effect, as a looser data class would (CHY-160). A stricter one is
    taken, and a later, stricter setting further up overrides it the same way.

    `sample_rate` goes with `minimal` and only there (CHY-269) — the API model
    says so before this is called, and a CHECK in migration 048 holds it for
    every row written since. A share below the one inherited is refused for the
    reason a looser class is.
    """
    setter = await resolve_actor(pool, caller)
    require(setter, "architect")

    async with pool.acquire() as conn, conn.transaction():
        chain = await ancestor_chain(conn, scope_id)
        if not chain:
            raise ScopeNotFound(scope_id)
        inherited = effective_direct_call_risk_class(chain[:-1])
        if (risk_class is not None and inherited is not None
                and RISK_CLASSES.index(risk_class) < RISK_CLASSES.index(inherited)):
            raise ScopeLoosensRiskClass(risk_class, inherited)
        inherited_rate = effective_direct_call_sample_rate(chain[:-1])
        if (sample_rate is not None and inherited_rate is not None
                and sample_rate < inherited_rate):
            raise ScopeLoosensSampleRate(float(sample_rate), float(inherited_rate))

        before = chain[-1]["direct_call_risk_class"]
        rate_before = chain[-1]["direct_call_sample_rate"]
        await conn.execute(
            "INSERT INTO direct_call_risk_classes (scope_id, risk_class, sample_rate, set_by) "
            "VALUES ($1, $2, $3, $4)",
            scope_id, risk_class, sample_rate, setter.id,
        )
        after = direct_call_risk(
            [*chain[:-1], {**dict(chain[-1]), "direct_call_risk_class": risk_class,
                           "direct_call_sample_rate": sample_rate}]
        )
        await write_audit(
            conn,
            action=ACTION_SCOPE_DIRECT_CALL_RISK_CLASS_SET,
            actor_id=setter.id,
            target=target_ref("scope", scope_id),
            payload={"from": before, "to": risk_class, "effective": after.effective,
                     "sample_rate": {"from": _number(rate_before), "to": _number(sample_rate),
                                     "effective": _number(after.sample_rate)}},
        )

    return after


def _number(rate: Decimal | None) -> float | None:
    """A share as the audit's JSON can hold it."""
    return None if rate is None else float(rate)


async def all_paths(conn) -> list:
    """Every scope with its path as text — the whole tree in one read.

    For the retention purge (CHY-17), which needs the period of every scope at
    once and derives each scope's ancestors from its path rather than asking
    for one chain per scope.

    Each row carries `gxp_mode_since` like the rows of `ancestor_chain`
    (CHY-302): a period set on one scope is judged by every scope it reaches,
    and kernel/gxp_mode.py reads the mode of all of them off these rows — the
    tree is queried in this module only (tests/test_kernel_scopes.py).
    """
    return await conn.fetch(
        "SELECT s.id, s.scope_path::text AS scope_path, g.approved_at AS gxp_mode_since "
        "FROM scope_nodes s LEFT JOIN gxp_mode_approvals g ON g.scope_id = s.id"
    )


def chains_from_paths(scope_rows) -> dict[UUID, list]:
    """Every scope's chain, root first, from rows that carry `id` and `scope_path` as text.

    A scope's ancestors are the scopes whose path is a prefix of its own, so
    the whole tree's chains come out of one read — for the questions asked
    about every scope at once: the periods of a purge (CHY-17), and which
    scopes are in GxP mode (CHY-302). The rows are handed back as they came,
    with whatever else the caller selected.
    """
    scope_rows = list(scope_rows)
    row_by_path = {row["scope_path"]: row for row in scope_rows}
    chains: dict[UUID, list] = {}
    for row in scope_rows:
        labels = row["scope_path"].split(".")
        prefixes = (".".join(labels[:depth]) for depth in range(1, len(labels) + 1))
        chains[row["id"]] = [row_by_path[prefix] for prefix in prefixes if prefix in row_by_path]
    return chains


def at_or_below(scope_rows, scope_id: UUID | None) -> set[UUID]:
    """The scope and every scope below it; with None, every scope.

    What a declaration on `scope_id` reaches: a setting applies in its scope
    and is inherited downwards, and one that belongs to no scope applies to
    the installation. An unknown scope reaches nothing.
    """
    scope_rows = list(scope_rows)
    if scope_id is None:
        return {row["id"] for row in scope_rows}
    own = next((row["scope_path"] for row in scope_rows if row["id"] == scope_id), None)
    if own is None:
        return set()
    return {row["id"] for row in scope_rows
            if row["scope_path"] == own or row["scope_path"].startswith(own + ".")}


async def every_membership(conn) -> list:
    """Every scope membership ever granted, revoked ones included (CHY-288).

    For the account review: who belonged where, in which role, granted when and
    by whom, revoked when and by whom. Each period is a row of its own since
    migration 051, so this table alone answers it; the audit log confirms it.
    The scope's name and path come along — the tree is queried here only.
    """
    return await conn.fetch(
        "SELECT m.actor_id, m.scope_id, s.name AS scope_name, s.scope_path::text AS scope_path, "
        "       m.role, m.granted_at, m.granted_by, m.revoked_at, m.revoked_by "
        "FROM scope_memberships m JOIN scope_nodes s ON s.id = m.scope_id "
        "ORDER BY m.granted_at, m.id"
    )


async def names_of(conn_or_pool, scope_ids) -> dict[UUID, str]:
    """The name of each scope, by id (CHY-286): an audit entry about a scope
    shows which one. One query for a page; unknown ids are absent."""
    wanted = sorted(set(scope_ids), key=str)
    if not wanted:
        return {}
    rows = await conn_or_pool.fetch(
        "SELECT id, name FROM scope_nodes WHERE id = ANY($1::uuid[])", wanted)
    return {row["id"]: row["name"] for row in rows}
