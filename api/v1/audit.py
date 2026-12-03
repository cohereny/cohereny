"""
api/v1/audit.py

Read access to the append-only audit log (CHY-31), searchable since CHY-286.

GET /v1/audit-log          one page, filters combined
GET /v1/audit-log/export   everything the filters match, as CSV or JSONL

Filters, any combination (kernel/audit_search.py):
  target=block:{uuid}      history of one object
  target_kind=workflow_run every object of one kind
  actor_id={uuid}          what one person did
  action=…                 one or more actions
  since, until             a period, [since, until)
  reason_contains=…        a word in the reason given
  order, after             newest or oldest first; continue after an entry

Who may ask:
  the history of one object       reviewer or above — and only if the caller
                                  sees the object; a block's author reads
                                  their block's history whatever their role
  anything naming a person        admin
  anything across objects         admin

Why the filter decides the required role:
  The history of a context block is review material — a reviewer needs to see
  who changed what before approving it. The complete set of actions by one named
  person is something else: a record of an individual's behaviour over time, and
  handing that to every reviewer would turn an audit trail into surveillance.
  Same table, different question, different bar. Combined filters (CHY-286) do
  not change that: an object and a person together is still a person, and a
  search across objects by action or period still returns everybody's actions.

Whose history it is matters as well (CHY-303). A run, a pilot run and a drawn
direct call are visible only to some — row security since CHY-92 and CHY-269 —
and their history goes to the same people. Before, a reviewer from another scope
read from the log who started a run, who decided at its gate and who put its
placeholders back, while the run itself answered "not found".

Writes go through kernel.audit, never through this module — with one entry of
its own: an export is recorded before it starts (audit_log.exported). The table
is physically append-only since migration 011.

Called by:
  - Reviewers inspecting an entity before approval
  - Administrators answering an audit or a GDPR Art. 15 request
  - Inspectors taking the trail into their own tool (export)

Dependencies:
  - api.deps      (require_auth, CurrentUser)
  - core.db       (get_pool)
  - kernel.access   (require)
  - kernel.audit_search (AuditQuery, search, every_entry, record_export)
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints

from api.deps import CurrentUser, require_auth
from api.v1._responses import FORBIDDEN, NOT_FOUND
from kernel.access import ResolvedActor, require
from kernel.identity import resolve_actor
from contexts.orchestration import service as orchestration
from contexts.pilots import service as pilots
from contexts.repository import service as repository
from core.db import get_pool
from kernel import audit_search
from kernel.audit_search import AuditQuery, AuditTrailEntry, ExportFormat
from kernel.schema import PG_INT_MAX

router = APIRouter()


async def _is_author(pool: asyncpg.Pool, target: str, actor_id) -> bool:
    """Did this actor write any version of the block `target` refers to?

    Any version, not just the current one: the entry a rejected author needs to
    read is attached to the version that was rejected, which a later edit may
    already have superseded.
    """
    try:
        block_id = UUID(target.split(":", 1)[1])
    except (IndexError, ValueError):
        return False
    # Through the repository context since CHY-105: this module owns
    # audit_log, not context_blocks, and asking the owner is the difference
    # between reading a table and knowing its schema.
    return await repository.is_author(pool, block_id, actor_id)

# Kinds of target whose object row security keeps from some callers, each asked
# through the context that owns the rule rather than by reading its table here.
_VISIBLE_TO = {
    "workflow_run": orchestration.run_visible,
    "pilot_run": pilots.run_visible,
    "direct_call_sample": orchestration.direct_sample_visible,
}

# Names of targets whose tables a context owns (CHY-286); the kernel names its
# own (actors, scopes, review areas) and cannot ask a context.
_NAMES = {"workflow": orchestration.workflow_names}


async def _visible(pool: asyncpg.Pool, target: str, actor_id) -> bool:
    """Whether the object `target` names is visible to this actor.

    True for kinds without row security (blocks, workflows, scopes, actors):
    their history follows the role alone. An id that does not parse names
    nothing anyone can see.
    """
    kind, _, raw = target.partition(":")
    check = _VISIBLE_TO.get(kind)
    if check is None:
        return True
    try:
        entity_id = UUID(raw)
    except ValueError:
        return False
    return await check(pool, actor_id, entity_id)


# A page bound exists so a single request cannot pull the entire log into memory.
# 100 is the default rather than the maximum: the common case is "the last few
# things that happened to this block".
_DEFAULT_LIMIT = 100
_MAX_LIMIT = 1000

#: An action as kernel/audit.py names them, `entity.past_participle`. The form
#: only, not the list of constants: entries keep the actions they were written
#: with, also ones no code writes any more, and a search for those must work.
_ACTION = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z_]*\.[a-z][a-z_]*$", max_length=80)]


class AuditSearchParams(BaseModel):
    """The filters of both routes, as query parameters (CHY-286)."""

    target: str | None = Field(
        default=None, max_length=200,
        description=(
            "One object, e.g. 'block:0f2c…'. Reviewer or above. A run, pilot run "
            "or drawn direct call only if the caller sees it; otherwise 404."
        ),
    )
    target_kind: str | None = Field(
        default=None, pattern=r"^[a-z][a-z_]{0,39}$",
        description="Every object of one kind, e.g. 'workflow_run'. Admin only.",
    )
    actor_id: UUID | None = Field(default=None, description="Actions by one person. Admin only.")
    action: list[_ACTION] = Field(
        default=[], max_length=20,
        description="One or more actions, e.g. 'workflow.run_oversight_decided'; any of them matches.",
    )
    since: AwareDatetime | None = Field(
        default=None, description="Entries written at or after this instant (with time zone).")
    until: AwareDatetime | None = Field(
        default=None, description="Entries written before this instant (with time zone).")
    reason_contains: str | None = Field(
        default=None, min_length=2, max_length=200,
        description="A word in the reason given, case ignored. An export records that "
                    "this was set, never the text.",
    )
    order: Literal["newest_first", "oldest_first"] = "newest_first"
    after: UUID | None = Field(
        default=None,
        description="Continue after this entry: the id of the last entry of the previous "
                    "page. Stable while new entries arrive, unlike offset.",
    )


def _audit_query(params: Annotated[AuditSearchParams, Query()]) -> AuditQuery:
    """The filters of both routes, read once. Contradictions are refused here
    rather than answered with an empty result that looks like "nothing there"."""
    if params.target is not None and params.target_kind is not None:
        raise HTTPException(
            status_code=422,
            detail="Use target or target_kind, not both: target names one object already.")
    if params.since is not None and params.until is not None and params.since >= params.until:
        raise HTTPException(status_code=422, detail="since must lie before until.")
    return AuditQuery(
        target=params.target, target_kind=params.target_kind, actor_id=params.actor_id,
        actions=tuple(params.action), since=params.since, until=params.until,
        reason_contains=params.reason_contains,
        newest_first=params.order == "newest_first", after=params.after,
    )


async def _authorised(pool: asyncpg.Pool, caller: CurrentUser, query: AuditQuery) -> ResolvedActor:
    """The caller, if they may ask `query`; otherwise 403, or 404 for a hidden object.

    Resolved before the log is touched, so an under-privileged caller cannot
    learn from timing whether an entity has entries at all.

    One exception, for blocks: their author may read their own block's entries
    whatever their role. Otherwise a contributor whose block was rejected gets a
    403 when they try to find out why — and the reason lives only in the audit
    payload, so that would make the review unanswerable (CHY-32). The exception
    covers the block's history, not a person filter on it.
    """
    actor = await resolve_actor(pool, caller)
    target = query.target
    if (query.minimum_role == "reviewer" and target is not None
            and target.startswith("block:")):
        if not actor.has_at_least("reviewer") and not await _is_author(pool, target, actor.id):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Role 'reviewer' or higher required, or authorship of this block."
                ),
            )
    else:
        require(actor, query.minimum_role)
    if target is not None and not await _visible(pool, target, actor.id):
        # The answer the run's own route gives: as if there were no such run.
        raise HTTPException(status_code=404, detail="No such entity.")
    return actor


@router.get("/audit-log", response_model=list[AuditTrailEntry],
            responses={**FORBIDDEN, **NOT_FOUND})
async def list_audit_log(
    query: AuditQuery = Depends(_audit_query),
    limit: int = Query(default=_DEFAULT_LIMIT, ge=1, le=_MAX_LIMIT),
    offset: int = Query(default=0, ge=0, le=PG_INT_MAX),
    caller: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> list[AuditTrailEntry]:
    """One page, newest first unless asked otherwise, people and objects named.

    Sorted by created_at, with id as the tie-breaker: two entries written in one
    transaction can share a timestamp, and without a second sort key their
    relative order varies between calls — which makes paging skip or repeat
    rows. Page with `after` (the id of the last entry seen); `offset` stays for
    callers that used it before CHY-286, and the two are not combined.
    """
    if query.after is not None and offset:
        raise HTTPException(
            status_code=422,
            detail="Use after or offset, not both: after already says where the page starts.")
    await _authorised(pool, caller, query)
    return await audit_search.search(pool, query, limit=limit, offset=offset, names=_NAMES)


_MEDIA_TYPES: dict[str, str] = {"csv": "text/csv", "jsonl": "application/x-ndjson"}


@router.get(
    "/audit-log/export",
    # Declared as CSV or JSON lines, not as JSON (compare the SSE route in
    # api/v1/pilots.py): a generated client would otherwise parse the body as one
    # JSON document and fail on a working export.
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {media: {"schema": {"type": "string"}} for media in _MEDIA_TYPES.values()},
            "description": "Every matching entry. CSV: a header line, then one record per "
                           "entry, cells that a spreadsheet would run as a formula prefixed "
                           "with ' . JSONL: one entry per line, as GET /v1/audit-log.",
        },
        **FORBIDDEN, **NOT_FOUND,
    },
)
async def export_audit_log(
    export_format: ExportFormat = Query(..., alias="format", description="csv or jsonl."),
    query: AuditQuery = Depends(_audit_query),
    caller: CurrentUser = Depends(require_auth),
    pool: asyncpg.Pool = Depends(get_pool),
) -> StreamingResponse:
    """Everything the filters match, in one response, for the tool an inspector brings.

    The same filters and the same bar as a page (EU-109: search, sort, or export
    into a suitable tool). Unpaged on purpose — a copy assembled page by page
    is a copy nobody can show is complete. Streamed, so the size of the log is
    not the size of the server's memory.

    Recorded before the first line goes out, as `audit_log.exported`: who, which
    filters, which format.
    """
    actor = await _authorised(pool, caller, query)
    # Before anything is recorded or sent: inside the stream a refused cursor
    # would come after the 200 and break the download, and the record would
    # name an export that never went out (CHY-286, contract fuzz 02.12.2026).
    await audit_search.check_after(pool, query.after)
    await audit_search.record_export(pool, actor.id, query, export_format)

    async def lines() -> AsyncIterator[str]:
        if export_format == "csv":
            yield audit_search.csv_header()
        render = audit_search.csv_row if export_format == "csv" else audit_search.jsonl_row
        async for entry in audit_search.every_entry(pool, query, names=_NAMES):
            yield render(entry)

    return StreamingResponse(
        lines(),
        media_type=_MEDIA_TYPES[export_format],
        headers={"Content-Disposition": f'attachment; filename="audit-log.{export_format}"'},
    )
