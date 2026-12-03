"""
tests/test_complete.py

Unit tests for POST /v1/complete (Issue #10, #22).

LiteLLM is mocked via httpx mock — no real LiteLLM needed.

The patch target is `core.completion.httpx` since CHY-129: the model call moved
out of the route handler so that the workflow runner and a scheduled job can
reach it too. These tests still drive it through the endpoint, which is the
right level for them — what changed is where the client lives, not what the
endpoint promises.
DB pool is mocked via dependency override — no real PostgreSQL needed.
Tests cover: routing, block injection, auth, error handling.
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime, UTC
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import status
from fastapi.testclient import TestClient

from api.main import app
from api.deps import require_auth, CurrentUser
from core.db import get_pool
from core.redis import get_redis
from tests.conftest import as_caller, make_pool, make_redis

_stub_user = CurrentUser(sub="test-sub", username="testuser")
_SCOPE_ID = uuid4()
_NOW = datetime(2026, 8, 13, 12, 0, tzinfo=UTC)
_BLOCK_ID = uuid4()


#: A scope where /v1/complete may answer at all (CHY-199): internal data and
#: direct calls classified minimal, the one combination that asks only for
#: sample review. What refuses a direct call is tested in tests/test_direct_calls.py.
_CHAIN = [{"id": _SCOPE_ID, "scope_path": "org_x", "node_type": "org", "name": "x", "depth": 1,
           "privacy_level": "internal", "direct_call_risk_class": "minimal",
           "direct_call_sample_rate": Decimal("0.05")}]


@pytest.fixture(autouse=True)
def _nothing_drawn(monkeypatch):
    """A share of direct calls is drawn for review (CHY-269), by a hash of a
    fresh id. These tests are about the call itself, so none is drawn here;
    tests/test_direct_calls.py draws, with ids it chose."""
    monkeypatch.setattr("api.v1.complete.orchestration.draw_direct_call",
                        AsyncMock(return_value=None))


def _block(content: str, **kw) -> dict:
    """A composed block as core.compose reads it out of the database."""
    return {
        "block_id": kw.get("block_id", uuid4()),
        "version": kw.get("version", 1),
        "block_type": kw.get("block_type", "system_prompt"),
        "content": content,
        "scope_id": kw.get("scope_id", _SCOPE_ID),
        "tags": [],
        "scope_path": "org_x",
        "depth": 1, "privacy_level": None,
        # Selected by the query since CHY-62. Present here even though this
        # test never sets them: a fixture that omits a column the query returns
        # would read as "makes no governance claim" for the wrong reason, and
        # the ratchet would be silently untested rather than satisfied.
        "governance_key": kw.get("governance_key"),
        "privacy_impact": kw.get("privacy_impact"),
        "locked": kw.get("locked", False),
        "created_at": _NOW,
    }


#: One rule for every task type these tests ask for. The chain is two local
#: models on different hosts, which is what the fallback tests need.
_ROUTING_RULES = [
    {
        "block_id": uuid4(), "version": 1, "scope_id": _SCOPE_ID,
        "content": "Standard für die Tests",
        "metadata": {"task_type": t, "candidates": ["gemma3-4b", "phi3-mini"],
                     "max_tokens": 256},
    }
    for t in ("summarize", "extract", "mindmap", "quiz", "audio_script")
]


def _make_pool(fetch_return=None, scope_exists=True, redaction_rules=None) -> MagicMock:
    """Pool for /v1/complete.

    Since CHY-24 the scope path goes through core.compose, which reads the
    ancestor chain first and the blocks second. Dispatching on the statement
    rather than counting calls keeps this working for the explicit-ids path
    too, which issues only one query.
    """
    pool = make_pool()
    rows = fetch_return or []

    async def _fetch(sql, *args):
        if "scope_nodes" in sql and "context_blocks" not in sql:
            return _CHAIN if scope_exists else []
        # Since CHY-87 step 2b the model is a stored decision, read from the
        # same table by its own query. Dispatched on the statement rather than
        # answered with `rows`, which would hand the composition path a routing
        # rule and the routing path a system prompt.
        if "block_type = 'routing_rule'" in sql:
            return _ROUTING_RULES
        # The scope's redaction rules (CHY-63), by their own query too: handed
        # the composition rows, the reading would take a system prompt for a
        # rule and refuse the call.
        if "block_type = 'redaction_rule'" in sql:
            return redaction_rules or []
        return rows

    pool.fetch = AsyncMock(side_effect=_fetch)
    return pool


def _make_client(pool=None, redis=None) -> TestClient:
    app.dependency_overrides[require_auth] = as_caller(_stub_user)
    app.dependency_overrides[get_pool] = lambda: (pool if pool is not None else _make_pool())
    app.dependency_overrides[get_redis] = lambda: redis if redis is not None else make_redis()
    return TestClient(app)


def _cleanup():
    app.dependency_overrides.pop(require_auth, None)
    app.dependency_overrides.pop(get_pool, None)
    app.dependency_overrides.pop(get_redis, None)


def _litellm_response(content: str, model: str = "gemma3-4b") -> dict:
    return {
        "id": "chatcmpl-abc123",
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 100},
    }


def _mock_http(content: str = "Antwort."):
    """Returns a pre-wired AsyncClient mock that responds with a LiteLLM response."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = _litellm_response(content)
    mock_resp.raise_for_status = MagicMock()

    mock_http = AsyncMock()
    mock_http.__aenter__ = AsyncMock(return_value=mock_http)
    mock_http.__aexit__ = AsyncMock(return_value=False)
    mock_http.post = AsyncMock(return_value=mock_resp)
    return mock_http


