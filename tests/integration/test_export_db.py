"""
tests/integration/test_export_db.py

The export of the installation on a real PostgreSQL (CHY-289).

What only the database shows:

  - every table file holds every row of its table, as the system context sees
    them, and the copy passes its own check
  - the export is recorded before it reads: its entry is in the copy, in the
    audit log and in the hash chain whose head the manifest names
  - rows are written as PostgreSQL writes them in UTC: a timestamp with
    +00:00, bytea as \\x hex
  - values stay as stored: a run's input holds its placeholder, not the value,
    and its mapping in the copy opens with the installation's key and with no
    other (the failure case)
  - every column the copy describes has its description from the database

The shared database holds what other tests left: the counts here are taken
right after the export, with nothing running in between.
"""
from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest

from api.v1._redaction import mapping_keys
from cli import export as command
from kernel import acting, export, mapping_cipher
from kernel.audit_chain import head
from tests.integration.conftest import _database_url
from tests.integration.test_run_placeholders_db import (  # noqa: F401 -- fixtures
    echo,
    people,
    resolvable,
)

pytestmark = pytest.mark.integration


def _rows(out: Path, table: str) -> list[dict]:
    with (out / export.TABLES_DIR / f"{table}.jsonl").open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


@pytest.fixture
async def copy(tmp_path, resolvable) -> tuple[Path, dict, UUID, str]:  # noqa: F811
    run_id, email = resolvable
    out = tmp_path / "export"
    manifest = await command.run(_database_url(), out)
    return out, manifest, run_id, email


class TestEverythingIsInIt:
    @pytest.mark.req("REQ-AUDIT-015")
    async def test_every_table_file_holds_every_row_and_the_copy_passes_its_check(
            self, copy, system_pool):
        out, manifest, _run, _email = copy
        assert [t["name"] for t in manifest["tables"]] == export.exported_tables()
        async with system_pool.acquire() as conn:
            for table in manifest["tables"]:
                count = await conn.fetchval(
                    f'SELECT count(*) FROM "{table["name"]}"')  # noqa: S608 -- inventory names
                assert table["rows"] == count, table["name"]
        assert export.verify(out) == []

    @pytest.mark.req("REQ-AUDIT-015")
    async def test_the_export_is_recorded_before_it_reads_and_the_copy_holds_the_record(
            self, copy, system_pool):
        out, manifest, _run, _email = copy
        entry = manifest["export"]["audit_entry"]
        recorded = [row for row in _rows(out, "audit_log") if row["id"] == entry]
        assert [(r["action"], r["actor_id"], r["target_ref"]) for r in recorded] == [
            ("installation.exported", None, None)]
        assert recorded[0]["payload"] == {"form": export.FORM,
                                          "tables": len(export.exported_tables())}
        links = [row for row in _rows(out, "audit_chain") if row["entry_id"] == entry]
        assert len(links) == 1, "its link is in the copy"
        seq, _, link_hash = manifest["audit_chain_head"].partition(":")
        assert int(seq) >= links[0]["seq"], "the head covers the export's own entry"
        async with system_pool.acquire() as conn:
            now = await head(conn)
        assert (now.seq, now.hash) == (int(seq), link_hash), "nothing written since"

    @pytest.mark.req("REQ-AUDIT-015")
    async def test_rows_are_written_as_postgresql_writes_them_in_utc(self, copy):
        out, _manifest, run_id, _email = copy
        [run] = [row for row in _rows(out, "workflow_runs") if row["id"] == str(run_id)]
        assert run["created_at"].endswith("+00:00")
        [mapping] = [row for row in _rows(out, "pii_mappings") if row["run_id"] == str(run_id)]
        assert mapping["nonce"].startswith("\\x") and mapping["ciphertext"].startswith("\\x")


class TestValuesStayAsStored:
    @pytest.mark.req("REQ-AUDIT-015")
    async def test_the_input_holds_the_placeholder_and_the_mapping_opens_only_with_the_key(
            self, copy):
        out, _manifest, run_id, email = copy
        [run] = [row for row in _rows(out, "workflow_runs") if row["id"] == str(run_id)]
        assert email not in json.dumps(run), "no value in the copy of the run"
        [row] = [r for r in _rows(out, "pii_mappings") if r["run_id"] == str(run_id)]
        sealed = mapping_cipher.Sealed(row["key_id"], bytes.fromhex(row["nonce"][2:]),
                                       bytes.fromhex(row["ciphertext"][2:]))

        opened = mapping_cipher.unseal(sealed, run_id=run_id, keys=mapping_keys())
        assert email in opened.values()

        stranger = mapping_cipher.keyring_from(mapping_cipher.generate_key(row["key_id"]))
        with pytest.raises(mapping_cipher.MappingUnreadableError):
            mapping_cipher.unseal(sealed, run_id=run_id, keys=stranger)


class TestTheFormatIsDescribed:
    @pytest.mark.req("REQ-AUDIT-017")
    async def test_every_column_of_the_copy_has_its_description(self, copy):
        _out, manifest, _run, _email = copy
        undescribed = [f"{t['name']}.{c['name']}" for t in manifest["tables"]
                       for c in t["columns"] if not c["description"]]
        assert undescribed == []
        assert all(t["description"] for t in manifest["tables"])


async def _undescribed(conn) -> list[str]:
    rows = await conn.fetch(
        "SELECT c.relname, a.attname, obj_description(c.oid, 'pg_class') IS NULL AS no_table, "
        "       col_description(c.oid, a.attnum) IS NULL AS no_column "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public' "
        "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
        "WHERE c.relkind = 'r' AND c.relname = ANY($1::text[]) ORDER BY 1, 2",
        list(export.INVENTORY))
    tables = sorted({r["relname"] for r in rows if r["no_table"]})
    return tables + [f"{r['relname']}.{r['attname']}" for r in rows if r["no_column"]]


class TestEveryColumnIsDescribed:
    @pytest.mark.req("REQ-AUDIT-017")
    async def test_every_table_and_column_the_application_keeps_has_a_comment(self, pool):
        async with pool.acquire() as conn:
            assert await _undescribed(conn) == []

    @pytest.mark.req("REQ-AUDIT-017")
    async def test_a_column_added_without_a_comment_is_found(self, owner_pool):
        """The failure case: a migration that adds a column and no COMMENT."""
        async with owner_pool.acquire() as conn:
            transaction = conn.transaction()
            await transaction.start()
            try:
                await conn.execute("ALTER TABLE scope_nodes ADD COLUMN probe_undescribed text")
                assert await _undescribed(conn) == ["scope_nodes.probe_undescribed"]
            finally:
                await transaction.rollback()


async def test_the_system_context_is_what_the_export_reads(system_pool):
    """The copy is of every run, not of the runs one person sees: the pool it
    uses is set up like this one (cli/export.py, acting.as_system)."""
    async with system_pool.acquire() as conn:
        assert await conn.fetchval("SELECT current_setting($1, true)",
                                   acting.SYSTEM_SETTING) == "on"
