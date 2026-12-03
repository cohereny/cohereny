"""
tests/test_run_list.py

The list of workflow runs (CHY-286): who may narrow it how, what a row carries,
and that the route is reachable at all.

Who sees which run is row security on a real PostgreSQL and is shown in
tests/integration/test_audit_search_db.py; here the rules that sit in Python.

Mocks: asyncpg pool. No PostgreSQL needed.
"""
from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api.deps import CurrentUser, require_auth
from api.main import app
from core.db import get_pool
from tests.conftest import actor_row, as_caller, make_pool

_ME = uuid4()
_SOMEONE = uuid4()
_NOW = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)


def _run_row(**overrides) -> dict:
    return {
        "id": uuid4(), "workflow_id": uuid4(), "workflow_name": "batch release",
        "workflow_version": 2, "status": "failed", "actor_id": _SOMEONE,
        "created_at": _NOW, "started_at": _NOW, "completed_at": _NOW,
        "parent_run_id": None, "content_purged_at": None, **overrides,
    }


def _pool(role: str, runs=None, position=None):
    runs = runs if runs is not None else []

    def fetch(sql, *args):
        if "FROM workflow_runs r" in sql:
            return runs
        if "FROM actors" in sql:
            return [{"id": _SOMEONE, "display_name": "bob"}]
        return []

    return make_pool(actor=actor_row(_ME, role), fetch=fetch,
                     conn_fetchrow=[position] if position is not None else None)


@pytest.fixture
def client_as():
    def build(pool) -> TestClient:
        app.dependency_overrides[require_auth] = as_caller(CurrentUser(sub="me", username="me"))
        app.dependency_overrides[get_pool] = lambda: pool
        return TestClient(app)
    yield build
    app.dependency_overrides.pop(require_auth, None)
    app.dependency_overrides.pop(get_pool, None)


def _run_queries(pool) -> list:
    return [c for c in pool.fetch.call_args_list if "FROM workflow_runs r" in c.args[0]]


class TestTheList:
    @pytest.mark.req("REQ-AUDIT-005")
    def test_runs_that_did_not_end_as_planned_are_found_by_status(self, client_as):
        pool = _pool("reviewer", runs=[_run_row()])
        resp = client_as(pool).get("/v1/workflows/runs",
                                   params={"status": ["failed", "rejected", "expired"]})
        assert resp.status_code == 200, resp.text
        [item] = resp.json()["items"]
        assert (item["status"], item["actor_name"], item["workflow_name"]) == (
            "failed", "bob", "batch release")
        [query] = _run_queries(pool)
        assert "r.status = ANY($1::text[])" in query.args[0]
        assert query.args[1] == ["failed", "rejected", "expired"]

    def test_the_route_is_not_taken_for_a_workflow_id(self, client_as):
        """/{workflow_id} would answer 422 for "runs" if it came first."""
        pool = _pool("consumer")
        assert client_as(pool).get("/v1/workflows/runs").status_code == 200
        assert _run_queries(pool), "the run list was never asked"

    def test_a_row_carries_no_content(self, client_as):
        """Input, result and error text are read on the run, one at a time."""
        resp = client_as(_pool("admin", runs=[_run_row()])).get("/v1/workflows/runs")
        item = resp.json()["items"][0]
        assert not {"input_data", "result", "error_message"} & set(item)

    def test_newest_first_with_a_tie_breaker(self, client_as):
        pool = _pool("admin")
        client_as(pool).get("/v1/workflows/runs")
        assert "ORDER BY r.created_at DESC, r.id DESC" in _run_queries(pool)[0].args[0]

    @pytest.mark.parametrize("params", [
        {"status": "lost"},
        {"since": "2026-11-17T00:00:00Z", "until": "2026-11-16T00:00:00Z"},
        {"since": "2026-11-17T00:00:00"},
        {"limit": 1000},
    ])
    def test_a_question_that_cannot_be_answered_is_refused(self, client_as, params):
        pool = _pool("admin")
        assert client_as(pool).get("/v1/workflows/runs", params=params).status_code == 422
        assert not _run_queries(pool)


class TestNarrowingByStarter:
    """A list of one person's runs is a record of that person (CHY-31)."""

    @pytest.mark.req("REQ-AUDIT-005")
    def test_a_reviewer_may_not_list_somebody_elses_runs(self, client_as):
        pool = _pool("reviewer")
        resp = client_as(pool).get("/v1/workflows/runs", params={"started_by": str(_SOMEONE)})
        assert resp.status_code == 403
        assert not _run_queries(pool)

    def test_ones_own_runs_are_always_open(self, client_as):
        pool = _pool("consumer")
        resp = client_as(pool).get("/v1/workflows/runs", params={"started_by": str(_ME)})
        assert resp.status_code == 200
        assert _run_queries(pool)[0].args[1] == _ME

    def test_admin_may(self, client_as):
        pool = _pool("admin")
        resp = client_as(pool).get("/v1/workflows/runs", params={"started_by": str(_SOMEONE)})
        assert resp.status_code == 200


class TestPaging:
    def test_a_cursor_the_caller_does_not_see_is_refused(self, client_as):
        """Unknown and invisible answer alike: the refusal says nothing about runs elsewhere."""
        pool = _pool("reviewer")  # run_position finds no row
        resp = client_as(pool).get("/v1/workflows/runs", params={"after": str(uuid4())})
        assert resp.status_code == 422
        assert not _run_queries(pool)

    def test_a_known_cursor_continues_after_it(self, client_as):
        cursor = uuid4()
        pool = _pool("reviewer", position={"created_at": _NOW, "id": cursor})
        resp = client_as(pool).get("/v1/workflows/runs", params={"after": str(cursor)})
        assert resp.status_code == 200, resp.text
        sql, *params = _run_queries(pool)[0].args
        assert "(r.created_at, r.id) < ($1::timestamptz, $2::uuid)" in sql
        assert params[:2] == [_NOW, cursor]
