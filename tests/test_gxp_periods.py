"""
tests/test_gxp_periods.py

What GxP mode asks of the retention periods, without a database (CHY-302).

The integration suite shows the rules at work (tests/integration/
test_gxp_periods_db.py). Held here are their edges, where a None read as zero
or a default mistaken for a decision would slip through:

- when a period counts as the one Cohereny shipped, and when as somebody's —
  including the installation-wide period an admin set, which the shared
  integration database cannot show without changing every other test's world
- which change shortens, with "without limit" on either side
- when the trace ends before the content, and that only a change that causes
  it is refused
- which scopes a period reaches, and so where its change needs a reason
  (CHY-283)
- that the refusals say what to do
"""
from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from kernel import gxp_mode, retention, scopes
from kernel.errors import (
    GxpContentPeriodNotSet,
    GxpPeriodShortened,
    GxpTraceShorterThanContent,
    ReasonRequiredInGxpMode,
)
from kernel.retention import Periods

pytestmark = pytest.mark.req("REQ-GXP-005")

ORG, TEAM, PROJECT, OTHER_ORG = uuid4(), uuid4(), uuid4(), uuid4()
ADMIN = uuid4()
SINCE = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)


def _policy(retention_class: str, scope_id: UUID | None, keep_days: int | None,
            set_by: UUID | None = ADMIN) -> dict:
    return {"retention_class": retention_class, "scope_id": scope_id, "keep_days": keep_days,
            "set_by": set_by}


#: What migration 030 ships: installation-wide, and set by nobody.
SHIPPED = [_policy("run_content", None, 30, set_by=None),
           _policy("run_trace", None, 183, set_by=None)]


def _tree(*in_gxp_mode: UUID) -> list[dict]:
    """org → team → project, and a second organisation next to them — as
    kernel.scopes.all_paths returns them. `in_gxp_mode` have an approval of
    their own."""
    paths = {ORG: "org", TEAM: "org.team", PROJECT: "org.team.project", OTHER_ORG: "other"}
    return [{"id": scope_id, "scope_path": path,
             "gxp_mode_since": SINCE if scope_id in in_gxp_mode else None}
            for scope_id, path in paths.items()]


# ── the tree, from one read ───────────────────────────────────────────────────

class TestTheTree:
    def test_a_chain_is_the_scopes_whose_path_is_a_prefix_root_first(self):
        chains = scopes.chains_from_paths(_tree())
        assert [row["id"] for row in chains[PROJECT]] == [ORG, TEAM, PROJECT]
        assert [row["id"] for row in chains[OTHER_ORG]] == [OTHER_ORG]

    def test_a_label_that_only_starts_alike_is_not_an_ancestor(self):
        """`org` is no ancestor of `org_two`: paths are compared label by label."""
        rows = [{"id": ORG, "scope_path": "org"}, {"id": TEAM, "scope_path": "org_two"}]
        assert [row["id"] for row in scopes.chains_from_paths(rows)[TEAM]] == [TEAM]
        assert scopes.at_or_below(rows, ORG) == {ORG}

    def test_a_declaration_reaches_its_scope_and_everything_below(self):
        assert scopes.at_or_below(_tree(), TEAM) == {TEAM, PROJECT}
        assert scopes.at_or_below(_tree(), PROJECT) == {PROJECT}

    def test_the_installation_reaches_every_scope_and_an_unknown_scope_none(self):
        assert scopes.at_or_below(_tree(), None) == {ORG, TEAM, PROJECT, OTHER_ORG}
        assert scopes.at_or_below(_tree(), uuid4()) == set()

    def test_gxp_mode_is_inherited_downwards_and_not_sideways_or_up(self):
        assert gxp_mode.scopes_in_gxp_mode(_tree(TEAM)) == {TEAM, PROJECT}
        assert gxp_mode.scopes_in_gxp_mode(_tree()) == set()
        assert gxp_mode.scopes_in_gxp_mode(_tree(ORG, OTHER_ORG)) == {ORG, TEAM, PROJECT, OTHER_ORG}