# --- Passthrough tests (no blocks) ---

def test_complete_basic():
    client = _make_client()
    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        mock_cls.return_value = _mock_http("Eine Zusammenfassung.")
        try:
            resp = client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), 
                "task_type": "summarize",
                "prompt": "Fasse diesen Text zusammen: ...",
            })
            assert resp.status_code == 200
            data = resp.json()
            assert data["content"] == "Eine Zusammenfassung."
            assert data["model_used"] == "gemma3-4b"
            assert data["input_tokens"] == 50
            assert data["output_tokens"] == 100
            assert data["latency_ms"] >= 0
            assert data["blocks_used"] == 0
        finally:
            _cleanup()


def test_complete_requires_auth():
    client = TestClient(app)
    resp = client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), "task_type": "summarize", "prompt": "test"})
    assert resp.status_code in (401, 403)


def test_complete_missing_prompt():
    client = _make_client()
    try:
        resp = client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), "task_type": "summarize"})
        assert resp.status_code == 422
    finally:
        _cleanup()


def test_complete_missing_task_type():
    client = _make_client()
    try:
        resp = client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), "prompt": "test"})
        assert resp.status_code == 422
    finally:
        _cleanup()


def test_complete_litellm_error_502():
    client = _make_client()
    mock_http = AsyncMock()
    mock_http.__aenter__ = AsyncMock(return_value=mock_http)
    mock_http.__aexit__ = AsyncMock(return_value=False)
    error_resp = MagicMock()
    error_resp.status_code = 500
    error_resp.text = "Internal Server Error"
    mock_http.post = AsyncMock(
        side_effect=httpx.HTTPStatusError("error", request=MagicMock(), response=error_resp)
    )
    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        mock_cls.return_value = mock_http
        try:
            resp = client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), "task_type": "summarize", "prompt": "test"})
            assert resp.status_code == 502
        finally:
            _cleanup()


