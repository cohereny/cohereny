"""
cli/export.py

The command behind `cc export` (CHY-289): a complete copy of the installation's
records into a directory, and the check of such a copy.

As the installation, like `cc verify`: the copy must hold every run, whoever
started it (CHY-92), so it reads in the system context. No wider than what the
host already gives — whoever can run it holds the database credentials and
could dump the database. What it adds is a documented format, checksums a
recipient can check, and a record: `installation.exported`, written before
anything is read (kernel/export.py).

Only on the command line, never through the API (decision E8, 11.11.2026): a
copy of everything is the operator's act, on the host, not a download a token
could trigger.

Composition root: zone 1 may call every context (ADR-030). The product version
and the migration state of the code are known here, not in the kernel.

Dependencies:
  - kernel/export.py, core.version, migrations/CHECKSUMS
"""
from __future__ import annotations

from pathlib import Path

import asyncpg

from api.config import settings
from core.db import _register_codecs
from core.version import VERSION
from kernel import acting, export, least_privilege

#: The check of a copy needs no database; named here so `cc export` loads one module.
verify = export.verify

#: The migrations this code expects, newest last.
CHECKSUMS = Path(__file__).resolve().parents[1] / "migrations" / "CHECKSUMS"


def migration_state() -> str:
    """The newest migration of this code, as its file name without `.sql`."""
    lines = [line for line in CHECKSUMS.read_text(encoding="utf-8").splitlines() if line.strip()]
    return lines[-1].split("  ", 1)[1].removesuffix(".sql")


async def run(dsn: str | None, out: Path) -> dict:
    """Write the export into `out`, which must not exist or be empty. Returns the manifest.

    `dsn` None reads it like the API does (api/config.py). As the application
    role, refusing to run as more (kernel/least_privilege.py, CHY-85).
    """
    export.prepare(out)
    pool = await asyncpg.create_pool(dsn or settings.database_url, min_size=1, max_size=1,
                                     init=_register_codecs, setup=acting.as_system)
    try:
        async with pool.acquire() as conn:
            await least_privilege.check(conn)
            recorded = await export.record(conn, tables=len(export.exported_tables()))
            return await export.write(conn, out, recorded=recorded, version=VERSION,
                                      migration=migration_state())
    finally:
        await pool.close()
