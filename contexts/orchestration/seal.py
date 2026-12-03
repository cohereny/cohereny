"""
contexts/orchestration/seal.py

The checksums of a finished run's record, and what a later look at its rows
says about them (CHY-290).

Why checksums and not a chain. A run's rows stay writable after it ends: the
purge clears its content and later deletes its trace (ADR-046), and the
application role holds UPDATE on these tables for that. A chain over rows that
change by design would break every day. What can be said instead: *at its end,
the record was this.* The transaction that ends a run takes two SHA-256
checksums and writes them into the audit log (`workflow.run_sealed`), which is
chained (migration 055). `cc verify` recomputes them from the rows and names a
run whose trace or content is no longer what it was.

Two checksums, because the purge treats the two halves apart (kernel/
retention.py): the content is cleared when its period ends, the trace stays
until its own. Once cleared, the content cannot match its checksum and is not
compared with it; instead the content must be what clearing leaves, and the
clearing must be one the log accounts for — a purge that names the run, or an
expiry past the content period. `content_purged_at` is not in the trace: the
purge sets it after the end.

What a record is (form 1): the run row, its node executions, the votes at its
gates with their signatures, the signing requests made at its gates, its
documents and its loop counters — each column trace, content, or named in
NOT_SEALED with the reason. The tables of runs not in it are named in
TABLES_NOT_SEALED, each with its reason: review_samples, direct_call_samples,
pii_mappings.
tests/test_run_seal.py holds both lists to the code: a column added to one of
these tables fails there until it is sealed (in a new form, so that the runs
sealed with form 1 still verify) or named as not sealed, and so does a table of
runs added to kernel/retention.py INVENTORY.

jsonb as text. The store reads every jsonb column as PostgreSQL writes it as
text, and that text is hashed — not a dict, whose numbers and key order would
depend on the codec of the connection that read it. Everything else goes
through the canonical form of kernel/digest.py: times in UTC, UUIDs as text.

Pure: no I/O.

Called by:
  - contexts/orchestration/service.py   (`_seal_run`, `check_run_seals`)
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from kernel.digest import ALGORITHM, canonical_json, sha256_hex

#: The form of a seal this version computes. A seal names its form; a later
#: form gets a new number and keeps this one's column lists for older seals.
FORM = 1


@dataclass(frozen=True)
class Columns:
    """How one table of a record is sealed."""

    #: What stays when the content period ends.
    trace: tuple[str, ...]
    #: What the purge clears — the same columns kernel/retention.py lists.
    content: tuple[str, ...]
    #: Orders the rows, and names a row beside its content: trace columns
    #: that together are unique within one run.
    order: tuple[str, ...]


#: The tables of a record and their columns, form 1.
SEALED: dict[str, Columns] = {
    "workflow_runs": Columns(
        trace=("id", "workflow_id", "workflow_version", "status", "actor_id",
               "started_at", "completed_at", "created_at", "parent_run_id", "parent_node_id"),
        content=("input_data", "result", "error_message"),
        order=("id",)),
    "node_executions": Columns(
        trace=("id", "node_id", "iteration", "status", "model_used", "started_at",
               "completed_at", "consumed_edges", "review_level"),
        content=("input_data", "output_data", "error_message"),
        order=("id",)),
    "review_votes": Columns(
        trace=("execution_id", "actor_id", "decision", "cast_at", "area_id",
               # The signature (CHY-280 to CHY-282, migrations 053 and 054):
               # what it means, what it was given on, who signed by name as
               # they were then, and the sign-in it was given with. Written
               # once; the purge clears the reason and none of these.
               "meaning", "content_sha256", "is_electronic_signature",
               "signer_name", "signer_username", "signer_role",
               "authenticated_at", "authentication_methods", "authentication_context",
               "signing_request_id"),
        content=("reason",),
        order=("execution_id", "actor_id")),
    # A signing request is made only while the run waits at the gate, under
    # the run's lock (CHY-280), so the set is closed when the run ends. Written
    # once, never changed; a used one is what a signature's sign-in is checked
    # against, an unused one shows a signature that was begun and not given.
    "signing_requests": Columns(
        trace=("id", "execution_id", "actor_id", "decision", "content_sha256",
               "requested_at", "expires_at"),
        content=(),
        order=("id",)),
    "workflow_run_documents": Columns(
        trace=("name", "media_type", "bytes", "pages", "characters", "findings", "received_at"),
        content=("text",),
        order=("received_at", "name")),
    "loop_counters": Columns(
        trace=("connection_id", "traversals"),
        content=(),
        order=("connection_id",)),
}

#: The orchestration context's tables of runs (`run_trace` in kernel/retention.py
#: INVENTORY) that are not in SEALED, and why. signing_requests (migration 054)
#: came after form 1 was first written; tests/test_run_seal.py now fails for a
#: table of runs that is in neither list.
TABLES_NOT_SEALED: dict[str, str] = {
    "review_samples": "a sample is judged after its run ended (CHY-223), and the verdict "
                      "has its own audit entry",
    "direct_call_samples": "a drawn direct call, not a workflow run: there is no end of a "
                           "run to seal it at, and the verdict has its own audit entry",
    "pii_mappings": "each run's mapping is sealed with AES-GCM under its run id already "
                    "(CHY-234); a changed byte fails its decryption",
}

#: Columns of those tables outside the seal, and why.
NOT_SEALED: dict[str, dict[str, str]] = {
    "workflow_runs": {
        "content_purged_at": "set by the purge after the end; the check reads it to know "
                             "the content was cleared, and asks the log whether it was",
    },
    "node_executions": {"run_id": "the run the record is of; every row of it has this one"},
    "workflow_run_documents": {"run_id": "the run the record is of"},
    "loop_counters": {"run_id": "the run the record is of"},
}

#: What clearing leaves in a content column, as jsonb text where it is not
#: NULL. The same as kernel/retention.py CLEARED_VALUES for these tables;
#: tests/test_run_seal.py holds the two together.
CLEARED_TEXT: dict[tuple[str, str], str] = {
    ("workflow_runs", "input_data"): "{}",
}

# What a check of one seal can find. Each says what is wrong, not who did it.
TRACE_CHANGED = "run_trace_changed"          # who, which model, when, which status: not as sealed
CONTENT_CHANGED = "run_content_changed"      # inputs, outputs, reasons: not as sealed
CONTENT_NOT_CLEARED = "run_content_not_cleared"  # marked as cleared, and still holds content
CLEARED_UNACCOUNTED = "run_cleared_unaccounted"  # cleared, and no purge or expiry says so
GONE_UNACCOUNTED = "run_gone_unaccounted"    # deleted, and no purge says so
FORM_UNKNOWN = "run_seal_form_unknown"       # a seal of a form this version cannot compute
SEAL_UNREADABLE = "run_seal_unreadable"      # a seal entry that names no run


@dataclass(frozen=True)
class Seal:
    """The two checksums of one record, and how many rows each table gave."""

    form: int
    trace_sha256: str
    content_sha256: str
    rows: dict[str, int]

    def payload(self, status: str) -> dict[str, Any]:
        """The audit entry `workflow.run_sealed`: no content, only checksums."""
        return {"status": status, "form": self.form, "algorithm": ALGORITHM,
                "trace_sha256": self.trace_sha256, "content_sha256": self.content_sha256,
                "rows": dict(sorted(self.rows.items()))}


def _ordered(rows: Sequence[Mapping[str, Any]], columns: Columns) -> list[Mapping[str, Any]]:
    """The rows in one order, whatever order the database returned them in."""
    return sorted(rows, key=lambda row: tuple(canonical_json(row[c]) for c in columns.order))


def seal(record: Mapping[str, Sequence[Mapping[str, Any]]]) -> Seal:
    """The checksums of a record: table name → its rows (the run as one row).

    The content half carries each row's ordering columns beside its content,
    so that a value moved from one row to another changes it.
    """
    trace: dict[str, Any] = {"form": FORM}
    content: dict[str, Any] = {"form": FORM}
    for table, columns in SEALED.items():
        rows = _ordered(record[table], columns)
        trace[table] = [{c: row[c] for c in columns.trace} for row in rows]
        if columns.content:
            content[table] = [{c: row[c] for c in (*columns.order, *columns.content)}
                              for row in rows]
    return Seal(FORM, sha256_hex(trace), sha256_hex(content),
                {table: len(record[table]) for table in SEALED})


def is_cleared(record: Mapping[str, Sequence[Mapping[str, Any]]]) -> bool:
    """Whether every content column holds what clearing leaves."""
    return all(row[column] == CLEARED_TEXT.get((table, column))
               for table, columns in SEALED.items()
               for row in record[table]
               for column in columns.content)


@dataclass(frozen=True)
class Accounted:
    """What the log says the purge and the expiry did to runs.

    `hashed_until` is the time of the newest purge entry that named its runs
    by a hash only (more than kernel/retention.py AFFECTED_IDS_LISTED of
    them). A run sealed before it and cleared or deleted without being named
    elsewhere cannot be confirmed, and cannot be refuted either; a run sealed
    after it can be, because no purge since has hidden its ids.
    """

    cleared: frozenset[UUID] = frozenset()
    deleted: frozenset[UUID] = frozenset()
    hashed_until: datetime | None = None

    def may_hide(self, sealed_at: datetime) -> bool:
        """Whether a purge with hashed ids came after this seal."""
        return self.hashed_until is not None and sealed_at < self.hashed_until


@dataclass(frozen=True)
class RunProblem:
    """One sealed run whose rows are not what the seal and the log say."""

    kind: str
    run_id: UUID | None
    detail: str

    def as_dict(self) -> dict[str, str | None]:
        return {"kind": self.kind,
                "run_id": None if self.run_id is None else str(self.run_id),
                "detail": self.detail}


#: How many run problems a report lists one by one; every one is counted.
LISTED_PROBLEMS = 1000


@dataclass
class RunsReport:
    """What a check of every seal found."""

    #: sealed, intact, content_cleared, deleted, unconfirmed, finished_unsealed
    counts: Counter = field(default_factory=Counter)
    problems: list[RunProblem] = field(default_factory=list)
    problem_counts: Counter = field(default_factory=Counter)

    def add(self, problem: RunProblem) -> None:
        self.problem_counts[problem.kind] += 1
        if len(self.problems) < LISTED_PROBLEMS:
            self.problems.append(problem)

    @property
    def ok(self) -> bool:
        return not self.problem_counts

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "counts": dict(sorted(self.counts.items())),
                "problem_counts": dict(sorted(self.problem_counts.items())),
                "problems": [problem.as_dict() for problem in self.problems],
                "problems_not_listed": max(0, sum(self.problem_counts.values())
                                           - len(self.problems))}


@dataclass(frozen=True)
class SealEntry:
    """One `workflow.run_sealed` entry: whose run, what it says, and when."""

    run_id: UUID
    payload: Mapping[str, Any]
    sealed_at: datetime


def judge(report: RunsReport, entry: SealEntry,
          record: Mapping[str, Sequence[Mapping[str, Any]]] | None,
          accounted: Accounted) -> None:
    """One seal against the rows as they are now and what the log accounts for.

    `record` is None when the run's row is gone. A run without a problem is
    counted under exactly one of intact, content_cleared, deleted and
    unconfirmed; a run with one is counted by its problems only.
    """
    run_id, sealed, sealed_at = entry.run_id, entry.payload, entry.sealed_at
    report.counts["sealed"] += 1
    if sealed.get("form") != FORM:
        report.add(RunProblem(FORM_UNKNOWN, run_id,
                              f"form {sealed.get('form')!r}; this version computes form {FORM}"))
        return
    if record is None:
        _judge_gone(report, run_id, sealed_at, accounted)
        return
    found: list[RunProblem] = []
    now = seal(record)
    if now.trace_sha256 != sealed.get("trace_sha256"):
        found.append(RunProblem(TRACE_CHANGED, run_id,
                                "the run's trace no longer gives the checksum taken at its end"))
    [run_row] = record["workflow_runs"]
    if run_row["content_purged_at"] is None:
        state = "intact"
        if now.content_sha256 != sealed.get("content_sha256"):
            found.append(RunProblem(CONTENT_CHANGED, run_id,
                                    "the run's content no longer gives the checksum taken at "
                                    "its end"))
    else:
        state = _judge_cleared(found, run_id, sealed_at, record, accounted)
    for problem in found:
        report.add(problem)
    if not found:
        report.counts[state] += 1


def _judge_gone(report: RunsReport, run_id: UUID, sealed_at: datetime,
                accounted: Accounted) -> None:
    """A sealed run whose row is gone: the purge must have taken it."""
    if run_id in accounted.deleted:
        report.counts["deleted"] += 1
    elif accounted.may_hide(sealed_at):
        report.counts["unconfirmed"] += 1
    else:
        report.add(RunProblem(GONE_UNACCOUNTED, run_id,
                              "the run is gone, and no purge entry names it"))


def _judge_cleared(found: list[RunProblem], run_id: UUID, sealed_at: datetime,
                   record: Mapping[str, Sequence[Mapping[str, Any]]],
                   accounted: Accounted) -> str:
    """A run marked as cleared: its content must be gone, and the log must say
    why. Returns the count it belongs to when nothing is wrong."""
    if not is_cleared(record):
        found.append(RunProblem(CONTENT_NOT_CLEARED, run_id,
                                "content_purged_at is set and the run still holds content"))
    elif run_id in accounted.cleared:
        return "content_cleared"
    elif accounted.may_hide(sealed_at):
        return "unconfirmed"
    else:
        found.append(RunProblem(CLEARED_UNACCOUNTED, run_id,
                                "the content was cleared, and neither a purge nor an expiry "
                                "names the run"))
    return "content_cleared"
