"""
tests/integration/test_run_report_db.py

The readable report of a run on a real PostgreSQL (CHY-287).

What only the database shows:

  - who gets it: a reviewer who sees the run; a reviewer who does not gets the
    answer the run's own route gives, a contributor gets 403 — and neither
    leaves an entry behind
  - that every retrieval is recorded before it is returned, with the format
    and the seal's state and checksums, and that the report carries that entry
    as the last of its trail
  - that the report says what `cc verify` says about the same run: unchanged,
    a changed output, a changed model, content cleared by hand or by the
    purge — each change made as the application role could make it, in a
    transaction that is rolled back
  - `cc report run`: as the installation, recorded without a person

The fixtures and the workflow are test_run_seal_db's: a run that waits at a
gate, decided by the reviewer.
"""
from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest

from contexts.orchestration import service as orchestration
from contexts.orchestration import store
from contexts.orchestration.errors import RunNotFound
from contexts.orchestration.schema import OversightDecision
from kernel import retention
from kernel.audit import target_ref
from kernel.errors import AccessDenied
from kernel.identity import resolve_actor
from tests.integration.conftest import _database_url
from tests.integration.test_run_placeholders_db import (  # noqa: F401 -- fixtures
    _engine,
    echo,
    people,
)
from tests.integration.test_run_seal_db import _as_the_application, _seals, _waiting

pytestmark = pytest.mark.integration


async def _retrievals(pool, run_id: UUID) -> list[dict]:
    rows = await pool.fetch(
        "SELECT id, actor_id, payload::text AS payload FROM audit_log "
        "WHERE action = 'workflow.run_report_exported' AND target_ref = $1 ORDER BY created_at",
        target_ref("workflow_run", run_id))
    return [{"id": r["id"], "actor_id": r["actor_id"], **json.loads(r["payload"])} for r in rows]


@pytest.fixture
async def finished(pool, system_pool, owner_pool, scope, echo, people) -> UUID:  # noqa: F811
    run_id = await _waiting(pool, system_pool, owner_pool, scope, echo, people)
    await orchestration.record_oversight(
        pool, people.reviewer, run_id, OversightDecision(decision="approved", reason="geprüft"),
        engine=_engine(pool, system_pool))
    return run_id


class TestWhoGetsIt:
    @pytest.mark.req("REQ-AUDIT-013")
    async def test_a_reviewer_who_sees_the_run_gets_the_whole_record(
            self, pool, system_pool, finished, people):  # noqa: F811
        out = await orchestration.run_report(pool, people.reviewer, finished,
                                             report_format="json")

        assert out.run.id == finished and out.run.status == "complete"
        assert out.workflow_name == f"it v{out.run.workflow_version}"
        assert [step.node_ref for step in out.steps] == ["draft", "revise", "approve"]
        assert all(step.model_used for step in out.steps[:2]), "the model of every call"
        [vote] = out.steps[-1].signatures
        assert (vote.decision, vote.reason, vote.content_state) == (
            "approved", "geprüft", "valid")
        actions = [entry.action for entry in out.audit_trail]
        assert actions[0] == "workflow.run_started"
        assert {"workflow.run_oversight_decided", "workflow.run_sealed"} <= set(actions)
        assert all(entry.actor_name for entry in out.audit_trail if entry.actor_id is not None)

    @pytest.mark.req("REQ-AUDIT-013")
    async def test_the_seal_is_the_one_written_at_the_end(
            self, pool, system_pool, finished, people):  # noqa: F811
        out = await orchestration.run_report(pool, people.reviewer, finished,
                                             report_format="json")
        [sealed] = await _seals(system_pool, finished)
        assert out.seal.state == "unchanged" and out.seal.problems == []
        assert (out.seal.trace_sha256, out.seal.content_sha256) == (
            sealed["trace_sha256"], sealed["content_sha256"])

    @pytest.mark.req("REQ-AUDIT-014")
    async def test_every_retrieval_is_recorded_and_is_the_last_entry_of_its_trail(
            self, pool, system_pool, finished, people):  # noqa: F811
        out = await orchestration.run_report(pool, people.reviewer, finished,
                                             report_format="html")
        reviewer = await resolve_actor(pool, people.reviewer)

        [recorded] = await _retrievals(system_pool, finished)
        assert recorded["id"] == out.retrieval_id == out.audit_trail[-1].id
        assert recorded["actor_id"] == reviewer.id
        assert recorded["format"] == "html"
        assert recorded["seal"]["state"] == "unchanged"
        assert recorded["seal"]["trace_sha256"] == out.seal.trace_sha256
        assert out.generated_at == out.audit_trail[-1].created_at

        await orchestration.run_report(pool, people.reviewer, finished, report_format="json")
        assert [r["format"] for r in await _retrievals(system_pool, finished)] == ["html", "json"]

    @pytest.mark.req("REQ-AUDIT-013")
    async def test_a_reviewer_who_does_not_see_the_run_gets_not_found_and_leaves_nothing(
            self, pool, system_pool, finished, people):  # noqa: F811
        with pytest.raises(RunNotFound):
            await orchestration.run_report(pool, people.stranger, finished,
                                           report_format="json")
        assert await _retrievals(system_pool, finished) == []

    @pytest.mark.req("REQ-AUDIT-013")
    async def test_below_reviewer_it_is_refused_and_leaves_nothing(
            self, pool, system_pool, finished, people):  # noqa: F811
        """The starter sees the run (GET …/nodes) — but not its audit trail, which
        the report carries (CHY-286), so not the report either."""
        await orchestration.run_nodes(pool, people.starter, finished)
        with pytest.raises(AccessDenied):
            await orchestration.run_report(pool, people.starter, finished,
                                           report_format="json")
        assert await _retrievals(system_pool, finished) == []

    @pytest.mark.req("REQ-AUDIT-013")
    async def test_a_run_that_does_not_exist_is_not_found(self, pool, people):  # noqa: F811
        with pytest.raises(RunNotFound):
            await orchestration.run_report(pool, people.reviewer, uuid4(), report_format="json")


