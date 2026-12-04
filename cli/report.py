"""
cli/report.py

The command behind `cc report run` (CHY-287).

The same report as GET /v1/workflows/runs/{run_id}/report — the run, its steps,
the signatures at its gates, its audit trail and what its seal says now — for
an operator on the host: for an inspection without a reviewer's account at
hand, or a run whose scope nobody active is a member of any more.

As the installation, like `cc verify`: the command must reach every run,
whoever started it (CHY-92), so it acts in the system context, where row
security shows everything. That is no wider than what the host already gives —
whoever can run it holds the database credentials and could read the rows
directly. What it adds is that the retrieval is recorded: as
`workflow.run_report_exported` without a person, in the same transaction as the
report, before anything is printed.

Composition root: zone 1 may call every context (ADR-030).
"""
from __future__ import annotations

from uuid import UUID

import asyncpg

from api.config import settings
from contexts.orchestration import report as report_page
from contexts.orchestration import service as orchestration
from contexts.orchestration.errors import RunNotFound
from contexts.orchestration.schema import ReportFormat
from core.db import _register_codecs
from kernel import acting, least_privilege


async def run(dsn: str | None, run_id: UUID, *, report_format: ReportFormat) -> bytes | None:
    """The report of one run in `report_format`, as the bytes to write; None if no such run.

    `dsn` None reads it like the API does (api/config.py). As the application
    role, refusing to run as more (kernel/least_privilege.py, CHY-85), with the
    JSON codecs the report's models expect. A run that does not exist leaves no
    entry: the transaction that would have recorded it is rolled back.
    """
    pool = await asyncpg.create_pool(dsn or settings.database_url, min_size=1, max_size=2,
                                     init=_register_codecs, setup=acting.as_system)
    try:
        async with pool.acquire() as conn:
            await least_privilege.check(conn)
            built = await orchestration.build_report(conn, run_id, actor_id=None,
                                                     report_format=report_format)
    except RunNotFound:
        return None
    finally:
        await pool.close()
    if report_format == "json":
        return built.model_dump_json(indent=2).encode("utf-8")
    return report_page.render(built, report_format)[0]
