"""
tests/test_run_report.py

The readable report of a run without a database (CHY-287): what the seal says,
the page, and the route.

  - the state of the seal is `cc verify`'s judgement for one run, for every
    outcome it has — and a run without a seal says why it has none
  - each form escapes everything that came from a model or a person on its own
    terms — a model's answer, a reason, a name, a payload reach it as text, never
    as markup. The failure cases: a script for the page, embedded HTML and a fence
    of its own for the Markdown, an image tag naming a file on disk for the PDF
  - the PDF embeds its fonts and prints what Latin-1 does not have
  - the page offers a line to sign on paper only for a record that is sealed
    and unchanged, and names it by the seal's checksums
  - the route answers JSON by default, the page with a policy that lets it
    load and run nothing, and refuses any other format

The database side — who gets it, the record of each retrieval, the seal read
from real rows — is tests/integration/test_run_report_db.py.
"""
from __future__ import annotations

import copy
import io
import re
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

from api.deps import CurrentUser, require_auth
from api.main import app
from api.v1.workflows import REPORT_PAGE_POLICY
from contexts.orchestration import report as report_page
from contexts.orchestration import seal
from contexts.orchestration import service as orchestration
from contexts.orchestration.schema import (
    GateSignatureOut,
    NodeExecutionOut,
    RunReportOut,
    RunSealOut,
    WorkflowRunOut,
)
from core.db import get_pool
from kernel.audit_events import EVENTS, Actor
from kernel.audit_search import AuditTrailEntry
from tests.conftest import as_caller
from tests.test_run_seal import _T0, _cleared, _record

_SCRIPT = "<script>alert('x')</script>"
_ENDED = _T0 + timedelta(minutes=5)


def _entry(record, *, sealed_from=None, form=seal.FORM) -> seal.SealEntry:
    run_id = record["workflow_runs"][0]["id"]
    payload = {**seal.seal(sealed_from or record).payload("complete"), "form": form}
    return seal.SealEntry(run_id, payload, _ENDED)


# ── what the seal says ────────────────────────────────────────────────────────

class TestTheSealsState:
    @pytest.mark.req("REQ-AUDIT-013")
    def test_an_untouched_run_is_unchanged_and_shows_its_checksums(self):
        record = _record()
        sealed = seal.seal(record)
        out = report_page.seal_now([_entry(record)], record, seal.Accounted(), ended=True)
        assert (out.state, out.problems) == ("unchanged", [])
        assert (out.trace_sha256, out.content_sha256) == (sealed.trace_sha256,
                                                          sealed.content_sha256)
        assert (out.sealed_at, out.form, out.algorithm) == (_ENDED, seal.FORM, "sha256")

    @pytest.mark.req("REQ-AUDIT-013")
    def test_a_changed_output_and_a_changed_model_are_named(self):
        record = _record()
        changed = copy.deepcopy(record)
        changed["node_executions"][0]["output_data"] = '{"content": "anders"}'
        changed["node_executions"][0]["model_used"] = "ein-anderes-modell"
        out = report_page.seal_now([_entry(changed, sealed_from=record)], changed,
                                   seal.Accounted(), ended=True)
        assert out.state == "changed"
        assert out.problems == [seal.CONTENT_CHANGED, seal.TRACE_CHANGED]
        assert out.trace_sha256 == seal.seal(record).trace_sha256, "the checksum as sealed"

    @pytest.mark.req("REQ-AUDIT-013")
    def test_content_cleared_by_the_purge_is_not_a_change_and_by_hand_it_is(self):
        record = _record()
        run_id = record["workflow_runs"][0]["id"]
        cleared = _cleared(copy.deepcopy(record))
        entry = _entry(cleared, sealed_from=record)
        by_purge = report_page.seal_now([entry], cleared,
                                        seal.Accounted(cleared=frozenset({run_id})), ended=True)
        by_hand = report_page.seal_now([entry], cleared, seal.Accounted(), ended=True)
        assert (by_purge.state, by_purge.problems) == ("content_cleared", [])
        assert (by_hand.state, by_hand.problems) == ("changed", [seal.CLEARED_UNACCOUNTED])

    @pytest.mark.req("REQ-AUDIT-013")
    def test_a_purge_that_named_its_runs_by_hash_leaves_it_unconfirmed(self):
        record = _record()
        cleared = _cleared(copy.deepcopy(record))
        hidden = seal.Accounted(hashed_until=_ENDED + timedelta(days=31))
        out = report_page.seal_now([_entry(cleared, sealed_from=record)], cleared, hidden,
                                   ended=True)
        assert (out.state, out.problems) == ("unconfirmed", [])

    @pytest.mark.req("REQ-AUDIT-013")
    def test_a_form_this_version_cannot_compute_is_not_called_a_change(self):
        record = _record()
        out = report_page.seal_now([_entry(record, form=seal.FORM + 1)], record,
                                   seal.Accounted(), ended=True)
        assert (out.state, out.problems) == ("form_unknown", [seal.FORM_UNKNOWN])

    @pytest.mark.req("REQ-AUDIT-013")
    @pytest.mark.parametrize(("ended", "state"), [(False, "not_ended"), (True, "not_sealed")])
    def test_without_a_seal_the_report_says_why_and_shows_no_checksum(self, ended, state):
        out = report_page.seal_now([], None, seal.Accounted(), ended=ended)
        assert out.state == state
        assert out.trace_sha256 is None and out.content_sha256 is None

    def test_every_state_has_its_sentence(self):
        assert set(report_page.STATE_TEXT) == set(RunSealOut.model_fields["state"]
                                                  .annotation.__args__)


