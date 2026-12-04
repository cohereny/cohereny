"""
kernel/export.py

A complete copy of the installation's records as files (CHY-289): every table
the application keeps as JSON Lines, a manifest with a checksum per file, a
cover to read with the format of every column, and SHA256SUMS over all of it.

What it answers (EU GMP Annex 11 draft §7.5 viii, §12.9; PIC/S PI 041-1 §7.7.5,
§9.4 item 3; 21 CFR 11.10(b); GAMP 5 App. M10): the customer keeps control of
all data — at the end of a contract, for an inspection, for an analysis over
time — as a true copy with its metadata, audit trail, signatures and earlier
versions included, in a documented format rather than a flat, locked file.
`pg_dump` copies the database already; what it does not give is a format a
reader can understand without the code, and checksums a recipient can check.

How a row is written. Each line is the row as PostgreSQL itself writes it with
`to_jsonb(row)::text`, in one REPEATABLE READ, READ ONLY transaction with the
time zone set to UTC — one snapshot for every table, so no file shows a moment
another does not. Nothing is converted in Python, so nothing is rounded or
reinterpreted: a uuid is a string, a timestamp ISO 8601 with +00:00, a numeric
the exact number, bytea a "\\x" hex string, jsonb nested JSON, an interval or
an ltree its text. Rows are ordered by the primary key, or by their own text
where a table has none, so the same data gives the same file.

What is in it, and what not. Every table of kernel/retention.py INVENTORY but
those in NOT_EXPORTED, with the reason; the tables of the LangGraph pilots'
checkpoints are outside the inventory and named with theirs. Values appear as
stored, with the run's placeholders such as {{PERSON_1}}: the mapping back is
in `pii_mappings`, sealed with AES-256-GCM under keys that are not in the
export (decision E8, 11.11.2026). Whoever is meant to read the values gets the
keys from the operator, separately; the cover says how to open a mapping.

The description of each column comes from the database — its type, NULL, key,
reference and COMMENT (migration 057) — so it describes the schema that was
exported and no other.

The export is recorded before anything is read (`installation.exported`, by
the caller, kernel/export.py `record`), in a transaction of its own: the copy
leaves the installation as it is written, and an entry written afterwards
would be missing exactly when the export failed halfway. The snapshot starts
after that entry, so the copy holds its own record and the head of the hash
chain in the manifest covers it.

The kernel uses nobody (ADR-030 zone 3): the tables come from the inventory
and the catalog, not from the contexts; the product version and the migration
state are handed in by the caller.

Called by:
  - cli/export.py   (cc export --out DIR, cc export --verify DIR)

Dependencies:
  - kernel.retention (INVENTORY), kernel.audit_chain (head), kernel.audit,
    kernel.readable (the cover)
"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from kernel import audit_chain, readable
from kernel.audit import ACTION_INSTALLATION_EXPORTED, write_audit
from kernel.readable import Block, Checks, Facts, Heading, Mark, PageBreak, Para, Table, when
from kernel.retention import EXTERNAL_TABLES, INVENTORY

#: The form of an export this version writes. A later form gets a new number,
#: and the manifest says which one a copy has.
FORM = 1

#: Tables of the inventory that are not exported, and why.
NOT_EXPORTED: dict[str, str] = {
    "schema_migrations": "the migration runner's own bookkeeping, which the application role "
                         "may not read; the manifest names the migration state of the code, and "
                         "every column of every exported table is described as the database had it",
}

#: Why the tables outside the inventory are not exported.
EXTERNAL_REASON = ("state of the deprecated LangGraph pilots (ADR-028), kept by LangGraph and "
                   "outside the tables Cohereny owns; pilot runs themselves are exported")

#: Where the files go inside the export directory.
TABLES_DIR = "tables"
MANIFEST = "manifest.json"
SUMS = "SHA256SUMS"
COVER = "export"  # export.html, export.md, export.pdf

#: Files and directories are for their owner only: an export holds run content.
_DIR_MODE = 0o700
_FILE_MODE = 0o600


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    not_null: bool
    references: str | None
    description: str | None


@dataclass(frozen=True)
class TableSpec:
    """One table as the catalog describes it, with what the inventory says about it."""

    name: str
    description: str | None
    primary_key: tuple[str, ...]
    columns: tuple[Column, ...]

    @property
    def owner(self) -> str:
        return INVENTORY[self.name].owner

    @property
    def retention_class(self) -> str:
        return INVENTORY[self.name].row_class.value

    @property
    def content_columns(self) -> tuple[str, ...]:
        return INVENTORY[self.name].content_columns


@dataclass(frozen=True)
class TableFile:
    spec: TableSpec
    file: str
    rows: int
    sha256: str


@dataclass(frozen=True)
class Recorded:
    """The audit entry that records an export."""

    entry_id: UUID
    created_at: datetime


def exported_tables() -> list[str]:
    """Every table of the inventory that goes into an export, sorted."""
    return sorted(name for name in INVENTORY if name not in NOT_EXPORTED)


async def record(conn, *, tables: int) -> Recorded:
    """Write `installation.exported` and return it. Its own transaction, before any read.

    No actor: the export runs as the installation, from the host.
    """
    async with conn.transaction():
        entry_id = await write_audit(conn, action=ACTION_INSTALLATION_EXPORTED, actor_id=None,
                                     payload={"form": FORM, "tables": tables})
        created_at = await conn.fetchval("SELECT created_at FROM audit_log WHERE id = $1",
                                         entry_id)
    return Recorded(entry_id, created_at)


_CATALOG = """
SELECT c.relname AS table_name, obj_description(c.oid, 'pg_class') AS table_description,
       a.attnum, a.attname, format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull,
       col_description(c.oid, a.attnum) AS description,
       (SELECT array_agg(k.attname ORDER BY x.ord)
          FROM pg_index i
          CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS x(attnum, ord)
          JOIN pg_attribute k ON k.attrelid = i.indrelid AND k.attnum = x.attnum
         WHERE i.indrelid = c.oid AND i.indisprimary) AS primary_key,
       (SELECT string_agg(f.relname || '.' || fa.attname, ', ')
          FROM pg_constraint fk
          JOIN pg_class f ON f.oid = fk.confrelid
          JOIN pg_attribute fa ON fa.attrelid = fk.confrelid AND fa.attnum = fk.confkey[1]
         WHERE fk.conrelid = c.oid AND fk.contype = 'f' AND array_length(fk.conkey, 1) = 1
           AND fk.conkey[1] = a.attnum) AS references
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public'
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE c.relkind = 'r' AND c.relname = ANY($1::text[])
ORDER BY c.relname, a.attnum
"""


async def catalog(conn, tables: Iterable[str]) -> dict[str, TableSpec]:
    """The tables as the database describes them: columns, types, keys, references, comments."""
    rows = await conn.fetch(_CATALOG, list(tables))
    found: dict[str, list] = {}
    for row in rows:
        found.setdefault(row["table_name"], []).append(row)
    return {name: TableSpec(
        name=name, description=group[0]["table_description"],
        primary_key=tuple(group[0]["primary_key"] or ()),
        columns=tuple(Column(r["attname"], r["type"], r["attnotnull"], r["references"],
                             r["description"]) for r in group))
        for name, group in found.items()}


def _ident(name: str) -> str:
    """A table or column name as an SQL identifier. The names come from the
    inventory and the catalog, never from a caller; quoted all the same."""
    return '"' + name.replace('"', '""') + '"'


def _open_new(path: Path, mode: str = "wb"):
    """A new file for the owner only; an existing one is never overwritten."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _FILE_MODE), mode)


