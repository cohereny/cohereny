"""The node entry in the audit log carries numbers as numbers (CHY-285).

A timeout and a sample rate are read by an export and compared by a checksum
(CHY-291, kernel/digest.py). As text — "2 days, 0:00:00", "0.100" — they would
be one more format to parse, and "0.100" and "0.1" would be two values.
"""
import json
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from contexts.orchestration.service import node_audit_payload


def _row(**kw):
    row = dict.fromkeys((
        "node_ref", "node_type", "name", "join_policy", "task_type", "function",
        "function_version", "document_name", "document_max_bytes", "document_max_pages",
        "target_workflow_id", "target_workflow_version", "review_role", "review_timeout",
        "on_timeout", "review_areas", "review_sample_rate", "signature_meaning", "description",
        "config",
        "context_requirements", "output_schema", "input_mapping", "output_mapping"))
    return {**row, "id": uuid4(), "node_ref": "check", "node_type": "review", **kw}


class TestNumbersStayNumbers:
    def test_a_timeout_is_seconds(self):
        payload = node_audit_payload(_row(review_timeout=timedelta(days=2)))
        assert payload["review_timeout"] == 172800

    def test_a_fraction_of_a_second_is_kept(self):
        payload = node_audit_payload(_row(review_timeout=timedelta(seconds=1.5)))
        assert payload["review_timeout"] == 1.5

    def test_a_sample_rate_is_a_number_without_trailing_zeros(self):
        payload = node_audit_payload(_row(review_sample_rate=Decimal("0.100")))
        assert payload["review_sample_rate"] == 0.1
        assert '"review_sample_rate": 0.1,' in json.dumps(payload)

    def test_a_rate_of_one_is_an_integer(self):
        payload = node_audit_payload(_row(review_sample_rate=Decimal("1.000")))
        assert payload["review_sample_rate"] == 1
        assert isinstance(payload["review_sample_rate"], int)

    def test_the_payload_is_json_as_write_audit_sends_it(self):
        row = _row(review_timeout=timedelta(hours=4), review_sample_rate=Decimal("0.250"),
                   target_workflow_id=uuid4())
        assert json.loads(json.dumps(node_audit_payload(row)))["review_sample_rate"] == 0.25
