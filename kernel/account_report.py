"""
kernel/account_report.py

The account review: every account with its role, whether it is a technical
account, its memberships with their periods, and the changes to all of it
(CHY-288).

What the review asks for:
  - a list of the users with access, each with a unique identifier and roles,
    for the periodic review (PIC/S PI 041-1 §9.5 item 1; EU GMP Annex 11 draft
    §11.11)
  - users, roles and rights with their history, so the customer can keep and
    check the list of who is authorised (FDA Data Integrity Q&A 2018, Q4)

Put together from the kernel's own tables, each read by its owner:

  accounts            kernel.identity.accounts
  scope memberships   kernel.scopes.every_membership — each period a row of
                      its own since migration 051, revoked ones included
  review areas        kernel.review_areas.every_membership — one row per
                      person and area, made current again on a new grant
  changes             the audit log, read here: entries about an account
                      (`actor:<id>`), and entries about a membership, which
                      name the scope as target and the person in `member_id`

What "access" means here, and where it ends:
  The identity provider decides who can sign in. Cohereny knows an account's
  role and technical-account flag from its last request (kernel/identity.py);
  an account removed at the IdP stays here with the role it had until somebody
  erases it. The report says what Cohereny would grant on that account's next
  request. Whether the person can still make one is the IdP's answer, and
  reconciling the two lists is the customer's part (SECURITY.md, shared
  responsibility). Two dates help find accounts nobody has used, and neither
  is the last sign-in at the identity provider:
    last_seen_at     the account's last request to Cohereny, reading
                     included, to within an hour (actors.last_seen_at,
                     migration 056); null after an erasure
    last_action_at   the newest audit entry the account wrote; reading leaves
                     none, so an account that only reads has an old one or none

One snapshot:
  Read in one REPEATABLE READ, read-only transaction. A grant committed between
  two reads would otherwise show up as a membership without its entry, or an
  entry without its membership — a report that contradicts itself is one an
  inspector cannot rely on in either part.

Recorded on every retrieval (`account_report.exported`):
  The report is always complete and unpaged, so every retrieval is a copy of
  who had which access, for every account at once. Unlike a page of the audit
  trail, there is no small look at it that could be left unrecorded.

`admin` only, and never a technical account: the review is a person's task.

Called by:
  - api/v1/admin.py   (GET /v1/admin/accounts)

Dependencies:
  - kernel.identity, kernel.scopes, kernel.review_areas   (their tables)
  - kernel.audit, kernel.audit_search   (the record, names, CSV cells)
"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from kernel import identity, review_areas, scopes
from kernel.access import require
from kernel.audit import (
    ACTION_ACCOUNT_REPORT_EXPORTED,
    ACTION_ACTOR_ANONYMIZED,
    ACTION_ACTOR_PROVISIONED,
    ACTION_ACTOR_ROLE_CHANGED,
    ACTION_ACTOR_SERVICE_ACCOUNT_CHANGED,
    ACTION_REVIEW_AREA_MEMBER_ADDED,
    ACTION_REVIEW_AREA_MEMBER_REVOKED,
    ACTION_SCOPE_MEMBER_ADDED,
    ACTION_SCOPE_MEMBER_REVOKED,
    target_ref,
    write_audit,
)
from kernel.audit_search import AuditTrailEntry, csv_cell, csv_line, with_names
from kernel.errors import ServiceAccountMayNotReviewAccounts
from kernel.identity import Caller, resolve_actor
from kernel.roles import MembershipRole
from kernel.schema import ActorRole

ReportFormat = Literal["json", "csv"]

#: Entries whose target is the account itself (`actor:<id>`). Every action
#: named ACTION_ACTOR_* in kernel/audit.py belongs here, or a change to an
#: account goes missing from its history without anyone noticing;
#: tests/test_account_report.py holds the two together.
ACCOUNT_ACTIONS: tuple[str, ...] = (
    ACTION_ACTOR_PROVISIONED,
    ACTION_ACTOR_ROLE_CHANGED,
    ACTION_ACTOR_SERVICE_ACCOUNT_CHANGED,
    ACTION_ACTOR_ANONYMIZED,
)

#: Entries about a membership. Their target is the scope; the person is in
#: `payload.member_id`. Every *_MEMBER_* action of kernel/audit.py belongs here,
#: held by the same test.
MEMBERSHIP_ACTIONS: tuple[str, ...] = (
    ACTION_SCOPE_MEMBER_ADDED,
    ACTION_SCOPE_MEMBER_REVOKED,
    ACTION_REVIEW_AREA_MEMBER_ADDED,
    ACTION_REVIEW_AREA_MEMBER_REVOKED,
)


# ── the report ────────────────────────────────────────────────────────────────

class ScopeMembershipPeriod(BaseModel):
    """One period of the account in a scope: granted, and revoked or still current."""

    scope_id: UUID
    scope_name: str
    scope_path: str
    role: MembershipRole = Field(
        description="The role in the scope. `scope_admin` manages the scope's members and "
                    "those below; the others are recorded and grant nothing beyond the "
                    "membership itself, which shows the runs of the scope and those below.")
    granted_at: datetime
    granted_by: UUID | None = None
    granted_by_name: str | None = None
    revoked_at: datetime | None = None
    revoked_by: UUID | None = None
    revoked_by_name: str | None = None
    is_current: bool


class ReviewAreaMembership(BaseModel):
    """The account in a review area, which votes at gates that name it.

    One row per person and area: granted again, the row is current again with
    the new date, and the earlier period is in `changes`.
    """

    area_id: UUID
    area_name: str
    scope_id: UUID
    scope_name: str | None = None
    granted_at: datetime
    granted_by: UUID | None = None
    granted_by_name: str | None = None
    revoked_at: datetime | None = None
    revoked_by: UUID | None = None
    revoked_by_name: str | None = None
    is_current: bool


class AccountReportEntry(BaseModel):
    """One account, its rights, and how they came about."""

    actor_id: UUID = Field(description="The account's unique id in Cohereny.")
    name: str | None = Field(
        description="The user name from the identity provider's first sign-in. Null for an "
                    "account erased under GDPR Art. 17: its name is gone.")
    role: ActorRole = Field(
        description="The installation role, as the identity provider's groups gave it on the "
                    "account's last request. The provider decides whether a next request "
                    "can happen.")
    is_service_account: bool = Field(
        description="A technical account (group chy-service-accounts): never counted as a "
                    "person, never decides at a gate or approves.")
    is_anonymized: bool
    created_at: datetime
    anonymized_at: datetime | None = None
    last_action_at: datetime | None = Field(
        default=None,
        description="The newest audit entry this account wrote. Not the last sign-in: "
                    "reading leaves no entry.")
    last_seen_at: datetime | None = Field(
        default=None,
        description="The account's last request to Cohereny, reading included, to within "
                    "an hour. Not the last sign-in at the identity provider, which keeps its "
                    "own. Null if the account has made no request since this was recorded, "
                    "and for an erased account.")
    scope_memberships: list[ScopeMembershipPeriod] = []
    review_areas: list[ReviewAreaMembership] = []
    changes: list[AuditTrailEntry] = Field(
        default=[],
        description="Every audit entry about this account or one of its memberships, oldest "
                    "first: provisioned, role and technical-account flag changed, erased, "
                    "added to and revoked from scopes and review areas — with who did it.")


class AccountReport(BaseModel):
    """Every account Cohereny knows, for the periodic review of access (CHY-288)."""

    generated_at: datetime = Field(description="The moment the report reads, one snapshot.")
    changes_since: datetime | None = Field(
        default=None,
        description="Changes are listed from this instant on; null for all of them. "
                    "Accounts and memberships are always listed in full.")
    accounts: list[AccountReportEntry]


# ── reading ───────────────────────────────────────────────────────────────────

def account_of(entry: AuditTrailEntry) -> UUID | None:
    """The account an audit entry is a change to, or None.

    An entry about an account names it as its target; an entry about a
    membership names the scope and carries the person in `member_id`. A
    `member_id` that is not an id makes the entry nobody's rather than an error:
    the log is kept for good, and one malformed entry must not stop the review.
    """
    kind, _, raw = (entry.target_ref or "").partition(":")
    if entry.action in ACCOUNT_ACTIONS and kind == "actor":
        candidate = raw
    elif entry.action in MEMBERSHIP_ACTIONS:
        candidate = entry.payload.get("member_id")
    else:
        return None
    try:
        return UUID(str(candidate))
    except ValueError:
        return None


async def _changes(conn, targets: list[str], since: datetime | None) -> list[AuditTrailEntry]:
    """The entries about these accounts and scopes with an account's action, oldest first.

    By target, so the index on (target_ref, created_at) of migration 011 finds
    them instead of a scan over the whole log, which grows with every direct
    call. The membership entries are found through their scope and then
    assigned by `member_id` (account_of).
    """
    rows = await conn.fetch(
        "SELECT id, actor_id, actor_role, action, target_ref, payload, created_at "
        "FROM audit_log "
        "WHERE target_ref = ANY($1::text[]) AND action = ANY($2::text[]) "
        "AND ($3::timestamptz IS NULL OR created_at >= $3) "
        "ORDER BY created_at, id",
        targets, [*ACCOUNT_ACTIONS, *MEMBERSHIP_ACTIONS], since,
    )
    return await with_names(conn, rows)


async def _last_actions(conn, actor_ids: list[UUID]) -> dict[UUID, datetime]:
    """The newest entry each account wrote, one index lookup per account
    (idx_audit_log_actor, migration 011) rather than a pass over the log."""
    rows = await conn.fetch(
        "SELECT a.id AS actor_id, "
        "       (SELECT l.created_at FROM audit_log l WHERE l.actor_id = a.id "
        "        ORDER BY l.created_at DESC LIMIT 1) AS last_action_at "
        "FROM unnest($1::uuid[]) AS a(id)",
        actor_ids,
    )
    return {row["actor_id"]: row["last_action_at"] for row in rows
            if row["last_action_at"] is not None}


def _scope_period(row, names: dict[UUID, str]) -> ScopeMembershipPeriod:
    return ScopeMembershipPeriod(
        scope_id=row["scope_id"], scope_name=row["scope_name"], scope_path=row["scope_path"],
        role=row["role"], granted_at=row["granted_at"], granted_by=row["granted_by"],
        granted_by_name=names.get(row["granted_by"]), revoked_at=row["revoked_at"],
        revoked_by=row["revoked_by"], revoked_by_name=names.get(row["revoked_by"]),
        is_current=row["revoked_at"] is None,
    )


def _area_membership(row, names: dict[UUID, str],
                     scope_names: dict[UUID, str]) -> ReviewAreaMembership:
    return ReviewAreaMembership(
        area_id=row["area_id"], area_name=row["area_name"], scope_id=row["scope_id"],
        scope_name=scope_names.get(row["scope_id"]), granted_at=row["granted_at"],
        granted_by=row["granted_by"], granted_by_name=names.get(row["granted_by"]),
        revoked_at=row["revoked_at"], revoked_by=row["revoked_by"],
        revoked_by_name=names.get(row["revoked_by"]), is_current=row["revoked_at"] is None,
    )


def assemble(account_rows, scope_rows, area_rows, changes: list[AuditTrailEntry], *,
             names: dict[UUID, str], scope_names: dict[UUID, str],
             last_actions: dict[UUID, datetime]) -> list[AccountReportEntry]:
    """Each account with its memberships and changes. Pure, so the rules hold without a database.

    An erased account is listed — it still holds a role, its memberships and
    its history are evidence of who had access — but without a name.
    """
    by_account: dict[UUID, AccountReportEntry] = {}
    for row in account_rows:
        by_account[row["id"]] = AccountReportEntry(
            actor_id=row["id"],
            name=None if row["is_anonymized"] else row["display_name"],
            role=row["role"], is_service_account=row["is_service_account"],
            is_anonymized=row["is_anonymized"], created_at=row["created_at"],
            anonymized_at=row["anonymized_at"], last_action_at=last_actions.get(row["id"]),
            last_seen_at=row["last_seen_at"],
        )
    for row in scope_rows:
        if (account := by_account.get(row["actor_id"])) is not None:
            account.scope_memberships.append(_scope_period(row, names))
    for row in area_rows:
        if (account := by_account.get(row["actor_id"])) is not None:
            account.review_areas.append(_area_membership(row, names, scope_names))
    for entry in changes:
        if (account := by_account.get(account_of(entry))) is not None:
            account.changes.append(entry)
    return list(by_account.values())


async def _read(pool, changes_since: datetime | None) -> AccountReport:
    """The report, read in one snapshot."""
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read",
                                                         readonly=True):
        generated_at = await conn.fetchval("SELECT now()")
        account_rows = await identity.accounts(conn)
        scope_rows = await scopes.every_membership(conn)
        area_rows = await review_areas.every_membership(conn)
        actor_ids = [row["id"] for row in account_rows]
        scope_ids = [row["id"] for row in await scopes.all_paths(conn)]
        targets = ([target_ref("actor", actor_id) for actor_id in actor_ids]
                   + [target_ref("scope", scope_id) for scope_id in scope_ids])
        changes = await _changes(conn, targets, changes_since)
        people = {row[key] for row in [*scope_rows, *area_rows]
                  for key in ("granted_by", "revoked_by")}
        names = await identity.display_names(conn, people)
        scope_names = await scopes.names_of(conn, {row["scope_id"] for row in area_rows})
        last_actions = await _last_actions(conn, actor_ids)
    accounts = assemble(account_rows, scope_rows, area_rows, changes, names=names,
                        scope_names=scope_names, last_actions=last_actions)
    return AccountReport(generated_at=generated_at, changes_since=changes_since,
                         accounts=accounts)


async def _record(pool, reader_id: UUID, report: AccountReport,
                  report_format: ReportFormat) -> None:
    """The entry saying who took the report, in which format, of how many accounts.

    In its own transaction, after the report was read and before any of it is
    returned: if the entry cannot be written, the report does not go out. No
    target — the report is about every account, and an entry in each account's
    history would bury its changes under its readers.
    """
    async with pool.acquire() as conn, conn.transaction():
        await write_audit(
            conn,
            action=ACTION_ACCOUNT_REPORT_EXPORTED,
            actor_id=reader_id,
            payload={
                "format": report_format,
                "changes_since": (report.changes_since.isoformat()
                                  if report.changes_since is not None else None),
                "accounts": len(report.accounts),
            },
        )


async def report(pool, caller: Caller, *, changes_since: datetime | None = None,
                 report_format: ReportFormat = "json") -> AccountReport:
    """The account report, for `admin` — a person, not a technical account.

    Checked before anything is read: a caller who may not have the report
    learns nothing from it, not even how long it takes. Recorded before it is
    returned (`_record`).
    """
    reader = await resolve_actor(pool, caller)
    require(reader, "admin")
    if reader.is_service_account:
        raise ServiceAccountMayNotReviewAccounts
    built = await _read(pool, changes_since)
    await _record(pool, reader.id, built, report_format)
    return built


# ── CSV ───────────────────────────────────────────────────────────────────────

#: One file, one record per line, the kind of record in the first column. The
#: account's id, name, role and flags stand on every line, so a line filtered
#: out of its neighbours in a spreadsheet still says whose it is.
CSV_COLUMNS: tuple[str, ...] = (
    "record", "actor_id", "name", "role", "is_service_account", "is_anonymized",
    # record = account
    "created_at", "anonymized_at", "last_action_at", "last_seen_at",
    # record = scope_membership, review_area_membership
    "scope_id", "scope_name", "scope_path", "review_area", "membership_role",
    "granted_at", "granted_by", "granted_by_name", "revoked_at", "revoked_by", "revoked_by_name",
    "is_current",
    # record = change
    "change_at", "change_action", "changed_by", "changed_by_name", "changed_by_role",
    "change_payload",
)


def _csv_records(account: AccountReportEntry) -> Iterator[dict]:
    who = {"actor_id": account.actor_id, "name": account.name, "role": account.role,
           "is_service_account": account.is_service_account,
           "is_anonymized": account.is_anonymized}
    yield {**who, "record": "account", "created_at": account.created_at,
           "anonymized_at": account.anonymized_at, "last_action_at": account.last_action_at,
           "last_seen_at": account.last_seen_at}
    for period in account.scope_memberships:
        yield {**who, "record": "scope_membership", **period.model_dump(exclude={"role"}),
               "membership_role": period.role}
    for area in account.review_areas:
        yield {**who, "record": "review_area_membership",
               **area.model_dump(exclude={"area_id", "area_name"}), "review_area": area.area_name}
    for change in account.changes:
        yield {**who, "record": "change", "change_at": change.created_at,
               "change_action": change.action, "changed_by": change.actor_id,
               "changed_by_name": change.actor_name, "changed_by_role": change.actor_role,
               "change_payload": change.payload}


def csv_lines(built: AccountReport) -> Iterator[str]:
    """The report as CSV: a header, then every account followed by its records.

    Every text cell is neutralised as in the audit export (a name comes from
    the identity provider, `=HYPERLINK(…)` included).
    """
    yield csv_line(CSV_COLUMNS)
    for account in built.accounts:
        for record in _csv_records(account):
            yield csv_line(csv_cell(record.get(column)) for column in CSV_COLUMNS)
