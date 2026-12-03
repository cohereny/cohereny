"""
tests/integration/test_gate_signatures_db.py

A decision at a gate as an electronic signature, on a real PostgreSQL
(CHY-281, CHY-282).

The rule and the service's refusals are tested without a database
(tests/test_gate_signature.py). What only the database shows:

- in GxP mode the vote row holds the signer's full name, username and role as
  they were, the gate's meaning and the checksum of the gate's input — and the
  run's nodes show it back, signed
- the owner of the tables changes the input under a signature: the reading
  shows it unsigned. The checksum is the only thing that notices; there is no
  trigger on `node_executions.input_data`, and there cannot be one, the purge
  clears it
- the application role cannot rewrite a vote — only its reason, which the
  purge clears (migration 053)
- the CHECK of 053 keeps a plain name out of every vote that is no signature
  (E6), whoever writes the row
- a gate released before its scope went into GxP mode, without a meaning, is
  refused at the decision and nothing is written

The run is the one of test_who_decides_db.py: draft → revise → approve, an
echo model, a reviewer with a membership in the workflow's scope.
"""
from __future__ import annotations

import json
from datetime import timedelta
from uuid import UUID

import asyncpg
import pytest

from contexts.orchestration import service as orchestration
from contexts.orchestration.errors import GateMeaningMissing
from contexts.orchestration.schema import OversightDecision, WorkflowRunStart
from kernel import signatures
from kernel.gxp_mode import gxp_mode_of
from kernel.identity import resolve_actor
from tests.integration._callers import Caller
from tests.integration._signing import sign
from tests.integration._gxp import REASON, into_gxp_mode
from tests.integration.test_review_samples_db import _classify
from tests.integration.test_run_placeholders_db import (  # noqa: F401 -- fixtures
    _engine,
    _workflow,
    echo,
)
from tests.integration.test_who_decides_db import _member

pytestmark = pytest.mark.integration

GATE_DECIDED = "workflow.run_oversight_decided"


async def _at_the_gate(pool, system_pool, owner_pool, scope: UUID, echo_model, *,
                       meaning: str | None = "approval") -> UUID:
    """A run waiting at `approve`, a gate whose signature means `meaning`."""
    await _classify(owner_pool, scope, "internal")
    workflow = await _workflow(pool, scope, risk_class="limited", signature_meaning=meaning)
    advance = await orchestration.start_workflow_run(
        pool, await _member(pool, scope), workflow,
        WorkflowRunStart(input_data={"letter": f"Bitte an {echo_model.name} schreiben.",
                                     "identifiers_to_redact": {"PERSON": [echo_model.name]}}),
        engine=_engine(pool, system_pool))
    assert advance.run.status == "awaiting_oversight", advance.run
    return advance.run.id


async def _gate(pool, who: Caller, run_id: UUID):
    """The gate as the person deciding reads it: GET …/nodes."""
    nodes = await orchestration.run_nodes(pool, who, run_id)
    [gate] = [n for n in nodes.nodes if n.node_type == "human_review"]
    return gate


async def _sign(pool, system_pool, who: Caller, run_id: UUID) -> str:
    """Read the gate, decide on what was read; the checksum sent comes back.

    In GxP mode as a client signs: asked for and signed in for (CHY-280), with
    the reason GxP mode asks for (CHY-283).
    """
    checksum = (await _gate(pool, who, run_id)).input_sha256
    body = OversightDecision(decision="approved", content_sha256=checksum)
    scope = await system_pool.fetchval(
        "SELECT d.scope_id FROM workflow_runs r "
        "JOIN workflow_definitions d ON d.id = r.workflow_id WHERE r.id = $1", run_id)
    if await gxp_mode_of(system_pool, scope):
        await sign(pool, who, run_id, body.model_copy(update={"reason": REASON}),
                   engine=_engine(pool, system_pool))
    else:
        await orchestration.record_oversight(pool, who, run_id, body,
                                             engine=_engine(pool, system_pool))
    return checksum


async def _sign_in_by_owner(owner_pool, execution: UUID, actor_id: UUID,
                            checksum: str) -> tuple[UUID, object]:
    """A signing request for an approval, written by the owner, and a sign-in a
    second after it: what a row needs to pass migration 054, so that a test of
    053's CHECK meets 053's CHECK and no other."""
    row = await owner_pool.fetchrow(
        "INSERT INTO signing_requests (execution_id, actor_id, decision, content_sha256, "
        "  expires_at) VALUES ($1, $2, 'approved', $3, clock_timestamp() + interval '5 minutes') "
        "RETURNING id, requested_at", execution, actor_id, checksum)
    return row["id"], row["requested_at"] + timedelta(seconds=1)


