"""The seal of a finished run, without a database (CHY-290).

What is held here:

  - the columns: every column of the six tables of a record is trace, content
    or named as not sealed, against the migrations — a new column fails here
    until somebody decides; the content is what kernel/retention.py clears;
    and every table of runs in kernel/retention.py is sealed or named
  - the checksums: one record gives one pair whatever order its rows came in;
    each trace column moves the trace checksum and not the content one, and
    the other way round; the entry carries no content
  - the judgement of a seal against the rows now: intact, changed, cleared as
    the log says, cleared or deleted without it — and a purge that named its
    runs by a hash only, which excuses runs sealed before it and no others
  - every end of a run goes through `_end_run`, the one place that seals: no
    terminal status is set past it in contexts/orchestration/service.py

That the five ends really write a seal, and that a seal and the rows agree in
PostgreSQL, is tests/integration/test_run_seal_db.py.
"""
from __future__ import annotations

import ast
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from contexts.orchestration import seal
from contexts.orchestration.seal import (
    CLEARED_TEXT,
    CLEARED_UNACCOUNTED,
    CONTENT_CHANGED,
    CONTENT_NOT_CLEARED,
    FORM_UNKNOWN,
    GONE_UNACCOUNTED,
    NOT_SEALED,
    SEALED,
    TABLES_NOT_SEALED,
    TRACE_CHANGED,
    Accounted,
    RunsReport,
    SealEntry,
    judge,
)
from kernel.retention import CLEARED_VALUES, INVENTORY, RetentionClass
from tests.test_retention import _tables_and_columns

ROOT = Path(__file__).resolve().parents[1]
_T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


def _record() -> dict[str, list[dict]]:
    """A finished run with two steps, a signed vote with its signing request, a
    document and a loop counter. The vote is a signature in GxP mode, so that
    every column of it holds a value whose change can be shown."""
    run, gate, step, reviewer, request = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    signed_on = "ab" * 32
    return {
        "workflow_runs": [{
            "id": run, "workflow_id": uuid4(), "workflow_version": 2, "status": "complete",
            "actor_id": uuid4(), "started_at": _T0, "completed_at": _T0 + timedelta(minutes=5),
            "created_at": _T0, "parent_run_id": None, "parent_node_id": None,
            "content_purged_at": None, "input_data": '{"letter": "Bitte an {{NAME_1}}"}',
            "result": "{}", "error_message": None}],
        "node_executions": [
            {"id": step, "node_id": uuid4(), "iteration": 1, "status": "complete",
             "model_used": "gemma3:4b", "started_at": _T0, "completed_at": _T0,
             "consumed_edges": [uuid4()], "review_level": None,
             "input_data": '{"prompt": "x"}', "output_data": '{"content": "Entwurf"}',
             "error_message": None},
            {"id": gate, "node_id": uuid4(), "iteration": 1, "status": "complete",
             "model_used": None, "started_at": _T0, "completed_at": _T0,
             "consumed_edges": [], "review_level": "approver",
             "input_data": '{"content": "Entwurf"}', "output_data": '{"decision": "approved"}',
             "error_message": None}],
        "review_votes": [{"execution_id": gate, "actor_id": reviewer, "decision": "approved",
                          "cast_at": _T0, "area_id": None, "reason": "geprüft und richtig",
                          "meaning": "approval", "content_sha256": signed_on,
                          "is_electronic_signature": True, "signer_name": "Erika Mustermann",
                          "signer_username": "emustermann", "signer_role": "reviewer",
                          "authenticated_at": _T0 - timedelta(minutes=1),
                          "authentication_methods": ["pwd", "otp"],
                          "authentication_context": "gold", "signing_request_id": request}],
        "signing_requests": [{"id": request, "execution_id": gate, "actor_id": reviewer,
                              "decision": "approved", "content_sha256": signed_on,
                              "requested_at": _T0 - timedelta(minutes=2),
                              "expires_at": _T0 + timedelta(minutes=8)}],
        "workflow_run_documents": [{"name": "brief.pdf", "media_type": "application/pdf",
                                    "bytes": 1200, "pages": 1, "characters": 800,
                                    "findings": "[]", "received_at": _T0,
                                    "text": "Sehr geehrte {{NAME_1}}"}],
        "loop_counters": [{"connection_id": uuid4(), "traversals": 2}],
    }