async def _write_table(conn, spec: TableSpec, out: Path) -> TableFile:
    """Stream one table into its file, hashing as it goes. The SELECT is assembled
    from catalog names (S608); every value in it is an identifier, quoted."""
    order = ", ".join(_ident(c) for c in spec.primary_key) or "1"
    query = (f"SELECT to_jsonb(t)::text AS line FROM {_ident(spec.name)} t "
             f"ORDER BY {order}")
    relative = f"{TABLES_DIR}/{spec.name}.jsonl"
    digest, rows = hashlib.sha256(), 0
    with _open_new(out / relative) as handle:
        async for record_ in conn.cursor(query, prefetch=1000):
            data = (record_["line"] + "\n").encode("utf-8")
            handle.write(data)
            digest.update(data)
            rows += 1
    return TableFile(spec, relative, rows, digest.hexdigest())


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def prepare(out: Path) -> None:
    """The export directory: new or empty, for the owner only. Refuses anything else,
    so an export never mixes with files that were there before."""
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        msg = f"{out} exists and is not an empty directory"
        raise FileExistsError(msg)
    out.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
    out.chmod(_DIR_MODE)
    (out / TABLES_DIR).mkdir(mode=_DIR_MODE)


async def write(conn, out: Path, *, recorded: Recorded, version: str,
                migration: str) -> dict[str, Any]:
    """Write the export into `out` (prepared, empty) and return its manifest.

    One REPEATABLE READ, READ ONLY transaction with the time zone at UTC: every
    table and the head of the chain come from one snapshot. `conn` must see
    every row — the system context (kernel/acting.py) — or the copy would be
    of what one person sees.
    """
    names = exported_tables()
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        await conn.execute("SET LOCAL TimeZone = 'UTC'")
        head = await audit_chain.head(conn)
        specs = await catalog(conn, names)
        missing = sorted(set(names) - set(specs))
        if missing:
            msg = f"tables of the inventory missing from the database: {missing}"
            raise LookupError(msg)
        files = [await _write_table(conn, specs[name], out) for name in names]
    manifest = _manifest(files, recorded=recorded, version=version, migration=migration,
                         head=head)
    with _open_new(out / MANIFEST, "w") as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False, sort_keys=True)
        handle.write("\n")
    blocks = document(manifest)
    label = f"Cohereny export {recorded.created_at.date()}"
    for suffix, content in (
            ("html", readable.html(label, blocks).encode("utf-8")),
            ("md", readable.markdown(blocks).encode("utf-8")),
            ("pdf", readable.pdf(blocks, title=label, subject="export", footer=label))):
        with _open_new(out / f"{COVER}.{suffix}") as handle:
            handle.write(content)
    _write_sums(out)
    return manifest