# ── the page ──────────────────────────────────────────────────────────────────

def _report(*, state: str = "unchanged", text: str = "Entwurf") -> RunReportOut:
    """A complete report whose every text from a model or a person is `text`."""
    run_id, gate_actor = uuid4(), uuid4()
    sealed = (RunSealOut(state=state, sealed_at=_ENDED, form=1, algorithm="sha256",
                         trace_sha256="a" * 64, content_sha256="b" * 64)
              if state not in ("not_ended", "not_sealed") else RunSealOut(state=state))
    vote = GateSignatureOut(
        actor_id=gate_actor, decision="approved", reason=text, cast_at=_ENDED,
        meaning="approval", is_electronic_signature=True, signer_name=text,
        signer_username="emustermann", signer_role="reviewer", content_sha256="c" * 64,
        content_state="valid", signed=True, authenticated_at=_ENDED - timedelta(minutes=1),
        authentication_methods=["pwd", "otp"])
    steps = [
        NodeExecutionOut(node_ref="compose", node_type="context_compose", iteration=1,
                         status="complete", started_at=_T0, completed_at=_T0,
                         output={"prompt": text, "block_versions": {"blk-1": 3}}),
        NodeExecutionOut(node_ref="draft", node_type="llm_call", name=text, iteration=1,
                         status="complete", model_used="gemma3:4b", started_at=_T0,
                         completed_at=_T0, output={"content": text}),
        NodeExecutionOut(node_ref="approve", node_type="human_review", iteration=1,
                         status="complete", started_at=_T0, completed_at=_ENDED,
                         output={"decision": "approved"}, input={"content": text},
                         input_sha256="c" * 64, signatures=[vote]),
    ]
    retrieval = uuid4()
    trail = [AuditTrailEntry(id=uuid4(), actor_id=gate_actor, actor_role="reviewer",
                             action="workflow.run_oversight_decided",
                             target_ref=f"workflow_run:{run_id}",
                             payload={"reason": text}, created_at=_ENDED, actor_name=text),
             AuditTrailEntry(id=retrieval, actor_id=None, action="workflow.run_report_exported",
                             target_ref=f"workflow_run:{run_id}",
                             payload={"format": "html"}, created_at=_ENDED + timedelta(days=1))]
    return RunReportOut(
        retrieval_id=retrieval, generated_at=_ENDED + timedelta(days=1),
        run=WorkflowRunOut(id=run_id, workflow_id=uuid4(), workflow_version=2,
                           status="complete", actor_id=uuid4(), input_data={"letter": text},
                           result={"content": text}, created_at=_T0, started_at=_T0,
                           completed_at=_ENDED),
        workflow_name="Kreditanalyse v2", started_by=text, steps=steps, seal=sealed,
        audit_trail=trail)


def _with_vote(built: RunReportOut, **changes) -> RunReportOut:
    """The report with the gate's one decision changed."""
    gate = built.steps[-1]
    vote = gate.signatures[0].model_copy(update=changes)
    return built.model_copy(update={
        "steps": [*built.steps[:-1], gate.model_copy(update={"signatures": [vote]})]})