def test_complete_litellm_unreachable_503():
    client = _make_client()
    mock_http = AsyncMock()
    mock_http.__aenter__ = AsyncMock(return_value=mock_http)
    mock_http.__aexit__ = AsyncMock(return_value=False)
    mock_http.post = AsyncMock(side_effect=httpx.ConnectError("Connection refused"))
    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        mock_cls.return_value = mock_http
        try:
            resp = client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), "task_type": "summarize", "prompt": "test"})
            assert resp.status_code == 503
        finally:
            _cleanup()


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (httpx.ConnectError("Cannot connect to host gpu-box.lan:11434"), 503),
        (
            httpx.HTTPStatusError(
                "e", request=MagicMock(),
                response=MagicMock(status_code=500, text="upstream gpu-box.lan:11434 down"),
            ),
            502,
        ),
    ],
    ids=["unreachable", "refused"],
)
def test_a_gateway_failure_leaves_without_its_host(failure, expected):
    """Finding B6 of the audit of 14.08.2026, through the endpoint (CHY-97).

    The 502 of that day named a private address and port to the caller. Now
    the answer says what went wrong and which request it was; the rest is in
    the application log under that id.
    """
    client = _make_client()
    mock_http = AsyncMock()
    mock_http.__aenter__ = AsyncMock(return_value=mock_http)
    mock_http.__aexit__ = AsyncMock(return_value=False)
    mock_http.post = AsyncMock(side_effect=failure)
    with patch("core.completion.httpx.AsyncClient", return_value=mock_http):
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID), "task_type": "summarize", "prompt": "test"})
        finally:
            _cleanup()

    assert resp.status_code == expected
    assert "gpu-box" not in resp.text
    assert resp.json()["detail"].endswith(f"(request ID {resp.headers['X-Request-ID']})")


def test_complete_refuses_a_task_type_nobody_decided():
    """The behaviour that replaced the YAML `default` route (CHY-87 step 2b).

    Until the rules moved into the scope tree, an unknown task_type quietly got
    the default model and the call succeeded. That was a reasonable default for
    a file and a bad one for a governance decision: the trace then names a
    model, and nothing distinguishes "somebody chose this" from "nobody did".

    409 and not 404 — the scope exists and the name is fine; what is missing is
    a decision, and the fix is to approve a rule.
    """
    client = _make_client()
    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        mock_cls.return_value = _mock_http("Antwort.")
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID),
                "task_type": "completely_unknown_task",
                "prompt": "test",
            })
            assert resp.status_code == 409
            assert "completely_unknown_task" in resp.json()["detail"]
            assert mock_cls.call_count == 0, "a model was called anyway"
        finally:
            _cleanup()


def test_complete_without_a_scope_is_refused():
    """Routing is decided per scope, so a completion without one has nowhere to
    read its decision from — including the explicit-block-ids path, where the
    context needs no scope but the model choice still does."""
    client = _make_client()
    try:
        resp = client.post("/v1/complete", json={
            "task_type": "summarize", "prompt": "test",
        })
        assert resp.status_code == 422
        assert "scope_id" in resp.json()["detail"]
    finally:
        _cleanup()


# --- Block injection tests (#22) ---

def test_complete_injects_active_block_as_system_message():
    """Active block content is sent as a system message before the user prompt."""
    pool = _make_pool(fetch_return=[_block("Du bist ein Experte.")])
    client = _make_client(pool)

    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        http = _mock_http()
        mock_cls.return_value = http
        try:
            resp = client.post("/v1/complete", json={
                "task_type": "summarize",
                "prompt": "Test",
                "scope_id": str(_SCOPE_ID),
            })
            assert resp.status_code == 200
            assert resp.json()["blocks_used"] == 1

            messages = http.post.call_args.kwargs["json"]["messages"]
            assert messages[0]["role"] == "system"
            assert "Du bist ein Experte." in messages[0]["content"]
            assert messages[1]["role"] == "user"
            assert messages[1]["content"] == "Test"
        finally:
            _cleanup()


def test_complete_no_scope_no_blocks_injected():
    """Without scope_id or context_block_ids, only the user message is sent."""
    client = _make_client()

    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        http = _mock_http()
        mock_cls.return_value = http
        try:
            resp = client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), "task_type": "summarize", "prompt": "Test"})
            assert resp.status_code == 200
            assert resp.json()["blocks_used"] == 0

            messages = http.post.call_args.kwargs["json"]["messages"]
            assert len(messages) == 1
            assert messages[0]["role"] == "user"
        finally:
            _cleanup()


def test_complete_draft_block_not_injected():
    """compose filters status='active'; an empty block list means the scope has
    nothing approved yet — a 200 with no system message, not an error."""
    pool = _make_pool(fetch_return=[])
    client = _make_client(pool)

    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        mock_cls.return_value = _mock_http()
        try:
            resp = client.post("/v1/complete", json={
                "task_type": "summarize",
                "prompt": "Test",
                "scope_id": str(_SCOPE_ID),
            })
            assert resp.status_code == 200
            assert resp.json()["blocks_used"] == 0
        finally:
            _cleanup()


