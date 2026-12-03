"""
cli/verify.py

The check behind `cc verify` (CHY-290): the hash chain of the audit log and the
seals of finished runs, recomputed from the rows, with a report and the head
to keep outside the database.

What it answers. Whether every audit entry still gives the link stored for it
and every link the one before (kernel/audit_chain.py); whether every sealed run
still gives the checksums taken at its end, or the log accounts for what the
purge did to it (contexts/orchestration/seal.py); whether the triggers that
keep the log append-only are on. Exit 0 when nothing is wrong, 1 when anything
is — the operator's timer alarms on the code, the report says what and where.

What it cannot answer without help. Whoever can switch the log's triggers off
can also recompute the chain after a change. The head this command prints —
`seq:hash` — is the anchor against that (E2, decided 11.11.2026): kept where
that person cannot reach it, it turns a recomputed chain into a failed check
(`--expect`). Where to keep it is the operator's decision: the report file on
another host, the ntfy message (`--notify`), the export manifest (CHY-289).

One snapshot. Log, chain and runs are read in one read-only REPEATABLE READ
transaction, so an entry committed while the check runs is either wholly in it
or wholly outside. Then, unless `--no-record`, the check writes its own entry
(`audit_chain.verified`) in a transaction of its own — a check that is made
leaves a trace, and the next head covers it. `--no-record` is for a copy of the
database or a standby, where nothing should or can be written.

Runs as the application role and refuses to run as more, like the purge
(kernel/least_privilege.py, CHY-85); in the system context, because it checks
every run, whoever started it (CHY-92).

Composition root: zone 1 may call every context (ADR-030).
"""
from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg
import httpx
import typer

from api.config import settings
from contexts.orchestration import seal
from contexts.orchestration import service as orchestration
from core.version import VERSION
from kernel import acting, audit_chain, least_privilege

#: How long a notification may take. The check is done by then; a slow ntfy
#: must not hold the timer that started it.
NOTIFY_TIMEOUT_SECONDS = 10

# What a timer alarms on. 3 is an alarm of its own: the check passed, and the
# anchor it should have sent out is missing.
EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_WRONG_CALL = 2
EXIT_NOT_SENT = 3


@dataclass
class Verification:
    """One run of `cc verify`: when, where, and what the two checks found."""

    checked_at: datetime
    database: str
    chain: audit_chain.ChainReport
    runs: seal.RunsReport
    recorded: bool = False

    @property
    def ok(self) -> bool:
        return self.chain.ok and self.runs.ok

    def problem_counts(self) -> dict[str, int]:
        """Every problem of both checks, by kind."""
        return dict(sorted((Counter(self.chain.counts) + Counter(self.runs.problem_counts))
                           .items()))

    def as_dict(self) -> dict[str, Any]:
        return {"check": "cc verify", "version": VERSION, "database": self.database,
                "checked_at": self.checked_at.isoformat(), "ok": self.ok,
                "recorded": self.recorded, "problem_counts": self.problem_counts(),
                "chain": self.chain.as_dict(), "runs": self.runs.as_dict()}

    def text(self) -> str:
        """The report for a person: what was checked, the head, every problem."""
        chain, runs = self.chain, self.runs
        on = sum(1 for state in chain.protections.values() if state == "on")
        matched = sum(1 for result in chain.anchors if result.matches)
        counts = runs.counts
        lines = [
            "Cohereny integrity check (cc verify)",
            f"  version        {VERSION}",
            f"  database       {self.database}",
            f"  checked at     {self.checked_at.isoformat()} (one snapshot of the database)",
            "",
            "Audit chain",
            f"  links          {chain.links} for {chain.entries} entries",
            f"  head           {chain.head if chain.head else '(empty log)'}",
            f"  protections    {on} of {len(chain.protections)} triggers on",
            f"  anchors        {len(chain.anchors)} given, {matched} match",
            "",
            "Finished runs",
            (f"  sealed         {counts['sealed']}: intact {counts['intact']}, content cleared "
             f"{counts['content_cleared']}, deleted {counts['deleted']}, "
             f"unconfirmed {counts['unconfirmed']}"),
            f"  without seal   {counts['finished_unsealed']} (ended before migration 055)",
            "",
        ]
        lines += _problem_lines(self.problem_counts(), chain.problems, runs.problems)
        lines.append("")
        if self.ok:
            lines.append("Result: OK")
            if chain.head:
                lines.append(f"Keep the head outside this database: `cc verify --expect "
                             f"{chain.head}` shows later whether anything up to it changed.")
        else:
            lines.append("Result: PROBLEMS FOUND")
        if not self.recorded:
            lines.append("Not recorded in the audit log (--no-record).")
        return "\n".join(lines) + "\n"

    def notification(self) -> tuple[str, dict[str, str]]:
        """The ntfy message: the head, in ASCII, and headers for title and priority."""
        state = "ok" if self.ok else "PROBLEMS FOUND"
        body = (f"{self.database}: head {self.chain.head or 'none'} - {state}; "
                f"{self.chain.links} links, {self.runs.counts['sealed']} sealed runs, "
                f"checked {self.checked_at.isoformat()}")
        headers = {"Title": f"cohereny audit chain: {state}",
                   "Priority": "default" if self.ok else "high",
                   "Tags": "lock" if self.ok else "rotating_light"}
        return body, headers


