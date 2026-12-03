"""
api/v1/scopes.py

HTTP for the scope tree — and nothing else (ADR-030, CHY-121).

The scope tree belongs to the kernel: a scope is not content, it is *where*
content lives, and every context refers to one without owning it. This module
held eight SQL statements against `scope_nodes` and `scope_memberships` until
CHY-121; the work is in `kernel/scopes.py` now.

What is left is what exists because the protocol is HTTP: routes, status codes,
dependency injection, response models.

Since CHY-180 also the competence order of a scope: the areas that vote at a
gate and who belongs to them (kernel/review_areas.py, ADR-050). Since CHY-199
the risk class of direct model calls, which decides with the data class whether
/v1/complete answers in a scope (api/v1/_direct_calls.py). Since CHY-279 the
GxP mode of a scope: read, requested by one person, approved by another, or
the request withdrawn with a reason (kernel/gxp_mode.py). There is no route
that switches it off, because there is no switching off.

Called by:
  - clients managing the scope tree
"""
from decimal import Decimal
from functools import partial
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Query, status

from api.deps import CurrentUser, require_auth
from api.v1._direct_calls import DirectCallClassification, DirectCallRiskClassSet, classification
from api.v1._responses import CONFLICT, FORBIDDEN, NOT_FOUND
from contexts.orchestration import service as orchestration
from core.db import get_pool
from kernel import gxp_mode, retention, review_areas, scopes
from kernel.identity import resolve_actor
from kernel.schema import (
    GxpModeState,
    GxpModeWithdrawal,
    ReviewArea,
    ReviewAreaCreate,
    ReviewAreaMember,
    ReviewAreaMemberCreate,
    ScopeCreate,
    ScopeMemberCreate,
    ScopeMembership,
    ScopeNode,
)

router = APIRouter()


