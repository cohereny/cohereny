"""
cli/runs.py

The command behind `cc runs reap` (CHY-326).

A node's claim is committed before the node runs. A process that ends before
the result is recorded — every deploy during a model call — left its run at
`running` for good: nothing continued it, and the purge leaves running runs
alone, so their content outlived every period. This ends such a run as
`failed` once it has shown no sign of life for longer than the limit
(orchestration.service.reap_runs), and clears its content at once where its
content period has passed.

A command, not a check in the API's start-up, for two reasons. A starting API
process cannot tell a run of its dead predecessor from one a second replica is
running right now; the age can. And when something times out on a host is
operations (ADR-046 point 5), as for `cc oversight expire`: run it from the
same timer, before `cc retention purge`.

Composition root: zone 1 may call every context (ADR-030).
"""
from __future__ import annotations

from datetime import timedelta

import asyncpg

from api.config import settings
from contexts.orchestration import service as orchestration
from kernel import acting, least_privilege, retention


async def reap(dsn: str | None, *, older_than: timedelta, dry_run: bool) -> dict[str, int]:
    """End the runs without a sign of life for longer than `older_than`. Returns the counts.

    `dsn` None reads it like the API does, from the environment or .env
    (api/config.py) — resolved here rather than in cli/main.py, which keeps
    its imports for the commands that run.

    Runs as the application role, like the API, and refuses to run as more
    (kernel/least_privilege.py, CHY-85). In the system context, through a pool
    whose connections set it on every acquire: the command works for the
    installation and must reach every run, whoever started it (CHY-92). Unlike
    `cc oversight expire` it advances no run, so it needs no JSON codecs.
    """
    pool = await asyncpg.create_pool(dsn or settings.database_url, min_size=1, max_size=2,
                                     setup=acting.as_system)
    try:
        async with pool.acquire() as conn:
            await least_privilege.check(conn)
            periods = await retention.current_periods(conn)
        return await orchestration.reap_runs(pool, periods, older_than=older_than,
                                             dry_run=dry_run)
    finally:
        await pool.close()