def test_complete_explicit_block_ids():
    """context_block_ids selects specific blocks from the scope's own chain."""
    # Rows, not bare contents: since CHY-29 the query also selects block_id and
    # version so the trace can record *which version* answered.
    pool = _make_pool(fetch_return=[_block("Block A"), _block("Block B")])
    client = _make_client(pool)

    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        http = _mock_http()
        mock_cls.return_value = http
        try:
            resp = client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), 
                "task_type": "summarize",
                "prompt": "Test",
                "context_block_ids": [str(_BLOCK_ID)],
            })
            assert resp.status_code == 200
            assert resp.json()["blocks_used"] == 2

            messages = http.post.call_args.kwargs["json"]["messages"]
            assert messages[0]["role"] == "system"
            assert "Block A" in messages[0]["content"]
            assert "Block B" in messages[0]["content"]
        finally:
            _cleanup()


def test_an_explicit_block_from_another_scope_is_refused_before_any_model_is_asked():
    """The model is chosen and checked for scope_id; context from elsewhere may not reach it.

    The case CHY-196 closed: a scope whose rule allows a hosted model, and a
    block from a `critical` scope somewhere else in the tree. Before, its
    content went to the hosted model with only the first scope's class checked.
    """
    foreign = _block("Vertraulich aus einem anderen Scope", scope_id=uuid4())
    pool = _make_pool(fetch_return=[_block("Block A"), foreign])
    client = _make_client(pool)

    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        http = _mock_http()
        mock_cls.return_value = http
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID),
                "task_type": "summarize",
                "prompt": "Test",
                "context_block_ids": [str(uuid4()), str(foreign["block_id"])],
            })
            assert resp.status_code == 422
            assert "scope chain" in resp.json()["detail"]
            http.post.assert_not_called()
        finally:
            _cleanup()


def test_an_explicit_block_of_a_type_composition_never_serves_is_refused():
    """A routing rule is configuration, not prompt material (ADR-037).

    /v1/compose never serves it; the explicit list may not either, or it would
    be the one path on which a non-composable block reaches a model.
    """
    rule = _block("candidates: [cloud-model]", block_type="routing_rule")
    pool = _make_pool(fetch_return=[rule])
    client = _make_client(pool)

    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        http = _mock_http()
        mock_cls.return_value = http
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID),
                "task_type": "summarize",
                "prompt": "Test",
                "context_block_ids": [str(rule["block_id"])],
            })
            assert resp.status_code == 422
            http.post.assert_not_called()
        finally:
            _cleanup()


def test_complete_multiple_blocks_joined_with_separator():
    """Multiple blocks are joined with '---' separator in system message."""
    pool = _make_pool(fetch_return=[
        _block("Kontext 1"), _block("Kontext 2"), _block("Kontext 3"),
    ])
    client = _make_client(pool)

    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        http = _mock_http()
        mock_cls.return_value = http
        try:
            resp = client.post("/v1/complete", json={
                "task_type": "summarize",
                "prompt": "Test",
                "scope_id": str(_SCOPE_ID),
            })
            assert resp.status_code == 200
            assert resp.json()["blocks_used"] == 3

            system_content = http.post.call_args.kwargs["json"]["messages"][0]["content"]
            assert "---" in system_content
            assert "Kontext 1" in system_content
            assert "Kontext 3" in system_content
        finally:
            _cleanup()


# --- the fallback chain (CHY-87) ---

def _mock_http_falling_back(first_status: int = 502):
    """First candidate gets an error from the gateway, second one answers.

    The gateway *answers* — that is the 13.08.2026 shape, and the reason the
    chain fires here at all: a silent gateway would stop the chain instead.
    """
    bad = MagicMock()
    bad.status_code = first_status
    bad.text = "backend unavailable"
    bad.raise_for_status = MagicMock(
        side_effect=httpx.HTTPStatusError("boom", request=MagicMock(), response=bad)
    )

    good = MagicMock()
    good.status_code = 200
    good.json.return_value = _litellm_response("Antwort.", model="phi3-mini")
    good.raise_for_status = MagicMock()

    http = AsyncMock()
    http.__aenter__ = AsyncMock(return_value=http)
    http.__aexit__ = AsyncMock(return_value=False)
    http.post = AsyncMock(side_effect=[bad, good])
    return http


