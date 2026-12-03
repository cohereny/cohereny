"""
tests/integration/test_audit_search_db.py

Searching the audit trail and listing runs, on a real PostgreSQL (CHY-286).

The unit tests show the clauses; this file shows that they select the right
rows: combined filters, the reason search with its own wildcards, paging by key
through entries that share a timestamp — every entry written in one transaction
did before migration 026, and those entries are kept for good — names read from
their tables, and the run list under the row security of migration 035.

The log is append-only and shared by every test of the run, so each test
writes under targets and people of its own and asks only about those.
"""
from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest

from contexts.orchestration import service as orchestration
from contexts.orchestration.schema import RunFilter
from kernel import audit_search, identity
from kernel.audit import ACTION_AUDIT_LOG_EXPORTED
from kernel.audit_search import AuditQuery
from kernel.errors import AccessDenied, CursorUnknown
from kernel.identity import resolve_actor
from kernel.schema import ANONYMIZED_DISPLAY_NAME
from tests.integration._callers import caller
from tests.integration.test_run_isolation_db import _member, _scope

pytestmark = pytest.mark.integration


async def _write(pool, *entries: tuple) -> None:
    """Each (actor_id, action, target, payload) in one transaction: one timestamp.

    Inserted as kernel/audit.py inserts, as the application role, but past the
    event catalog (CHY-298): the search reads every entry the log holds, and
    the log keeps entries for good that were written before the catalog — or
    before a field it now requires. What it finds must not depend on whether
    an entry matches today's catalog, so the entries here carry only what the
    test asks about. The role at the time is still copied by migration 050.
    """
    async with pool.acquire() as conn, conn.transaction():
        for actor_id, action, target, payload in entries:
            await conn.execute(
                "INSERT INTO audit_log (actor_id, action, target_ref, payload) "
                "VALUES ($1, $2, $3, $4::text::jsonb)",
                actor_id, action, target, json.dumps(payload))


async def _person(pool, role: str = "reviewer") -> UUID:
    return (await resolve_actor(pool, caller(role))).id


class TestFiltersCombine:
    @pytest.mark.req("REQ-AUDIT-001")
    async def test_object_person_action_and_reason_narrow_together(self, pool):
        alice, bob = await _person(pool), await _person(pool)
        block, other = f"block:{uuid4()}", f"block:{uuid4()}"
        await _write(pool,
                     (alice, "block.approved", block, {}),
                     (bob, "block.rejected", block, {"reason": "Typo, 100% sure"}),
                     (alice, "block.created", other, {}))

        async def actions(**filters) -> list[str]:
            return [e.action for e in await audit_search.search(pool, AuditQuery(**filters))]

        assert await actions(target=block, actor_id=alice) == ["block.approved"]
        assert await actions(target=block, actions=("block.rejected",)) == ["block.rejected"]
        assert await actions(actor_id=alice, actions=("block.approved", "block.created")) \
            == ["block.created", "block.approved"]
        # Case ignored; the search's own % is a percent sign, its _ an underscore.
        assert await actions(target=block, reason_contains="TYPO") == ["block.rejected"]
        assert await actions(target=block, reason_contains="0% s") == ["block.rejected"]
        assert await actions(target=block, reason_contains="typo_") == []

    async def test_a_kind_does_not_match_a_longer_kind(self, pool):
        """`workflow` must not find `workflow_run:…` — the colon is part of the prefix."""
        alice = await _person(pool)
        await _write(pool,
                     (alice, "workflow.created", f"workflow:{uuid4()}", {}),
                     (alice, "workflow.run_started", f"workflow_run:{uuid4()}", {}))
        found = await audit_search.search(pool, AuditQuery(actor_id=alice, target_kind="workflow"))
        assert [e.action for e in found] == ["workflow.created"]

    async def test_a_period_is_since_inclusive_until_exclusive(self, pool):
        alice = await _person(pool)
        target = f"block:{uuid4()}"
        await _write(pool, (alice, "block.created", target, {}))
        between = await pool.fetchval("SELECT clock_timestamp()")
        await _write(pool, (alice, "block.edited", target, {}))

        later = await audit_search.search(pool, AuditQuery(target=target, since=between))
        earlier = await audit_search.search(pool, AuditQuery(target=target, until=between))
        assert [e.action for e in later] == ["block.edited"]
        assert [e.action for e in earlier] == ["block.created"]


