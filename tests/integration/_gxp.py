"""GxP mode for the integration tests: the seams as the composition root fills them.

The kernel takes what it needs to know about workflows from whoever calls it
(ADR-030): which scopes hold an active workflow, and what has to hold before a
scope enters GxP mode (CHY-302). api/v1/admin.py and api/v1/scopes.py hand in
the orchestration context's readers; the tests hand in the same ones, so a rule
shown here is the rule the API applies.

And what GxP mode asks of a test whose subject is something else (merge of the
chains A, B and C, 01.12.2026): a scope holding workflows enters it with its
content period set (`into_gxp_mode`), and a decision there gives a reason
(`REASON`). Each of those rules shows its own refusal in its own file; a test
of another rule meets it with a complete request, so that what refuses there
is the rule under test and not one it did not provide for.
"""
from __future__ import annotations

from functools import partial
from uuid import UUID

from contexts.orchestration import service as orchestration
from kernel import gxp_mode, retention
from kernel.schema import RetentionOverrideRemoval, RetentionPolicySet
from tests.integration._callers import caller

#: The reason a test gives where GxP mode asks for one (CHY-283) and the reason
#: is not what it is about. tests/integration/test_gxp_reasons_db.py shows each
#: decision refused without one.
REASON = "checked against the batch record"

#: The content period set before a scope that holds workflows enters GxP mode
#: (CHY-302). Below the shipped trace period (183 days), so the trace stays the
#: longer of the two.
CONTENT_DAYS = 90

#: The two readers a period change needs (CHY-266, CHY-302).
WORKFLOWS = retention.WorkflowReaders(
    high_risk_scopes=orchestration.high_risk_scopes,
    active_workflow_scopes=orchestration.active_workflow_scopes)

set_policy = partial(retention.set_policy, workflows=WORKFLOWS)


async def remove_override(pool, who, retention_class: str, scope: UUID, *,
                          reason: str | None = None) -> None:
    """Take a scope's own period away, as DELETE /v1/admin/retention/{class} does."""
    await retention.remove_override(
        pool, who, retention_class, RetentionOverrideRemoval(scope_id=scope, reason=reason),
        workflows=WORKFLOWS)

#: `before_switch` as api/v1/scopes.py composes it.
BEFORE_SWITCH = partial(retention.require_gxp_periods_before_switch,
                        active_workflow_scopes=orchestration.active_workflow_scopes)

approve = partial(gxp_mode.approve, before_switch=BEFORE_SWITCH)


async def switch_on(pool, scope: UUID, *, asker=None, approver=None):
    """Two people put a scope into GxP mode — for good, as everywhere."""
    await gxp_mode.request(pool, asker or caller("architect"), scope)
    return await approve(pool, approver or caller("admin"), scope)


async def into_gxp_mode(pool, scope: UUID, *, asker=None, approver=None):
    """Put a scope that holds workflows into GxP mode, as an operator has to.

    The content period first, set by an admin: the switch over an active
    workflow on the shipped content period is refused, and so is every
    activation after it (CHY-302, test_gxp_periods_db.py). Set while the scope
    is not in GxP mode yet, so it needs no reason (CHY-283).
    """
    await set_policy(pool, caller("admin"), "run_content",
                     RetentionPolicySet(scope_id=scope, keep_days=CONTENT_DAYS))
    return await switch_on(pool, scope, asker=asker, approver=approver)
