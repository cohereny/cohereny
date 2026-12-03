"""
tests/test_finite_output.py

`inf` and `nan` never reach the database as a node's output (CHY-327, R2-07).

Two lines, and this file holds both. `execution.finite` fails the node with a
named reason before anything is recorded; `store.complete_execution` refuses to
write `Infinity` should anything get past that. Without either, PostgreSQL
refused the output while the result was being recorded — a 500, and the run at
`running` for good. The run-level behaviour is in
tests/test_workflow_advance.py::TestEveryFailureAfterTheClaimIsRecorded.
"""
from __future__ import annotations

from uuid import uuid4

import pytest

from contexts.orchestration import store
from contexts.orchestration.errors import NodeExecutionFailed
from contexts.orchestration.execution import NodeResult, finite


class TestFinite:
    @pytest.mark.req("REQ-RUN-003")
    @pytest.mark.parametrize(("output", "where"), [
        ({"data": {"ratio": float("inf")}}, "data.ratio"),
        ({"data": {"ratio": float("-inf")}}, "data.ratio"),
        ({"data": {"rows": [1.0, float("nan")]}}, "data.rows.1"),
        ({"a": [{"b": 1}, {"b": float("nan")}]}, "a.1.b"),
    ])
    def test_a_non_finite_number_fails_the_node_saying_where(self, output, where):
        with pytest.raises(NodeExecutionFailed) as raised:
            finite(NodeResult(output=output), "ratios")
        assert f"{where} is not a finite number" in str(raised.value)
        assert "Node ratios" in str(raised.value)

    @pytest.mark.req("REQ-RUN-003")
    def test_a_finite_output_passes_unchanged(self):
        result = NodeResult(output={"data": {"ratio": 0.25, "n": 3, "big": 10 ** 400,
                                             "flag": True, "none": None, "text": "inf"}},
                            model_used="m")
        assert finite(result, "ratios") is result

    def test_the_first_one_is_named_and_no_value(self):
        """The reason goes to `error_message`, read by whoever reads the run:
        where, never what (as `output_schema`)."""
        with pytest.raises(NodeExecutionFailed) as raised:
            finite(NodeResult(output={"x": float("inf"), "y": float("nan")}), "n")
        assert "x is not a finite number" in str(raised.value)
        assert "y" not in str(raised.value).split("failed:", 1)[1]


class _RecordingConn:
    def __init__(self):
        self.args = None

    async def execute(self, _sql, *args):
        self.args = args


@pytest.mark.req("REQ-RUN-003")
async def test_the_store_refuses_to_write_infinity():
    """Python's json writes `Infinity`, which is not JSON. Refused in Python,
    with the reason, rather than by PostgreSQL with a syntax error."""
    conn = _RecordingConn()
    with pytest.raises(ValueError, match="not JSON compliant"):
        await store.complete_execution(conn, uuid4(), output={"r": float("inf")},
                                       model_used=None)
    assert conn.args is None, "the statement ran"


async def test_a_finite_output_is_written_as_json():
    """Counter-probe: the refusal is about `inf`, not about floats."""
    conn = _RecordingConn()
    await store.complete_execution(conn, uuid4(), output={"r": 0.5}, model_used="m")
    assert conn.args[1] == '{"r": 0.5}'
