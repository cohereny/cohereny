"""
kernel/audit_search.py

Searching the audit trail: by who, what, when, which object and why (CHY-286).

`kernel.audit` writes the log and keeps the two narrow readers it always had;
this module answers the questions a reviewer or an inspector brings to it
(EU GMP Annex 11 draft §12.4 and §12.5, PIC/S PI 041-1 §9.6 item 2, FDA Data
Integrity Q&A 2018 Q7):

  - filters that combine — object, kind of object, person, action, period, a
    word in the reason — instead of one filter or the other;
  - both orders, and pages that continue after an entry rather than after a
    count, so an entry written while someone pages does not shift the next
    page by one;
  - people and objects by name next to their ids, so the trail reads without a
    second lookup;
  - the whole result as CSV or JSONL, for the tool an inspector brings.

Who may ask which question is not decided here. The rule depends on who wrote
a block and who sees a run, which the repository and orchestration contexts
own; the kernel uses nobody (ADR-030 zone 3). `AuditQuery.minimum_role` states
the part that follows from the query alone, api/v1/audit.py composes the rest.

Why a module of its own and not more of kernel/audit.py:
  kernel/audit.py is the write path every writer imports, changed by every
  ticket that adds an action. A search with its SQL builder and two output
  formats is a different subject and would grow that file for every reader.

Called by:
  - api/v1/audit.py   (GET /v1/audit-log, GET /v1/audit-log/export)
  - kernel/account_report.py   (names and CSV cells, CHY-288)

Dependencies:
  - kernel.audit          (the entry model, write_audit for the export record)
  - kernel.identity, kernel.scopes, kernel.review_areas   (names, by their owners)
"""
from __future__ import annotations

import csv
import io
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from kernel import identity, review_areas, scopes
from kernel.audit import ACTION_AUDIT_LOG_EXPORTED, AuditLogEntry, write_audit
from kernel.errors import CursorUnknown

#: The payload keys under which writers put the reason a person gave. Most use
#: `reason`; a block edit carries `change_reason` (migration 016, kept by
#: cc_supersede_block). A key added by a later writer belongs here too, or the
#: search for "why" quietly skips its entries.
REASON_KEYS: tuple[str, ...] = ("reason", "change_reason")

ExportFormat = Literal["csv", "jsonl"]

#: Looks up the names of objects of one kind: (pool, ids) → {id: name}.
NameLookup = Callable[[Any, list[UUID]], Awaitable[Mapping[UUID, str]]]

#: The kinds of target whose tables the kernel owns. Contexts add theirs
#: through the `names` argument (api/v1/audit.py adds workflows).
_KERNEL_NAMES: dict[str, NameLookup] = {
    "actor": identity.display_names,
    "scope": scopes.names_of,
    "review_area": review_areas.names_of,
}


class AuditTrailEntry(AuditLogEntry):
    """An audit log entry as a reader sees it: the stored entry, and who and what it names.

    actor_name:  the display name of actor_id — the user name from the identity
                 provider, "[anonym]" for an account erased under GDPR Art. 17,
                 null where no person acted
    target_name: the name of the object target_ref points to, where it has one
                 (a person, scope, review area or workflow); null otherwise

    The names are read when the entry is read, not stored with it: they show
    what the object is called now. The ids are what the entry recorded.
    """

    actor_name: str | None = Field(
        default=None, description="Display name of actor_id at the time of reading.")
    target_name: str | None = Field(
        default=None, description="Name of the object target_ref names, where it has one.")


@dataclass(frozen=True)
class AuditQuery:
    """What a reader asks of the log. Every field narrows; none set is the whole log.

    target        one object, exactly as in target_ref (`workflow_run:<uuid>`)
    target_kind   every object of one kind (`workflow_run`)
    actor_id      what one person did
    actions       any of these actions
    since, until  created_at in [since, until)
    reason_contains   a word in the reason given (REASON_KEYS), case ignored
    newest_first  the order; the default is the one the log was always read in
    after         continue after this entry, in the order chosen
    """

    target: str | None = None
    target_kind: str | None = None
    actor_id: UUID | None = None
    actions: tuple[str, ...] = ()
    since: datetime | None = None
    until: datetime | None = None
    reason_contains: str | None = None
    newest_first: bool = True
    after: UUID | None = None

    @property
    def minimum_role(self) -> str:
        """The role the query itself asks for, before anything about the object.

        `reviewer` for the history of one object — review material. `admin` as
        soon as the query names a person, or reaches across objects: the actions
        of one person over time are a record of that person, and a search over
        the whole log returns exactly such a record for whoever it was filtered
        by (CHY-31). Narrowing by action or period does not lower the bar —
        "every gate decision this year" is still everybody's decisions.
        """
        return "admin" if self.actor_id is not None or self.target is None else "reviewer"

    def as_payload(self) -> dict[str, Any]:
        """The query as it goes into the entry recording an export.

        The reason search text is recorded as given or not, never as text: it is
        unchecked free text, the log is kept for good, and a search for a name
        would put that name there for good (DATA-PROTECTION.md §4).
        """
        return {
            "target": self.target,
            "target_kind": self.target_kind,
            "actor_id": str(self.actor_id) if self.actor_id is not None else None,
            "actions": list(self.actions),
            "since": self.since.isoformat() if self.since is not None else None,
            "until": self.until.isoformat() if self.until is not None else None,
            "reason_searched": self.reason_contains is not None,
            "newest_first": self.newest_first,
        }