class TestThePage:
    @pytest.mark.req("REQ-AUDIT-013")
    def test_it_names_model_block_versions_signer_and_checksums(self):
        page = report_page.render_html(_report())
        for expected in ("Kreditanalyse v2", "gemma3:4b",
                         "emustermann", "approval", "electronic signature, valid · input unchanged",
                         "pwd, otp", "blk-1 v3",
                         "a" * 64, "b" * 64, "c" * 64, "2026-12-01 08:05:00 UTC",
                         "workflow.run_report_exported"):
            assert expected in page, expected

    @pytest.mark.req("REQ-AUDIT-013")
    def test_markup_from_a_model_or_a_person_arrives_as_text(self):
        """The failure case: every text a model or a person wrote carries a script.
        None of them may reach the page as markup."""
        page = report_page.render_html(_report(text=_SCRIPT))
        assert "<script" not in page.lower()
        assert "&lt;script&gt;" in page
        quote_free = report_page.render_html(_report(text='"><img src=x onerror=alert(1)>'))
        assert "<img" not in quote_free and "&quot;&gt;&lt;img" in quote_free

    @pytest.mark.req("REQ-AUDIT-013")
    def test_it_loads_nothing_from_anywhere(self):
        page = report_page.render_html(_report())
        for tag in ("<script", "<link", "<img", "<iframe", "src=", "http://", "https://"):
            assert tag not in page, tag

    @pytest.mark.req("REQ-AUDIT-013")
    @pytest.mark.parametrize("state", sorted(report_page.SIGNABLE))
    def test_a_sealed_unchanged_record_gets_a_line_to_sign_naming_its_checksums(self, state):
        page = report_page.render_html(_report(state=state))
        block = page[page.index("Signature on paper"):]
        assert "a" * 64 in block and "b" * 64 in block
        assert "<b>Signature</b>" in block

    @pytest.mark.req("REQ-AUDIT-013")
    @pytest.mark.parametrize("state", ["changed", "unconfirmed", "form_unknown",
                                       "not_ended", "not_sealed"])
    def test_any_other_record_gets_none(self, state):
        page = report_page.render_html(_report(state=state))
        block = page[page.index("Signature on paper"):]
        assert "Not offered" in block and "<b>Signature</b>" not in block
        assert report_page.STATE_TEXT[state] in page

    @pytest.mark.req("REQ-AUDIT-013")
    def test_a_decision_outside_gxp_mode_names_the_voter_as_the_trail_does(self):
        built = _with_vote(_report(text="Erika Mustermann"), is_electronic_signature=False,
                           signer_name=None, signer_username=None, signed=False)
        steps = report_page.render_html(built).split("Audit trail")[0]
        assert "Erika Mustermann" in steps and "decision, no electronic signature" in steps
        assert str(built.steps[-1].signatures[0].actor_id) not in steps

    @pytest.mark.req("REQ-AUDIT-013")
    def test_a_signature_over_a_changed_input_reads_as_not_valid(self):
        built = _with_vote(_report(), signed=False, content_state="content_changed")
        page = report_page.render_html(built)
        assert "electronic signature, NOT VALID · INPUT CHANGED since" in page

    def test_the_page_names_the_entry_that_records_it(self):
        built = _report()
        page = report_page.render_html(built)
        assert f"audit entry {built.retrieval_id}, the last entry of the trail" in page

    def test_the_same_report_gives_the_same_page(self):
        built = _report()
        assert report_page.render_html(built) == report_page.render_html(built)


