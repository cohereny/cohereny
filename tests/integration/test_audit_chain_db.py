"""
tests/integration/test_audit_chain_db.py

The hash chain over the audit log on a real PostgreSQL (CHY-290, migration 055).

What only the database shows:

  - a link is written when the transaction commits, for every row inserted
    into audit_log — the made-up entries here (`_write`), the record of
    `cc verify` that write_audit writes, and the one SQL writes itself
    (cc_supersede_block); a rolled-back
    entry leaves none; transactions writing in parallel get one chain, not a
    fork; under REPEATABLE READ the commit is refused
  - SQL and Python compute the same link — the fixed value of
    tests/test_audit_chain.py — and the link covers every column of the log
  - the chain refuses change even from the owner, the application cannot
    write a link, and an entry cannot be deleted while its link exists
  - what the owner of the tables can still do — switch a trigger off, change,
    remove or slip in an entry, recompute the chain — `cc verify` finds, each
    at its place; a recomputed chain only against an anchor taken before
  - the stock: the migration's own block chains the entries it finds
  - `cc verify` as the application role, recorded and itself chained

Everything the owner does here happens in a transaction that is rolled back:
the shared database keeps one intact chain for every other test.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from cli import verify as cc_verify
from contexts.repository import service as repository
from contexts.repository.schema import BlockCreate
from kernel import audit_chain, least_privilege
from kernel.audit import target_ref
from kernel.audit_chain import (
    ANCHOR_BEYOND_HEAD,
    ANCHOR_DIFFERS,
    CHAINED_COLUMNS,
    ENTRY_UNCHAINED,
    GENESIS,
    LINK_CHANGED,
    LINK_MISSING,
    PROTECTION_OFF,
    Anchor,
    ChainedEntry,
    link_hash,
)
from tests.integration._callers import caller
from tests.integration._redis import Generations
from tests.integration.conftest import _database_url, _owner_database_url
from tests.test_audit_chain import GOLDEN_ENTRY, GOLDEN_HASH, GOLDEN_PREV, GOLDEN_SEQ

pytestmark = pytest.mark.integration

_MIGRATION = Path(__file__).resolve().parents[2] / "migrations" / "055_audit_chain.sql"


async def _write(conn, action: str, *, target: str | None = None,
                 payload: dict | None = None):
    """Insert an entry as kernel/audit.py does, past the event catalog. Its id.

    The chain is the database's: a trigger links every row of audit_log,
    however it got there — write_audit, an SQL function (016), the owner by
    hand. The entries written here are made up (`it.*`) so that the shared
    database never takes them for events of the product; the event catalog
    refuses exactly such an entry when the kernel writes it (CHY-298,
    tests/test_audit_events.py), which is why they go in past it.
    """
    return await conn.fetchval(
        "INSERT INTO audit_log (actor_id, action, target_ref, payload) "
        "VALUES (NULL, $1, $2, $3::text::jsonb) RETURNING id",
        action, target, json.dumps(payload or {}))


async def _entries(pool, n: int = 1) -> list:
    """Write n entries, each committed on its own; their ids, oldest first."""
    target = target_ref("it", uuid4())
    return [await _write(pool, "it.chained", target=target, payload={"n": i})
            for i in range(n)]


async def _link(conn, entry_id):
    return await conn.fetchrow("SELECT * FROM audit_chain WHERE entry_id = $1", entry_id)


async def _hash_before(conn, seq: int) -> str:
    """The hash a link at `seq` must name: its predecessor's, or nothing's."""
    found = await conn.fetchval("SELECT hash FROM audit_chain WHERE seq = $1", seq - 1)
    return GENESIS if seq == 1 else found


@asynccontextmanager
async def _as_the_owner(owner_pool):
    """A transaction as the owner of the tables, always rolled back: what the
    owner switches off or rewrites here is as before for every other test."""
    async with owner_pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            yield conn
        finally:
            await transaction.rollback()


async def _rewrite(conn, entry_id, payload: dict) -> None:
    """What the owner can do since 011 without leaving a trace: switch the
    trigger off, change the entry, switch it on again."""
    await conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_no_update")
    await conn.execute("UPDATE audit_log SET payload = $2::text::jsonb WHERE id = $1",
                       entry_id, json.dumps(payload))
    await conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_no_update")


async def _recompute_from(conn, seq: int) -> None:
    """And what the owner can do to the chain: every link from `seq` on, again,
    the way migration 055 computes them."""
    await conn.execute("ALTER TABLE audit_chain DISABLE TRIGGER audit_chain_no_update")
    before = await conn.fetchval("SELECT hash FROM audit_chain WHERE seq = $1", seq - 1)
    rows = await conn.fetch(
        "SELECT c.seq, l.id, l.actor_id, l.actor_role, l.action, l.target_ref, l.created_at, "
        "       l.payload::text AS payload_text "
        "FROM audit_chain c JOIN audit_log l ON l.id = c.entry_id "
        "WHERE c.seq >= $1 ORDER BY c.seq", seq)
    for row in rows:
        digest = await conn.fetchval(
            "SELECT cc_audit_chain_link(1, $1, $2, $3, $4, $5, $6, $7, $8, $9::text::jsonb)",
            before, row["seq"], row["id"], row["actor_id"], row["actor_role"], row["action"],
            row["target_ref"], row["created_at"], row["payload_text"])
        await conn.execute("UPDATE audit_chain SET prev_hash = $2, hash = $3 WHERE seq = $1",
                           row["seq"], before, digest)
        before = digest
    await conn.execute("ALTER TABLE audit_chain ENABLE TRIGGER audit_chain_no_update")


async def _verify(conn, *anchors) -> audit_chain.ChainReport:
    """The check on this connection, in its transaction — or in one of its own."""
    if conn.is_in_transaction():
        return await audit_chain.verify_chain(conn, anchors)
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        return await audit_chain.verify_chain(conn, anchors)


# ── a link per entry, at commit ───────────────────────────────────────────────

class TestEveryEntryIsChained:
    @pytest.mark.req("REQ-AUDIT-006")
    async def test_entries_get_their_links_when_the_transaction_commits(self, pool):
        async with pool.acquire() as conn:
            async with conn.transaction():
                first = await _write(conn, "it.chained", payload={"n": 1})
                second = await _write(conn, "it.chained", payload={"n": 2})
                assert await _link(pool, first) is None, "linked before the commit"
            one, two = await _link(pool, first), await _link(pool, second)
        assert two["seq"] == one["seq"] + 1
        assert two["prev_hash"] == one["hash"]
        assert await _hash_before(pool, one["seq"]) == one["prev_hash"]

    async def test_an_entry_rolled_back_leaves_no_link(self, pool):
        before = await pool.fetchval("SELECT count(*) FROM audit_chain")
        async with pool.acquire() as conn:
            transaction = conn.transaction()
            await transaction.start()
            await _write(conn, "it.rolled_back")
            await transaction.rollback()
        assert await pool.fetchval("SELECT count(*) FROM audit_chain") == before

    @pytest.mark.req("REQ-AUDIT-006")
    async def test_an_entry_sql_writes_itself_is_chained_too(self, pool, scope):
        """cc_supersede_block (016) writes its entry in SQL — the reason the link
        is made by a trigger and not in kernel/audit.py."""
        block = await repository.create_block(
            pool, Generations(), caller("architect"),
            BlockCreate(scope_id=scope, block_type="system_prompt", content="Antworte knapp."))
        await pool.fetchrow("SELECT version FROM cc_supersede_block($1, 'Antworte ausführlich.')",
                            block.block_id)
        entry_id = await pool.fetchval(
            "SELECT id FROM audit_log WHERE action = 'block.superseded' AND target_ref = $1",
            target_ref("block", block.block_id))
        assert await _link(pool, entry_id) is not None

    @pytest.mark.req("REQ-AUDIT-006")
    async def test_writers_in_parallel_get_one_chain_and_no_fork(self, pool):
        """Twelve transactions, three entries each, interleaved: every link names
        the one before it, and a transaction's entries stand together, because it
        appends them all under one lock at its commit."""
        async def writer(n: int) -> list:
            conn = await asyncpg.connect(_database_url())
            try:
                async with conn.transaction():
                    ids = []
                    for i in range(3):
                        ids.append(await _write(conn, "it.parallel",
                                                payload={"writer": n, "i": i}))
                        await asyncio.sleep(0.01)
                    return ids
            finally:
                await conn.close()

        batches = await asyncio.gather(*(writer(n) for n in range(12)))

        links = {entry_id: await _link(pool, entry_id) for batch in batches for entry_id in batch}
        assert all(links.values()), "an entry without a link"
        seqs = sorted(link["seq"] for link in links.values())
        assert seqs == list(range(seqs[0], seqs[0] + 36)), "a gap or a double"
        for link in links.values():
            assert await _hash_before(pool, link["seq"]) == link["prev_hash"]
        for batch in batches:
            mine = [links[entry_id]["seq"] for entry_id in batch]
            assert mine == list(range(mine[0], mine[0] + 3))

    @pytest.mark.req("REQ-AUDIT-006")
    async def test_an_entry_written_under_repeatable_read_is_refused(self, pool):
        """The head would be read from the transaction's first snapshot and could
        miss a link committed since. Refused at the commit, every time."""
        target = target_ref("it", uuid4())
        async with pool.acquire() as conn:
            with pytest.raises(asyncpg.exceptions.InvalidTransactionStateError,
                               match="READ COMMITTED only"):
                async with conn.transaction(isolation="repeatable_read"):
                    await _write(conn, "it.repeatable_read", target=target)
        assert await pool.fetchval(
            "SELECT count(*) FROM audit_log WHERE target_ref = $1", target) == 0


# ── one form in two languages ─────────────────────────────────────────────────

class TestOneForm:
    @pytest.mark.req("REQ-AUDIT-006")
    async def test_sql_computes_the_fixed_value_python_does(self, pool):
        entry = GOLDEN_ENTRY
        digest = await pool.fetchval(
            "SELECT cc_audit_chain_link(1, $1, $2, $3, $4, $5, $6, $7, $8, $9::text::jsonb)",
            GOLDEN_PREV, GOLDEN_SEQ, entry["entry_id"], entry["actor_id"], entry["actor_role"],
            entry["action"], entry["target_ref"], entry["created_at"], entry["payload_text"])
        assert digest == GOLDEN_HASH

    async def test_a_written_link_is_what_python_computes_from_the_row(self, pool):
        """With what the database makes of a payload: numbers, escapes, umlauts."""
        target = target_ref("it", uuid4())
        entry_id = await _write(pool, "it.form", target=target, payload={
            "betrag": 1.50, "zeilen": "a\nb", "zitat": 'er sagte "nein"', "name": "Jürgen"})
        row = await pool.fetchrow(
            "SELECT c.seq, c.prev_hash, c.hash, l.actor_id, l.actor_role, l.action, "
            "       l.target_ref, l.created_at, l.payload::text AS payload_text "
            "FROM audit_chain c JOIN audit_log l ON l.id = c.entry_id WHERE l.id = $1", entry_id)
        assert row["hash"] == link_hash(row["prev_hash"], row["seq"],
                                        ChainedEntry.from_row({**row, "id": entry_id}))

    @pytest.mark.req("REQ-AUDIT-006")
    async def test_the_link_covers_every_column_of_the_log(self, pool):
        """A column added to audit_log could otherwise change without breaking a link."""
        columns = {r["column_name"] for r in await pool.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'audit_log'")}
        assert columns == set(CHAINED_COLUMNS)


# ── what the chain refuses ────────────────────────────────────────────────────

class TestTheChainIsAppendOnly:
    @pytest.mark.req("REQ-AUDIT-006")
    @pytest.mark.parametrize("statement", [
        "UPDATE audit_chain SET hash = repeat('0', 64)",
        "DELETE FROM audit_chain",
        "TRUNCATE audit_chain",
    ], ids=["update", "delete", "truncate"])
    async def test_even_the_owner_is_refused(self, pool, owner_pool, statement):
        """In a transaction rolled back: were the trigger gone, the statement
        would otherwise rewrite the chain every other test reads."""
        await _entries(pool)
        async with _as_the_owner(owner_pool) as conn:
            with pytest.raises(asyncpg.exceptions.IntegrityConstraintViolationError,
                               match="append-only"):
                await conn.execute(statement)

    @pytest.mark.req("REQ-AUDIT-006")
    async def test_the_application_cannot_write_a_link(self, pool):
        [entry_id] = await _entries(pool)
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await pool.execute(
                "INSERT INTO audit_chain (seq, form, entry_id, prev_hash, hash) "
                "VALUES (1000000000, 1, $1, repeat('1', 64), repeat('2', 64))", entry_id)

    async def test_a_plain_truncate_of_the_log_meets_the_links_first(self, pool, owner_pool):
        """A second wall beside the trigger of 011: the links refer to the entries.
        TRUNCATE … CASCADE gets past it and meets the trigger
        (test_governance_triggers.py)."""
        await _entries(pool)
        with pytest.raises(asyncpg.exceptions.FeatureNotSupportedError, match="foreign key"):
            await owner_pool.execute("TRUNCATE audit_log")

    async def test_an_entry_cannot_be_deleted_while_its_link_exists(self, pool, owner_pool):
        """With the log's own trigger off, the foreign key still holds — and
        switching that off takes a superuser."""
        [entry_id] = await _entries(pool)
        async with _as_the_owner(owner_pool) as conn:
            await conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_no_delete")
            with pytest.raises(asyncpg.exceptions.ForeignKeyViolationError):
                await conn.execute("DELETE FROM audit_log WHERE id = $1", entry_id)


# ── what the owner can still do, and what cc verify sees of it ────────────────

class TestWhatTheOwnerDidIsFound:
    @pytest.mark.req("REQ-AUDIT-007")
    async def test_the_chain_of_this_database_is_intact(self, pool):
        """Counter-probe for the findings below: the shared database, after every
        test before this one, passes."""
        async with pool.acquire() as conn:
            report = await _verify(conn)
        assert report.ok, report.problems[:5]
        assert report.links == report.entries > 0

    @pytest.mark.req("REQ-AUDIT-007")
    async def test_a_changed_entry_is_found_at_its_link(self, pool, owner_pool):
        _, changed, _ = await _entries(pool, 3)
        async with _as_the_owner(owner_pool) as conn:
            await _rewrite(conn, changed, {"n": "rewritten"})
            report = await _verify(conn)
        assert report.counts == Counter({LINK_CHANGED: 1})
        assert report.problems[0].entry_id == changed

    @pytest.mark.req("REQ-AUDIT-007")
    async def test_an_entry_slipped_in_with_the_chain_switched_off(self, pool, owner_pool):
        await _entries(pool)
        async with _as_the_owner(owner_pool) as conn:
            await conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_chain")
            stray = await _write(conn, "block.approved", target=target_ref("block", uuid4()))
            report = await _verify(conn)
        assert report.counts == Counter({ENTRY_UNCHAINED: 1, PROTECTION_OFF: 1})
        assert stray in {problem.entry_id for problem in report.problems}
        assert report.protections["audit_log.audit_log_chain"] == "off"

    @pytest.mark.req("REQ-AUDIT-007")
    async def test_an_entry_removed_with_its_link_leaves_a_gap(self, pool, owner_pool):
        _, removed, _ = await _entries(pool, 3)
        async with _as_the_owner(owner_pool) as conn:
            for table in ("audit_chain", "audit_log"):
                await conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER {table}_no_delete")
            seq = await conn.fetchval("DELETE FROM audit_chain WHERE entry_id = $1 "
                                      "RETURNING seq", removed)
            await conn.execute("DELETE FROM audit_log WHERE id = $1", removed)
            for table in ("audit_chain", "audit_log"):
                await conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER {table}_no_delete")
            report = await _verify(conn)
        assert report.counts == Counter({LINK_MISSING: 1})
        assert report.problems[0].seq == seq

    @pytest.mark.req("REQ-AUDIT-008")
    async def test_a_chain_cut_at_its_end_is_found_by_an_older_anchor(self, pool, owner_pool):
        """Removing the newest entries with their links leaves no gap: the chain
        alone looks whole. An anchor taken before knows it was longer."""
        cut = await _entries(pool, 2)
        async with pool.acquire() as conn:
            anchor = await audit_chain.head(conn)
        async with _as_the_owner(owner_pool) as conn:
            for table in ("audit_chain", "audit_log"):
                await conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER {table}_no_delete")
            await conn.execute("DELETE FROM audit_chain WHERE entry_id = ANY($1::uuid[])", cut)
            await conn.execute("DELETE FROM audit_log WHERE id = ANY($1::uuid[])", cut)
            for table in ("audit_chain", "audit_log"):
                await conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER {table}_no_delete")
            alone = await _verify(conn)
            anchored = await _verify(conn, anchor)
        assert alone.ok
        assert anchored.counts == Counter({ANCHOR_BEYOND_HEAD: 1})

    @pytest.mark.req("REQ-AUDIT-008")
    async def test_a_recomputed_chain_passes_alone_and_fails_against_an_anchor_taken_before(
            self, pool, owner_pool):
        """The case of the ticket: an entry changed in the database and the chain
        recomputed completely afterwards. Without an anchor, `cc verify` cannot
        see it — that is the limit SECURITY.md states. With the head taken out
        before the change, it fails."""
        _, changed, _ = await _entries(pool, 3)
        async with pool.acquire() as conn:
            anchor = await audit_chain.head(conn)
        async with _as_the_owner(owner_pool) as conn:
            await _rewrite(conn, changed, {"n": "rewritten"})
            await _recompute_from(conn, (await _link(conn, changed))["seq"])
            alone = await _verify(conn)
            anchored = await _verify(conn, anchor)
        assert alone.ok, "the rewrite is invisible without an anchor"
        assert anchored.counts == Counter({ANCHOR_DIFFERS: 1})
        assert anchored.anchors[0].found != anchor.hash

    @pytest.mark.req("REQ-AUDIT-007")
    async def test_a_trigger_left_switched_off_is_reported(self, pool, owner_pool):
        async with _as_the_owner(owner_pool) as conn:
            await conn.execute("ALTER TABLE audit_chain DISABLE TRIGGER audit_chain_no_truncate")
            report = await _verify(conn)
        assert report.counts == Counter({PROTECTION_OFF: 1})
        assert report.protections["audit_chain.audit_chain_no_truncate"] == "off"


# ── the stock ─────────────────────────────────────────────────────────────────

def _stock_block() -> str:
    """The block of migration 055 that chains the entries written before it."""
    sql = _MIGRATION.read_text(encoding="utf-8")
    [block] = re.findall(r"^DO \$\$.*?^\$\$;$", sql, re.S | re.M)
    return block


async def test_the_migration_chains_the_entries_it_finds(pool, owner_pool):
    """Run as the owner on an empty chain — in a transaction rolled back — the
    block of the migration gives every entry a link, and the check passes."""
    await _entries(pool, 2)
    async with _as_the_owner(owner_pool) as conn:
        await conn.execute("ALTER TABLE audit_chain DISABLE TRIGGER audit_chain_no_delete")
        await conn.execute("DELETE FROM audit_chain")
        await conn.execute("ALTER TABLE audit_chain ENABLE TRIGGER audit_chain_no_delete")
        assert not (await _verify(conn)).ok, "an empty chain must not pass"
        await conn.execute(_stock_block())
        report = await _verify(conn)
    assert report.ok, report.problems[:5]
    assert report.links == report.entries


# ── cc verify, as the operator runs it ────────────────────────────────────────

class TestCcVerify:
    @pytest.mark.req("REQ-AUDIT-007")
    async def test_it_runs_as_the_application_role_and_its_check_is_chained(self, pool):
        await _entries(pool)
        async with pool.acquire() as conn:
            anchor = await audit_chain.head(conn)

        result = await cc_verify.verify(_database_url(), anchors=[anchor])

        assert result.chain.ok, result.chain.problems[:5]
        assert result.recorded and result.chain.anchors[0].matches
        entry = await pool.fetchrow(
            "SELECT id, payload::text AS payload FROM audit_log "
            "WHERE action = 'audit_chain.verified' ORDER BY created_at DESC LIMIT 1")
        payload = json.loads(entry["payload"])
        assert payload["head"] == str(result.chain.head)
        assert payload["anchors_matched"] == 1
        link = await _link(pool, entry["id"])
        assert link["seq"] == result.chain.head.seq + 1, "the check is the next link"

    async def test_no_record_writes_nothing(self, pool):
        before = await pool.fetchval("SELECT count(*) FROM audit_log")
        await cc_verify.verify(_database_url(), record=False)
        assert await pool.fetchval("SELECT count(*) FROM audit_log") == before

    async def test_the_owner_is_refused(self):
        """Like the purge: a check run with the owner's credentials would be
        run with the credentials it exists to watch."""
        with pytest.raises(least_privilege.ExcessPrivilegeError):
            await cc_verify.verify(_owner_database_url(), record=False)

    async def test_an_anchor_in_the_future_is_reported_not_ignored(self, pool):
        async with pool.acquire() as conn:
            head = await audit_chain.head(conn)
        result = await cc_verify.verify(
            _database_url(), anchors=[Anchor(head.seq + 1000, head.hash)], record=False)
        assert result.chain.counts[ANCHOR_BEYOND_HEAD] == 1
        assert not result.ok