# ── shipped, or somebody's ────────────────────────────────────────────────────

class TestShippedOrSet:
    def test_the_shipped_row_is_the_default(self):
        assert retention.on_shipped_default(SHIPPED, [ORG, TEAM], "run_content") is True

    def test_an_installation_wide_period_an_admin_set_is_a_decision(self):
        """Also at the 30 days that were shipped: what counts is that somebody
        decided, not what (E3)."""
        policies = [_policy("run_content", None, 30), SHIPPED[1]]
        assert retention.on_shipped_default(policies, [ORG, TEAM], "run_content") is False

    @pytest.mark.parametrize("declared_on", [ORG, TEAM])
    def test_a_period_on_the_chain_is_a_decision_wherever_on_it(self, declared_on):
        policies = [*SHIPPED, _policy("run_content", declared_on, 365)]
        assert retention.on_shipped_default(policies, [ORG, TEAM], "run_content") is False

    def test_a_period_on_another_scope_or_for_the_other_class_is_not(self):
        """Counter-probe: the declaration has to be this class's, on this chain."""
        policies = [*SHIPPED, _policy("run_content", OTHER_ORG, 365),
                    _policy("run_trace", TEAM, 365)]
        assert retention.on_shipped_default(policies, [ORG, TEAM], "run_content") is True

    def test_no_installation_wide_row_at_all_is_no_decision_either(self):
        assert retention.on_shipped_default([], [ORG], "run_content") is True

    def test_the_days_and_the_default_come_from_the_same_row(self):
        """`effective_keep_days` and `on_shipped_default` read one declaration:
        the nearest, not the first found."""
        policies = [*SHIPPED, _policy("run_content", ORG, 365), _policy("run_content", TEAM, 90)]
        assert retention.effective_keep_days(policies, [ORG, TEAM], "run_content") == (90, TEAM)
        assert retention.effective_keep_days(policies, [ORG], "run_content") == (365, ORG)
        assert retention.effective_keep_days(policies, [OTHER_ORG], "run_content") == (30, None)

    def test_periods_know_which_scopes_run_on_the_default(self):
        periods = retention.periods_from([*SHIPPED, _policy("run_content", TEAM, 90)], _tree())
        assert periods.content_on_default == {ORG, OTHER_ORG}
        assert periods.by_scope[PROJECT]["run_content"] == 90


# ── shorter, with "without limit" on either side ──────────────────────────────

def _periods(content: int | None, trace: int | None = 500, *,
             on_default: frozenset = frozenset()) -> Periods:
    return Periods(installation={"run_trace": 183, "run_content": 30},
                   by_scope={PROJECT: {"run_trace": trace, "run_content": content},
                             OTHER_ORG: {"run_trace": 183, "run_content": 30}},
                   content_on_default=on_default)


class TestShortening:
    @pytest.mark.parametrize(("before", "after", "refused"), [
        (400, 399, True),      # by one day
        (400, 400, False),     # the same value set again
        (400, 401, False),     # longer
        (None, 3650, True),    # a limit on what was kept without one
        (400, None, False),    # to "without limit": the longest there is
        (None, None, False),
    ])
    def test_any_shortening_counts_and_nothing_else(self, before, after, refused):
        found = retention.shortened_in_gxp_mode(_periods(before), _periods(after), {PROJECT})
        assert (found == {PROJECT: {"run_content": (before, after)}}) is refused

    def test_both_classes_are_named_when_both_shrink(self):
        found = retention.shortened_in_gxp_mode(_periods(400, 500), _periods(300, 450), {PROJECT})
        assert found == {PROJECT: {"run_content": (400, 300), "run_trace": (500, 450)}}

    def test_a_scope_without_an_active_gxp_workflow_is_not_looked_at(self):
        """Counter-probe: the same shortening, the scope not among those in service."""
        assert retention.shortened_in_gxp_mode(_periods(400), _periods(7), {OTHER_ORG}) == {}


