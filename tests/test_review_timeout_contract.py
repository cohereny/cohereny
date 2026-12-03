"""
tests/test_review_timeout_contract.py

`review_timeout` as the contract declares it: `format: duration`, which refers
to RFC 3339, appendix A (CHY-354). The contract fuzz found the API writing
"P14Y92D" for a gate that waits 5202 days — pydantic's default for 365 days and
more, and not a duration under that grammar (after years come months, and only
then days). The grammar is written out here rather than borrowed from a fuzzer.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from pydantic import TypeAdapter, ValidationError

from contexts.orchestration.schema import NodeCreate, WorkflowNode, iso_days

# RFC 3339, appendix A: dur-second … duration. No sign, no fractions.
_TIME = r"T(?:\d+H(?:\d+M(?:\d+S)?)?|\d+M(?:\d+S)?|\d+S)"
_DATE = r"(?:\d+Y(?:\d+M(?:\d+D)?)?|\d+M(?:\d+D)?|\d+D)"
RFC3339_DURATION = re.compile(rf"^P(?:\d+W|{_DATE}(?:{_TIME})?|{_TIME})$")

SPANS = [timedelta(seconds=1), timedelta(hours=2), timedelta(days=1, seconds=30),
         timedelta(days=364), timedelta(days=365), timedelta(days=5202),
         timedelta(days=36500, hours=23, minutes=59, seconds=59)]


class TestTheGrammar:
    def test_the_old_answer_is_not_a_duration(self):
        """Counter-probe: what pydantic wrote before fails the grammar this file checks."""
        old = TypeAdapter(timedelta).dump_python(timedelta(days=5202), mode="json")
        assert old == "P14Y92D"
        assert RFC3339_DURATION.match(old) is None

    @pytest.mark.parametrize("text", ["PT1.5S", "-P3D", "P1Y2D", "P", "PT"])
    def test_what_it_refuses(self, text):
        assert RFC3339_DURATION.match(text) is None


class TestWhatTheApiWrites:
    @pytest.mark.parametrize("span", SPANS)
    def test_every_span_is_a_duration_and_reads_back_the_same(self, span):
        text = iso_days(span)
        assert RFC3339_DURATION.match(text), text
        assert NodeCreate(node_ref="g", node_type="human_review", review_timeout=text).review_timeout == span

    def test_a_long_gate_is_written_in_days(self):
        node = WorkflowNode.model_construct(review_timeout=timedelta(days=5202))
        assert node.model_dump(mode="json", include={"review_timeout"}) == {"review_timeout": "P5202D"}

    def test_in_python_it_stays_a_timedelta(self):
        node = WorkflowNode.model_construct(review_timeout=timedelta(days=2))
        assert node.model_dump(include={"review_timeout"}) == {"review_timeout": timedelta(days=2)}

    def test_a_stored_fraction_is_written_to_the_second_not_refused(self):
        assert iso_days(timedelta(seconds=90, microseconds=600_000)) == "PT91S"


class TestWhatItAccepts:
    @pytest.mark.parametrize("value", ["PT0S", "-PT1H", "PT1.5S", 1.5, -60])
    def test_a_span_without_whole_positive_seconds_is_refused(self, value):
        with pytest.raises(ValidationError, match="positive span in whole seconds"):
            NodeCreate(node_ref="g", node_type="human_review", review_timeout=value)

    def test_none_stays_none(self):
        assert NodeCreate(node_ref="g", node_type="human_review").review_timeout is None