def _cleared(record: dict) -> dict:
    """The record as the purge leaves it."""
    for table, columns in SEALED.items():
        for row in record[table]:
            for column in columns.content:
                row[column] = CLEARED_TEXT.get((table, column))
    record["workflow_runs"][0]["content_purged_at"] = _T0 + timedelta(days=31)
    return record


# ── the columns ───────────────────────────────────────────────────────────────

def _migrated() -> dict[str, set[str]]:
    """Columns per table from the migrations. The parser of test_retention.py
    also yields the odd value of a CHECK list that spans lines (`'complete',`);
    only identifiers are columns. tests/integration/test_run_seal_db.py holds the
    same lists against the catalog, which has no such noise."""
    return {table: {c for c in columns if c.isidentifier()}
            for table, columns in _tables_and_columns().items()}


class TestEveryColumnIsDecided:
    _MIGRATED = _migrated()

    def test_the_parser_finds_the_tables(self):
        """Counter-probe: an empty parse would make the next test compare nothing."""
        assert set(SEALED) <= set(self._MIGRATED)
        assert len(self._MIGRATED["node_executions"]) >= 10

    @pytest.mark.req("REQ-AUDIT-009")
    @pytest.mark.parametrize("table", sorted(SEALED))
    def test_each_column_is_trace_content_or_named_as_not_sealed(self, table):
        columns = SEALED[table]
        decided = [*columns.trace, *columns.content, *NOT_SEALED.get(table, {})]
        assert len(decided) == len(set(decided)), f"{table}: a column decided twice"
        assert set(decided) == self._MIGRATED[table], (
            f"{table}: a column of the migrations is neither sealed nor named in NOT_SEALED, "
            f"or the seal names one the table does not have. Seal it in a new form — the "
            f"runs sealed with form {seal.FORM} must still verify — or say why not")

    @pytest.mark.parametrize("table", sorted(SEALED))
    def test_the_content_is_what_the_purge_clears(self, table):
        assert set(SEALED[table].content) == set(INVENTORY[table].content_columns)

    @pytest.mark.parametrize("table", sorted(SEALED))
    def test_a_row_is_ordered_by_trace_columns(self, table):
        assert set(SEALED[table].order) <= set(SEALED[table].trace)

    def test_cleared_means_what_the_purge_writes(self):
        """`'{}'::jsonb` in the inventory is `{}` as jsonb text; everything else NULL."""
        for (table, column), literal in CLEARED_VALUES.items():
            if table in SEALED:
                assert literal == f"'{CLEARED_TEXT[(table, column)]}'::jsonb"
        assert set(CLEARED_TEXT) <= set(CLEARED_VALUES)

    @pytest.mark.req("REQ-AUDIT-009")
    def test_every_table_of_a_run_is_sealed_or_named(self):
        """A table of runs added later fails here until it is sealed or named
        with its reason — signing_requests (054) arrived after form 1 was first
        written, and only the merge with chain A brought it to light."""
        of_runs = {table for table, entry in INVENTORY.items()
                   if entry.owner == "orchestration" and entry.row_class is RetentionClass.RUN_TRACE}
        assert len(of_runs) >= 6, "counter-probe: the inventory is read"
        assert set(SEALED) | set(TABLES_NOT_SEALED) == of_runs
        assert not set(SEALED) & set(TABLES_NOT_SEALED)
        assert all(len(reason) > 15 for reason in TABLES_NOT_SEALED.values())

    def test_every_not_sealed_column_says_why(self):
        assert all(len(reason) > 15 for reasons in NOT_SEALED.values()
                   for reason in reasons.values())


# ── the checksums ─────────────────────────────────────────────────────────────