class TestTraceAndContent:
    @pytest.mark.parametrize(("trace", "content", "shorter"), [
        (183, 30, False),      # the shipped pair
        (400, 400, False),     # equal is long enough
        (399, 400, True),      # one day short
        (None, 400, False),    # a trace without limit is never the shorter one
        (None, None, False),
        (3650, None, True),    # a content without limit outlives any limited trace
    ])
    def test_shorter_means_the_trace_ends_first(self, trace, content, shorter):
        days = {"run_trace": trace, "run_content": content}
        assert retention.trace_shorter_than_content(days) is shorter

    def test_only_a_change_that_puts_the_trace_below_is_refused(self):
        fine, short = _periods(400, 400), _periods(400, 399)
        assert retention.trace_newly_shorter(fine, short, {PROJECT}) == {PROJECT: (399, 400)}

    def test_a_scope_that_was_there_already_does_not_block_another_change(self):
        """Nor the change that mends it step by step: 300 under 400 is still
        short, and longer than the 200 before."""
        assert retention.trace_newly_shorter(_periods(400, 200), _periods(400, 300), {PROJECT}) == {}

    def test_a_scope_outside_gxp_mode_is_not_looked_at(self):
        """Counter-probe."""
        assert retention.trace_newly_shorter(_periods(400, 400), _periods(400, 1), set()) == {}


# ── where a period change needs a reason (CHY-283) ────────────────────────────

@pytest.mark.req("REQ-GXP-004")
class TestReasonForAChange:
    def _needs_a_reason(self, declared_on: UUID | None, *in_gxp_mode: UUID,
                        reason: str | None = None) -> bool:
        rows = _tree(*in_gxp_mode)
        try:
            retention.require_reason_for_change(
                rows, gxp_mode.scopes_in_gxp_mode(rows), declared_on, reason)
        except ReasonRequiredInGxpMode as refused:
            assert refused.what == "a change of a retention period"
            return True
        return False

    @pytest.mark.parametrize("declared_on", [PROJECT, TEAM, ORG, None])
    def test_a_period_declared_on_or_above_a_gxp_scope_needs_one(self, declared_on):
        """The project is in GxP mode: its own period, its team's, its
        organisation's and the installation's all apply there."""
        assert self._needs_a_reason(declared_on, PROJECT) is True

    def test_a_period_that_reaches_no_gxp_scope_needs_none(self):
        """Counter-probe: the other organisation, and the tree with no GxP scope."""
        assert self._needs_a_reason(OTHER_ORG, PROJECT) is False
        assert self._needs_a_reason(None) is False

    def test_below_a_gxp_scope_every_scope_is_one(self):
        assert self._needs_a_reason(PROJECT, ORG) is True

    @pytest.mark.parametrize("reason", ["", "   ", "\n\t"])
    def test_whitespace_is_not_a_reason(self, reason):
        assert self._needs_a_reason(PROJECT, PROJECT, reason=reason) is True

    def test_with_a_reason_it_goes_through(self):
        assert self._needs_a_reason(None, PROJECT, reason="retention schedule 2027") is False


# ── the refusals say what to do ───────────────────────────────────────────────

class TestTheSentences:
    @pytest.mark.parametrize(("occasion", "says"), [
        ("activating", "This workflow's scope is in GxP mode"),
        ("switching", "GxP mode would apply to active workflows"),
        ("changing", "The change would leave active workflows"),
    ])
    def test_a_content_period_nobody_set_names_the_scope_and_the_way_out(self, occasion, says):
        message = str(GxpContentPeriodNotSet([PROJECT], occasion=occasion))
        assert says in message and str(PROJECT) in message
        assert "PUT /v1/admin/retention/run_content" in message

    def test_a_short_trace_gives_both_numbers(self):
        message = str(GxpTraceShorterThanContent({PROJECT: (183, None)}, occasion="switching"))
        assert f"scope {PROJECT}: run_trace 183 days, run_content without limit" in message

    def test_a_shortening_says_from_what_to_what(self):
        message = str(GxpPeriodShortened({PROJECT: {"run_content": (None, 400)}}))
        assert "run_content from without limit to 400 days" in message
        assert "retire the workflow first" in message