class TestWhatTheSealSays:
    """The same changes test_run_seal_db makes, read through the report."""

    async def _report(self, conn, run_id: UUID):
        return await orchestration.build_report(conn, run_id, actor_id=None,
                                                report_format="json")

    @pytest.mark.req("REQ-AUDIT-013")
    async def test_a_run_waiting_at_its_gate_has_no_seal_yet(
            self, pool, system_pool, owner_pool, scope, echo, people):  # noqa: F811
        run_id = await _waiting(pool, system_pool, owner_pool, scope, echo, people)
        out = await orchestration.run_report(pool, people.reviewer, run_id,
                                             report_format="json")
        assert out.seal.state == "not_ended"
        assert out.seal.trace_sha256 is None and out.seal.content_sha256 is None

    @pytest.mark.req("REQ-AUDIT-013")
    async def test_a_changed_output_shows(self, system_pool, finished):
        async with _as_the_application(system_pool) as conn:
            untouched = await self._report(conn, finished)
            await conn.execute(
                "UPDATE node_executions SET output_data = '{\"content\": \"anders\"}' "
                "WHERE run_id = $1 AND output_data IS NOT NULL", finished)
            changed = await self._report(conn, finished)
        assert untouched.seal.state == "unchanged", "counter-probe"
        assert changed.seal.state == "changed"
        assert changed.seal.problems == ["run_content_changed"]
        assert changed.seal.trace_sha256 == untouched.seal.trace_sha256, "the sealed one"

    @pytest.mark.req("REQ-AUDIT-013")
    async def test_a_changed_model_shows(self, system_pool, finished):
        async with _as_the_application(system_pool) as conn:
            await conn.execute(
                "UPDATE node_executions SET model_used = 'ein-anderes-modell' "
                "WHERE run_id = $1 AND model_used IS NOT NULL", finished)
            changed = await self._report(conn, finished)
        assert (changed.seal.state, changed.seal.problems) == ("changed", ["run_trace_changed"])

    @pytest.mark.req("REQ-AUDIT-013")
    async def test_content_cleared_by_hand_shows_and_by_the_purge_does_not(
            self, system_pool, finished):
        async with _as_the_application(system_pool) as conn:
            await store.clear_run_content(conn, [finished])
            by_hand = await self._report(conn, finished)
            await retention.record_purge(
                conn, {"workflow_runs_cleared": 1},
                retention.Periods(installation={}, by_scope={}),
                affected={"workflow_runs_cleared": [finished]})
            by_the_purge = await self._report(conn, finished)
        assert (by_hand.seal.state, by_hand.seal.problems) == (
            "changed", ["run_cleared_unaccounted"])
        assert (by_the_purge.seal.state, by_the_purge.seal.problems) == ("content_cleared", [])
        assert by_the_purge.run.content_purged_at is not None


class TestTheCommand:
    @pytest.mark.req("REQ-AUDIT-014")
    async def test_cc_report_run_prints_the_page_and_records_it_without_a_person(
            self, system_pool, finished):
        from cli import report

        page = (await report.run(_database_url(), finished, report_format="html")).decode()

        assert str(finished) in page and "Unchanged since the run ended" in page
        [recorded] = await _retrievals(system_pool, finished)
        assert recorded["actor_id"] is None and recorded["format"] == "html"
        assert str(recorded["id"]) in page, "the page names its own entry"

    @pytest.mark.req("REQ-AUDIT-014")
    async def test_cc_report_run_writes_a_pdf_of_a_real_run(self, system_pool, finished):
        import io

        from pypdf import PdfReader

        from cli import report

        data = await report.run(_database_url(), finished, report_format="pdf")

        text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages)
        assert str(finished) in "".join(text.split())
        assert [r["format"] for r in await _retrievals(system_pool, finished)] == ["pdf"]

    async def test_a_run_that_does_not_exist_gives_nothing(self):
        from cli import report

        assert await report.run(_database_url(), uuid4(), report_format="json") is None