class TestPagingByKey:
    @pytest.mark.req("REQ-AUDIT-001")
    @pytest.mark.parametrize("newest_first", [True, False])
    async def test_entries_sharing_a_timestamp_are_neither_skipped_nor_repeated(
            self, pool, owner_pool, newest_first):
        """Written as the owner with one explicit timestamp: the application writes
        clock_timestamp() since 026, but the entries from before keep now()."""
        alice = await _person(pool)
        target = f"block:{uuid4()}"
        await owner_pool.execute(
            "INSERT INTO audit_log (actor_id, action, target_ref, payload, created_at) "
            "SELECT $1, 'block.edited', $2, jsonb_build_object('n', n), "
            "       '2026-08-01T12:00:00+00'::timestamptz FROM generate_series(0, 4) AS n",
            alice, target)
        stamps = await pool.fetchval(
            "SELECT count(DISTINCT created_at) FROM audit_log WHERE target_ref = $1", target)
        assert stamps == 1, "the test needs entries that share a timestamp"

        whole = await audit_search.search(
            pool, AuditQuery(target=target, newest_first=newest_first))
        paged, after = [], None
        while True:
            page = await audit_search.search(
                pool, AuditQuery(target=target, newest_first=newest_first, after=after), limit=2)
            paged += page
            if len(page) < 2:
                break
            after = page[-1].id
        assert [e.id for e in paged] == [e.id for e in whole]
        assert len({e.id for e in paged}) == 5

    async def test_the_two_orders_are_each_others_reverse(self, pool):
        alice = await _person(pool)
        target = f"block:{uuid4()}"
        await _write(pool, *[(alice, "block.edited", target, {"n": n}) for n in range(3)])
        newest = await audit_search.search(pool, AuditQuery(target=target))
        oldest = await audit_search.search(pool, AuditQuery(target=target, newest_first=False))
        assert [e.id for e in oldest] == [e.id for e in reversed(newest)]

    async def test_an_export_reads_every_page(self, pool):
        alice = await _person(pool)
        target = f"block:{uuid4()}"
        await _write(pool, *[(alice, "block.edited", target, {"n": n}) for n in range(5)])
        exported = [e async for e in audit_search.every_entry(
            pool, AuditQuery(target=target), page_size=2)]
        assert sorted(e.payload["n"] for e in exported) == [0, 1, 2, 3, 4]

    async def test_a_cursor_that_names_nothing_is_refused(self, pool):
        with pytest.raises(CursorUnknown):
            await audit_search.search(pool, AuditQuery(after=uuid4()))


class TestNames:
    @pytest.mark.req("REQ-AUDIT-003")
    async def test_people_and_scopes_by_name_and_an_erased_person_by_the_placeholder(
            self, pool, scope):
        admin = caller("admin")
        alice_caller, gone_caller = caller("reviewer"), caller("reviewer")
        alice = (await resolve_actor(pool, alice_caller)).id
        gone = (await resolve_actor(pool, gone_caller)).id
        await _write(pool,
                     (alice, "scope.member_added", f"scope:{scope}", {"member_id": str(gone)}),
                     (gone, "block.created", f"actor:{alice}", {}))
        await identity.anonymize_actor(pool, admin, gone)

        by_alice = await audit_search.search(pool, AuditQuery(actor_id=alice))
        by_gone = await audit_search.search(pool, AuditQuery(actor_id=gone))
        scope_name = await pool.fetchval("SELECT name FROM scope_nodes WHERE id = $1", scope)
        assert (by_alice[0].actor_name, by_alice[0].target_name) == (alice_caller.username, scope_name)
        assert (by_gone[0].actor_name, by_gone[0].target_name) == (
            ANONYMIZED_DISPLAY_NAME, alice_caller.username)
        assert gone_caller.sub not in by_gone[0].model_dump_json()

    async def test_a_workflow_is_named_through_its_context(self, pool, workflow):
        alice = await _person(pool)
        await _write(pool, (alice, "workflow.created", f"workflow:{workflow}", {}))
        [entry] = await audit_search.search(
            pool, AuditQuery(actor_id=alice, actions=("workflow.created",)),
            names={"workflow": orchestration.workflow_names})
        name, version = (await pool.fetchrow(
            "SELECT name, version FROM workflow_definitions WHERE id = $1", workflow)).values()
        assert entry.target_name == f"{name} v{version}"


class TestExportIsRecorded:
    @pytest.mark.req("REQ-AUDIT-004")
    async def test_the_entry_stands_in_the_objects_history_with_the_role(self, pool):
        admin = await _person(pool, "admin")
        target = f"block:{uuid4()}"
        query = AuditQuery(target=target, reason_contains="Mustermann")
        await audit_search.record_export(pool, admin, query, "jsonl")
        [entry] = await audit_search.search(
            pool, AuditQuery(target=target, actions=(ACTION_AUDIT_LOG_EXPORTED,)))
        assert (entry.actor_id, entry.actor_role) == (admin, "admin")
        assert entry.payload["format"] == "jsonl"
        assert entry.payload["query"]["reason_searched"] is True
        assert "Mustermann" not in entry.model_dump_json()