class TestTheChecksums:
    def test_the_order_of_the_rows_does_not_matter(self):
        record = _record()
        before = seal.seal(record)
        record["node_executions"].reverse()
        assert seal.seal(record) == before

    @pytest.mark.req("REQ-AUDIT-009")
    @pytest.mark.parametrize(("table", "column"), [
        (table, column) for table, columns in SEALED.items() for column in columns.trace])
    def test_each_trace_column_moves_the_trace_checksum_only(self, table, column):
        record = _record()
        before = seal.seal(record)
        row = record[table][0]
        row[column] = _other(row[column])
        after = seal.seal(record)
        assert after.trace_sha256 != before.trace_sha256
        if column not in SEALED[table].order:
            assert after.content_sha256 == before.content_sha256

    @pytest.mark.req("REQ-AUDIT-009")
    @pytest.mark.parametrize(("table", "column"), [
        (table, column) for table, columns in SEALED.items() for column in columns.content])
    def test_each_content_column_moves_the_content_checksum_only(self, table, column):
        record = _record()
        before = seal.seal(record)
        record[table][0][column] = '{"x": "changed"}'
        after = seal.seal(record)
        assert after.content_sha256 != before.content_sha256
        assert after.trace_sha256 == before.trace_sha256

    def test_output_moved_from_one_step_to_another_is_a_change(self):
        record = _record()
        before = seal.seal(record)
        first, second = record["node_executions"]
        first["output_data"], second["output_data"] = second["output_data"], first["output_data"]
        assert seal.seal(record).content_sha256 != before.content_sha256

    def test_the_entry_carries_checksums_and_counts_never_content(self):
        payload = seal.seal(_record()).payload("complete")
        assert set(payload) == {"status", "form", "algorithm", "trace_sha256",
                                "content_sha256", "rows"}
        assert payload["rows"] == {"loop_counters": 1, "node_executions": 2, "review_votes": 1,
                                   "signing_requests": 1, "workflow_run_documents": 1,
                                   "workflow_runs": 1}
        text = json.dumps(payload)
        # Nor the plain name of a signature: it goes with the run's trace, the
        # log is kept for good and stays pseudonymous (ADR-016).
        for secret in ("Entwurf", "richtig", "Sehr geehrte", "brief.pdf", "Mustermann"):
            assert secret not in text


def _other(value):
    """A different value of the same kind."""
    if isinstance(value, UUID):
        return uuid4()
    if isinstance(value, datetime):
        return value + timedelta(seconds=1)
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1
    if isinstance(value, list):
        return [*value, uuid4()]
    if value is None:
        return "approver"
    return f"{value}-x"


# ── the judgement ─────────────────────────────────────────────────────────────

_NOTHING_ACCOUNTED = Accounted()


def _judge(record, *, sealed_from=None, accounted=_NOTHING_ACCOUNTED,
           sealed_at=_T0 + timedelta(minutes=5)) -> RunsReport:
    run_id = (sealed_from or record or _record())["workflow_runs"][0]["id"]
    payload = seal.seal(sealed_from or record).payload("complete")
    report = RunsReport()
    judge(report, SealEntry(run_id, payload, sealed_at), record, accounted)
    return report


