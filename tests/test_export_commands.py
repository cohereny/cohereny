"""
tests/test_export_commands.py

The export and the report commands without a database (CHY-287, CHY-289): what
they do with the connection they are given, against stand-ins for it.

  - kernel/export.write reads in one REPEATABLE READ, READ ONLY transaction
    with the time zone at UTC, writes one file per table and every other file
    of a copy, and the copy passes its own check; a table of the inventory the
    database does not have stops the export instead of leaving it out
  - cli/export.run prepares the directory, checks the role, records, then writes
  - cli/report.run gives the bytes of every form and nothing for a run that
    does not exist

What only the database shows is tests/integration/test_export_db.py and
tests/integration/test_run_report_db.py.
"""
from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from cli import export as export_command
from cli import report as report_command
from contexts.orchestration.errors import RunNotFound
from kernel import export
from tests.test_run_report import _report

_CREATED = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


class _Conn:
    """A connection that answers the export's statements: the catalog, the head of
    the chain, and two rows per table."""

    def __init__(self, tables: list[str]):
        self.tables = tables
        self.executed: list[str] = []
        self.transactions: list[dict] = []

    @asynccontextmanager
    async def _transaction(self, **options):
        self.transactions.append(options)
        yield

    def transaction(self, **options):
        return self._transaction(**options)

    async def execute(self, query, *args):
        self.executed.append(query)

    async def fetchrow(self, query, *args):
        return {"seq": 7, "hash": "ab" * 32}

    async def fetch(self, query, *args):
        return [{"table_name": name, "table_description": f"The {name}.", "attnum": 1,
                 "attname": "id", "type": "uuid", "attnotnull": True, "description": "Id.",
                 "primary_key": ["id"], "references": None} for name in self.tables]

    async def cursor(self, query, prefetch=None):
        table = re.search(r'FROM "(\w+)" t', query)[1]
        for number in range(2):
            yield {"line": json.dumps({"id": f"{table}-{number}"})}


class TestWriting:
    @pytest.mark.req("REQ-AUDIT-015")
    async def test_one_snapshot_in_utc_one_file_per_table_and_a_copy_that_checks(self, tmp_path):
        out = tmp_path / "copy"
        export.prepare(out)
        conn = _Conn(export.exported_tables())
        manifest = await export.write(conn, out, recorded=export.Recorded(uuid4(), _CREATED),
                                      version="0.3.0", migration="057_column_comments")

        assert conn.transactions == [{"isolation": "repeatable_read", "readonly": True}]
        assert conn.executed == ["SET LOCAL TimeZone = 'UTC'"]
        assert [t["rows"] for t in manifest["tables"]] == [2] * len(export.exported_tables())
        assert manifest["audit_chain_head"] == "7:" + "ab" * 32
        for name in (export.MANIFEST, "export.html", "export.md", "export.pdf", export.SUMS):
            assert (out / name).is_file(), name
        assert (out / export.MANIFEST).stat().st_mode & 0o777 == 0o600
        assert export.verify(out) == []

    async def test_a_table_the_database_does_not_have_stops_the_export(self, tmp_path):
        out = tmp_path / "copy"
        export.prepare(out)
        conn = _Conn(export.exported_tables()[1:])
        with pytest.raises(LookupError, match=export.exported_tables()[0]):
            await export.write(conn, out, recorded=export.Recorded(uuid4(), _CREATED),
                               version="0.3.0", migration="057")


class _Pool:
    def __init__(self, conn):
        self.conn = conn
        self.closed = False

    @asynccontextmanager
    async def _acquire(self):
        yield self.conn

    def acquire(self):
        return self._acquire()

    async def close(self):
        self.closed = True


@pytest.fixture
def pool(monkeypatch):
    """asyncpg.create_pool for both commands, and the role check, stood in for."""
    made = _Pool(object())

    async def create_pool(*args, **kwargs):
        made.options = kwargs
        return made

    monkeypatch.setattr(export_command.asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(report_command.asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(export_command.least_privilege, "check", AsyncMock())
    return made


class TestTheExportCommand:
    @pytest.mark.req("REQ-AUDIT-015")
    async def test_it_prepares_records_then_writes_in_the_system_context(
            self, tmp_path, pool, monkeypatch):
        calls = []
        recorded = export.Recorded(uuid4(), _CREATED)

        async def record(conn, *, tables):
            calls.append(("record", tables))
            return recorded

        async def write(conn, out, *, recorded, version, migration):
            calls.append(("write", out.is_dir(), recorded.entry_id, migration))
            return {"tables": []}

        monkeypatch.setattr(export_command.export, "record", record)
        monkeypatch.setattr(export_command.export, "write", write)
        out = tmp_path / "copy"
        await export_command.run("postgresql://stand-in", out)

        assert calls == [("record", len(export.exported_tables())),
                         ("write", True, recorded.entry_id, export_command.migration_state())]
        assert pool.options["setup"].__name__ == "as_system"
        assert pool.closed


class TestTheReportCommand:
    @pytest.mark.req("REQ-AUDIT-014")
    @pytest.mark.parametrize(("form", "start"), [("json", b"{"), ("html", b"<!doctype html>"),
                                                  ("md", b"# Run report"), ("pdf", b"%PDF-")])
    async def test_every_form_as_bytes(self, pool, monkeypatch, form, start):
        built = _report()
        build = AsyncMock(return_value=built)
        monkeypatch.setattr(report_command.orchestration, "build_report", build)

        content = await report_command.run("postgresql://stand-in", built.run.id,
                                           report_format=form)

        assert content.startswith(start)
        assert build.await_args.kwargs == {"actor_id": None, "report_format": form}
        assert pool.closed

    async def test_a_run_that_does_not_exist_gives_nothing(self, pool, monkeypatch):
        monkeypatch.setattr(report_command.orchestration, "build_report",
                            AsyncMock(side_effect=RunNotFound))
        assert await report_command.run("postgresql://stand-in", uuid4(),
                                        report_format="pdf") is None
