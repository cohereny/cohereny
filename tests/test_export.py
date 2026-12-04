"""
tests/test_export.py

The export of the installation without a database (CHY-289): what goes into it,
the check of a copy, and its cover.

  - every table of the inventory is exported or named with the reason it is
    not; a table added to the inventory is exported without anyone deciding it
  - a copy is checked against its own SHA256SUMS and manifest: one changed
    byte, a missing file, a file slipped in and a table file with a row more
    each fail the check (the failure cases); an untouched copy passes
  - the cover ticks what holds and crosses a column without a description
  - an export never writes into a directory that holds something already

The export itself, against a real PostgreSQL, is
tests/integration/test_export_db.py.
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cli import export as command
from kernel import export
from kernel.retention import EXTERNAL_TABLES, INVENTORY

_CREATED = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


def _manifest(*, described: bool = True) -> dict:
    """A manifest of two tables, as export.write builds it."""
    def table(name: str, rows: int) -> dict:
        return {"name": name, "file": f"tables/{name}.jsonl", "rows": rows, "sha256": "a" * 64,
                "owner": INVENTORY[name].owner,
                "retention_class": INVENTORY[name].row_class.value,
                "content_columns": list(INVENTORY[name].content_columns), "primary_key": ["id"],
                "description": f"The {name}.",
                "columns": [{"name": "id", "type": "uuid", "not_null": True, "references": None,
                             "description": "Id." if described else None}]}
    return {"export": {"form": export.FORM, "product": "cohereny", "version": "0.3.0",
                       "created_at": _CREATED.isoformat(), "audit_entry": "e" * 8,
                       "migration": "057_column_comments", "snapshot": "…", "time_zone": "UTC",
                       "row_format": "…"},
            "audit_chain_head": "12:" + "f" * 64,
            "tables": [table("scope_nodes", 2), table("workflow_runs", 1)],
            "not_exported": [{"name": n, "reason": r} for n, r in export.NOT_EXPORTED.items()],
            "mapping_keys": "not included"}


def _copy(tmp_path: Path) -> Path:
    """A copy on disk as export.write leaves it: tables, manifest, SHA256SUMS."""
    out = tmp_path / "copy"
    export.prepare(out)
    manifest = _manifest()
    for table in manifest["tables"]:
        lines = "".join(json.dumps({"id": i}) + "\n" for i in range(table["rows"]))
        (out / table["file"]).write_text(lines, encoding="utf-8")
    (out / export.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    export._write_sums(out)
    return out


class TestWhatGoesIn:
    @pytest.mark.req("REQ-AUDIT-015")
    def test_every_table_of_the_inventory_is_exported_or_named_with_its_reason(self):
        exported = set(export.exported_tables())
        assert exported | set(export.NOT_EXPORTED) == set(INVENTORY)
        assert not exported & set(export.NOT_EXPORTED)
        assert all(reason.strip() for reason in export.NOT_EXPORTED.values())

    def test_the_tables_outside_the_inventory_are_named_in_the_manifest(self):
        manifest = export._manifest([], recorded=export.Recorded(None, _CREATED),
                                    version="0.3.0", migration="057", head=None)
        named = {entry["name"] for entry in manifest["not_exported"]}
        assert named == set(export.NOT_EXPORTED) | set(EXTERNAL_TABLES)

    @pytest.mark.req("REQ-AUDIT-015")
    def test_the_run_content_and_the_audit_trail_are_in_it(self):
        for name in ("workflow_runs", "node_executions", "review_votes", "pii_mappings",
                     "audit_log", "audit_chain", "context_blocks", "workflow_definitions"):
            assert name in export.exported_tables(), name

    def test_the_migration_state_is_the_newest_line_of_the_checksums(self):
        last = command.CHECKSUMS.read_text(encoding="utf-8").strip().splitlines()[-1]
        assert command.migration_state() == last.split("  ")[1].removesuffix(".sql")


class TestCheckingACopy:
    @pytest.mark.req("REQ-AUDIT-016")
    def test_an_untouched_copy_passes(self, tmp_path):
        assert export.verify(_copy(tmp_path)) == []

    @pytest.mark.req("REQ-AUDIT-016")
    def test_one_changed_byte_is_found(self, tmp_path):
        out = _copy(tmp_path)
        path = out / "tables/scope_nodes.jsonl"
        data = bytearray(path.read_bytes())
        data[2] ^= 0x01
        path.write_bytes(bytes(data))
        assert export.verify(out) == ["tables/scope_nodes.jsonl: checksum differs"]

    @pytest.mark.req("REQ-AUDIT-016")
    def test_a_missing_and_a_slipped_in_file_are_found(self, tmp_path):
        out = _copy(tmp_path)
        (out / "tables/workflow_runs.jsonl").unlink()
        (out / "tables/extra.jsonl").write_text("{}\n", encoding="utf-8")
        assert export.verify(out) == ["tables/workflow_runs.jsonl: missing",
                                      "tables/extra.jsonl: not listed in SHA256SUMS"]

    @pytest.mark.req("REQ-AUDIT-016")
    def test_a_row_added_with_rewritten_sums_still_shows_against_the_manifest(self, tmp_path):
        """A changed file whose SHA256SUMS line was rewritten to match: the rows the
        manifest names still differ."""
        out = _copy(tmp_path)
        path = out / "tables/scope_nodes.jsonl"
        path.write_text(path.read_text(encoding="utf-8") + '{"id": 99}\n', encoding="utf-8")
        sums = out / export.SUMS
        sums.unlink()
        export._write_sums(out)
        assert export.verify(out) == ["tables/scope_nodes.jsonl: 3 rows, the manifest says 2"]

    def test_without_sums_nothing_can_be_checked(self, tmp_path):
        out = _copy(tmp_path)
        (out / export.SUMS).unlink()
        assert export.verify(out) == ["SHA256SUMS is missing"]

    def test_the_sums_are_what_sha256sum_reads(self, tmp_path):
        out = _copy(tmp_path)
        for line in (out / export.SUMS).read_text(encoding="utf-8").splitlines():
            checksum, name = line.split("  ")
            assert hashlib.sha256((out / name).read_bytes()).hexdigest() == checksum


class TestTheDirectory:
    def test_a_directory_with_something_in_it_is_refused(self, tmp_path):
        (tmp_path / "old.txt").write_text("x", encoding="utf-8")
        with pytest.raises(FileExistsError):
            export.prepare(tmp_path)

    def test_a_new_directory_is_for_its_owner_only(self, tmp_path):
        out = tmp_path / "new"
        export.prepare(out)
        assert out.stat().st_mode & 0o777 == 0o700
        assert (out / export.TABLES_DIR).is_dir()


class TestTheCover:
    @pytest.mark.req("REQ-AUDIT-015")
    def test_it_ticks_what_holds_and_names_what_is_not_in_it(self):
        from kernel import readable

        page = readable.html("export", export.document(_manifest()))
        for verdict in ("Every table the application keeps is exported (2)",
                        "One snapshot for every table", "Every column described (2)",
                        "This export is recorded"):
            assert f"mark-ok'>✓</span> {verdict}" in page, verdict
        assert "Not exported: schema_migrations" in page
        assert "Mapping keys not included" in page
        assert "cohereny.pii_mapping.v1:" in page, "how a mapping opens"

    @pytest.mark.req("REQ-AUDIT-017")
    def test_a_column_without_a_description_is_crossed(self):
        from kernel import readable

        page = readable.html("export", export.document(_manifest(described=False)))
        assert "mark-fail'>✗</span> Columns without a description: 2 of 2" in page