def test_complete_falls_back_to_the_second_candidate():
    """The outage this ticket exists for, driven through the endpoint."""
    client = _make_client()
    with (
        patch("core.completion.httpx.AsyncClient") as mock_cls,
        patch("api.v1.complete.write_audit", new=AsyncMock()),
    ):
        mock_cls.return_value = _mock_http_falling_back()
        resp = client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), "prompt": "p", "task_type": "summarize"})
    _cleanup()

    assert resp.status_code == 200
    assert resp.json()["model_used"] == "phi3-mini"


def test_a_fallback_is_written_to_the_audit_log():
    """Otherwise the fallback is invisible.

    The answer names the model that replied, and nothing anywhere says it was
    not the one the routing table chose. The routing table records what was
    intended; only this row records what happened.
    """
    client = _make_client()
    audit = AsyncMock()
    with (
        patch("core.completion.httpx.AsyncClient") as mock_cls,
        patch("api.v1.complete.write_audit", new=audit),
    ):
        mock_cls.return_value = _mock_http_falling_back()
        client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), "prompt": "p", "task_type": "summarize"})
    _cleanup()

    entries = _entries_by_action(audit)
    assert "routing.fell_back" in entries, "the fallback left no trace"
    payload = entries["routing.fell_back"]
    assert payload["chosen"] == "gemma3-4b"
    assert payload["answered"] == "phi3-mini"
    assert [a["outcome"] for a in payload["attempts"]] == ["refused", "answered"]
    assert "502" in payload["attempts"][0]["detail"]
    # The audit log is kept for good; the gateway's words stay in the
    # application log, which is not (CHY-97).
    assert "backend unavailable" not in payload["attempts"][0]["detail"]
    # And the entry every call writes says so too (CHY-285).
    assert entries["direct_call.answered"]["fell_back"] is True
    assert entries["direct_call.answered"]["answered"] == "phi3-mini"


def _entries_by_action(audit: AsyncMock) -> dict[str, dict]:
    """The payload of each audited action, one entry per action expected."""
    actions = [c.kwargs["action"] for c in audit.await_args_list]
    assert len(actions) == len(set(actions)), actions
    return {c.kwargs["action"]: c.kwargs["payload"] for c in audit.await_args_list}


def test_no_fallback_entry_when_the_first_candidate_answers():
    """Counter-probe: a fallback entry per completion would hide the exception
    it exists to show. The one entry left is the call itself (CHY-285)."""
    client = _make_client()
    audit = AsyncMock()
    with (
        patch("core.completion.httpx.AsyncClient") as mock_cls,
        patch("api.v1.complete.write_audit", new=audit),
    ):
        mock_cls.return_value = _mock_http()
        client.post("/v1/complete", json={"scope_id": str(_SCOPE_ID), "prompt": "p", "task_type": "summarize"})
    _cleanup()

    assert list(_entries_by_action(audit)) == ["direct_call.answered"]


def test_every_answered_call_is_audited_with_model_and_context_but_without_content():
    """CHY-285 (CHY-201 folded in): per answer, which model answered with which
    block versions as context, for whom, in which scope -- and neither the
    prompt nor the answer, which the log would keep for good."""
    client = _make_client()
    audit = AsyncMock()
    with (
        patch("core.completion.httpx.AsyncClient") as mock_cls,
        patch("api.v1.complete.write_audit", new=audit),
    ):
        mock_cls.return_value = _mock_http()
        resp = client.post("/v1/complete", json={
            "scope_id": str(_SCOPE_ID), "prompt": "Bitte Erika Mustermann antworten",
            "task_type": "summarize"})
    _cleanup()
    assert resp.status_code == 200, resp.text

    [call] = audit.await_args_list
    assert call.kwargs["action"] == "direct_call.answered"
    assert call.kwargs["target"] == f"scope:{_SCOPE_ID}"
    assert call.kwargs["actor_id"] is not None
    payload = call.kwargs["payload"]
    assert payload["task_type"] == "summarize"
    assert payload["chosen"] == payload["answered"] == resp.json()["model_used"]
    assert payload["fell_back"] is False
    assert isinstance(payload["block_versions"], dict)
    assert "sample_id" in payload and "redactions" in payload
    flat = json.dumps(payload)
    assert "Mustermann" not in flat and resp.json()["content"] not in flat


