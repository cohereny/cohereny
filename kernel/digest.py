"""
kernel/digest.py

A canonical form and a checksum for anything that has to be compared or
attested later (CHY-291).

Why one place: four tickets need a checksum of something stored — the
definition a workflow was validated as (CHY-291), the input of a gate (CHY-282),
the audit chain (CHY-290), an export (CHY-287). Two of them computing it with
different key orders or number formats would agree today by accident and
disagree the day somebody reorders a dict. The shape of *what* goes in is each
caller's business; *how* it becomes bytes is decided here, once.

Canonical means:
  - object keys sorted, no whitespace, so the same mapping is the same text
    whatever order it was built in
  - `Decimal` as a number in fixed notation without trailing zeros, so the
    `0.100` a NUMERIC(4, 3) column hands back and the `0.1` an author sent are
    one value
  - `timedelta` as seconds, `datetime` in UTC as ISO 8601, `date`/`time` as
    ISO 8601, `UUID` as its text, `bytes` as hex, sets and tuples as lists
  - no NaN or infinity: `allow_nan=False`, because two NaNs compare unequal and
    a checksum of one would attest nothing

What is *excluded* — ids that change on a copy, timestamps of the copy — is the
caller's decision, because only the caller knows which of its fields are
identity and which are content.

Pure: no I/O, nothing imported from the contexts (ADR-030, zone 3).

Called by:
  - contexts/orchestration/definition.py

Dependencies:
  - stdlib only
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Callable, Mapping, Set
from decimal import Decimal
from typing import Any
from uuid import UUID

#: Named with the algorithm so a stored value says how it was made. A later
#: change of form or algorithm gets a new name, and a verifier can tell them apart.
ALGORITHM = "sha256"


def canonical(value: Any) -> Any:
    """`value` reduced to what `json.dumps` can emit the same way every time.

    Mappings keep their keys as text (JSON has no other key type), and a key
    that is not already text is refused rather than stringified: two keys `1`
    and `"1"` would collapse into one and the checksum would attest a merge
    nobody made.
    """
    if value is None or isinstance(value, _AS_IS):
        return value
    for kinds, form in _FORMS:
        if isinstance(value, kinds):
            return form(value)
    msg = f"no canonical form for {type(value).__name__}"
    raise TypeError(msg)


def canonical_json(value: Any) -> str:
    """The one text a value has: sorted keys, no whitespace, no NaN."""
    return json.dumps(canonical(value), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def sha256_hex(value: Any) -> str:
    """The SHA-256 of the canonical text, as hex. What an audit entry carries."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _decimal(value: Decimal) -> str:
    """Fixed notation without trailing zeros, as text.

    Text and not a float: `Decimal("0.001")` survives, and a reader never has
    to wonder whether a float was rounded on the way. `normalize()` drops the
    trailing zeros of a column's scale; `format(..., "f")` keeps 100 as `100`
    where `normalize()` alone would write `1E+2`.
    """
    if not value.is_finite():
        msg = "canonical form takes finite decimals only"
        raise ValueError(msg)
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "0") else text


def _datetime(value: dt.datetime) -> str:
    """UTC, ISO 8601, so the same instant written in two zones is one text."""
    if value.tzinfo is None:
        msg = "canonical form takes aware datetimes only"
        raise ValueError(msg)
    return value.astimezone(dt.UTC).isoformat()


def _seconds(value: dt.timedelta) -> int | float:
    total = value.total_seconds()
    return int(total) if total.is_integer() else total


def _mapping(value: Mapping) -> dict[str, Any]:
    for key in value:
        if not isinstance(key, str):
            msg = f"canonical form takes text keys only, not {key!r}"
            raise TypeError(msg)
    return {key: canonical(item) for key, item in value.items()}


def _set(value: Set) -> list[str]:
    """A set has no order of its own; its canonical form is sorted text."""
    return sorted(canonical_json(item) for item in value)


def _sequence(value: list | tuple) -> list[Any]:
    return [canonical(item) for item in value]


#: What passes through unchanged.
_AS_IS = (bool, int, float, str)

#: The form of everything else, tried in order. `datetime` before `date`: it is
#: a subclass, and a datetime written as a date would lose its time.
_FORMS: tuple[tuple[type | tuple[type, ...], Callable[[Any], Any]], ...] = (
    (Decimal, _decimal),
    (UUID, str),
    (bytes, bytes.hex),
    (dt.datetime, _datetime),
    ((dt.date, dt.time), lambda value: value.isoformat()),
    (dt.timedelta, _seconds),
    (Mapping, _mapping),
    (Set, _set),
    ((list, tuple), _sequence),
)
