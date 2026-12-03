"""
tests/integration/test_run_seal_db.py

The seal of a finished run on a real PostgreSQL (CHY-290).

What only the database shows:

  - every one of the five ends — complete, rejected, cancelled, failed,
    expired — writes `workflow.run_sealed`, and its checksums are what the
    rows give when they are read again, through a connection with the
    application's JSON codec and through one without
  - the columns sealed are the columns of the tables, against the catalog
  - `cc verify`'s check of the seals finds what the application role itself
    could do to a finished run — change an output or a model, clear the
    content, delete the run — and lets the purge's clearing and deletion pass
    when the log names the run

The shared database holds runs other tests changed on purpose (a completed_at
set back to age a run, for one): the checks here judge their own runs only.
What is changed here is changed in a transaction that is rolled back.
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg
import pytest

from cli.oversight import expire
from contexts.orchestration import seal
from contexts.orchestration import service as orchestration
from contexts.orchestration import store
from contexts.orchestration.schema import OversightDecision, RunCancelRequest, WorkflowRunStart
from kernel import acting, retention
from kernel.audit import target_ref
from tests.integration import _gxp
from tests.integration._callers import caller
from tests.integration._signing import ask, sign
from tests.integration.conftest import _database_url
from tests.integration.test_audit_completeness_db import _failing_workflow
from tests.integration.test_gate_expiry_db import DAY, _at_the_gate
from tests.integration.test_gate_expiry_db import _workflow as _gate_workflow
from tests.integration.test_run_placeholders_db import (  # noqa: F401 -- fixtures
    _engine,
    _workflow as _gated_workflow,
    echo,
    people,
)

pytestmark = pytest.mark.integration


async def _seals(pool, run_id: UUID) -> list[dict]:
    rows = await pool.fetch(
        "SELECT payload::text AS payload, created_at FROM audit_log "
        "WHERE action = 'workflow.run_sealed' AND target_ref = $1", target_ref("workflow_run", run_id))
    return [json.loads(row["payload"]) for row in rows]


async def _reads_as_sealed(system_pool, run_id: UUID, sealed: dict) -> None:
    """The rows give the sealed checksums again — on the application's pool,
    with its JSON codec, and on a bare connection without one."""
    async with system_pool.acquire() as conn:
        again = seal.seal(await store.run_record(conn, run_id))
    bare = await acting.connect_as_system(_database_url())
    try:
        without_codec = seal.seal(await store.run_record(bare, run_id))
    finally:
        await bare.close()
    for now in (again, without_codec):
        assert (now.trace_sha256, now.content_sha256) == (
            sealed["trace_sha256"], sealed["content_sha256"])


async def _internal(owner_pool, scope: UUID) -> None:
    """An internal scope: with a limited workflow, one approval releases the
    gate (CHY-223). Left unclassified, both would ask for four eyes."""
    await owner_pool.execute(
        "UPDATE scope_nodes SET privacy_level = 'internal' WHERE id = $1", scope)


async def _waiting(pool, system_pool, owner_pool, scope, echo, people,  # noqa: F811
                   signature_meaning: str | None = None) -> UUID:
    await _internal(owner_pool, scope)
    workflow = await _gated_workflow(pool, scope, risk_class="limited",
                                     signature_meaning=signature_meaning)
    advance = await orchestration.start_workflow_run(
        pool, people.starter, workflow,
        WorkflowRunStart(input_data={"letter": f"Bitte an {echo.name} schreiben."}),
        engine=_engine(pool, system_pool))
    assert advance.run.status == "awaiting_oversight"
    assert await _seals(system_pool, advance.run.id) == [], "sealed before its end"
    return advance.run.id


# ── every end is sealed ───────────────────────────────────────────────────────

class TestEveryEndIsSealed:
    @pytest.mark.req("REQ-AUDIT-009")
    @pytest.mark.parametrize("decision", ["approved", "rejected"])
    async def test_a_decision_that_ends_the_run(self, pool, system_pool, owner_pool, scope,
                                                echo, people, decision):  # noqa: F811
        run_id = await _waiting(pool, system_pool, owner_pool, scope, echo, people)
        out = await orchestration.record_oversight(
            pool, people.reviewer, run_id, OversightDecision(decision=decision, reason="geprüft"),
            engine=_engine(pool, system_pool))

        status = "complete" if decision == "approved" else "rejected"
        assert out.run.status == status
        [sealed] = await _seals(system_pool, run_id)
        assert sealed["status"] == status and sealed["form"] == seal.FORM
        assert sealed["rows"]["review_votes"] == 1
        await _reads_as_sealed(system_pool, run_id, sealed)

    @pytest.mark.req("REQ-AUDIT-009")
    async def test_a_run_a_person_stops(self, pool, system_pool, owner_pool, scope,
                                        echo, people):  # noqa: F811
        run_id = await _waiting(pool, system_pool, owner_pool, scope, echo, people)
        await orchestration.cancel_run(pool, people.starter, run_id,
                                       RunCancelRequest(reason="falsche Akte"),
                                       engine=_engine(pool, system_pool))
        [sealed] = await _seals(system_pool, run_id)
        assert sealed["status"] == "cancelled"
        await _reads_as_sealed(system_pool, run_id, sealed)

    @pytest.mark.req("REQ-AUDIT-009")
    async def test_a_run_the_engine_fails(self, pool, system_pool, scope, echo):  # noqa: F811
        workflow = await _failing_workflow(pool, scope)
        advance = await orchestration.start_workflow_run(
            pool, caller("contributor"), workflow,
            WorkflowRunStart(input_data={"letter": f"Bitte an {echo.name} schreiben."}),
            engine=_engine(pool, system_pool))
        assert advance.run.status == "failed"
        [sealed] = await _seals(system_pool, advance.run.id)
        assert sealed["status"] == "failed"
        await _reads_as_sealed(system_pool, advance.run.id, sealed)

    @pytest.mark.req("REQ-AUDIT-009")
    async def test_a_run_nobody_decided_in_time(self, pool, system_pool, owner_pool, scope):
        workflow = await _gate_workflow(pool, scope, limit=(DAY, "reject"))
        run_id = await _at_the_gate(pool, system_pool, workflow, waited=2 * DAY,
                                    owner_pool=owner_pool)
        await expire(_database_url(), dry_run=False)
        [sealed] = await _seals(system_pool, run_id)
        assert sealed["status"] == "expired"
        await _reads_as_sealed(system_pool, run_id, sealed)

    @pytest.mark.req("REQ-AUDIT-009")
    async def test_a_signature_and_the_requests_at_its_gate_are_sealed(
            self, pool, system_pool, owner_pool, scope, echo, people):  # noqa: F811
        """GxP mode (CHY-280 to CHY-283, merged 01.12.2026): the vote is a
        signature — the signer's name, the sign-in's methods as a text array,
        its time — given under a signing request, and a request made and not
        used stands beside it. All of it is the record the seal covers, and it
        reads back as sealed with the application's codec and without."""
        run_id = await _waiting(pool, system_pool, owner_pool, scope, echo, people,
                                signature_meaning="approval")
        await _gxp.into_gxp_mode(pool, scope)
        nodes = await orchestration.run_nodes(pool, people.reviewer, run_id)
        [gate] = [n for n in nodes.nodes if n.node_type == "human_review"]
        body = OversightDecision(decision="approved", content_sha256=gate.input_sha256,
                                 reason=_gxp.REASON)
        await ask(pool, people.reviewer, run_id, body.model_copy(update={"decision": "rejected"}))
        out = await sign(pool, people.reviewer, run_id, body, engine=_engine(pool, system_pool))

        assert out.run.status == "complete"
        [sealed] = await _seals(system_pool, run_id)
        assert (sealed["rows"]["review_votes"], sealed["rows"]["signing_requests"]) == (1, 2)
        record = await store.run_record(system_pool, run_id)
        [vote] = record["review_votes"]
        assert vote["is_electronic_signature"] is True and vote["authentication_methods"] == ["pwd"]
        assert vote["signer_name"] not in json.dumps(sealed), "the log stays pseudonymous"
        await _reads_as_sealed(system_pool, run_id, sealed)

    async def test_the_seal_names_no_content(self, pool, system_pool, owner_pool, scope,
                                             echo, people):  # noqa: F811
        run_id = await _waiting(pool, system_pool, owner_pool, scope, echo, people)
        await orchestration.record_oversight(
            pool, people.reviewer, run_id, OversightDecision(decision="approved"),
            engine=_engine(pool, system_pool))
        text = await system_pool.fetchval(
            "SELECT payload::text FROM audit_log WHERE action = 'workflow.run_sealed' "
            "AND target_ref = $1", target_ref("workflow_run", run_id))
        assert "Bitte" not in text and echo.name.split()[-1] not in text