# --- The answer length (CHY-166) ---

def _complete(body: dict):
    """POST /v1/complete with a recording gateway; returns (response, gateway)."""
    client = _make_client()
    with patch("core.completion.httpx.AsyncClient") as mock_cls:
        gateway = _mock_http()
        mock_cls.return_value = gateway
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID), "task_type": "summarize",
                "prompt": "ping", **body,
            })
        finally:
            _cleanup()
    return resp, gateway


def test_without_max_tokens_the_rules_limit_goes_to_the_gateway():
    resp, gateway = _complete({})
    assert resp.status_code == 200, resp.text
    assert gateway.post.call_args.kwargs["json"]["max_tokens"] == 256


def test_a_smaller_max_tokens_goes_to_the_gateway():
    resp, gateway = _complete({"max_tokens": 16})
    assert resp.status_code == 200, resp.text
    assert gateway.post.call_args.kwargs["json"]["max_tokens"] == 16


def test_a_max_tokens_above_the_rule_is_refused_before_any_model_is_asked():
    """422 with a sentence that names the limit, and no gateway call — a
    refused request must not cost a model call first."""
    resp, gateway = _complete({"max_tokens": 1000})
    assert resp.status_code == 422, resp.text
    assert "256" in resp.json()["detail"]
    gateway.post.assert_not_called()


def test_max_tokens_zero_fails_validation():
    resp, gateway = _complete({"max_tokens": 0})
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], list)
    gateway.post.assert_not_called()


# --- identifiers out, values back (CHY-63) ---

def test_named_identifiers_never_reach_the_model_and_come_back_in_the_answer():
    client = _make_client()
    mock_http = _mock_http("Liebe {{PERSON_1}}, Ihr Termin steht.")
    with patch("core.completion.httpx.AsyncClient", return_value=mock_http):
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID), "task_type": "summarize",
                "prompt": "Schreib Erika Mustermann (erika@example.de) eine Zusage.",
                "identifiers_to_redact": {"PERSON": ["Erika Mustermann"]},
            })
        finally:
            _cleanup()
    assert resp.status_code == status.HTTP_200_OK, resp.text
    sent = mock_http.post.call_args.kwargs["json"]["messages"][-1]["content"]
    assert sent == "Schreib {{PERSON_1}} ({{EMAIL_1}}) eine Zusage."
    data = resp.json()
    assert data["content"] == "Liebe Erika Mustermann, Ihr Termin steht."
    assert data["redactions"] == {"PERSON": 1, "EMAIL": 1}
    assert data["unresolved_placeholders"] == 0


def test_a_drawn_call_is_kept_with_placeholders_and_named_in_the_answer(monkeypatch):
    """CHY-269: the scope draws a share for a check afterwards. What is kept is
    what the model saw and gave — placeholders —, never the values the caller
    gets back; and the answer names the sample, so a later objection can be
    traced to the call."""
    drawn_id = uuid4()
    draw = AsyncMock(return_value=drawn_id)
    monkeypatch.setattr("api.v1.complete.orchestration.draw_direct_call", draw)
    client = _make_client()
    mock_http = _mock_http("Liebe {{PERSON_1}}, Ihr Termin steht.")
    with patch("core.completion.httpx.AsyncClient", return_value=mock_http):
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID), "task_type": "summarize",
                "prompt": "Schreib Erika Mustermann (erika@example.de) eine Zusage.",
                "identifiers_to_redact": {"PERSON": ["Erika Mustermann"]},
            })
        finally:
            _cleanup()
    assert resp.status_code == status.HTTP_200_OK, resp.text
    assert resp.json()["content"] == "Liebe Erika Mustermann, Ihr Termin steht."
    assert resp.json()["sample_id"] == str(drawn_id)

    _pool, call, rate = draw.await_args.args
    assert rate == Decimal("0.05")
    assert call.prompt == "Schreib {{PERSON_1}} ({{EMAIL_1}}) eine Zusage."
    assert call.answer == "Liebe {{PERSON_1}}, Ihr Termin steht."
    assert "Erika" not in call.prompt + call.answer
    assert "erika@" not in call.prompt + call.answer
    assert (call.scope_id, call.task_type, call.model_used) == (_SCOPE_ID, "summarize", "gemma3-4b")


