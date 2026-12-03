"""
tests/test_runs_reap.py

`cc runs reap` without a database (CHY-326). What the reaper does to a run is
shown against PostgreSQL in tests/integration/test_orphaned_runs_db.py; here
are the command's options and the two queries that must agree.
"""
from __future__ import annotations

import inspect
import re
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from cli.main import app, runs_reap
from contexts.orchestration import service, store


class TestCommand:
    @pytest.mark.parametrize("args, dry_run, hours", [
        ([], False, 6), (["--dry-run"], True, 6), (["--older-than-hours", "2"], False, 2),
    ])
    def test_it_passes_its_options_through_and_prints_the_counts(self, args, dry_run, hours):
        fake = AsyncMock(return_value={"runs_reaped": 2, "runs_cleared": 1})
        with patch("cli.runs.reap", fake):
            result = CliRunner().invoke(
                app, ["runs", "reap", *args, "--database-url", "postgresql://x/y"])
        assert result.exit_code == 0, result.output
        fake.assert_awaited_once_with("postgresql://x/y", older_than=timedelta(hours=hours),
                                      dry_run=dry_run)
        assert "runs_reaped" in result.output and "2" in result.output

    def test_the_default_limit_is_the_engines(self):
        """The command does not import the service at start-up (cli/main.py),
        so it writes the default as a number; this holds the two together."""
        option = inspect.signature(runs_reap).parameters["older_than_hours"].default
        assert timedelta(hours=option.default) == service.IN_FLIGHT_LIMIT

    def test_less_than_an_hour_is_refused(self):
        """A slow model call is not a dead one; a limit of minutes would end
        runs that are alive."""
        fake = AsyncMock(return_value={})
        with patch("cli.runs.reap", fake):
            result = CliRunner().invoke(
                app, ["runs", "reap", "--older-than-hours", "0",
                      "--database-url", "postgresql://x/y"])
        assert result.exit_code != 0
        fake.assert_not_awaited()


def _last_sign_of_life(function) -> str:
    """The GREATEST(...) over run and executions, as written in the function."""
    source = "".join(re.findall(r'"([^"]*)"', inspect.getsource(function)))
    match = re.search(r"GREATEST\(r\.created_at.*?e\.run_id = r\.id\)\)", source)
    assert match, function.__name__
    return " ".join(match.group(0).split())


def test_the_search_and_the_check_under_the_lock_agree_on_a_sign_of_life():
    """Written out twice, not assembled (store.py's module docstring): a sign
    of life added to one and not to the other would find a run the check then
    never confirms, or confirm one the search would not have found."""
    assert _last_sign_of_life(store.stale_runs) == _last_sign_of_life(store.still_stale)