@pytest.mark.req("REQ-AUDIT-009")
async def test_the_sealed_columns_are_the_columns_of_the_tables(pool):
    """The unit suite reads the migrations; this reads the catalog."""
    for table, columns in seal.SEALED.items():
        found = {r["column_name"] for r in await pool.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = $1", table)}
        assert found == {*columns.trace, *columns.content, *seal.NOT_SEALED.get(table, {})}, table


# ── what the check finds ──────────────────────────────────────────────────────

@asynccontextmanager
async def _as_the_application(system_pool):
    """The application role in the system context, in a transaction rolled
    back: what it may do to a finished run, and what the check makes of it."""
    async with system_pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            yield conn
        finally:
            await transaction.rollback()


def _of(report: seal.RunsReport, run_id: UUID) -> set[str]:
    return {problem.kind for problem in report.problems if problem.run_id == run_id}


@pytest.fixture
async def finished(pool, system_pool, owner_pool, scope, echo, people) -> UUID:  # noqa: F811
    run_id = await _waiting(pool, system_pool, owner_pool, scope, echo, people)
    await orchestration.record_oversight(
        pool, people.reviewer, run_id, OversightDecision(decision="approved"),
        engine=_engine(pool, system_pool))
    return run_id


class TestTheCheck:
    @pytest.mark.req("REQ-AUDIT-009")
    async def test_an_untouched_run_has_no_problem(self, system_pool, finished):
        """Counter-probe for the findings below."""
        async with _as_the_application(system_pool) as conn:
            report = await orchestration.check_run_seals(conn)
        assert _of(report, finished) == set()
        assert report.counts["intact"] >= 1

    @pytest.mark.req("REQ-AUDIT-009")
    async def test_a_changed_output_is_found(self, system_pool, finished):
        async with _as_the_application(system_pool) as conn:
            await conn.execute(
                "UPDATE node_executions SET output_data = '{\"content\": \"anders\"}' "
                "WHERE run_id = $1 AND output_data IS NOT NULL", finished)
            report = await orchestration.check_run_seals(conn)
        assert _of(report, finished) == {seal.CONTENT_CHANGED}

    @pytest.mark.req("REQ-AUDIT-009")
    async def test_a_changed_model_is_found(self, system_pool, finished):
        async with _as_the_application(system_pool) as conn:
            await conn.execute(
                "UPDATE node_executions SET model_used = 'ein-anderes-modell' "
                "WHERE run_id = $1 AND model_used IS NOT NULL", finished)
            report = await orchestration.check_run_seals(conn)
        assert _of(report, finished) == {seal.TRACE_CHANGED}

    @pytest.mark.req("REQ-AUDIT-009")
    async def test_content_cleared_by_hand_is_found_and_by_the_purge_is_not(
            self, system_pool, finished):
        """The purge's own statement, once without and once with its entry."""
        async with _as_the_application(system_pool) as conn:
            await store.clear_run_content(conn, [finished])
            unaccounted = await orchestration.check_run_seals(conn)
            await retention.record_purge(
                conn, {"workflow_runs_cleared": 1},
                retention.Periods(installation={}, by_scope={}),
                affected={"workflow_runs_cleared": [finished]})
            accounted = await orchestration.check_run_seals(conn)
        assert _of(unaccounted, finished) == {seal.CLEARED_UNACCOUNTED}
        assert _of(accounted, finished) == set()

    @pytest.mark.req("REQ-AUDIT-009")
    async def test_a_run_deleted_by_hand_is_found_and_by_the_purge_is_not(
            self, system_pool, finished):
        async with _as_the_application(system_pool) as conn:
            gone, _held = await store.delete_runs(conn, [finished])
            assert gone == [finished]
            unaccounted = await orchestration.check_run_seals(conn)
            await retention.record_purge(
                conn, {"workflow_runs_deleted": 1},
                retention.Periods(installation={}, by_scope={}),
                affected={"workflow_runs_deleted": [finished]})
            accounted = await orchestration.check_run_seals(conn)
        assert _of(unaccounted, finished) == {seal.GONE_UNACCOUNTED}
        assert _of(accounted, finished) == set()

    async def test_the_check_is_part_of_cc_verify(self, pool, finished):
        from cli import verify as cc_verify

        result = await cc_verify.verify(_database_url(), record=False)
        assert finished not in {problem.run_id for problem in result.runs.problems}
        assert result.runs.counts["sealed"] >= 1


async def test_a_seal_is_read_with_the_rows_it_names_not_others(system_pool, finished):
    """Row security does not hide a run from the check: it runs in the system
    context. Asked for someone else, the record would be empty, and a seal
    would look like a deleted run."""
    async with system_pool.acquire() as conn:
        assert await store.run_record(conn, finished) is not None
    bare = await asyncpg.connect(_database_url())
    try:
        assert await store.run_record(bare, finished) is None
    finally:
        await bare.close()
