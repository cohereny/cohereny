"""
tests/test_audit_search.py

Searching the audit trail (CHY-286): combined filters, who may ask what, names,
and the export as CSV or JSONL.

What a mock can show is shown here: the clauses a query builds, the bar it sets,
the names a page gets, a cell made inert, the order of record and stream. That
the clauses select the right rows from a real log, that paging by key neither
skips nor repeats entries sharing a timestamp, and that names come from the
tables: tests/integration/test_audit_search_db.py.

Mocks: asyncpg pool. No PostgreSQL needed.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import api.v1.audit as audit_api
from api.deps import CurrentUser, require_auth
from api.main import app
from core.db import get_pool
from kernel import audit_search
from kernel.audit import ACTION_AUDIT_LOG_EXPORTED
from kernel.audit_search import AuditQuery, AuditTrailEntry
from kernel.errors import CursorUnknown
from tests.conftest import actor_row, as_caller, make_pool

_NOW = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
_ACTOR_ID = uuid4()
_stub_user = CurrentUser(sub="caller-sub", username="caller")


def _row(**overrides) -> dict:
    return {
        "id": uuid4(), "actor_id": _ACTOR_ID, "actor_role": "reviewer",
        "action": "block.created", "target_ref": f"block:{uuid4()}",
        "payload": {"v": 1}, "created_at": _NOW, **overrides,
    }


def _entry(**overrides) -> AuditTrailEntry:
    return AuditTrailEntry(**_row(**overrides))


# ── who may ask what ──────────────────────────────────────────────────────────

class TestTheBarFollowsTheQuestion:
    """The rule of CHY-31, extended to combined filters (CHY-286)."""

    @pytest.mark.req("REQ-AUDIT-002")
    @pytest.mark.parametrize("query,expected", [
        (AuditQuery(target="block:x"), "reviewer"),
        (AuditQuery(target="block:x", actions=("block.approved",), since=_NOW), "reviewer"),
        (AuditQuery(target="block:x", reason_contains="typo"), "reviewer"),
        (AuditQuery(target="block:x", actor_id=_ACTOR_ID), "admin"),
        (AuditQuery(actor_id=_ACTOR_ID), "admin"),
        (AuditQuery(), "admin"),
        (AuditQuery(target_kind="workflow_run"), "admin"),
        (AuditQuery(actions=("workflow.run_oversight_decided",)), "admin"),
        (AuditQuery(since=_NOW - timedelta(days=1), until=_NOW), "admin"),
    ])
    def test_one_object_is_review_material_a_person_or_the_whole_log_is_not(self, query, expected):
        assert query.minimum_role == expected


# ── the query ─────────────────────────────────────────────────────────────────

class TestConditions:
    def test_every_filter_narrows_and_they_combine(self):
        query = AuditQuery(
            target="workflow_run:abc", actor_id=_ACTOR_ID,
            actions=("workflow.run_started", "workflow.run_failed"),
            since=_NOW - timedelta(days=1), until=_NOW, reason_contains="typo")
        clauses, params = audit_search._conditions(query, None)
        sql = " AND ".join(clauses)
        assert "target_ref = $1" in sql
        assert "actor_id = $2" in sql
        assert "action = ANY($3::text[])" in sql
        assert "created_at >= $4" in sql and "created_at < $5" in sql
        assert "payload->>'reason' ILIKE $6" in sql and "payload->>'change_reason' ILIKE $6" in sql
        assert params[0] == "workflow_run:abc"
        assert params[2] == ["workflow.run_started", "workflow.run_failed"]
        assert params[5] == "%typo%"

    def test_no_filter_is_no_clause(self):
        assert audit_search._conditions(AuditQuery(), None) == ([], [])

    def test_a_kind_matches_by_prefix_with_its_colon(self):
        """`workflow` must not match `workflow_run:…`."""
        clauses, params = audit_search._conditions(AuditQuery(target_kind="workflow"), None)
        assert clauses == ["starts_with(target_ref, $1)"]
        assert params == ["workflow:"]

    def test_wildcards_in_the_reason_search_are_taken_literally(self):
        """`100%` searches for a percent sign, not for everything after 100."""
        _, params = audit_search._conditions(AuditQuery(reason_contains="100%_a\\b"), None)
        assert params == ["%100\\%\\_a\\\\b%"]

    @pytest.mark.parametrize("newest_first,operator", [(True, "<"), (False, ">")])
    def test_a_page_continues_past_its_cursor_in_the_order_chosen(self, newest_first, operator):
        entry_id = uuid4()
        clauses, params = audit_search._conditions(
            AuditQuery(newest_first=newest_first), (_NOW, entry_id))
        assert clauses == [f"(created_at, id) {operator} ($1::timestamptz, $2::uuid)"]
        assert params == [_NOW, entry_id]

    def test_the_export_record_never_holds_the_reason_text(self):
        """The log is kept for good; a search for a name would keep the name."""
        payload = AuditQuery(target="block:x", reason_contains="Mustermann").as_payload()
        assert payload["reason_searched"] is True
        assert "Mustermann" not in json.dumps(payload)


class TestSearch:
    async def test_the_order_is_chosen_with_its_tie_breaker(self):
        for newest_first, direction in ((True, "DESC"), (False, "ASC")):
            pool = make_pool(fetch=[])
            await audit_search.search(pool, AuditQuery(newest_first=newest_first))
            sql = pool.fetch.call_args.args[0]
            assert f"ORDER BY created_at {direction}, id {direction}" in sql

    async def test_a_cursor_that_names_no_entry_is_refused(self):
        """An empty page would read as "nothing further" (CHY-286)."""
        pool = make_pool(fetch=[])
        pool.fetchval = AsyncMock(return_value=None)
        with pytest.raises(CursorUnknown):
            await audit_search.search(pool, AuditQuery(after=uuid4()))
        pool.fetch.assert_not_called()

    async def test_a_known_cursor_becomes_the_position(self):
        pool = make_pool(fetch=[])
        pool.fetchval = AsyncMock(return_value=_NOW)
        entry_id = uuid4()
        await audit_search.search(pool, AuditQuery(after=entry_id))
        assert pool.fetch.call_args.args[1:3] == (_NOW, entry_id)

    async def test_every_entry_pages_by_key_until_a_short_page(self, monkeypatch):
        pages = [[_entry(), _entry()], [_entry(), _entry()], [_entry()]]
        seen: list[AuditQuery] = []

        async def fake_search(pool, query, *, limit, names=None, offset=0):
            seen.append(query)
            return pages[len(seen) - 1]

        monkeypatch.setattr(audit_search, "search", fake_search)
        entries = [e async for e in audit_search.every_entry(object(), AuditQuery(), page_size=2)]
        assert [e.id for e in entries] == [e.id for page in pages for e in page]
        assert [q.after for q in seen] == [None, pages[0][-1].id, pages[1][-1].id]


# ── names instead of ids ──────────────────────────────────────────────────────

class TestNames:
    @pytest.mark.req("REQ-AUDIT-003")
    async def test_people_and_objects_are_named_one_lookup_per_kind(self, monkeypatch):
        other, scope_id, workflow_id = uuid4(), uuid4(), uuid4()
        rows = [
            _row(target_ref=f"actor:{other}"),
            _row(actor_id=other, target_ref=f"scope:{scope_id}"),
            _row(actor_id=None, target_ref=f"workflow:{workflow_id}"),
            _row(target_ref="task_type:summarize"),
        ]
        people = AsyncMock(return_value={_ACTOR_ID: "alice", other: "[anonym]"})
        scope_names = AsyncMock(return_value={scope_id: "Pharma QA"})
        workflow_names = AsyncMock(return_value={workflow_id: "Batch release v2"})
        monkeypatch.setitem(audit_search._KERNEL_NAMES, "actor", people)
        monkeypatch.setitem(audit_search._KERNEL_NAMES, "scope", scope_names)

        entries = await audit_search.with_names(object(), rows, {"workflow": workflow_names})

        assert [(e.actor_name, e.target_name) for e in entries] == [
            ("alice", "[anonym]"), ("[anonym]", "Pharma QA"),
            (None, "Batch release v2"), ("alice", None),
        ]
        people.assert_awaited_once()
        assert set(people.await_args.args[1]) == {_ACTOR_ID, other}

    async def test_a_target_that_names_no_uuid_asks_nobody(self, monkeypatch):
        people = AsyncMock(return_value={})
        monkeypatch.setitem(audit_search._KERNEL_NAMES, "actor", people)
        entries = await audit_search.with_names(
            object(), [_row(actor_id=None, target_ref="actor:not-a-uuid")], None)
        assert entries[0].target_name is None
        people.assert_not_awaited()


# ── the export formats ────────────────────────────────────────────────────────

class TestCsv:
    @pytest.mark.req("REQ-AUDIT-004")
    @pytest.mark.parametrize("value", [
        '=HYPERLINK("http://x","y")', "+1", "-2+3", "@SUM(A1)", "\tx", "\rx"])
    def test_a_cell_that_would_run_as_a_formula_is_made_inert(self, value):
        assert audit_search.neutralise_cell(value) == "'" + value

    @pytest.mark.parametrize("value", ["alice", "workflow_run:1", '{"a": 1}', "", "a=b"])
    def test_ordinary_text_is_left_alone(self, value):
        assert audit_search.neutralise_cell(value) == value

    @pytest.mark.req("REQ-AUDIT-004")
    def test_a_name_from_the_identity_provider_cannot_run_in_a_spreadsheet(self):
        entry = _entry(payload={"reason": "=cmd|' /C calc'!A0"})
        entry.actor_name = '=HYPERLINK("http://evil","click")'
        [record] = list(csv.reader(io.StringIO(audit_search.csv_row(entry))))
        cells = dict(zip(audit_search.CSV_COLUMNS, record, strict=True))
        assert cells["actor_name"].startswith("'=")
        # The payload is one JSON object per cell; it opens with "{", and the
        # reason inside it is text in that JSON, not a cell of its own.
        assert json.loads(cells["payload"]) == {"reason": "=cmd|' /C calc'!A0"}

    def test_the_header_names_the_columns_once(self):
        assert audit_search.csv_header().strip() == ",".join(audit_search.CSV_COLUMNS)

    def test_a_jsonl_line_is_the_entry_as_the_api_returns_it(self):
        entry = _entry(actor_role=None)
        line = audit_search.jsonl_row(entry)
        assert line.endswith("\n") and line.count("\n") == 1
        assert AuditTrailEntry.model_validate_json(line) == entry


class TestRecordExport:
    @pytest.mark.req("REQ-AUDIT-004")
    async def test_who_what_and_which_format_go_into_one_entry(self):
        pool = make_pool()
        query = AuditQuery(target="block:x", actions=("block.approved",))
        await audit_search.record_export(pool, _ACTOR_ID, query, "csv")
        conn = pool.conn
        sql, actor_id, action, target, payload = conn.fetchval.call_args.args
        assert "INSERT INTO audit_log" in sql
        assert (actor_id, action, target) == (_ACTOR_ID, ACTION_AUDIT_LOG_EXPORTED, "block:x")
        assert json.loads(payload) == {"format": "csv", "query": query.as_payload()}
        conn.transaction.assert_called_once()


# ── the routes ────────────────────────────────────────────────────────────────

def _pool(role: str, rows=None):
    entries = rows if rows is not None else []
    return make_pool(actor=actor_row(_ACTOR_ID, role),
                     fetch=lambda sql, *args: entries if "FROM audit_log" in sql else [])


@pytest.fixture
def client_as():
    def build(pool) -> TestClient:
        app.dependency_overrides[require_auth] = as_caller(_stub_user)
        app.dependency_overrides[get_pool] = lambda: pool
        return TestClient(app)
    yield build
    app.dependency_overrides.pop(require_auth, None)
    app.dependency_overrides.pop(get_pool, None)


class TestSearchRoute:
    @pytest.mark.req("REQ-AUDIT-001")
    def test_a_reviewer_narrows_one_objects_history(self, client_as):
        pool = _pool("reviewer", rows=[_row()])
        resp = client_as(pool).get("/v1/audit-log", params={
            "target": "block:abc", "action": ["block.approved", "block.rejected"],
            "since": "2026-11-01T00:00:00+01:00", "until": "2026-11-17T00:00:00+01:00",
            "order": "oldest_first"})
        assert resp.status_code == 200, resp.text
        sql, *params = pool.fetch.call_args_list[0].args
        assert "action = ANY($2::text[])" in sql and "ORDER BY created_at ASC" in sql
        assert params[:2] == ["block:abc", ["block.approved", "block.rejected"]]

    @pytest.mark.req("REQ-AUDIT-002")
    @pytest.mark.parametrize("params", [
        {"target_kind": "workflow_run"},
        {"action": "workflow.run_oversight_decided"},
        {"since": "2026-01-01T00:00:00Z"},
        {"reason_contains": "typo"},
    ])
    def test_a_reviewer_does_not_search_across_objects(self, client_as, params):
        pool = _pool("reviewer")
        resp = client_as(pool).get("/v1/audit-log", params=params)
        assert resp.status_code == 403
        pool.fetch.assert_not_called()

    def test_admin_searches_across_objects(self, client_as):
        pool = _pool("admin", rows=[_row()])
        resp = client_as(pool).get("/v1/audit-log", params={
            "target_kind": "workflow_run", "action": "workflow.run_failed"})
        assert resp.status_code == 200, resp.text

    @pytest.mark.parametrize("params", [
        {"target": "block:a", "target_kind": "block"},
        {"since": "2026-11-17T00:00:00Z", "until": "2026-11-17T00:00:00Z"},
        {"since": "2026-11-17T00:00:00"},  # no time zone: which day would it be?
        {"after": str(uuid4()), "offset": 5},
        {"action": "DROP TABLE"},
        {"target_kind": "work%"},
        {"order": "random"},
    ])
    def test_a_question_that_cannot_be_answered_is_refused(self, client_as, params):
        """Refused rather than answered with an empty page that reads as "nothing there"."""
        pool = _pool("admin")
        resp = client_as(pool).get("/v1/audit-log", params=params)
        assert resp.status_code == 422, resp.text
        pool.fetch.assert_not_called()

    def test_an_unknown_cursor_is_422(self, client_as):
        pool = _pool("admin")
        pool.fetchval = AsyncMock(return_value=None)
        resp = client_as(pool).get("/v1/audit-log", params={"after": str(uuid4())})
        assert resp.status_code == 422
        assert "continue after" in resp.json()["detail"]

    def test_entries_carry_names(self, client_as, monkeypatch):
        monkeypatch.setitem(audit_search._KERNEL_NAMES, "actor",
                            AsyncMock(return_value={_ACTOR_ID: "alice"}))
        resp = client_as(_pool("admin", rows=[_row()])).get("/v1/audit-log")
        assert resp.json()[0]["actor_name"] == "alice"


class TestExportRoute:
    @pytest.mark.req("REQ-AUDIT-004")
    def test_csv_with_header_recorded_before_it_streams(self, client_as, monkeypatch):
        order: list[str] = []
        record = AsyncMock(side_effect=lambda *a, **k: order.append("recorded"))

        async def entries(pool, query, *, names=None, page_size=500):
            order.append("streamed")
            yield _entry(action="block.approved")

        monkeypatch.setattr(audit_search, "record_export", record)
        monkeypatch.setattr(audit_search, "every_entry", entries)
        resp = client_as(_pool("reviewer")).get(
            "/v1/audit-log/export", params={"format": "csv", "target": "block:abc"})

        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("text/csv")
        assert "attachment" in resp.headers["content-disposition"]
        lines = resp.text.splitlines()
        assert lines[0] == ",".join(audit_search.CSV_COLUMNS)
        assert "block.approved" in lines[1] and len(lines) == 2
        assert order == ["recorded", "streamed"]
        _pool_arg, actor_id, query, export_format = record.await_args.args
        assert (actor_id, query.target, export_format) == (_ACTOR_ID, "block:abc", "csv")

    def test_jsonl_is_one_entry_per_line(self, client_as, monkeypatch):
        async def entries(pool, query, *, names=None, page_size=500):
            yield _entry()
            yield _entry()

        monkeypatch.setattr(audit_search, "record_export", AsyncMock())
        monkeypatch.setattr(audit_search, "every_entry", entries)
        resp = client_as(_pool("admin")).get("/v1/audit-log/export", params={"format": "jsonl"})
        assert resp.headers["content-type"].startswith("application/x-ndjson")
        assert [AuditTrailEntry.model_validate_json(line).action
                for line in resp.text.splitlines()] == ["block.created", "block.created"]

    @pytest.mark.req("REQ-AUDIT-002")
    @pytest.mark.parametrize("role,params,status", [
        ("contributor", {"target": "block:abc"}, 403),
        ("reviewer", {"actor_id": str(_ACTOR_ID)}, 403),
        ("reviewer", {}, 403),
    ])
    def test_the_bar_of_a_page_applies_and_a_refusal_records_nothing(
            self, client_as, monkeypatch, role, params, status):
        record = AsyncMock()
        monkeypatch.setattr(audit_search, "record_export", record)
        pool = _pool(role)
        pool.fetchval = AsyncMock(return_value=False)  # not the block's author
        resp = client_as(pool).get("/v1/audit-log/export", params={"format": "csv", **params})
        assert resp.status_code == status
        record.assert_not_awaited()

    def test_a_hidden_run_is_not_found_and_not_recorded(self, client_as, monkeypatch):
        record = AsyncMock()
        monkeypatch.setattr(audit_search, "record_export", record)
        monkeypatch.setitem(audit_api._VISIBLE_TO, "workflow_run", AsyncMock(return_value=False))
        resp = client_as(_pool("reviewer")).get(
            "/v1/audit-log/export", params={"format": "jsonl", "target": f"workflow_run:{uuid4()}"})
        assert resp.status_code == 404
        record.assert_not_awaited()

    def test_an_unknown_cursor_is_refused_before_anything_is_recorded_or_sent(
            self, client_as, monkeypatch):
        """Found by the contract fuzz (02.12.2026): checked inside the stream, the
        cursor was refused after the 200 had gone out — a broken download, and
        an export in the audit log that never happened."""
        record, streamed = AsyncMock(), AsyncMock()
        monkeypatch.setattr(audit_search, "record_export", record)
        monkeypatch.setattr(audit_search, "every_entry", streamed)
        pool = _pool("admin")
        pool.fetchval = AsyncMock(return_value=None)  # no entry with that id
        resp = client_as(pool).get(
            "/v1/audit-log/export", params={"format": "csv", "after": str(uuid4())})
        assert resp.status_code == 422
        assert "continue after" in resp.json()["detail"]
        record.assert_not_awaited()
        streamed.assert_not_called()

    def test_a_format_is_required_and_known(self, client_as):
        client = client_as(_pool("admin"))
        assert client.get("/v1/audit-log/export").status_code == 422
        assert client.get("/v1/audit-log/export", params={"format": "xlsx"}).status_code == 422

    def test_no_write_verbs_on_the_route(self):
        assert set(app.openapi()["paths"]["/v1/audit-log/export"]) == {"get"}
