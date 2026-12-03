"""`cc verify`, without a database (CHY-290).

What is held here:

  - the order of the check: the role is checked before anything is read, the
    connection works in the system context, log, chain and runs are read in
    one read-only REPEATABLE READ snapshot, and the check is recorded after it,
    in a transaction of its own — unless `--no-record`
  - the report: the head to keep outside, every problem with its place, the
    same in JSON
  - the exit codes a timer alarms on: 0, 1 for a problem, 2 for a wrong call,
    3 when the head did not reach ntfy
  - ntfy: https only, the head in the message, a failure raised and not
    swallowed

The check against PostgreSQL, as the application role, is
tests/integration/test_audit_chain_db.py.
"""
from __future__ import annotations

import json
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from cli import verify as check
from cli.main import app
from contexts.orchestration import seal
from kernel import audit_chain
from kernel.audit_chain import Anchor, ChainReport, Problem

_HEAD = Anchor(41, "e" * 64)
_AT = datetime(2026, 12, 1, 7, 30, tzinfo=UTC)


def _verification(*, chain_problem: str | None = None, run_problem: str | None = None,
                  recorded: bool = True) -> check.Verification:
    chain = ChainReport(links=41, entries=41, head=_HEAD,
                        protections={f"{t}.{n}": "on" for t, n in audit_chain.PROTECTIONS})
    if chain_problem:
        chain.add(Problem(chain_problem, 7, None, "the entry no longer gives the hash"))
    runs = seal.RunsReport(counts=Counter({"sealed": 3, "intact": 3, "finished_unsealed": 2}))
    if run_problem:
        runs.add(seal.RunProblem(run_problem, None, "changed"))
    return check.Verification(_AT, "cohereny_prod", chain, runs, recorded=recorded)


# ── the order of the check ────────────────────────────────────────────────────

class _Conn:
    """Records what happens, in order."""

    def __init__(self, steps: list[str]):
        self.steps = steps

    def transaction(self, **options):
        steps = self.steps

        @asynccontextmanager
        async def scope():
            steps.append(f"begin {options}")
            yield
            steps.append("commit")
        return scope()

    async def fetchrow(self, sql, *args):
        self.steps.append("snapshot")
        return {"at": _AT, "name": "cohereny_it"}

    async def close(self):
        self.steps.append("close")


async def _run(monkeypatch, *, record: bool) -> list[str]:
    steps: list[str] = []
    conn = _Conn(steps)

    def step(name, result=None):
        async def recorded(*args, **kwargs):
            steps.append(name)
            return result
        return recorded

    monkeypatch.setattr(check.asyncpg, "connect", step("connect", conn))
    monkeypatch.setattr(check.least_privilege, "check", step("role checked"))
    monkeypatch.setattr(check.acting, "as_system", step("system context"))
    monkeypatch.setattr(check.audit_chain, "verify_chain", step("chain", ChainReport()))
    monkeypatch.setattr(check.orchestration, "check_run_seals", step("runs", seal.RunsReport()))
    monkeypatch.setattr(check.audit_chain, "record_verification", step("recorded"))
    result = await check.verify("postgresql://x/y", record=record)
    assert result.recorded is record
    return steps


class TestTheOrder:
    @pytest.mark.req("REQ-AUDIT-007")
    async def test_role_then_one_snapshot_then_the_record(self, monkeypatch):
        steps = await _run(monkeypatch, record=True)
        assert steps == [
            "connect", "role checked", "system context",
            "begin {'isolation': 'repeatable_read', 'readonly': True}",
            "snapshot", "chain", "runs", "commit",
            "begin {}", "recorded", "commit", "close"]

    async def test_no_record_writes_nothing(self, monkeypatch):
        steps = await _run(monkeypatch, record=False)
        assert "recorded" not in steps
        assert [s for s in steps if s.startswith("begin")] == [
            "begin {'isolation': 'repeatable_read', 'readonly': True}"]


# ── the report ────────────────────────────────────────────────────────────────