def _manifest(files: Sequence[TableFile], *, recorded: Recorded, version: str,
              migration: str, head) -> dict[str, Any]:
    return {
        "export": {
            "form": FORM, "product": "cohereny", "version": version,
            "created_at": recorded.created_at.isoformat(),
            "audit_entry": str(recorded.entry_id), "migration": migration,
            "snapshot": "one transaction, repeatable read, read only",
            "time_zone": "UTC", "row_format": "to_jsonb(row)::text, one row per line",
        },
        "audit_chain_head": None if head is None else f"{head.seq}:{head.hash}",
        "tables": [{
            "name": f.spec.name, "file": f.file, "rows": f.rows, "sha256": f.sha256,
            "owner": f.spec.owner, "retention_class": f.spec.retention_class,
            "content_columns": list(f.spec.content_columns),
            "primary_key": list(f.spec.primary_key), "description": f.spec.description,
            "columns": [{"name": c.name, "type": c.type, "not_null": c.not_null,
                         "references": c.references, "description": c.description}
                        for c in f.spec.columns],
        } for f in files],
        "not_exported": [{"name": name, "reason": reason}
                         for name, reason in sorted(NOT_EXPORTED.items())]
                        + [{"name": name, "reason": EXTERNAL_REASON}
                           for name in sorted(EXTERNAL_TABLES)],
        "mapping_keys": "not included; handed over by the operator separately",
    }


def _write_sums(out: Path) -> None:
    """SHA256SUMS over every file, in the format `sha256sum -c` reads."""
    files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*")
                   if p.is_file() and p.name != SUMS)
    with _open_new(out / SUMS, "w") as handle:
        for name in files:
            handle.write(f"{_sha256(out / name)}  {name}\n")


# ── checking a copy ───────────────────────────────────────────────────────────

def verify(out: Path) -> list[str]:
    """What is wrong with a copy, against its own SHA256SUMS and manifest; empty if nothing.

    Every file listed must be there with its checksum, every file there must be
    listed, and every table file must hold as many rows as the manifest says.
    A copy whose SHA256SUMS was rewritten to match a change passes the first
    two checks: compare the checksum of manifest.json, or of SHA256SUMS itself,
    with the one recorded when the copy was handed over.
    """
    problems: list[str] = []
    sums_path = out / SUMS
    if not sums_path.is_file():
        return [f"{SUMS} is missing"]
    listed: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        checksum, _, name = line.partition("  ")
        listed[name] = checksum
    for name, checksum in sorted(listed.items()):
        path = out / name
        if not path.is_file():
            problems.append(f"{name}: missing")
        elif _sha256(path) != checksum:
            problems.append(f"{name}: checksum differs")
    present = {p.relative_to(out).as_posix() for p in out.rglob("*")
               if p.is_file() and p.name != SUMS}
    problems += [f"{name}: not listed in {SUMS}" for name in sorted(present - set(listed))]
    manifest_path = out / MANIFEST
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for table in manifest["tables"]:
            path = out / table["file"]
            if path.is_file():
                with path.open("rb") as handle:
                    rows = sum(1 for _ in handle)
                if rows != table["rows"]:
                    problems.append(f"{table['file']}: {rows} rows, the manifest says "
                                    f"{table['rows']}")
    return problems


# ── the cover ─────────────────────────────────────────────────────────────────