def _like_pattern(text: str) -> str:
    """`text` as a substring pattern for ILIKE, its own % and _ taken literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _conditions(query: AuditQuery, position: tuple[datetime, UUID] | None) -> tuple[list[str], list]:
    """The WHERE clauses for `query` and their parameters, numbered from $1."""
    clauses: list[str] = []
    params: list = []

    def bind(value) -> str:
        params.append(value)
        return f"${len(params)}"

    if query.target is not None:
        clauses.append(f"target_ref = {bind(query.target)}")
    if query.target_kind is not None:
        clauses.append(f"starts_with(target_ref, {bind(query.target_kind + ':')})")
    if query.actor_id is not None:
        clauses.append(f"actor_id = {bind(query.actor_id)}")
    if query.actions:
        clauses.append(f"action = ANY({bind(list(query.actions))}::text[])")
    if query.since is not None:
        clauses.append(f"created_at >= {bind(query.since)}")
    if query.until is not None:
        clauses.append(f"created_at < {bind(query.until)}")
    if query.reason_contains is not None:
        pattern = bind(_like_pattern(query.reason_contains))
        clauses.append("(" + " OR ".join(
            f"payload->>'{key}' ILIKE {pattern}" for key in REASON_KEYS) + ")")
    if position is not None:
        # Row comparison: strictly past the entry in the order chosen, its
        # timestamp first and its id for entries that share one.
        created_at, entry_id = position
        operator = "<" if query.newest_first else ">"
        clauses.append(
            f"(created_at, id) {operator} ({bind(created_at)}::timestamptz, {bind(entry_id)}::uuid)")
    return clauses, params


async def check_after(pool, after: UUID | None) -> None:
    """Refuse an `after` that names no entry (`CursorUnknown`), on its own.

    For the export (api/v1/audit.py): a stream has sent its 200 before the
    first page is read, so a cursor refused inside it would break the download
    instead of answering 422 — and the export would already be recorded. The
    contract fuzz found it on 02.12.2026 (CHY-286).
    """
    if after is not None:
        await _position(pool, after)


async def _position(pool, entry_id: UUID) -> tuple[datetime, UUID]:
    created_at = await pool.fetchval("SELECT created_at FROM audit_log WHERE id = $1", entry_id)
    if created_at is None:
        raise CursorUnknown.audit_entry()
    return created_at, entry_id


def _target_parts(target: str | None) -> tuple[str, UUID] | None:
    """(`kind`, id) of a target that names an object by UUID; None otherwise."""
    if target is None:
        return None
    kind, _, raw = target.partition(":")
    try:
        return kind, UUID(raw)
    except ValueError:
        return None


async def with_names(pool, rows,
                     extra: Mapping[str, NameLookup] | None = None) -> list[AuditTrailEntry]:
    """The rows as entries, with the names of their actors and targets.

    Public for the account report (CHY-288), whose changes are audit entries
    read the same way.

    One lookup per kind for the whole page. The actor of an entry and an
    `actor:` target share the lookup, so a page about people asks once.
    """
    lookups = {**_KERNEL_NAMES, **(extra or {})}
    wanted: dict[str, set[UUID]] = {"actor": set()}
    for row in rows:
        if row["actor_id"] is not None:
            wanted["actor"].add(row["actor_id"])
        parts = _target_parts(row["target_ref"])
        if parts is not None and parts[0] in lookups:
            wanted.setdefault(parts[0], set()).add(parts[1])
    names = {kind: await lookups[kind](pool, sorted(ids, key=str))
             for kind, ids in wanted.items() if ids}

    entries = []
    for row in rows:
        parts = _target_parts(row["target_ref"])
        target_name = names.get(parts[0], {}).get(parts[1]) if parts is not None else None
        actor_name = names.get("actor", {}).get(row["actor_id"])
        entries.append(AuditTrailEntry(**dict(row), actor_name=actor_name, target_name=target_name))
    return entries


async def search(pool, query: AuditQuery, *, limit: int = 100, offset: int = 0,
                 names: Mapping[str, NameLookup] | None = None) -> list[AuditTrailEntry]:
    """One page of the entries `query` asks for, in its order, with names.

    The order is created_at and then id, in the same direction: entries can
    share a timestamp — all of one transaction did before migration 026 — and
    without the second key their order varies between calls and a page
    boundary splits them differently each time.

    The WHERE clause is assembled, which S608 counts. Every value is a bound
    parameter; what the f-strings put in are placeholder numbers, column names
    and a sort direction written in this module.
    """
    position = await _position(pool, query.after) if query.after is not None else None
    clauses, params = _conditions(query, position)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    direction = "DESC" if query.newest_first else "ASC"
    rows = await pool.fetch(
        "SELECT id, actor_id, actor_role, action, target_ref, payload, created_at "
        f"FROM audit_log {where}"
        f"ORDER BY created_at {direction}, id {direction} "
        f"LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}",
        *params, limit, offset,
    )
    return await with_names(pool, rows, names)


async def every_entry(pool, query: AuditQuery, *, names: Mapping[str, NameLookup] | None = None,
                      page_size: int = 500) -> AsyncIterator[AuditTrailEntry]:
    """Every entry `query` asks for, page by page, for an export.

    Paged by key rather than held open as one cursor: an export of a long log
    then holds no transaction and no connection between pages, and it ends
    where the log ended when its last page was read.
    """
    current = query
    while True:
        page = await search(pool, current, limit=page_size, names=names)
        for entry in page:
            yield entry
        if len(page) < page_size:
            return
        current = replace(current, after=page[-1].id)


async def record_export(pool, actor_id: UUID, query: AuditQuery, export_format: ExportFormat) -> UUID:
    """Write the entry saying who exported which part of the trail, in which format.

    Before the first line is sent, in its own transaction: the copy leaves the
    installation as it streams, and an entry written afterwards would be missing
    exactly when the export broke off halfway. With a target the entry is part
    of that object's history, so whoever reads the history sees who took it.

    Reading a page is not recorded. Every look a reviewer takes at a history
    would become an entry, and the log would soon record its readers more than
    its changes. An export is different: it is a copy that leaves, complete.
    Whether a page filtered by person should be recorded too is open (CHY-286).
    """
    async with pool.acquire() as conn, conn.transaction():
        return await write_audit(
            conn,
            action=ACTION_AUDIT_LOG_EXPORTED,
            actor_id=actor_id,
            target=query.target,
            payload={"format": export_format, "query": query.as_payload()},
        )


# ── the two export formats ────────────────────────────────────────────────────

CSV_COLUMNS: tuple[str, ...] = (
    "created_at", "id", "action", "actor_id", "actor_name", "actor_role",
    "target_ref", "target_name", "payload",
)

#: What a spreadsheet reads as the start of a formula (OWASP, CSV injection).
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def neutralise_cell(value: str) -> str:
    """`value`, made inert for a spreadsheet: a leading formula character gets a `'`.

    A user name comes from the identity provider and a reason from whoever typed
    it; `=HYPERLINK(…)` in either would run as a formula on the inspector's
    machine the moment the export is opened. The apostrophe is what a
    spreadsheet itself puts in front of text that only looks like a formula.
    """
    return f"'{value}" if value.startswith(_FORMULA_START) else value


def csv_cell(value: Any) -> str:
    """One value as a CSV cell: empty for None, ISO for a time, JSON for a dict,
    every text neutralised. Shared with the account report (CHY-288)."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return neutralise_cell(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return neutralise_cell(str(value))


def csv_line(cells) -> str:
    """Cells as one CSV record, CRLF-terminated as RFC 4180 has it."""
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerow(cells)
    return buffer.getvalue()


def csv_header() -> str:
    return csv_line(CSV_COLUMNS)


def csv_row(entry: AuditTrailEntry) -> str:
    """One entry as one CSV record, every text cell neutralised."""
    values = entry.model_dump()
    return csv_line(csv_cell(values[column]) for column in CSV_COLUMNS)


def jsonl_row(entry: AuditTrailEntry) -> str:
    """One entry as one JSON line: the shape GET /v1/audit-log returns."""
    return entry.model_dump_json() + "\n"