class TestTheReport:
    @pytest.mark.req("REQ-AUDIT-008")
    def test_a_clean_check_names_the_head_to_keep_outside(self):
        text = _verification().text()
        assert f"head           {_HEAD}" in text
        assert f"cc verify --expect {_HEAD}" in text
        assert "Result: OK" in text
        assert "8 of 8 triggers on" in text

    @pytest.mark.req("REQ-AUDIT-007")
    def test_every_problem_is_named_with_its_place(self):
        text = _verification(chain_problem=audit_chain.LINK_CHANGED,
                             run_problem=seal.TRACE_CHANGED).text()
        assert "Result: PROBLEMS FOUND" in text
        assert "link_changed at link 7" in text
        assert "run_trace_changed" in text
        assert "--expect" not in text, "no anchor is offered from a failed check"

    def test_the_json_says_the_same(self):
        data = _verification(chain_problem=audit_chain.LINK_CHANGED).as_dict()
        assert data["ok"] is False
        assert data["chain"]["head"] == str(_HEAD)
        assert data["problem_counts"] == {"link_changed": 1}
        assert data["runs"]["counts"]["finished_unsealed"] == 2
        json.dumps(data)

    def test_an_unrecorded_check_says_so(self):
        assert "Not recorded" in _verification(recorded=False).text()


# ── the command ───────────────────────────────────────────────────────────────

def _invoke(verification, *args):
    fake = AsyncMock(return_value=verification)
    with patch("cli.verify.verify", fake):
        result = CliRunner().invoke(app, ["verify", "--database-url", "postgresql://x/y", *args])
    return result, fake


class TestTheCommand:
    @pytest.mark.req("REQ-AUDIT-007")
    def test_nothing_wrong_exits_0_and_something_wrong_exits_1(self):
        ok, _ = _invoke(_verification())
        assert ok.exit_code == 0, ok.output
        broken, _ = _invoke(_verification(run_problem=seal.CONTENT_CHANGED))
        assert broken.exit_code == 1

    @pytest.mark.req("REQ-AUDIT-008")
    def test_anchors_are_passed_on_and_no_record_too(self):
        result, fake = _invoke(_verification(), "--expect", str(_HEAD),
                               "--expect", f"3:{'a' * 64}", "--no-record")
        assert result.exit_code == 0, result.output
        fake.assert_awaited_once_with("postgresql://x/y",
                                      anchors=[_HEAD, Anchor(3, "a" * 64)], record=False)

    def test_a_malformed_anchor_is_a_wrong_call(self):
        result, fake = _invoke(_verification(), "--expect", "41:abc")
        assert result.exit_code == 2
        fake.assert_not_awaited()

    def test_json_on_request(self):
        result, _ = _invoke(_verification(), "--json")
        assert result.exit_code == 0
        assert json.loads(result.output)["chain"]["head"] == str(_HEAD)

    def test_notify_takes_https_only(self):
        result, fake = _invoke(_verification(), "--notify", "http://ntfy.local/cohereny")
        assert result.exit_code == 2
        fake.assert_not_awaited()

    @pytest.mark.req("REQ-AUDIT-008")
    def test_a_head_that_did_not_reach_ntfy_exits_3(self):
        def refuse(*args, **kwargs):
            raise httpx.ConnectError("refused")
        with patch("cli.verify.notify", refuse):
            result, _ = _invoke(_verification(), "--notify", "https://ntfy.example/cohereny")
        assert result.exit_code == 3

    def test_a_problem_outranks_a_failed_notification(self):
        def refuse(*args, **kwargs):
            raise httpx.ConnectError("refused")
        with patch("cli.verify.notify", refuse):
            result, _ = _invoke(_verification(chain_problem=audit_chain.LINK_MISSING),
                                "--notify", "https://ntfy.example/cohereny")
        assert result.exit_code == 1


# ── ntfy ──────────────────────────────────────────────────────────────────────

class TestNtfy:
    @pytest.mark.req("REQ-AUDIT-008")
    def test_the_head_goes_out_in_the_message(self):
        sent = []

        def ntfy(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200)

        check.notify("https://ntfy.example/cohereny", _verification(),
                     transport=httpx.MockTransport(ntfy))
        [request] = sent
        assert str(_HEAD) in request.content.decode("ascii")
        assert request.headers["Priority"] == "default"

    def test_problems_go_out_loud(self):
        sent = []
        check.notify("https://ntfy.example/cohereny",
                     _verification(chain_problem=audit_chain.LINK_CHANGED),
                     transport=httpx.MockTransport(
                         lambda request: sent.append(request) or httpx.Response(200)))
        assert sent[0].headers["Priority"] == "high"
        assert "PROBLEMS FOUND" in sent[0].headers["Title"]

    def test_a_refusal_by_ntfy_is_raised(self):
        with pytest.raises(httpx.HTTPStatusError):
            check.notify("https://ntfy.example/cohereny", _verification(),
                         transport=httpx.MockTransport(lambda request: httpx.Response(403)))

    def test_plain_http_is_refused_before_anything_is_sent(self):
        with pytest.raises(ValueError, match="https"):
            check.notify("http://ntfy.example/cohereny", _verification(),
                         transport=httpx.MockTransport(lambda request: pytest.fail("sent")))