class TestTheJudgement:
    @pytest.mark.req("REQ-AUDIT-009")
    def test_an_untouched_run_is_intact(self):
        """Counter-probe for every finding below."""
        report = _judge(_record())
        assert report.ok
        assert report.counts == Counter({"sealed": 1, "intact": 1})

    @pytest.mark.req("REQ-AUDIT-009")
    def test_a_changed_model_is_a_changed_trace(self):
        sealed = _record()
        now = _record_copy(sealed)
        now["node_executions"][0]["model_used"] = "gpt-x"
        report = _judge(now, sealed_from=sealed)
        assert report.problem_counts == Counter({TRACE_CHANGED: 1})
        assert report.counts == Counter({"sealed": 1})

    @pytest.mark.req("REQ-AUDIT-009")
    def test_a_changed_output_is_a_changed_content(self):
        sealed = _record()
        now = _record_copy(sealed)
        now["node_executions"][0]["output_data"] = '{"content": "anders"}'
        assert _judge(now, sealed_from=sealed).problem_counts == Counter({CONTENT_CHANGED: 1})

    @pytest.mark.req("REQ-AUDIT-009")
    def test_content_the_purge_cleared_and_named_is_fine(self):
        sealed = _record()
        now = _cleared(_record_copy(sealed))
        run_id = sealed["workflow_runs"][0]["id"]
        report = _judge(now, sealed_from=sealed, accounted=Accounted(cleared=frozenset({run_id})))
        assert report.ok and report.counts["content_cleared"] == 1

    @pytest.mark.req("REQ-AUDIT-009")
    def test_content_cleared_without_a_purge_that_names_it_is_a_problem(self):
        """The application role may set content_purged_at itself; the mark alone
        must not excuse a run from its content checksum."""
        sealed = _record()
        now = _cleared(_record_copy(sealed))
        assert _judge(now, sealed_from=sealed).problem_counts == Counter({CLEARED_UNACCOUNTED: 1})

    @pytest.mark.req("REQ-AUDIT-009")
    def test_marked_as_cleared_while_the_content_is_still_there_is_a_problem(self):
        sealed = _record()
        now = _record_copy(sealed)
        now["workflow_runs"][0]["content_purged_at"] = _T0 + timedelta(days=31)
        now["node_executions"][0]["output_data"] = '{"content": "anders"}'
        run_id = sealed["workflow_runs"][0]["id"]
        report = _judge(now, sealed_from=sealed, accounted=Accounted(cleared=frozenset({run_id})))
        assert report.problem_counts == Counter({CONTENT_NOT_CLEARED: 1})

    @pytest.mark.req("REQ-AUDIT-009")
    def test_a_run_the_purge_deleted_and_named_is_fine_one_it_did_not_name_is_not(self):
        sealed = _record()
        run_id = sealed["workflow_runs"][0]["id"]
        named = _judge(None, sealed_from=sealed, accounted=Accounted(deleted=frozenset({run_id})))
        assert named.ok and named.counts["deleted"] == 1
        unnamed = _judge(None, sealed_from=sealed)
        assert unnamed.problem_counts == Counter({GONE_UNACCOUNTED: 1})

    def test_a_purge_with_hashed_ids_excuses_only_the_runs_sealed_before_it(self):
        sealed = _record()
        purge_at = _T0 + timedelta(days=200)
        accounted = Accounted(hashed_until=purge_at)
        before = _judge(None, sealed_from=sealed, accounted=accounted,
                        sealed_at=purge_at - timedelta(days=1))
        assert before.ok and before.counts["unconfirmed"] == 1
        after = _judge(None, sealed_from=sealed, accounted=accounted,
                       sealed_at=purge_at + timedelta(days=1))
        assert after.problem_counts == Counter({GONE_UNACCOUNTED: 1})

    def test_a_seal_of_an_unknown_form_is_not_guessed_at(self):
        record = _record()
        report = RunsReport()
        judge(report, SealEntry(record["workflow_runs"][0]["id"], {"form": 2}, _T0), record,
              Accounted())
        assert report.problem_counts == Counter({FORM_UNKNOWN: 1})


def _record_copy(record: dict) -> dict:
    return {table: [dict(row) for row in rows] for table, rows in record.items()}


# ── one place seals every end ─────────────────────────────────────────────────

_SERVICE = ROOT / "contexts" / "orchestration" / "service.py"
_ENDS = {"complete", "failed", "rejected", "cancelled", "expired", "CANCELLED", "EXPIRED"}


def _status_calls() -> list[tuple[str, ast.expr]]:
    """Every `store.set_run_status(...)` in the service: enclosing function, status argument."""
    tree = ast.parse(_SERVICE.read_text(encoding="utf-8"))
    found = []
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(function):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "set_run_status"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "store"):
                found.append((function.name, node.args[2]))
    return found


class TestEveryEndIsSealed:
    def test_the_calls_are_found(self):
        """Counter-probe: a scan that found nothing would pass the next test."""
        assert len(_status_calls()) >= 4

    @pytest.mark.req("REQ-AUDIT-009")
    def test_no_end_is_set_past_end_run(self):
        """A terminal status set directly would end a run without a seal, and
        `cc verify` would count it as ended before migration 055."""
        for function, status in _status_calls():
            if function == "_end_run":
                continue
            name = (status.value if isinstance(status, ast.Constant)
                    else getattr(status, "id", ast.dump(status)))
            assert name not in _ENDS, f"{function} sets {name} without _end_run"
            assert isinstance(status, ast.Constant), (
                f"{function} sets a status the scan cannot read; use _end_run for an end")