def _problem_lines(counts: dict[str, int], chain_problems: Sequence[audit_chain.Problem],
                   run_problems: Sequence[seal.RunProblem]) -> list[str]:
    if not counts:
        return ["Problems       none"]
    lines = [f"Problems       {sum(counts.values())}"]
    lines += [f"  {kind:22} {count}" for kind, count in counts.items()]
    for problem in chain_problems:
        where = f"link {problem.seq}" if problem.seq is not None else "log"
        entry = f", entry {problem.entry_id}" if problem.entry_id else ""
        lines.append(f"  - {problem.kind} at {where}{entry}: {problem.detail}")
    for problem in run_problems:
        lines.append(f"  - {problem.kind}, run {problem.run_id}: {problem.detail}")
    listed = len(chain_problems) + len(run_problems)
    if listed < sum(counts.values()):
        lines.append(f"  ... {sum(counts.values()) - listed} more, counted above")
    return lines


async def verify(dsn: str, *, anchors: Sequence[audit_chain.Anchor] = (),
                 record: bool = True) -> Verification:
    """Check the chain and every seal in one snapshot; record the check unless told not to."""
    conn = await asyncpg.connect(dsn)
    try:
        await least_privilege.check(conn)
        await acting.as_system(conn)
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            snapshot = await conn.fetchrow("SELECT now() AS at, current_database() AS name")
            chain = await audit_chain.verify_chain(conn, anchors)
            runs = await orchestration.check_run_seals(conn)
        verification = Verification(snapshot["at"], snapshot["name"], chain, runs)
        if record:
            async with conn.transaction():
                await audit_chain.record_verification(
                    conn, chain, ok=verification.ok, runs=dict(runs.counts),
                    problems=verification.problem_counts())
            verification.recorded = True
        return verification
    finally:
        await conn.close()


def notify(url: str, verification: Verification, *,
           transport: httpx.BaseTransport | None = None) -> None:
    """Post the head to an ntfy topic (E2). Raises when it did not arrive.

    https only: the message is the anchor, and a message that someone on the
    way could replace would anchor what they chose. It carries no personal
    data — a database name, a hash, counts —, and goes only where the operator
    points it; Cohereny sends no credentials of its own.
    """
    if not url.startswith("https://"):
        msg = f"--notify takes an https:// URL, not {url!r}"
        raise ValueError(msg)
    body, headers = verification.notification()
    with httpx.Client(timeout=NOTIFY_TIMEOUT_SECONDS, transport=transport) as client:
        response = client.post(url, content=body.encode("ascii", "replace"), headers=headers)
        response.raise_for_status()


def command(*, expect: Sequence[str], as_json: bool, notify_url: str | None, record: bool,
            database_url: str | None) -> int:
    """`cc verify` behind its options (cli/main.py). Returns the exit code.

    The call is checked before the database is touched: a malformed anchor or
    a plain-http ntfy URL is a wrong call, not a check that found nothing.
    """
    try:
        anchors = [audit_chain.Anchor.parse(text) for text in expect]
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        return EXIT_WRONG_CALL
    if notify_url is not None and not notify_url.startswith("https://"):
        typer.echo(f"--notify takes an https:// URL, not {notify_url!r}", err=True)
        return EXIT_WRONG_CALL

    result = asyncio.run(verify(database_url or settings.database_url,
                                anchors=anchors, record=record))
    typer.echo(json.dumps(result.as_dict(), indent=2, ensure_ascii=False) + "\n"
               if as_json else result.text(), nl=False)

    code = EXIT_OK if result.ok else EXIT_PROBLEMS
    if notify_url is not None:
        try:
            notify(notify_url, result)
        except (httpx.HTTPError, ValueError) as exc:
            typer.echo(f"The head did not reach {notify_url}: {exc}", err=True)
            code = code or EXIT_NOT_SENT
    return code