def test_a_call_not_drawn_says_so():
    """Counter-probe: nothing drawn, nothing named (the module draws nothing)."""
    client = _make_client()
    with patch("core.completion.httpx.AsyncClient", return_value=_mock_http()):
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID), "task_type": "summarize", "prompt": "p"})
        finally:
            _cleanup()
    assert resp.status_code == status.HTTP_200_OK, resp.text
    assert resp.json()["sample_id"] is None


def test_minimal_without_a_share_is_refused_before_any_model_is_asked():
    """Only a classification from before migration 048 has no share (CHY-269):
    refused, not answered unchecked."""
    chain = [{**_CHAIN[0], "direct_call_sample_rate": None}]
    mock_http = _mock_http()
    with patch("tests.test_complete._CHAIN", chain), \
            patch("core.completion.httpx.AsyncClient", return_value=mock_http):
        client = _make_client()
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID), "task_type": "summarize", "prompt": "p"})
        finally:
            _cleanup()
    assert resp.status_code == status.HTTP_409_CONFLICT, resp.text
    assert "no share of them is drawn" in resp.json()["detail"]
    mock_http.post.assert_not_called()


def test_unusable_identifiers_are_refused_before_any_model_is_asked():
    client = _make_client()
    mock_http = _mock_http()
    with patch("core.completion.httpx.AsyncClient", return_value=mock_http):
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID), "task_type": "summarize", "prompt": "x",
                "identifiers_to_redact": {"person": ["Erika"]},
            })
        finally:
            _cleanup()
    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, resp.text
    assert "upper case" in resp.text
    mock_http.post.assert_not_called()


def _scope_rule(metadata: dict, **kw) -> dict:
    return {"block_id": uuid4(), "version": 1, "scope_id": _SCOPE_ID, "metadata": metadata,
            "governance_key": kw.get("key"), "privacy_impact": kw.get("impact"),
            "created_at": _NOW}


def test_the_scopes_own_rules_apply_and_a_switched_off_rule_does_not():
    """CHY-63 part 2: a scope adds names and switches a shipped rule off."""
    rules = [
        _scope_rule({"category": "STAFF", "texts": ["Dr. Schmidt"]}),
        _scope_rule({"disable": ["PHONE"]}, key="pii_redaction", impact="permissive"),
    ]
    client = _make_client(pool=_make_pool(redaction_rules=rules))
    mock_http = _mock_http("Gern, {{STAFF_1}}.")
    with patch("core.completion.httpx.AsyncClient", return_value=mock_http):
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID), "task_type": "summarize",
                "prompt": "Dr. Schmidt, Tel. 069 1234567.",
            })
        finally:
            _cleanup()
    assert resp.status_code == status.HTTP_200_OK, resp.text
    sent = mock_http.post.call_args.kwargs["json"]["messages"][-1]["content"]
    assert sent == "{{STAFF_1}}, Tel. 069 1234567."
    assert resp.json()["content"] == "Gern, Dr. Schmidt."


def test_a_scope_rule_that_cannot_be_read_refuses_the_call_before_any_model_is_asked():
    rules = [_scope_rule({"category": "CODE", "pattern": "(a+)+"})]
    client = _make_client(pool=_make_pool(redaction_rules=rules))
    mock_http = _mock_http()
    with patch("core.completion.httpx.AsyncClient", return_value=mock_http):
        try:
            resp = client.post("/v1/complete", json={
                "scope_id": str(_SCOPE_ID), "task_type": "summarize", "prompt": "x",
            })
        finally:
            _cleanup()
    assert resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR, resp.text
    mock_http.post.assert_not_called()