@router.get("", response_model=list[ScopeNode])
async def list_scopes(
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> list[ScopeNode]:
    """Every scope, ordered by path so the tree reads top-down."""
    return await scopes.list_scopes(pool)


@router.post("", response_model=ScopeNode, status_code=status.HTTP_201_CREATED,
             responses=FORBIDDEN | NOT_FOUND)
async def create_scope(
    body: ScopeCreate,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> ScopeNode:
    """Create a scope. The path is derived from the parent, never accepted."""
    return await scopes.create_scope(pool, actor, body)


@router.get("/{scope_id}/members", response_model=list[ScopeMembership],
            responses=FORBIDDEN | NOT_FOUND)
async def list_members(
    scope_id: UUID,
    include_revoked: bool = Query(
        False, description="Also the revoked memberships, each with its date and revoker. "
                           "Admin of the installation only; 403 otherwise."),
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> list[ScopeMembership]:
    """Who holds which role in this scope — the current memberships, not permissions.

    With `include_revoked=true` also who held one, with date and revoker
    (CHY-256) — for `admin` of the installation only, because that is a record
    of who had access where and when. `role` is the role in the scope; only
    `scope_admin` does anything (manages the members here and below).
    """
    return await scopes.list_members(pool, actor, scope_id, include_revoked=include_revoked)


@router.post("/{scope_id}/members", response_model=ScopeMembership,
             status_code=status.HTTP_201_CREATED, responses=FORBIDDEN | NOT_FOUND | CONFLICT)
async def add_member(
    scope_id: UUID,
    body: ScopeMemberCreate,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> ScopeMembership:
    """Grant an actor a role in this scope, or again after a revocation.

    By `admin` of the installation, or by a current member with role
    `scope_admin` in this scope or one above it. `scope_admin` in a membership
    means "manages the members of this scope and everything below it" — not
    admin of the installation, and no other right; the other five values have
    no effect yet.
    """
    return await scopes.add_member(pool, actor, scope_id, body)


@router.delete("/{scope_id}/members/{actor_id}", response_model=ScopeMembership,
               responses=FORBIDDEN | NOT_FOUND)
async def revoke_member(
    scope_id: UUID,
    actor_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> ScopeMembership:
    """End a membership, effective at once.

    By whoever may grant one here, and by anyone for their own. The row stays
    with the date and the revoker, so what the member saw under it stays
    provable; from now on the runs of the scope and the scopes below are gone
    for the person. Not a current member: 404.
    """
    return await scopes.revoke_member(pool, actor, scope_id, actor_id)


# ── direct model calls (CHY-199, ADR-050) ─────────────────────────────────────

@router.get("/{scope_id}/direct-call-risk-class", response_model=DirectCallClassification,
            responses=FORBIDDEN | NOT_FOUND)
async def get_direct_call_risk_class(
    scope_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> DirectCallClassification:
    """Whether /v1/complete answers in this scope, and what decides it."""
    # Resolved, not only authenticated: the request line of the application
    # log then names who asked (CHY-97), and the stored role follows the
    # token's groups as on every other call that knows its caller.
    await resolve_actor(pool, actor)
    return classification(await scopes.direct_call_risk_of(pool, scope_id))


@router.put("/{scope_id}/direct-call-risk-class", response_model=DirectCallClassification,
            responses=FORBIDDEN | NOT_FOUND)
async def set_direct_call_risk_class(
    scope_id: UUID,
    body: DirectCallRiskClassSet,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> DirectCallClassification:
    """Classify direct model calls in this scope. Architect and above.

    Recorded with who and when, and in the audit log. The answer says whether
    /v1/complete now answers here: that depends on the data class as well.
    With minimal goes the share of direct calls judged afterwards (CHY-269).
    """
    rate = None if body.sample_rate is None else Decimal(str(body.sample_rate))
    return classification(
        await scopes.set_direct_call_risk_class(pool, actor, scope_id, body.risk_class, rate)
    )


# ── GxP mode (CHY-279) ────────────────────────────────────────────────────────

@router.get("/{scope_id}/gxp-mode", response_model=GxpModeState, responses=NOT_FOUND)
async def get_gxp_mode(
    scope_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> GxpModeState:
    """Whether this scope is in GxP mode — itself or through a scope above — and
    whether a request is waiting for its second person."""
    # Resolved, not only authenticated, as for the risk class: the request line
    # of the application log then names who asked (CHY-97).
    await resolve_actor(pool, actor)
    return await gxp_mode.read(pool, scope_id)


@router.post("/{scope_id}/gxp-mode/request", response_model=GxpModeState,
             status_code=status.HTTP_201_CREATED, responses=FORBIDDEN | NOT_FOUND | CONFLICT)
async def request_gxp_mode(
    scope_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> GxpModeState:
    """Ask for GxP mode on this scope. Architect and above, not a technical account.

    The first of two decisions; a different person approves. Refused where the
    mode is on already or a request is open. Audited.
    """
    return await gxp_mode.request(pool, actor, scope_id)


#: What the periods have to be before a scope enters GxP mode (CHY-302). The
#: composition root's half of `before_switch`: the kernel owns the rule, the
#: orchestration context knows where workflows are active, and neither imports
#: the other (ADR-030).
_BEFORE_GXP_SWITCH = partial(retention.require_gxp_periods_before_switch,
                             active_workflow_scopes=orchestration.active_workflow_scopes)

_GXP_APPROVAL_CONFLICT = {
    409: {"description": "GxP mode is on already, the request was withdrawn — or the "
                         "switch would apply to an active workflow whose run content is "
                         "kept for the shipped default, or to a scope that keeps the run "
                         "trace for less time than the run content (CHY-302). The last two "
                         "name the scopes; set the periods there "
                         "(PUT /v1/admin/retention/{class}) and approve again."},
}


@router.post("/{scope_id}/gxp-mode/approval", response_model=GxpModeState,
             responses=FORBIDDEN | NOT_FOUND | _GXP_APPROVAL_CONFLICT)
async def approve_gxp_mode(
    scope_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> GxpModeState:
    """Approve the open request: from now on this scope and every scope below it
    are in GxP mode, for good. Architect and above, not a technical account, and
    not the person who asked. Audited.

    Refused while a workflow is active in the scope or below it whose run
    content period nobody set, or while a scope there keeps the run trace for
    less time than the content (CHY-302): the request stays open.
    """
    return await gxp_mode.approve(pool, actor, scope_id, before_switch=_BEFORE_GXP_SWITCH)


@router.post("/{scope_id}/gxp-mode/withdrawal", response_model=GxpModeState,
             responses=FORBIDDEN | NOT_FOUND | CONFLICT)
async def withdraw_gxp_mode_request(
    scope_id: UUID,
    body: GxpModeWithdrawal,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> GxpModeState:
    """Drop the open request for GxP mode, with a reason. By whoever asked, or
    by architect and above; not a technical account. A withdrawn request is
    never approved; a new one may follow. Audited, reason included — an
    administrative note, no personal data.
    """
    return await gxp_mode.withdraw(pool, actor, scope_id, body)


# ── review areas (CHY-180, ADR-050) ───────────────────────────────────────────

@router.get("/{scope_id}/review-areas", response_model=list[ReviewArea],
            responses=NOT_FOUND)
async def list_review_areas(
    scope_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> list[ReviewArea]:
    """The areas this scope defines and their members, revoked ones with the date.

    Inherited areas are listed where they are defined.
    """
    return await review_areas.list_areas(pool, actor, scope_id)


@router.post("/{scope_id}/review-areas", response_model=ReviewArea,
             status_code=status.HTTP_201_CREATED, responses=FORBIDDEN | NOT_FOUND | CONFLICT)
async def create_review_area(
    scope_id: UUID,
    body: ReviewAreaCreate,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> ReviewArea:
    """Define an area that votes at a gate, for this scope and every scope below. Admin only."""
    return await review_areas.create_area(pool, actor, scope_id, body)


@router.post("/{scope_id}/review-areas/{name}/members", response_model=ReviewAreaMember,
             status_code=status.HTTP_201_CREATED, responses=FORBIDDEN | NOT_FOUND | CONFLICT)
async def add_review_area_member(
    scope_id: UUID,
    name: str,
    body: ReviewAreaMemberCreate,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> ReviewAreaMember:
    """Add an actor to an area of this scope, or again after a revocation. Admin only."""
    return await review_areas.add_member(pool, actor, scope_id, name, body)


@router.delete("/{scope_id}/review-areas/{name}/members/{actor_id}",
               response_model=ReviewAreaMember, responses=FORBIDDEN | NOT_FOUND)
async def revoke_review_area_member(
    scope_id: UUID,
    name: str,
    actor_id: UUID,
    actor: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> ReviewAreaMember:
    """Revoke a membership, effective at once. The row stays with the date, so a
    vote cast before stays provable; a new one is refused. Admin only."""
    return await review_areas.revoke_member(pool, actor, scope_id, name, actor_id)
