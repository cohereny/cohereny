"""
tests/integration/test_time_zone_db.py

Which time zone a time stamp refers to, on a real PostgreSQL (CHY-297, US-019).

The system description says: every point in time is stored as an instant and
comes back in UTC, whatever the time zone of the database session. Only a real
server shows that — the zone is a session setting of PostgreSQL, and the
conversion happens in the driver's codec — so the session is set to a zone far
from UTC here, and the value read back is compared.

The counter-probe is in the same test: the session really is in that zone, as
the server's own text rendering of the same instant shows.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.integration

#: UTC+14, the furthest from UTC there is: a value read in the session's zone
#: could not be mistaken for UTC here.
FAR_ZONE = "Pacific/Kiritimati"


@pytest.mark.req("REQ-SYSTEM-003")
async def test_a_time_comes_back_in_utc_whatever_the_session_zone(pool):
    instant = datetime(2026, 11, 17, 9, 14, 37, tzinfo=UTC)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(f"SET LOCAL TIME ZONE '{FAR_ZONE}'")
        as_text, value, now = await conn.fetchrow(
            "SELECT $1::timestamptz::text, $1::timestamptz, now()", instant)
    # The session is in the far zone: the server writes the instant there.
    assert as_text == "2026-11-17 23:14:37+14"
    # The driver hands back the same instant, in UTC.
    assert value == instant
    assert value.utcoffset() == timedelta(0)
    assert now.utcoffset() == timedelta(0)