# ── the run list under row security (migration 035) ───────────────────────────

class _World:
    def __init__(self, **kw):
        self.__dict__.update(kw)


@pytest.fixture
async def runs_world(pool, system_pool) -> _World:
    """Two runs in a project, one in a neighbouring organisation, and the people."""
    org = await _scope(pool)
    project = await _scope(pool, parent=org)
    neighbour = await _scope(pool)
    people = {name: caller(role) for name, role in (
        ("starter", "contributor"), ("org_member", "reviewer"),
        ("neighbour", "reviewer"), ("stranger", "consumer"), ("admin", "admin"))}
    ids = {name: (await resolve_actor(pool, c)).id for name, c in people.items()}
    await _member(pool, org, ids["org_member"])
    await _member(pool, neighbour, ids["neighbour"])

    async def workflow(scope_id: UUID) -> UUID:
        return await pool.fetchval(
            "INSERT INTO workflow_definitions (scope_id, name) VALUES ($1, 'it') RETURNING id",
            scope_id)

    async def run(workflow_id: UUID, starter: UUID, status: str) -> UUID:
        return await system_pool.fetchval(
            "INSERT INTO workflow_runs (workflow_id, workflow_version, actor_id, input_data, status) "
            "VALUES ($1, 1, $2, '{\"patient\": \"Ms Mustermann\"}', $3) RETURNING id",
            workflow_id, starter, status)

    project_workflow, neighbour_workflow = await workflow(project), await workflow(neighbour)
    failed = await run(project_workflow, ids["starter"], "failed")
    complete = await run(project_workflow, ids["starter"], "complete")
    elsewhere = await run(neighbour_workflow, ids["neighbour"], "rejected")
    return _World(people=people, ids=ids, failed=failed, complete=complete,
                  elsewhere=elsewhere, workflows=(project_workflow, neighbour_workflow))


async def _listed(pool, world, who: str, **filters) -> set[UUID]:
    """The run ids `who` gets, from the world's two workflows only."""
    found: set[UUID] = set()
    for workflow_id in world.workflows:
        page = await orchestration.list_runs(
            pool, world.people[who], RunFilter(workflow_id=workflow_id, **filters))
        found |= {item.id for item in page.items}
    return found


class TestTheRunList:
    @pytest.mark.req("REQ-AUDIT-005")
    async def test_each_reader_gets_the_runs_they_could_open(self, pool, runs_world):
        w = runs_world
        assert await _listed(pool, w, "org_member") == {w.failed, w.complete}
        assert await _listed(pool, w, "starter") == {w.failed, w.complete}
        assert await _listed(pool, w, "neighbour") == {w.elsewhere}
        assert await _listed(pool, w, "admin") == {w.failed, w.complete, w.elsewhere}
        assert await _listed(pool, w, "stranger") == set()

    @pytest.mark.req("REQ-AUDIT-005")
    async def test_the_runs_that_did_not_end_as_planned(self, pool, runs_world):
        w = runs_world
        assert await _listed(pool, w, "admin", statuses=("failed", "rejected")) \
            == {w.failed, w.elsewhere}

    async def test_a_row_names_the_starter_and_carries_no_content(self, pool, runs_world):
        w = runs_world
        page = await orchestration.list_runs(
            pool, w.people["org_member"], RunFilter(workflow_id=w.workflows[0], statuses=("failed",)))
        [item] = page.items
        assert item.actor_name == w.people["starter"].username
        assert "Mustermann" not in page.model_dump_json()

    async def test_somebody_elses_runs_need_admin_ones_own_do_not(self, pool, runs_world):
        w = runs_world
        with pytest.raises(AccessDenied):
            await orchestration.list_runs(pool, w.people["org_member"],
                                          RunFilter(started_by=w.ids["starter"]))
        assert await _listed(pool, w, "starter", started_by=w.ids["starter"]) \
            == {w.failed, w.complete}
        assert await _listed(pool, w, "admin", started_by=w.ids["neighbour"]) == {w.elsewhere}

    async def test_paging_continues_after_a_run_and_refuses_one_out_of_view(
            self, pool, runs_world):
        w = runs_world
        member = w.people["org_member"]
        project = RunFilter(workflow_id=w.workflows[0])
        first = await orchestration.list_runs(pool, member, project, limit=1)
        second = await orchestration.list_runs(pool, member, project,
                                               limit=1, after=first.items[0].id)
        assert {first.items[0].id, second.items[0].id} == {w.failed, w.complete}
        with pytest.raises(CursorUnknown):
            await orchestration.list_runs(pool, member, after=w.elsewhere)