async def _vote_row(system_pool, run_id: UUID) -> dict:
    [row] = await system_pool.fetch(
        "SELECT v.* FROM review_votes v JOIN node_executions e ON e.id = v.execution_id "
        "WHERE e.run_id = $1", run_id)
    return dict(row)


async def _gate_execution(system_pool, run_id: UUID) -> UUID:
    return await system_pool.fetchval(
        "SELECT e.id FROM node_executions e JOIN workflow_nodes n ON n.id = e.node_id "
        "WHERE e.run_id = $1 AND n.node_type = 'human_review'", run_id)


# ── the signature, written and read (CHY-281) ─────────────────────────────────

@pytest.mark.req("REQ-GATE-007")
async def test_in_gxp_mode_the_vote_is_a_signature_with_name_role_meaning_and_checksum(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    await into_gxp_mode(pool, scope)
    reviewer = await _member(pool, scope)
    checksum = await _sign(pool, system_pool, reviewer, run_id)

    vote = await _vote_row(system_pool, run_id)
    assert vote["is_electronic_signature"] is True
    assert (vote["signer_name"], vote["signer_username"], vote["signer_role"]) == (
        "It Person", "it reviewer", "reviewer")
    assert (vote["meaning"], vote["content_sha256"]) == ("approval", checksum)
    assert vote["cast_at"].tzinfo is not None, "time with its zone"
    assert vote["actor_id"] == (await resolve_actor(pool, reviewer)).id

    [shown] = (await _gate(pool, reviewer, run_id)).signatures
    assert (shown.signer_name, shown.meaning, shown.content_state, shown.signed) == (
        "It Person", "approval", "valid", True)


@pytest.mark.req("REQ-GATE-007")
async def test_the_audit_entry_carries_meaning_and_checksum_but_not_the_name(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """The log is kept for good (011) and stays pseudonymous (ADR-016)."""
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    await into_gxp_mode(pool, scope)
    checksum = await _sign(pool, system_pool, await _member(pool, scope), run_id)
    [entry] = await system_pool.fetch(
        "SELECT payload, actor_role FROM audit_log WHERE action = $1 AND target_ref = $2",
        GATE_DECIDED, f"workflow_run:{run_id}")
    payload = entry["payload"] if isinstance(entry["payload"], dict) else json.loads(entry["payload"])
    assert (payload["meaning"], payload["content_sha256"], payload["electronic_signature"]) == (
        "approval", checksum, True)
    assert entry["actor_role"] == "reviewer"
    assert "It Person" not in json.dumps(payload)


@pytest.mark.req("REQ-GATE-007")
async def test_outside_gxp_mode_the_vote_is_bound_and_carries_no_plain_name(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """E6: the plain name only in GxP mode; the checksum always (CHY-282)."""
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    reviewer = await _member(pool, scope)
    checksum = await _sign(pool, system_pool, reviewer, run_id)
    vote = await _vote_row(system_pool, run_id)
    assert vote["is_electronic_signature"] is False
    assert (vote["signer_name"], vote["signer_username"], vote["signer_role"]) == (None,) * 3
    assert (vote["meaning"], vote["content_sha256"]) == ("approval", checksum)
    [shown] = (await _gate(pool, reviewer, run_id)).signatures
    assert (shown.content_state, shown.signed) == ("valid", False)


@pytest.mark.req("REQ-GATE-007")
async def test_in_gxp_mode_a_gate_released_without_a_meaning_is_refused_and_nothing_written(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """Released before the scope went into GxP mode (E5): it cannot be signed at."""
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo, meaning=None)
    await into_gxp_mode(pool, scope)
    with pytest.raises(GateMeaningMissing):
        await _sign(pool, system_pool, await _member(pool, scope), run_id)
    assert await system_pool.fetchval(
        "SELECT count(*) FROM review_votes WHERE execution_id = $1",
        await _gate_execution(system_pool, run_id)) == 0
    assert await system_pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action = $1 AND target_ref = $2",
        GATE_DECIDED, f"workflow_run:{run_id}") == 0


# ── the link to what was signed (CHY-282) ─────────────────────────────────────

@pytest.mark.req("REQ-GATE-008")
async def test_the_owner_changing_the_input_makes_the_signature_unsigned(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """The counter-probe of the ticket: the owner rewrites what was signed."""
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    await into_gxp_mode(pool, scope)
    reviewer = await _member(pool, scope)
    await _sign(pool, system_pool, reviewer, run_id)

    await owner_pool.execute(
        "UPDATE node_executions SET input_data = input_data || '{\"added\": \"later\"}'::jsonb "
        "WHERE id = $1", await _gate_execution(system_pool, run_id))

    gate = await _gate(pool, reviewer, run_id)
    [shown] = gate.signatures
    assert (shown.content_state, shown.signed) == ("content_changed", False)
    assert gate.input_sha256 != shown.content_sha256


@pytest.mark.req("REQ-GATE-008")
async def test_an_input_removed_outside_the_purge_is_a_change_and_by_the_purge_is_not(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    await into_gxp_mode(pool, scope)
    reviewer = await _member(pool, scope)
    await _sign(pool, system_pool, reviewer, run_id)
    await owner_pool.execute("UPDATE node_executions SET input_data = NULL WHERE id = $1",
                             await _gate_execution(system_pool, run_id))
    [shown] = (await _gate(pool, reviewer, run_id)).signatures
    assert (shown.content_state, shown.signed) == ("content_changed", False)

    await owner_pool.execute(
        "UPDATE workflow_runs SET content_purged_at = now() WHERE id = $1", run_id)
    [shown] = (await _gate(pool, reviewer, run_id)).signatures
    assert (shown.content_state, shown.signed) == ("content_purged", False)


@pytest.mark.req("REQ-GATE-008")
@pytest.mark.parametrize("column", ["decision", "content_sha256", "meaning", "signer_name",
                                    "is_electronic_signature", "cast_at", "actor_id"])
async def test_the_application_cannot_rewrite_a_vote(
        pool, system_pool, owner_pool, scope, echo, column):  # noqa: F811
    """Migration 053: UPDATE on the reason only. The value set is the column's
    own, so only the privilege can refuse it."""
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    await into_gxp_mode(pool, scope)
    await _sign(pool, system_pool, await _member(pool, scope), run_id)
    execution = await _gate_execution(system_pool, run_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        # The column name comes from the parameter list above, not from outside.
        await system_pool.execute(
            f"UPDATE review_votes SET {column} = {column} WHERE execution_id = $1",  # noqa: S608
            execution)


async def test_the_application_still_clears_a_votes_reason(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """The positive case: the purge clears the reason (ADR-046) and must still
    be able to — the statement of store._CLEAR_REVIEW_VOTES."""
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    await _sign(pool, system_pool, await _member(pool, scope), run_id)
    await system_pool.execute(
        "UPDATE review_votes SET reason = NULL WHERE execution_id IN "
        "(SELECT id FROM node_executions WHERE run_id = ANY($1::uuid[]))", [run_id])
    assert (await _vote_row(system_pool, run_id))["reason"] is None


@pytest.mark.req("REQ-GATE-007")
@pytest.mark.parametrize(("signature", "name", "meaning"), [
    (False, "Somebody", None),
    (True, None, "approval"),
    (True, "Somebody", None),
    (True, "   ", "approval"),
], ids=["name-without-signature", "signature-without-name",
        "signature-without-meaning", "blank-name"])
async def test_the_check_keeps_a_signature_complete_and_a_plain_name_out_of_other_votes(
        pool, system_pool, owner_pool, scope, echo, signature, name, meaning):  # noqa: F811
    """As the owner, past every rule of the service: the CHECK still holds."""
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    actor = await resolve_actor(pool, await _member(pool, scope))
    execution = await _gate_execution(system_pool, run_id)
    checksum = signatures.content_checksum({})
    # A signature with a valid sign-in (054), so only 053's CHECK can refuse it.
    request_id, signed_in_at = (await _sign_in_by_owner(owner_pool, execution, actor.id, checksum)
                                if signature else (None, None))
    with pytest.raises(asyncpg.CheckViolationError, match="review_votes_signature_complete"):
        await owner_pool.execute(
            "INSERT INTO review_votes (execution_id, actor_id, decision, meaning, "
            "  content_sha256, is_electronic_signature, signer_name, signer_username, "
            "  signer_role, signing_request_id, authenticated_at) "
            "VALUES ($1, $2, 'approved', $3, $4, $5, $6, 'u', 'reviewer', $7, $8)",
            execution, actor.id, meaning, checksum, signature, name, request_id, signed_in_at)


async def test_the_check_lets_a_complete_signature_through(
        pool, system_pool, owner_pool, scope, echo):  # noqa: F811
    """The positive case: a check that refused everything would pass the above."""
    run_id = await _at_the_gate(pool, system_pool, owner_pool, scope, echo)
    actor = await resolve_actor(pool, await _member(pool, scope))
    execution = await _gate_execution(system_pool, run_id)
    checksum = signatures.content_checksum({})
    request_id, signed_in_at = await _sign_in_by_owner(owner_pool, execution, actor.id, checksum)
    await owner_pool.execute(
        "INSERT INTO review_votes (execution_id, actor_id, decision, meaning, content_sha256, "
        "  is_electronic_signature, signer_name, signer_username, signer_role, "
        "  signing_request_id, authenticated_at) "
        "VALUES ($1, $2, 'approved', 'review', $3, true, 'Somebody', 'u', 'reviewer', $4, $5)",
        execution, actor.id, checksum, request_id, signed_in_at)
