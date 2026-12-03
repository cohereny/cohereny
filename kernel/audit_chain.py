"""
kernel/audit_chain.py

The hash chain over the audit log: the form of a link, the head, and the check
that recomputes every link (CHY-290, migration 055).

What the chain shows. Migration 055 gives every audit entry a link: its
position, the hash of the link before, and its own hash over both. Whoever
switches the log's triggers off — the owner of the table or a superuser — and
changes, removes or slips in an entry breaks the chain at that place, and
`verify_chain` names the place.

What it cannot show on its own. The same person can recompute every link after
the change, and the chain agrees with itself again. Only a head kept outside
the database shows that (E2, decided 11.11.2026): `cc verify` reports the head
as `seq:hash`, and a later run with that anchor fails if anything up to it is
different. An anchor is compared with the hash stored at its position — the
stored one, because every link up to it has just been recomputed from the rows,
and a stored hash that passed its own check is the hash the rows give.

Why the check recomputes in Python rather than calling cc_audit_chain_link.
Whoever can rewrite the log can replace a function in the database too, and a
function that hands back the old hashes for changed rows would pass every check
that asks it. Here the hash comes from the column values alone. The payload is
the one value read as the database writes it: jsonb as text, from PostgreSQL's
built-in output function — the one form of a jsonb value that does not depend
on who reads it, and not something an owner replaces with CREATE OR REPLACE.

Why not kernel/digest.py. A link is computed in SQL at commit (migration 055
says why), so its form must be one SQL writes byte for byte. Sorted-key JSON of
a jsonb value cannot be written that way in SQL; length-prefixed fields can.
The checksums of finished runs are computed in Python and use
kernel/digest.py (contexts/orchestration/seal.py).

Reads only, in the transaction its caller opened: `cc verify` opens one
read-only REPEATABLE READ transaction, so that log and chain are read at one
moment; a test opens one in which it has changed rows first.

Called by:
  - cli/verify.py                       (`cc verify`)
  - contexts/orchestration/service.py   (entries_with_action, for the run seals)

Dependencies:
  - asyncpg, through the caller's connection
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from kernel.audit import ACTION_AUDIT_CHAIN_VERIFIED, AuditLogEntry, target_ref, write_audit

#: The hash before the first link.
GENESIS = "0" * 64

#: The form of a link this version computes, as migration 055 stores it in
#: `audit_chain.form`. A later form gets a new number; the rows say which they use.
FORM = 1

#: The columns of audit_log a link of form 1 covers, in the order they enter
#: it. tests/integration/test_audit_chain_db.py holds this to the table: a column
#: added to audit_log later would otherwise be changeable without breaking a link.
CHAINED_COLUMNS: tuple[str, ...] = (
    "id", "actor_id", "actor_role", "action", "target_ref", "created_at", "payload",
)

#: How many problems a report lists one by one. Every problem is counted; a
#: chain broken from its first link would otherwise make a report of a million
#: lines that nobody reads past the first.
LISTED_PROBLEMS = 1000

#: Rows fetched per round trip while the chain is read.
_PREFETCH = 2000

#: The triggers that keep the log and the chain as they are (011, 050, 055).
PROTECTIONS: tuple[tuple[str, str], ...] = (
    ("audit_log", "audit_log_no_update"),
    ("audit_log", "audit_log_no_delete"),
    ("audit_log", "audit_log_no_truncate"),
    ("audit_log", "audit_log_actor_role"),
    ("audit_log", "audit_log_chain"),
    ("audit_chain", "audit_chain_no_update"),
    ("audit_chain", "audit_chain_no_delete"),
    ("audit_chain", "audit_chain_no_truncate"),
)

#: `pg_trigger.tgenabled` under which a trigger fires in an ordinary session:
#: O (on, the default) and A (always). D is off; R fires only on a replica.
_FIRING = frozenset({"O", "A"})

# The kinds of problem a check reports. Each names what is wrong, not a guess
# at who did it: a broken link may be a disk, a restore gone wrong, or a person.
LINK_CHANGED = "link_changed"            # the entry's columns no longer give the stored hash
LINK_BROKEN = "link_broken"              # prev_hash is not the hash of the link before
LINK_MISSING = "link_missing"            # positions without a link: a gap in the chain
ENTRY_MISSING = "entry_missing"          # a link whose entry is gone from the log
ENTRY_UNCHAINED = "entry_unchained"      # an entry with no link: written with the trigger off
FORM_UNKNOWN = "form_unknown"            # a link of a form this version cannot compute
ANCHOR_DIFFERS = "anchor_differs"        # the chain is not what it was when the anchor was taken
ANCHOR_BEYOND_HEAD = "anchor_beyond_head"  # the anchor lies past the head: the chain got shorter
PROTECTION_OFF = "protection_off"        # a trigger of the log or the chain is off or gone

_ANCHOR = re.compile(r"(?P<seq>[1-9]\d*):(?P<hash>[0-9a-fA-F]{64})")


# ── the form of a link ────────────────────────────────────────────────────────

def utc_microseconds(moment: datetime) -> str:
    """The time of an entry as a link writes it: UTC, microseconds, `Z`.

    The same text `to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')`
    gives in migration 055. Written out field by field rather than with
    strftime, whose `%Y` does not pad every year on every platform.
    """
    if moment.tzinfo is None:
        msg = "a link takes aware times only"
        raise ValueError(msg)
    utc = moment.astimezone(UTC)
    return (f"{utc.year:04d}-{utc.month:02d}-{utc.day:02d}T"
            f"{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d}.{utc.microsecond:06d}Z")


def _field(value: str | None) -> str:
    """One field: its length in bytes, `:`, the text, `;` — or `-;` for none.

    The length says where the field ends, so no character needs escaping and
    none can move from one field to the next unseen; a missing value and the
    empty text (`0:;`) differ.
    """
    if value is None:
        return "-;"
    return f"{len(value.encode('utf-8'))}:{value};"


@dataclass(frozen=True)
class ChainedEntry:
    """The columns of one audit entry a link covers, in CHAINED_COLUMNS order.

    `payload_text` is the payload as PostgreSQL writes jsonb as text
    (`payload::text`), not a re-serialised dict: see the module docstring.
    """

    entry_id: UUID
    actor_id: UUID | None
    actor_role: str | None
    action: str
    target_ref: str | None
    created_at: datetime
    payload_text: str

    @classmethod
    def from_row(cls, row: Mapping[str, Any], *, id_column: str = "id") -> ChainedEntry:
        """From a row that names the columns as the log does, payload as `payload_text`."""
        return cls(row[id_column], row["actor_id"], row["actor_role"], row["action"],
                   row["target_ref"], row["created_at"], row["payload_text"])


def link_material(prev_hash: str, seq: int, entry: ChainedEntry, *, form: int = FORM) -> bytes:
    """The bytes one link hashes, exactly as cc_audit_chain_link builds them."""
    if form != FORM:
        msg = f"no form {form} of a link; this version computes form {FORM}"
        raise ValueError(msg)
    fields = (str(seq), str(entry.entry_id),
              None if entry.actor_id is None else str(entry.actor_id),
              entry.actor_role, entry.action, entry.target_ref,
              utc_microseconds(entry.created_at), entry.payload_text)
    head = f"cohereny-audit-chain/{form}\n{prev_hash}\n"
    return (head + "".join(_field(value) for value in fields)).encode("utf-8")


def link_hash(prev_hash: str, seq: int, entry: ChainedEntry) -> str:
    """SHA-256, hex, of one link."""
    return hashlib.sha256(link_material(prev_hash, seq, entry)).hexdigest()


# ── anchors and reports ───────────────────────────────────────────────────────

@dataclass(frozen=True, order=True)
class Anchor:
    """A position of the chain and its hash, as taken out of the database."""

    seq: int
    hash: str

    @classmethod
    def parse(cls, text: str) -> Anchor:
        """`seq:hash` — what `cc verify` prints as the head."""
        match = _ANCHOR.fullmatch(text.strip())
        if match is None:
            msg = (f"an anchor is `seq:hash`, a position from 1 and 64 hex digits, "
                   f"not {text!r}")
            raise ValueError(msg)
        return cls(int(match["seq"]), match["hash"].lower())

    def __str__(self) -> str:
        return f"{self.seq}:{self.hash}"


@dataclass(frozen=True)
class Problem:
    """One thing wrong with the chain, where it is, and in words."""

    kind: str
    seq: int | None = None
    entry_id: UUID | None = None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "seq": self.seq,
                "entry_id": None if self.entry_id is None else str(self.entry_id),
                "detail": self.detail}


@dataclass(frozen=True)
class AnchorResult:
    """An anchor and the hash the chain holds at its position now."""

    anchor: Anchor
    found: str | None

    @property
    def matches(self) -> bool:
        return self.found == self.anchor.hash


@dataclass
class ChainReport:
    """What one check found: sizes, head, anchors, protections, problems."""

    links: int = 0
    entries: int = 0
    head: Anchor | None = None
    anchors: list[AnchorResult] = field(default_factory=list)
    #: `table.trigger` → `on`, `off` or `missing`.
    protections: dict[str, str] = field(default_factory=dict)
    #: The first LISTED_PROBLEMS, in the order found.
    problems: list[Problem] = field(default_factory=list)
    #: Every problem, by kind — also those past the listed ones.
    counts: Counter = field(default_factory=Counter)

    def add(self, problem: Problem) -> None:
        self.counts[problem.kind] += 1
        if len(self.problems) < LISTED_PROBLEMS:
            self.problems.append(problem)

    @property
    def ok(self) -> bool:
        return not self.counts

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "links": self.links,
            "entries": self.entries,
            "head": None if self.head is None else str(self.head),
            "anchors": [{"anchor": str(result.anchor), "found": result.found,
                         "matches": result.matches} for result in self.anchors],
            "protections": dict(sorted(self.protections.items())),
            "problem_counts": dict(sorted(self.counts.items())),
            "problems": [problem.as_dict() for problem in self.problems],
            "problems_not_listed": max(0, sum(self.counts.values()) - len(self.problems)),
        }


# ── reading ───────────────────────────────────────────────────────────────────

_HEAD = "SELECT seq, hash FROM audit_chain ORDER BY seq DESC LIMIT 1"

# Every link with its entry, in chain order. LEFT JOIN: a link whose entry is
# gone must still be read, or a deleted entry would leave no trace here.
_LINKS = (
    "SELECT c.seq, c.form, c.entry_id, c.prev_hash, c.hash, "
    "       l.id AS log_id, l.actor_id, l.actor_role, l.action, l.target_ref, "
    "       l.created_at, l.payload::text AS payload_text "
    "FROM audit_chain c LEFT JOIN audit_log l ON l.id = c.entry_id "
    "ORDER BY c.seq"
)

# Entries without a link — written while the chain's trigger was off.
_UNCHAINED = (
    "SELECT l.id, l.action, l.created_at FROM audit_log l "
    "WHERE NOT EXISTS (SELECT 1 FROM audit_chain c WHERE c.entry_id = l.id) "
    "ORDER BY l.created_at, l.id"
)

_ENTRY_COUNT = "SELECT count(*) FROM audit_log"

_TRIGGERS = (
    "SELECT c.relname AS table_name, t.tgname AS trigger_name, "
    "       t.tgenabled::text AS enabled "
    "FROM pg_trigger t "
    "JOIN pg_class c ON c.oid = t.tgrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND c.relname IN ('audit_log', 'audit_chain') "
    "  AND NOT t.tgisinternal"
)

_ENTRIES_WITH_ACTION = (
    "SELECT id, actor_id, actor_role, action, target_ref, payload::text AS payload_text, "
    "       created_at "
    "FROM audit_log WHERE action = $1 ORDER BY created_at, id"
)


async def head(conn) -> Anchor | None:
    """The newest link, as `cc verify` reports it and the export manifest carries it.

    None for an installation whose log is empty.
    """
    row = await conn.fetchrow(_HEAD)
    return None if row is None else Anchor(row["seq"], row["hash"])


async def entries_with_action(conn, action: str) -> AsyncIterator[AuditLogEntry]:
    """Every entry of one action, oldest first, streamed in the caller's transaction.

    For the checks of `cc verify`, which read every seal and every purge. The
    payload is read as text and parsed here, so the entry is the same on a
    connection with the application's JSON codec and on one without.
    """
    async for row in conn.cursor(_ENTRIES_WITH_ACTION, action, prefetch=_PREFETCH):
        values = dict(row)
        values["payload"] = json.loads(values.pop("payload_text"))
        yield AuditLogEntry(**values)


# ── the check ─────────────────────────────────────────────────────────────────

async def verify_chain(conn, anchors: Iterable[Anchor] = ()) -> ChainReport:
    """Recompute every link from its entry, and compare the anchors given.

    Checked, each on its own so that one change is reported once, where it is:
      - positions run from 1 without a gap (LINK_MISSING)
      - each link names the hash of the link before (LINK_BROKEN)
      - each link's hash is what its entry's columns give now (LINK_CHANGED),
        and its entry still exists (ENTRY_MISSING)
      - every entry has a link (ENTRY_UNCHAINED)
      - every anchor matches the hash at its position (ANCHOR_DIFFERS), and no
        anchor lies past the head (ANCHOR_BEYOND_HEAD)
      - the triggers of 011, 050 and 055 are there and on (PROTECTION_OFF)

    Must run inside a transaction (the chain is read through a cursor); read
    only, and the caller chooses the isolation.
    """
    wanted: dict[int, list[Anchor]] = {}
    for anchor in anchors:
        wanted.setdefault(anchor.seq, []).append(anchor)

    report = ChainReport()
    expected_seq, hash_before = 1, GENESIS
    async for row in conn.cursor(_LINKS, prefetch=_PREFETCH):
        _check_link(report, row, expected_seq, hash_before)
        for anchor in wanted.pop(row["seq"], ()):
            _compare(report, anchor, row["hash"])
        report.links += 1
        expected_seq, hash_before = row["seq"] + 1, row["hash"]
    if report.links:
        report.head = Anchor(expected_seq - 1, hash_before)

    head_seq = report.head.seq if report.head else 0
    for seq, missed in sorted(wanted.items()):
        for anchor in missed:
            if seq > head_seq:
                report.anchors.append(AnchorResult(anchor, None))
                report.add(Problem(ANCHOR_BEYOND_HEAD, seq, detail=(
                    f"the anchor names position {seq}, the chain ends at {head_seq}: "
                    f"links were removed from its end")))
            else:
                _compare(report, anchor, None)

    async for row in conn.cursor(_UNCHAINED, prefetch=_PREFETCH):
        report.add(Problem(ENTRY_UNCHAINED, entry_id=row["id"], detail=(
            f"{row['action']} of {utc_microseconds(row['created_at'])} has no link")))
    report.entries = await conn.fetchval(_ENTRY_COUNT)
    _check_protections(report, await conn.fetch(_TRIGGERS))
    return report


def _check_link(report: ChainReport, row: Mapping[str, Any], expected_seq: int,
                hash_before: str) -> None:
    """One link: its place in the chain, then whether its entry still gives it."""
    seq = row["seq"]
    if seq != expected_seq:
        # The link before this one is gone, so its prev_hash cannot match what
        # was read last; the gap is the finding, not a second one beside it.
        report.add(Problem(LINK_MISSING, expected_seq, detail=(
            f"positions {expected_seq} to {seq - 1} have no link")))
    elif row["prev_hash"] != hash_before:
        report.add(Problem(LINK_BROKEN, seq, row["entry_id"],
                           "the hash before is not the hash of the link before"))
    if row["form"] != FORM:
        report.add(Problem(FORM_UNKNOWN, seq, row["entry_id"],
                           f"form {row['form']}; this version computes form {FORM}"))
        return
    if row["log_id"] is None:
        report.add(Problem(ENTRY_MISSING, seq, row["entry_id"],
                           "the link names an entry the log no longer holds"))
        return
    recomputed = link_hash(row["prev_hash"], seq, ChainedEntry.from_row(row, id_column="log_id"))
    if recomputed != row["hash"]:
        report.add(Problem(LINK_CHANGED, seq, row["entry_id"], (
            f"{row['action']}: the entry no longer gives the hash stored for it")))


def _compare(report: ChainReport, anchor: Anchor, found: str | None) -> None:
    result = AnchorResult(anchor, found)
    report.anchors.append(result)
    if not result.matches:
        report.add(Problem(ANCHOR_DIFFERS, anchor.seq, detail=(
            "no link at this position" if found is None else
            "the chain holds another hash here than when the anchor was taken")))


def _check_protections(report: ChainReport, rows: Iterable[Mapping[str, Any]]) -> None:
    states = {(row["table_name"], row["trigger_name"]): row["enabled"] for row in rows}
    for table, trigger in PROTECTIONS:
        state = states.get((table, trigger))
        name = f"{table}.{trigger}"
        if state is None:
            report.protections[name] = "missing"
            report.add(Problem(PROTECTION_OFF, detail=f"trigger {name} does not exist"))
        elif state not in _FIRING:
            report.protections[name] = "off"
            report.add(Problem(PROTECTION_OFF, detail=f"trigger {name} is switched off"))
        else:
            report.protections[name] = "on"


# ── the record of a check ─────────────────────────────────────────────────────

async def record_verification(conn, report: ChainReport, *, ok: bool,
                              runs: Mapping[str, int],
                              problems: Mapping[str, int]) -> None:
    """The audit entry of one `cc verify`, written after the check, in a
    transaction of its own.

    `ok` and `problems` are those of the whole check — chain and runs — which
    the caller composes; `runs` are the counts of the run seals. The entry is
    itself chained: the next head covers it. It is a record that the check was
    made, not an anchor (see ACTION_AUDIT_CHAIN_VERIFIED).
    """
    await write_audit(
        conn, action=ACTION_AUDIT_CHAIN_VERIFIED, actor_id=None,
        target=target_ref("audit_chain", "verify"),
        payload={"result": "ok" if ok else "problems_found",
                 "head": None if report.head is None else str(report.head),
                 "links": report.links, "entries": report.entries,
                 "anchors_given": len(report.anchors),
                 "anchors_matched": sum(1 for result in report.anchors if result.matches),
                 "problems": dict(sorted(problems.items())),
                 "runs": dict(sorted(runs.items()))},
    )
