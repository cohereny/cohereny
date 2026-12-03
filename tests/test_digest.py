"""
tests/test_digest.py

The canonical form and checksum of kernel/digest.py (CHY-291).

What a checksum attests depends on the form it is taken over. These hold the
rules the module promises — same mapping in another order, same text; a NUMERIC
column's `0.100` and an author's `0.1`, one value — and the rules it refuses:
non-text keys, NaN, naive datetimes. Each rule has the case that would pass a
sloppier form, so removing the rule turns a test red.
"""
from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal
from uuid import UUID

import pytest

from kernel import digest


class TestOneText:
    def test_key_order_does_not_matter(self):
        assert digest.canonical_json({"b": 1, "a": {"d": 2, "c": 3}}) == \
            digest.canonical_json({"a": {"c": 3, "d": 2}, "b": 1})

    def test_whitespace_is_gone(self):
        assert digest.canonical_json({"a": [1, 2]}) == '{"a":[1,2]}'

    def test_list_order_does_matter(self):
        """A list is a sequence; the caller sorts where order is not meaning."""
        assert digest.canonical_json([1, 2]) != digest.canonical_json([2, 1])

    def test_a_set_is_sorted(self):
        assert digest.canonical_json({3, 1, 2}) == digest.canonical_json({2, 3, 1})

    def test_the_digest_is_sha256_hex(self):
        value = digest.sha256_hex({"a": 1})
        assert len(value) == 64 and int(value, 16) >= 0
        assert digest.ALGORITHM == "sha256"

    def test_a_changed_value_changes_the_digest(self):
        assert digest.sha256_hex({"a": 1}) != digest.sha256_hex({"a": 2})


class TestNumbersAndTimes:
    @pytest.mark.parametrize("stored, sent", [
        (Decimal("0.100"), Decimal("0.1")),
        (Decimal("1.000"), Decimal("1")),
        (Decimal("100"), Decimal("1E+2")),
        (Decimal("0.000"), Decimal("0")),
    ])
    def test_a_columns_scale_does_not_make_two_values(self, stored, sent):
        """NUMERIC(4, 3) hands back 0.100 for the 0.1 an author sent."""
        assert digest.canonical(stored) == digest.canonical(sent)

    def test_a_decimal_stays_exact_text(self):
        assert digest.canonical(Decimal("0.001")) == "0.001"
        assert digest.canonical(Decimal("100")) == "100"

    def test_a_timedelta_is_seconds(self):
        assert digest.canonical(dt.timedelta(hours=1)) == 3600
        assert digest.canonical(dt.timedelta(milliseconds=1500)) == 1.5

    def test_a_datetime_is_utc(self):
        berlin = dt.timezone(dt.timedelta(hours=1))
        assert digest.canonical(dt.datetime(2026, 11, 11, 13, 0, tzinfo=berlin)) == \
            digest.canonical(dt.datetime(2026, 11, 11, 12, 0, tzinfo=dt.UTC))

    def test_a_uuid_is_its_text(self):
        value = UUID("00000000-0000-0000-0000-000000000001")
        assert digest.canonical(value) == str(value)

    def test_bytes_are_hex(self):
        assert digest.canonical(b"\x00\xff") == "00ff"


class TestRefused:
    def test_a_naive_datetime(self):
        with pytest.raises(ValueError, match="aware"):
            digest.canonical(dt.datetime(2026, 11, 11, 12, 0))  # noqa: DTZ001 -- the case under test

    def test_nan(self):
        with pytest.raises(ValueError):
            digest.canonical_json({"a": math.nan})

    def test_a_non_text_key(self):
        """`1` and `"1"` would collapse into one key."""
        with pytest.raises(TypeError, match="text keys"):
            digest.canonical({1: "a"})

    def test_an_unknown_type(self):
        with pytest.raises(TypeError, match="no canonical form"):
            digest.canonical(object())