#: How a reader opens the mapping of a run, for the cover.
MAPPING_HOW_TO = (
    "pii_mappings holds, per run, what each placeholder stands for, sealed with AES-256-GCM. "
    "The key is the one key_id names in PII_MAPPING_KEYS (<key id>:<32 bytes, base64url>), "
    "handed over separately by the operator; nonce and ciphertext are hex in the export "
    "(\\x…). The associated data is the ASCII text cohereny.pii_mapping.v1: followed by the "
    "run id as written in run_id. The plaintext is a JSON object from placeholder to value. "
    "A mapping cleared at the end of its period has no nonce and no ciphertext."
)

#: How the rows are written, for the cover.
ROW_FORMAT = (
    "One file per table under tables/, UTF-8, JSON Lines: one row per line, as PostgreSQL "
    "writes it with to_jsonb(row), read in one snapshot with the time zone UTC. A uuid is a "
    "string; a timestamp ISO 8601 with +00:00; a numeric the exact number; bytea a \\x hex "
    "string; jsonb nested JSON; an array a JSON array; interval, ltree and date their text. "
    "Rows are ordered by the primary key, or by their own text where a table has none. Values "
    "appear as stored: with the run's placeholders such as {{PERSON_1}}, and run content that "
    "a retention period cleared stays cleared."
)


def document(manifest: dict[str, Any]) -> list[Block]:
    """The cover of an export: its facts and checks, the tables at a glance, and the
    format of every column as the appendix."""
    meta, tables = manifest["export"], manifest["tables"]
    rows_total = sum(t["rows"] for t in tables)
    columns = [c for t in tables for c in t["columns"]]
    undescribed = [f"{t['name']}.{c['name']}" for t in tables for c in t["columns"]
                   if not c["description"]]
    created = datetime.fromisoformat(meta["created_at"])
    blocks: list[Block] = [
        Heading(1, "Export of the installation"),
        Para(f"Cohereny {meta['version']} · {when(created)}", "note"),
        Facts((("Product version", meta["version"]), ("Export form", str(meta["form"])),
               ("Created", when(created)), ("Recorded as audit entry", meta["audit_entry"]),
               ("Migrations (code)", meta["migration"]),
               ("Audit chain head", manifest["audit_chain_head"] or "—"),
               ("Tables", str(len(tables))), ("Rows", str(rows_total))),
              mono=frozenset({"Recorded as audit entry", "Audit chain head"})),
        Heading(2, "Checks"),
        Checks((
            Mark("ok", f"Every table the application keeps is exported ({len(tables)})"),
            *(Mark("none", f"Not exported: {n['name']} — {n['reason']}")
              for n in manifest["not_exported"] if n["name"] in NOT_EXPORTED),
            Mark("none", f"Not exported: the LangGraph checkpoint tables — {EXTERNAL_REASON}"),
            Mark("ok", "One snapshot for every table (repeatable read, read only)"),
            Mark("ok", f"Every file has its SHA-256 in {SUMS}, every table file in {MANIFEST}"),
            (Mark("ok", f"Every column described ({len(columns)})") if not undescribed
             else Mark("fail", f"Columns without a description: {len(undescribed)} of "
                               f"{len(columns)}")),
            Mark("ok", f"This export is recorded (audit entry {meta['audit_entry']})"),
            Mark("none", "Mapping keys not included: the values behind placeholders need "
                         "PII_MAPPING_KEYS, handed over separately"),
        )),
        Heading(2, "Tables"),
        Table(("Table", "Rows", "Class", "Owner", "SHA-256"),
              tuple((t["name"], str(t["rows"]), t["retention_class"], t["owner"],
                     t["sha256"][:16] + "…") for t in tables)),
        Heading(2, "Checking this copy"),
        Para(f"cc export --verify <directory>, or sha256sum -c {SUMS} inside it. Keep the "
             f"SHA-256 of {MANIFEST} or of {SUMS} with the record of the handover: a copy "
             "whose files and sums were both changed passes either check alone."),
        PageBreak(),
        Heading(2, "Appendix — the format"),
        Para(ROW_FORMAT),
        Para(MAPPING_HOW_TO),
    ]
    for table in tables:
        blocks += [
            Heading(3, table["name"]),
            Para(table["description"] or "(no description)",
                 "note" if table["description"] else "warn"),
            Facts((("Rows", str(table["rows"])), ("File", table["file"]),
                   ("SHA-256", table["sha256"]),
                   ("Retention class", table["retention_class"]), ("Owner", table["owner"]),
                   ("Primary key", ", ".join(table["primary_key"]) or "—"),
                   ("Run content", ", ".join(table["content_columns"]) or "—")),
                  mono=frozenset({"File", "SHA-256"})),
            Table(("Column", "Type", "Null", "References", "Description"),
                  tuple((c["name"], c["type"], "not null" if c["not_null"] else "null",
                         c["references"] or "—",
                         c["description"] or "(no description)")
                        for c in table["columns"])),
        ]
    return blocks
