"""
tests/integration/test_actor_last_seen_db.py

When an account last made a request, on a real PostgreSQL, as the application
role (CHY-288, migration 056).

What only the database can show:
  - the throttle is in the UPDATE itself: within the hour it matches no row and
    leaves the row version as it was; after it, the time moves
  - the application may UPDATE exactly the columns kernel/retention.py lists for
    actors, last_seen_at among them, and not `id` or `created_at`
  - noting a request writes no audit entry, so the hash chain does not move
  - an erasure clears the time, a request after it cannot put it back, and the
    CHECK refuses it even from the owner
  - the account report reads it

The database is shared by every test of the run, so each test looks only at the
accounts it made.
"""
from __future__ import annotations

from datetime import timedelta

import asyncpg
import pytest

from kernel import account_report, audit_chain, identity
from kernel.identity import LAST_SEEN_RESOLUTION, resolve_actor
from kernel.retention import INVENTORY
from tests.integration._callers import caller

pytestmark = pytest.mark.integration


async def _seen(pool, actor_id):
    return await pool.fetchrow(
        "SELECT last_seen_at, xmin::text AS version FROM actors WHERE id = $1", actor_id)


class TestTheThrottle:
    @pytest.mark.req("REQ-ACCOUNT-001")
    async def test_a_request_is_noted_and_the_next_within_the_hour_writes_nothing(self, pool):
        person = caller("consumer")
        actor_id = (await resolve_actor(pool, person)).id
        first = await _seen(pool, actor_id)
        assert first["last_seen_at"] is not None

        await resolve_actor(pool, person)
        again = await _seen(pool, actor_id)
        # Same value and the same row version: the UPDATE matched nothing.
        assert again["last_seen_at"] == first["last_seen_at"]
        assert again["version"] == first["version"]

    @pytest.mark.req("REQ-ACCOUNT-001")
    async def test_after_the_hour_the_time_moves(self, pool):
        person = caller("consumer")
        actor_id = (await resolve_actor(pool, person)).id
        earlier = await pool.fetchval(
            "UPDATE actors SET last_seen_at = now() - $2::interval WHERE id = $1 "
            "RETURNING last_seen_at",
            actor_id, LAST_SEEN_RESOLUTION + timedelta(minutes=1))

        await resolve_actor(pool, person)
        assert (await _seen(pool, actor_id))["last_seen_at"] > earlier

    @pytest.mark.req("REQ-ACCOUNT-001")
    async def test_noting_writes_no_audit_entry_and_the_chain_stays(self, pool):
        """A usage datum, not an act: the head of the chain (055) does not move."""
        person = caller("reviewer")
        actor_id = (await resolve_actor(pool, person)).id
        await pool.execute(
            "UPDATE actors SET last_seen_at = NULL WHERE id = $1", actor_id)
        async with pool.acquire() as conn:
            head_before = await audit_chain.head(conn)
            entries_before = await conn.fetchval(
                "SELECT count(*) FROM audit_log WHERE actor_id = $1", actor_id)

            await resolve_actor(pool, person)

            assert (await _seen(pool, actor_id))["last_seen_at"] is not None
            assert await audit_chain.head(conn) == head_before
            assert await conn.fetchval(
                "SELECT count(*) FROM audit_log WHERE actor_id = $1", actor_id) == entries_before


class TestTheColumnGrant:
    @pytest.mark.req("REQ-ACCOUNT-001")
    @pytest.mark.parametrize("table", sorted(t for t, e in INVENTORY.items() if e.update_columns))
    async def test_update_is_granted_on_exactly_the_listed_columns(self, pool, table):
        columns = await pool.fetch(
            "SELECT column_name, has_column_privilege(current_user, $1, column_name, 'UPDATE') "
            "AS may FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = $1", table)
        assert {c["column_name"] for c in columns if c["may"]} == set(INVENTORY[table].update_columns)

    @pytest.mark.req("REQ-ACCOUNT-001")
    @pytest.mark.parametrize("statement", [
        "UPDATE actors SET created_at = now() - interval '1 year' WHERE id = $1",
        "UPDATE actors SET id = gen_random_uuid() WHERE id = $1",
    ], ids=["created_at", "id"])
    async def test_the_application_cannot_redate_or_renumber_an_account(self, pool, statement):
        actor_id = (await resolve_actor(pool, caller("consumer"))).id
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await pool.execute(statement, actor_id)

    async def test_the_columns_it_needs_it_may_write(self, pool):
        """Counter-probe: a role that could update nothing would pass the test above."""
        actor_id = (await resolve_actor(pool, caller("consumer"))).id
        assert await pool.execute(
            "UPDATE actors SET last_seen_at = now(), role = 'consumer' WHERE id = $1",
            actor_id) == "UPDATE 1"


class TestErasure:
    @pytest.mark.req("REQ-ACCOUNT-001")
    async def test_an_erasure_clears_it_and_a_late_request_cannot_restore_it(self, pool):
        admin = caller("admin")
        await resolve_actor(pool, admin)
        person = caller("consumer")
        actor_id = (await resolve_actor(pool, person)).id
        assert (await _seen(pool, actor_id))["last_seen_at"] is not None

        await identity.anonymize_actor(pool, admin, actor_id)
        assert (await _seen(pool, actor_id))["last_seen_at"] is None

        # A request that resolved just before the erasure committed.
        await identity._note_seen(pool, actor_id)
        assert (await _seen(pool, actor_id))["last_seen_at"] is None

    @pytest.mark.req("REQ-ACCOUNT-001")
    async def test_the_database_refuses_an_erased_account_with_a_last_request(
            self, pool, owner_pool):
        admin = caller("admin")
        await resolve_actor(pool, admin)
        actor_id = (await resolve_actor(pool, caller("consumer"))).id
        await identity.anonymize_actor(pool, admin, actor_id)
        with pytest.raises(asyncpg.CheckViolationError,
                           match="actors_anonymized_has_no_last_seen"):
            await owner_pool.execute(
                "UPDATE actors SET last_seen_at = now() WHERE id = $1", actor_id)


class TestTheReport:
    @pytest.mark.req("REQ-ACCOUNT-001")
    async def test_the_report_carries_the_last_request_of_an_account_that_only_reads(
            self, pool):
        """The case `last_action_at` misses: a request with no audit entry."""
        admin = caller("admin")
        await resolve_actor(pool, admin)
        reader = caller("consumer")
        reader_id = (await resolve_actor(pool, reader)).id
        seen = (await _seen(pool, reader_id))["last_seen_at"]

        report = await account_report.report(pool, admin)
        (found,) = [a for a in report.accounts if a.actor_id == reader_id]
        assert found.last_seen_at == seen
        # Provisioning is the only entry the reader wrote; reading wrote none.
        assert found.last_action_at is not None and found.last_action_at <= seen
