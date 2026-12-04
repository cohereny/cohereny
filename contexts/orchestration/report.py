"""
contexts/orchestration/report.py

A run as one record to read, print and sign: its steps with model and block
versions, the signatures at its gates, its audit trail, and what its seal says
about its rows now (CHY-287) — as a page (HTML), as text (Markdown) and as a
document to file (PDF).

What a reader of a GxP record is owed (EU GMP Annex 11 §8.1, §8.2, draft
§13.9; PIC/S PI 041-1 §9.9 item 4):
  - a clear copy of the stored data with its metadata — who, when, which
    workflow version, which model, which block versions;
  - whether the data were changed after they were entered;
  - for a signature on paper, a checksum of the record, so that a later change
    voids what was signed.

Why the seal and no checksum of its own. The seal of a run (CHY-290) already is
the checksum of its record: taken in the transaction that ended the run,
written into the chained audit log, recomputed by `cc verify`. The report
recomputes it from the rows as they are now and says what it finds — the same
judgement as `cc verify` (seal.judge), for one run. A checksum over the report
itself would attest a layout and change with every fix to it. A run that has
not ended has no seal yet; the report says so instead of printing a number its
next step would change.

One content, three forms. `document` decides once *what* the report says — a
cover page with the run's checks, its steps and decisions in short and the
lines to sign, then the appendix with everything in detail — as a list of
blocks with plain text. How a block looks in HTML, Markdown and PDF, and how
each form keeps a model's or a person's text from becoming markup, is
kernel/readable.py's, shared with the export of the installation (CHY-289).
Everything from a model or a person — outputs, reasons, names, payloads — is
text an attacker can shape through the run's input; the route sends the page
with a Content-Security-Policy that lets it load and run nothing as well.

Readable copies, not the copy. The record that keeps its meaning is the run in
the installation; its electronic copy is the JSON form of the report and
`cc export` (CHY-289).

Pure: no I/O.

Called by:
  - contexts/orchestration/service.py   (build_report: the seal's state)
  - api/v1/workflows.py                 (GET /v1/workflows/runs/{run_id}/report)
  - cli/report.py                       (cc report run)
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from contexts.orchestration import seal
from contexts.orchestration.schema import (
    GateSignatureOut,
    NodeExecutionOut,
    RunReportOut,
    RunSealOut,
)
from kernel import readable
from kernel.readable import (
    Block,
    Cell,
    Checks,
    Code,
    Facts,
    Heading,
    Mark,
    PageBreak,
    Para,
    SignLines,
    Table,
    as_json,
    or_dash,
    when,
)

#: The states in which the report offers lines to sign on paper: the run has
#: ended, and its rows give the checksums taken then. A changed record is not
#: signed, whatever it says; an unconfirmed one is not either — nobody can say
#: what it was.
SIGNABLE = frozenset({"unchanged", "content_cleared"})

#: What each state of the seal means, as the report says it.
STATE_TEXT: dict[str, str] = {
    "unchanged": "Unchanged since the run ended: its trace and its content still give the "
                 "checksums taken at its end.",
    "content_cleared": "The content was cleared at the end of its retention period, and the "
                       "audit log names the purge or expiry that did it. The trace still "
                       "gives the checksum taken at the end; the content checksum is the one "
                       "of the content as it was.",
    "unconfirmed": "The content was cleared, and a purge that named its runs by a hash only "
                   "came after the seal: the audit log can neither confirm nor refute that "
                   "it cleared this run.",
    "changed": "CHANGED after the run ended. The rows no longer give the checksums taken at "
               "its end; the checksums below are those of the record as it ended.",
    "form_unknown": "Sealed in a form this version cannot compute. Check it with the version "
                    "that sealed it.",
    "not_ended": "The run has not ended. It is sealed when it ends; until then there is no "
                 "checksum to sign against.",
    "not_sealed": "The run ended before seals were taken (migration 055): there is no "
                  "checksum to compare with.",
}

#: How a state reads at a glance: fine, a warning, or neither.
_TONE = {"unchanged": "ok", "content_cleared": "ok", "changed": "warn", "form_unknown": "warn"}

#: What the media types and file names of the forms are; json is the model itself.
MEDIA_TYPES = {"html": "text/html; charset=utf-8", "md": "text/markdown; charset=utf-8",
               "pdf": "application/pdf"}

def seal_now(entries: Sequence[seal.SealEntry],
             record: Mapping[str, Sequence[Mapping[str, Any]]] | None,
             accounted: seal.Accounted, *, ended: bool) -> RunSealOut:
    """What the seal of one run says about its rows now.

    `entries` are the run's `workflow.run_sealed` entries, oldest first — one,
    unless something wrote a second; each is judged, and the checksums shown
    are the newest one's. The judgement is `cc verify`'s (seal.judge), so the
    report and the check cannot disagree about the same run.
    """
    if not ended:
        return RunSealOut(state="not_ended")
    if not entries:
        return RunSealOut(state="not_sealed")
    found = seal.RunsReport()
    for entry in entries:
        seal.judge(found, entry, record, accounted)
    problems = sorted(found.problem_counts)
    if seal.FORM_UNKNOWN in problems:
        state = "form_unknown"
    elif problems:
        state = "changed"
    elif found.counts["intact"]:
        state = "unchanged"
    elif found.counts["content_cleared"]:
        state = "content_cleared"
    else:
        state = "unconfirmed"
    newest = entries[-1]
    return RunSealOut(
        state=state, sealed_at=newest.sealed_at, form=newest.payload.get("form"),
        algorithm=newest.payload.get("algorithm"),
        trace_sha256=newest.payload.get("trace_sha256"),
        content_sha256=newest.payload.get("content_sha256"),
        problems=problems)


def audit_payload(report_format: str, sealed: RunSealOut) -> dict[str, Any]:
    """The entry `workflow.run_report_exported`: the format and what the seal said.

    The checksums go in with the state, so a printout found later can be
    matched to the retrieval that made it — and the log shows what the report
    told its reader. No content, no name.
    """
    return {"format": report_format, "seal": sealed.model_dump(mode="json")}


def _block_versions(step: NodeExecutionOut) -> str:
    """The block versions a compose step put into the prompt, from its output (CHY-201)."""
    versions = (step.output or {}).get("block_versions")
    if not isinstance(versions, Mapping) or not versions:
        return "—"
    return ", ".join(f"{block} v{version}" for block, version in sorted(versions.items()))


#: What the state of a decision's input means, as the report says it (kernel/signatures.py).
_INPUT_TEXT = {"valid": "input unchanged", "content_changed": "INPUT CHANGED since",
               "content_purged": "input cleared with the content", "not_bound": "no checksum kept"}

#: The same, as a verdict for the cover page.
_INPUT_MARK = {"valid": Mark("ok", "unchanged"), "content_changed": Mark("fail", "CHANGED"),
               "content_purged": Mark("none", "cleared"), "not_bound": Mark("none", "no checksum")}

#: How a run or a step ended, as a verdict: a rejection at a gate is a decision,
#: not a fault, and a run still under way has not ended at all.
_ENDED_BADLY = frozenset({"failed", "cancelled", "expired"})

#: What the seal says, as the first check of the cover page.
_SEAL_CHECK = {
    "unchanged": Mark("ok", "Record unchanged since the run ended (seal)"),
    "content_cleared": Mark("ok", "Trace unchanged since the run ended; content cleared by "
                                  "its retention period"),
    "unconfirmed": Mark("none", "Content cleared; the audit log can neither confirm nor refute "
                                "the purge"),
    "changed": Mark("fail", "Record CHANGED after the run ended"),
    "form_unknown": Mark("fail", "Sealed in a form this version cannot check"),
    "not_ended": Mark("none", "Run not ended yet: no seal to check"),
    "not_sealed": Mark("none", "Run ended before seals were taken: no seal to check"),
}


def _status(status: str) -> Mark:
    if status == "complete":
        return Mark("ok", status)
    return Mark("fail" if status in _ENDED_BADLY else "none", status)


def _decision(decision: str) -> Mark:
    return Mark({"approved": "ok", "rejected": "fail"}.get(decision, "none"), decision)


def _signature_mark(vote: GateSignatureOut) -> Mark:
    if not vote.is_electronic_signature:
        return Mark("none", "none")
    return Mark("ok", "valid") if vote.signed else Mark("fail", "NOT VALID")


def _who(vote: GateSignatureOut, names: Mapping[Any, str]) -> str:
    """The signer's name as signed in GxP mode; outside it, the name the audit trail
    gives the voter — a decision there carries no name of its own."""
    return vote.signer_name or names.get(vote.actor_id) or str(vote.actor_id)


def _signature_row(vote: GateSignatureOut, names: Mapping[Any, str]) -> tuple[str, ...]:
    """One decision in full, for the appendix."""
    detail = " · ".join(part for part in (vote.signer_username, vote.signer_role) if part)
    sign_in = "—"
    if vote.is_electronic_signature:
        sign_in = when(vote.authenticated_at)
        if vote.authentication_methods:
            sign_in += f" ({', '.join(vote.authentication_methods)})"
        kind = "electronic signature, valid" if vote.signed else "electronic signature, NOT VALID"
    else:
        kind = "decision, no electronic signature"
    return (f"{_who(vote, names)}\n{detail}".rstrip(),
            f"{vote.decision}\n{vote.meaning or ''}".rstrip(),
            when(vote.cast_at),
            f"{kind} · {_INPUT_TEXT.get(vote.content_state, vote.content_state)}",
            sign_in, vote.reason or "")


def _decision_check(votes: list[GateSignatureOut]) -> Mark:
    if not votes:
        return Mark("none", "No decision at a gate")
    if any(vote.content_state == "content_changed" for vote in votes):
        return Mark("fail", "The input of a decision CHANGED after it was made")
    if all(vote.content_state == "valid" for vote in votes):
        return Mark("ok", f"Every decision made on the input shown, unchanged since ({len(votes)})")
    return Mark("none", "Inputs of decisions cleared with the content, or kept without a checksum")


def _signature_check(votes: list[GateSignatureOut]) -> Mark:
    signatures = [vote for vote in votes if vote.is_electronic_signature]
    if not signatures:
        return Mark("none", "No electronic signature in this run")
    invalid = sum(not vote.signed for vote in signatures)
    if invalid:
        return Mark("fail", f"Electronic signature NOT VALID: {invalid} of {len(signatures)}")
    return Mark("ok", f"Every electronic signature valid ({len(signatures)})")


def _checks(report: RunReportOut) -> Checks:
    """The verdicts a reader looks for first, each with its tick, cross or dash."""
    sealed, steps = report.seal, report.steps
    seal_check = _SEAL_CHECK[sealed.state]
    if sealed.problems:
        seal_check = Mark(seal_check.state, f"{seal_check.text}: {', '.join(sealed.problems)}")
    done = sum(step.status == "complete" for step in steps)
    failed = [step.node_ref for step in steps if step.status in _ENDED_BADLY]
    if failed:
        step_check = Mark("fail", f"Step did not complete: {', '.join(failed)}")
    elif steps and done == len(steps):
        step_check = Mark("ok", f"Every step completed ({done} of {len(steps)})")
    else:
        step_check = Mark("none", f"{done} of {len(steps)} steps completed")
    votes = [vote for step in steps for vote in (step.signatures or [])]
    loops = (Mark("fail", "Loop ran out: " + ", ".join(
        f"{loop.from_ref} → {loop.to_ref} after {loop.loop_limit}"
        for loop in report.exhausted_loops)) if report.exhausted_loops
        else Mark("ok", "No loop ran out"))
    return Checks((seal_check, step_check, _decision_check(votes), _signature_check(votes),
                   loops, Mark("ok", f"This retrieval is recorded (audit entry "
                                     f"{report.retrieval_id})")))


def _cover(report: RunReportOut, names: Mapping[Any, str]) -> list[Block]:
    """Page one: the run at a glance, its verdicts, and the lines to sign."""
    run, sealed = report.run, report.seal
    content = (f"cleared {when(run.content_purged_at)}" if run.content_purged_at
               else "present")
    blocks: list[Block] = [
        Heading(1, "Run report"),
        Para(f"{report.workflow_name or run.workflow_id} · run {run.id}", "note"),
        Facts((("Workflow", f"{report.workflow_name or '—'} (version {run.workflow_version})"),
               ("Status", _status(run.status)),
               ("Started by", or_dash(report.started_by or run.actor_id)),
               ("Started", when(run.started_at)), ("Completed", when(run.completed_at)),
               ("Content", content), ("Report generated", when(report.generated_at)))),
        Heading(2, "Checks"), _checks(report),
        Heading(2, "Steps"),
    ]
    if report.steps:
        blocks.append(Table(("#", "Step", "Type", "Status", "Model", "Completed"), tuple(
            (str(n), step.node_ref, step.node_type, _status(step.status),
             or_dash(step.model_used), when(step.completed_at))
            for n, step in enumerate(report.steps, start=1))))
    else:
        blocks.append(Para("No step ran.", "note"))
    decisions = tuple(
        (step.node_ref, _who(vote, names), _decision(vote.decision), when(vote.cast_at),
         _INPUT_MARK.get(vote.content_state, Mark("none", vote.content_state)),
         _signature_mark(vote))
        for step in report.steps for vote in (step.signatures or []))
    if decisions:
        blocks += [Heading(2, "Decisions"),
                   Table(("Gate", "Who", "Decision", "When", "Input", "Signature"), decisions)]
    blocks.append(Heading(2, "Signature on paper"))
    if sealed.state in SIGNABLE:
        blocks += [
            Para(f"This signature refers to run {run.id} as sealed at "
                 f"{when(sealed.sealed_at)}: trace SHA-256 {sealed.trace_sha256}, content "
                 f"SHA-256 {sealed.content_sha256}. cc verify reports any later change to "
                 "the record; a changed record voids this signature."),
            SignLines(("Name", "Meaning", "Date", "Signature"))]
    else:
        blocks.append(Para(f"Not offered: {STATE_TEXT[sealed.state]}", "warn"))
    return blocks


def _step(number: int, step: NodeExecutionOut, names: Mapping[Any, str]) -> list[Block]:
    title = f"{number}. {step.node_ref} — {step.node_type}"
    if step.name:
        title += f" ({step.name})"
    blocks: list[Block] = [Heading(3, title), Facts((
        ("Status", _status(step.status)), ("Pass", str(step.iteration)),
        ("Model", or_dash(step.model_used)), ("Block versions", _block_versions(step)),
        ("Started", when(step.started_at)), ("Completed", when(step.completed_at))),
        mono=frozenset({"Model", "Block versions"}))]
    if step.input_sha256 is not None or step.input is not None:
        blocks += [Heading(4, "Input decided on"), Code(as_json(step.input)),
                   Para(f"SHA-256 {or_dash(step.input_sha256)}", "note")]
    if step.output is not None:
        blocks += [Heading(4, "Output"), Code(as_json(step.output))]
    if step.error_message:
        blocks += [Heading(4, "Error"), Code(step.error_message)]
    if step.signatures is not None:
        blocks.append(Heading(4, "Decisions"))
        if step.signatures:
            blocks.append(Table(
                ("Signer", "Decision · meaning", "Cast at", "State", "Sign-in", "Reason"),
                tuple(_signature_row(vote, names) for vote in step.signatures)))
        else:
            blocks.append(Para("No decision at this pass.", "note"))
    return blocks


def _trail(report: RunReportOut) -> Table:
    rows = []
    for entry in report.audit_trail:
        who = entry.actor_name or ("system" if entry.actor_id is None else str(entry.actor_id))
        if entry.actor_role:
            who = f"{who} ({entry.actor_role})"
        rows.append((when(entry.created_at), entry.action, who, as_json(entry.payload)))
    return Table(("Time", "Action", "Who", "Details"), tuple(rows), code=frozenset({3}))


def _appendix(report: RunReportOut, names: Mapping[Any, str]) -> list[Block]:
    """Everything in detail: the seal, the run with its stored data, every step, the trail."""
    run, sealed = report.run, report.seal
    integrity: list[tuple[str, Cell]] = [
        ("Sealed at", when(sealed.sealed_at)),
        ("Form · algorithm", f"{or_dash(sealed.form)} · {or_dash(sealed.algorithm)}"),
        ("Trace checksum", or_dash(sealed.trace_sha256)),
        ("Content checksum", or_dash(sealed.content_sha256))]
    if sealed.problems:
        integrity.append(("Found", ", ".join(sealed.problems)))
    blocks: list[Block] = [
        Heading(2, "Appendix A — the run in detail"),
        Heading(3, "Integrity"),
        Para(STATE_TEXT[sealed.state], _TONE.get(sealed.state, "note")),
        Facts(tuple(integrity), mono=frozenset({"Trace checksum", "Content checksum"})),
        Heading(3, "Run"),
        Facts((("Run", str(run.id)),
               ("Workflow", f"{report.workflow_name or '—'} ({run.workflow_id})"),
               ("Version run", str(run.workflow_version)), ("Status", _status(run.status)),
               ("Started by", or_dash(report.started_by or run.actor_id)),
               ("Created", when(run.created_at)), ("Started", when(run.started_at)),
               ("Completed", when(run.completed_at)),
               ("Started by run", or_dash(run.parent_run_id)),
               ("Content cleared", when(run.content_purged_at))),
              mono=frozenset({"Run", "Started by run"})),
        Heading(4, "Input"), Code(as_json(run.input_data)),
    ]
    if run.result is not None:
        blocks += [Heading(4, "Result"), Code(as_json(run.result))]
    if run.error_message:
        blocks += [Heading(4, "Error"), Code(run.error_message)]
    for number, step in enumerate(report.steps, start=1):
        blocks += _step(number, step, names)
    if report.exhausted_loops:
        blocks += [Heading(3, "Loops that ran out"), Table(
            ("From", "Back to", "Limit"),
            tuple((loop.from_ref, loop.to_ref, str(loop.loop_limit))
                  for loop in report.exhausted_loops))]
    blocks += [Heading(2, "Appendix B — audit trail"), _trail(report)]
    return blocks


def document(report: RunReportOut) -> list[Block]:
    """What the report says, in order, as plain text: the one source of all three forms.

    A cover page to read at a glance and to sign — the run's verdicts with a
    tick or a cross, its steps and decisions in short — and after it the
    appendix with everything in detail, the stored data as JSON and the audit
    trail with its payloads.
    """
    # Who is who, as the trail names them: read once with the report, never stored.
    names = {entry.actor_id: entry.actor_name for entry in report.audit_trail
             if entry.actor_id is not None and entry.actor_name}
    return [*_cover(report, names), PageBreak(), *_appendix(report, names), Para(
        f"Generated {when(report.generated_at)}. This retrieval is recorded as audit entry "
        f"{report.retrieval_id}, the last entry of the trail above. Values appear with the "
        "run's placeholders, as stored and as signed. A readable copy: the record is the run "
        "in the installation, and its electronic copy is the JSON form of this report.",
        "note")]


# ── the three readable forms ──────────────────────────────────────────────────

def render_html(report: RunReportOut) -> str:
    """The report as one page to read and print, with nothing to load or run."""
    return readable.html(f"Run report {report.run.id}", document(report))


def render_markdown(report: RunReportOut) -> str:
    """The report as Markdown text: for a review in a repository or a ticket."""
    return readable.markdown(document(report))


def render_pdf(report: RunReportOut) -> bytes:
    """The report as an A4 PDF with its fonts embedded, the same bytes for the same report.

    When it was made is printed on it, from the audit entry that records it.
    """
    label = f"Run report {report.run.id}"
    return readable.pdf(document(report), title=label, subject=report.seal.state,
                        footer=f"{label} · {report.seal.state}")


def render(report: RunReportOut, report_format: str) -> tuple[bytes, str]:
    """The report in a readable form, as bytes and its media type."""
    if report_format == "html":
        return render_html(report).encode("utf-8"), MEDIA_TYPES["html"]
    if report_format == "md":
        return render_markdown(report).encode("utf-8"), MEDIA_TYPES["md"]
    if report_format == "pdf":
        return render_pdf(report), MEDIA_TYPES["pdf"]
    msg = f"not a readable form: {report_format!r}"
    raise ValueError(msg)