class TestTheCover:
    """Page one: the verdicts with a tick or a cross, the steps and decisions in short,
    the lines to sign; everything in detail after it."""

    @pytest.mark.req("REQ-AUDIT-013")
    def test_an_untouched_run_gets_green_ticks(self):
        cover = report_page.render_html(_report()).split("<div class='page-break'>")[0]
        for verdict in ("Record unchanged since the run ended",
                        "Every step completed (3 of 3)",
                        "Every decision made on the input shown, unchanged since (1)",
                        "Every electronic signature valid (1)", "No loop ran out",
                        "This retrieval is recorded"):
            assert f"mark-ok'>✓</span> {verdict}" in cover, verdict
        assert "mark-ok'>✓</span> approved" in cover, "the decision in the table"

    @pytest.mark.req("REQ-AUDIT-013")
    def test_a_changed_record_and_a_changed_input_get_a_red_cross(self):
        built = _with_vote(_report(state="changed"), signed=False,
                           content_state="content_changed")
        cover = report_page.render_html(built).split("<div class='page-break'>")[0]
        for verdict in ("Record CHANGED after the run ended",
                        "The input of a decision CHANGED after it was made",
                        "Electronic signature NOT VALID: 1 of 1"):
            assert f"mark-fail'>✗</span> {verdict}" in cover, verdict
        assert "mark-ok'>✓</span> Record unchanged" not in cover

    @pytest.mark.req("REQ-AUDIT-013")
    def test_in_the_pdf_the_cover_is_page_one_and_the_data_follows(self):
        pages = PdfReader(io.BytesIO(report_page.render_pdf(_report()))).pages
        first = pages[0].extract_text()
        assert "Checks" in first and "Signature on paper" in first
        assert "Appendix A" not in first and '"content"' not in first, "no JSON on the cover"
        assert "Appendix A" in pages[1].extract_text()

    def test_markdown_ticks_and_breaks_before_the_appendix(self):
        text = report_page.render_markdown(_report())
        assert "- ✅ Record unchanged since the run ended" in text
        cover, appendix = text.split("\n\n---\n\n", 1)
        assert "Appendix A" not in cover and "Appendix A" in appendix


class TestTheMarkdown:
    @pytest.mark.req("REQ-AUDIT-013")
    def test_it_says_what_the_page_says(self):
        text = report_page.render_markdown(_report())
        for expected in ("# Run report", "## Integrity", "gemma3:4b", "blk-1 v3",
                         "a" * 64, "b" * 64, "emustermann", "**Signature:**",
                         r"workflow.run\_report\_exported"):
            assert expected in text, expected

    @pytest.mark.req("REQ-AUDIT-013")
    def test_html_in_text_is_escaped_and_stored_data_cannot_leave_its_fence(self):
        """The failure case: every text a model or a person wrote closes a fence of
        three backticks and opens HTML of its own. Outside the fences, nothing of
        it may stand as markup; inside, the fence must be longer than its own."""
        breakout = "```\n<script>alert(1)</script>\n```"
        text = report_page.render_markdown(_report(text=breakout))

        assert re.search(r"^`{4,}$", text, flags=re.M), "no fence longer than the answer's"
        outside = re.sub(r"^(`{3,})$.*?^\1$", "", text, flags=re.M | re.S)
        assert r"\<script\>" in outside, "the text outside the fences, escaped"
        assert "<script" not in outside.replace(r"\<script", ""), "HTML outside a fence"
        assert "```\n<script" not in outside, "a fence of the answer's own"


def _pdf_text(data: bytes) -> str:
    return "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages)


class TestThePdf:
    @pytest.mark.req("REQ-AUDIT-013")
    def test_it_is_a_pdf_that_says_what_the_page_says(self):
        data = report_page.render_pdf(_report())
        assert data.startswith(b"%PDF-")
        text = _pdf_text(data)
        for expected in ("Run report", "Integrity", "gemma3:4b", "blk-1 v3", "a" * 64,
                         "emustermann", "Signature", "workflow.run_report_exported"):
            assert expected in text, expected

    @pytest.mark.req("REQ-AUDIT-013")
    def test_markup_is_printed_and_no_file_is_read(self, tmp_path):
        """The failure case: reportlab follows <img src=…> in a paragraph. A
        picture on disk named in a model's answer must be printed as text, not
        embedded."""
        picture = tmp_path / "secret.png"
        from PIL import Image

        Image.new("RGB", (4, 4), "red").save(picture)
        attack = f'<img src="{picture}" width="40" height="40"/><font color="red">x</font>'
        data = report_page.render_pdf(_report(text=attack))
        reader = PdfReader(io.BytesIO(data))
        assert not any(page.images for page in reader.pages), "an image was embedded"
        printed = "".join(_pdf_text(data).split())
        assert "".join(f'<img src="{picture}"'.split()) in printed, "the tag, as text"

    @pytest.mark.req("REQ-AUDIT-013")
    def test_it_embeds_its_fonts_and_prints_beyond_latin_1(self):
        data = report_page.render_pdf(_report(text="Prüfung → Ergebnis ≥ 3 € Σ"))
        assert "Prüfung → Ergebnis ≥ 3 € Σ" in _pdf_text(data)
        fonts = {str(font["/BaseFont"]) for page in PdfReader(io.BytesIO(data)).pages
                 for font in page["/Resources"]["/Font"].values()}
        assert fonts and all("DejaVu" in name for name in fonts), fonts

    @pytest.mark.req("REQ-AUDIT-013")
    def test_a_long_reason_and_a_long_output_run_over_pages(self):
        """A table row cannot split across pages; the PDF must not set one that
        would have to."""
        data = report_page.render_pdf(_report(text="Begründung. " * 1500))
        assert len(PdfReader(io.BytesIO(data)).pages) > 3

    def test_the_same_report_gives_the_same_file(self):
        built = _report()
        assert report_page.render_pdf(built) == report_page.render_pdf(built)


# ── the record of a retrieval ─────────────────────────────────────────────────

class TestTheEntry:
    @pytest.mark.req("REQ-AUDIT-014")
    def test_it_holds_the_format_and_the_seal_and_no_content(self):
        sealed = _report().seal
        payload = report_page.audit_payload("html", sealed)
        assert payload == {"format": "html", "seal": sealed.model_dump(mode="json")}
        assert set(payload["seal"]) == {"state", "sealed_at", "form", "algorithm",
                                        "trace_sha256", "content_sha256", "problems"}

    @pytest.mark.req("REQ-AUDIT-014")
    def test_the_catalog_knows_it_from_a_person_and_from_the_installation(self):
        event = EVENTS["workflow.run_report_exported"]
        assert event.actor is Actor.EITHER
        assert event.targets == ("workflow_run",)
        assert event.fields == ("format", "seal")


# ── the route ─────────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    built = _report(text=_SCRIPT)
    served = AsyncMock(return_value=built)
    monkeypatch.setattr(orchestration, "run_report", served)
    app.dependency_overrides[require_auth] = as_caller(CurrentUser(sub="r", username="r"))
    app.dependency_overrides[get_pool] = lambda: None
    yield TestClient(app), served, built
    app.dependency_overrides.pop(require_auth, None)
    app.dependency_overrides.pop(get_pool, None)


class TestTheRoute:
    @pytest.mark.req("REQ-AUDIT-013")
    def test_json_by_default(self, client):
        http, served, built = client
        resp = http.get(f"/v1/workflows/runs/{built.run.id}/report")
        assert resp.status_code == 200, resp.text
        assert resp.json()["retrieval_id"] == str(built.retrieval_id)
        assert served.await_args.kwargs == {"report_format": "json"}

    @pytest.mark.req("REQ-AUDIT-013")
    def test_the_page_comes_with_a_policy_that_lets_it_load_and_run_nothing(self, client):
        http, served, built = client
        resp = http.get(f"/v1/workflows/runs/{built.run.id}/report", params={"format": "html"})
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("text/html")
        assert resp.headers["content-security-policy"] == REPORT_PAGE_POLICY
        assert "default-src 'none'" in REPORT_PAGE_POLICY
        assert "script-src" not in REPORT_PAGE_POLICY, "scripts fall under default-src 'none'"
        assert "<script" not in resp.text.lower()
        assert served.await_args.kwargs == {"report_format": "html"}

    @pytest.mark.req("REQ-AUDIT-013")
    @pytest.mark.parametrize(("form", "media_type"), [("md", "text/markdown"),
                                                       ("pdf", "application/pdf")])
    def test_the_other_readable_forms(self, client, form, media_type):
        http, served, built = client
        resp = http.get(f"/v1/workflows/runs/{built.run.id}/report", params={"format": form})
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith(media_type)
        assert resp.headers["content-security-policy"] == REPORT_PAGE_POLICY
        assert f"run-{built.run.id}.{form}" in resp.headers["content-disposition"]
        assert served.await_args.kwargs == {"report_format": form}

    def test_another_format_is_refused_before_anything_is_read(self, client):
        http, served, built = client
        resp = http.get(f"/v1/workflows/runs/{built.run.id}/report", params={"format": "docx"})
        assert resp.status_code == 422
        served.assert_not_awaited()

