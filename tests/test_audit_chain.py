"""The hash chain over the audit log, without a database (CHY-290).

What is held here:

  - the form of a link: one fixed value for one fixed entry — the same value
    tests/integration/test_audit_chain_db.py demands of cc_audit_chain_link in
    SQL, so neither side changes alone —, every column in it, no character able
    to move between fields unseen, a missing value apart from the empty text
  - the check: an intact chain passes and names its head; each kind of damage
    is found once, at its place; a chain recomputed after a change passes on
    its own and fails against an anchor taken before — the case the anchor
    exists for (E2)
  - the record of a check: no actor, the head, the counts

The connection is a double that answers the four statements of
kernel/audit_chain.py. Whether the database writes the links the way this
module reads them is the integration suite's.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from kernel import audit_chain
from kernel.audit import ACTION_AUDIT_CHAIN_VERIFIED
from kernel.audit_chain import (
    ANCHOR_BEYOND_HEAD,
    ANCHOR_DIFFERS,
    ENTRY_MISSING,
    ENTRY_UNCHAINED,
    FORM_UNKNOWN,
    GENESIS,
    LINK_BROKEN,
    LINK_CHANGED,
    LINK_MISSING,
    PROTECTION_OFF,
    PROTECTIONS,
    Anchor,
    ChainedEntry,
    link_hash,
    link_material,
    verify_chain,
)

#: One entry and the hash its link must have at position 42 after `a`×64. The
#: integration suite demands the same hash of cc_audit_chain_link.
GOLDEN_ENTRY = {
    "entry_id": UUID("0b9e5f4e-6a7c-4e1d-9d55-1f2a3b4c5d6e"),
    "actor_id": UUID("5a1d2c3b-4e5f-4a6b-8c7d-9e0f1a2b3c4d"),
    "actor_role": "reviewer",
    "action": "workflow.run_oversight_decided",
    "target_ref": "workflow_run:7f3e2d1c-0b9a-4876-9543-210fedcba987",
    "created_at": datetime(2026, 12, 1, 9, 15, 30, 123456, tzinfo=timezone(timedelta(hours=1))),
    "payload_text": '{"note": "Grüße\\n\\"x\\"", "decision": "approved"}',
}
GOLDEN = ChainedEntry(**GOLDEN_ENTRY)
GOLDEN_PREV = "a" * 64
GOLDEN_SEQ = 42
GOLDEN_HASH = "2377d861d28220a42fa4167193869ed1c050e46850b7842f0e8abbded57aae99"


# ── the form of a link ────────────────────────────────────────────────────────

class TestTheFormOfALink:
    @pytest.mark.req("REQ-AUDIT-006")
    def test_one_entry_gives_one_fixed_hash(self):
        """The value SQL must give too. Changing the form on one side only fails
        here or in the integration suite, never silently in production."""
        assert link_hash(GOLDEN_PREV, GOLDEN_SEQ, GOLDEN) == GOLDEN_HASH

    def test_the_material_is_readable_and_names_its_form(self):
        """An auditor can rebuild it by hand and hash it with sha256sum."""
        material = link_material(GOLDEN_PREV, GOLDEN_SEQ, GOLDEN).decode("utf-8")
        assert material.startswith(f"cohereny-audit-chain/1\n{GOLDEN_PREV}\n2:42;36:")
        assert "27:2026-12-01T08:15:30.123456Z;" in material

    @pytest.mark.req("REQ-AUDIT-006")
    @pytest.mark.parametrize(("column", "other"), [
        ("entry_id", uuid4()),
        ("actor_id", uuid4()),
        ("actor_role", "admin"),
        ("action", "workflow.run_cancelled"),
        ("target_ref", "workflow_run:00000000-0000-4000-8000-000000000000"),
        ("created_at", GOLDEN_ENTRY["created_at"] + timedelta(microseconds=1)),
        ("payload_text", '{"note": "Grüße", "decision": "rejected"}'),
    ])
    def test_every_column_is_in_the_link(self, column, other):
        changed = replace(GOLDEN, **{column: other})
        assert link_hash(GOLDEN_PREV, GOLDEN_SEQ, changed) != GOLDEN_HASH

    def test_the_position_and_the_link_before_are_in_it(self):
        assert link_hash(GOLDEN_PREV, GOLDEN_SEQ + 1, GOLDEN) != GOLDEN_HASH
        assert link_hash("b" * 64, GOLDEN_SEQ, GOLDEN) != GOLDEN_HASH

    def test_no_character_moves_between_fields_unseen(self):
        """`ab` + `c` and `a` + `bc` concatenate alike; the lengths tell them apart."""
        one = link_hash(GENESIS, 1, replace(GOLDEN, action="ab", target_ref="c"))
        two = link_hash(GENESIS, 1, replace(GOLDEN, action="a", target_ref="bc"))
        assert one != two

    def test_a_missing_value_is_not_the_empty_text(self):
        absent = link_hash(GENESIS, 1, replace(GOLDEN, target_ref=None))
        empty = link_hash(GENESIS, 1, replace(GOLDEN, target_ref=""))
        dash = link_hash(GENESIS, 1, replace(GOLDEN, target_ref="-"))
        assert len({absent, empty, dash}) == 3

    def test_one_moment_in_two_zones_is_one_link(self):
        utc = GOLDEN.created_at.astimezone(UTC)
        assert link_hash(GOLDEN_PREV, GOLDEN_SEQ, replace(GOLDEN, created_at=utc)) == GOLDEN_HASH

    def test_a_time_without_a_zone_is_refused(self):
        with pytest.raises(ValueError, match="aware"):
            audit_chain.utc_microseconds(datetime(2026, 12, 1, 9, 0))  # noqa: DTZ001

    def test_a_form_this_version_does_not_know_is_refused(self):
        with pytest.raises(ValueError, match="form 2"):
            link_material(GENESIS, 1, GOLDEN, form=2)


class TestAnchors:
    def test_the_head_line_reads_back(self):
        text = f"17:{'AB' * 32}"
        anchor = Anchor.parse(f"  {text} ")
        assert anchor == Anchor(17, "ab" * 32)
        assert str(anchor) == f"17:{'ab' * 32}"

    @pytest.mark.parametrize("text", [
        "", "17", f"0:{'a' * 64}", f"-1:{'a' * 64}", f"17:{'a' * 63}", f"17:{'g' * 64}",
        f"17 {'a' * 64}", f"17:{'a' * 64}:x",
    ])
    def test_anything_else_is_refused(self, text):
        with pytest.raises(ValueError, match="seq:hash"):
            Anchor.parse(text)


# ── the check ─────────────────────────────────────────────────────────────────

def _entries(n: int) -> list[dict]:
    base = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    return [{"id": uuid4(), "actor_id": None if i % 3 else uuid4(),
             "actor_role": None if i % 3 else "reviewer", "action": f"it.step_{i}",
             "target_ref": f"it:{i}", "created_at": base + timedelta(seconds=i),
             "payload_text": f'{{"n": {i}}}'} for i in range(n)]


def _chain(entries: list[dict]) -> list[dict]:
    """The rows `_LINKS` returns for an intact chain over these entries."""
    rows, before = [], GENESIS
    for seq, entry in enumerate(entries, start=1):
        digest = _link(before, seq, entry)
        rows.append({"seq": seq, "form": 1, "entry_id": entry["id"], "prev_hash": before,
                     "hash": digest, "log_id": entry["id"], **_columns(entry)})
        before = digest
    return rows


def _columns(entry: dict) -> dict:
    return {key: entry[key] for key in ("actor_id", "actor_role", "action", "target_ref",
                                        "created_at", "payload_text")}


def _link(before: str, seq: int, entry: dict) -> str:
    return link_hash(before, seq, ChainedEntry(entry["id"], **_columns(entry)))


def _recompute_from(rows: list[dict], index: int) -> None:
    """What an owner does after a change: every link from there on, again."""
    before = rows[index - 1]["hash"] if index else GENESIS
    for row in rows[index:]:
        row["prev_hash"] = before
        row["hash"] = link_hash(before, row["seq"], ChainedEntry.from_row(row, id_column="log_id"))
        before = row["hash"]


_ALL_ON = [{"table_name": table, "trigger_name": trigger, "enabled": "O"}
           for table, trigger in PROTECTIONS]


class _Conn:
    """Answers the statements of verify_chain; nothing else."""

    def __init__(self, links, *, unchained=(), entries=None, triggers=None):
        self.links, self.unchained = links, list(unchained)
        self.entries = len(links) if entries is None else entries
        self.triggers = _ALL_ON if triggers is None else triggers

    def cursor(self, sql, *args, prefetch=None):
        rows = {audit_chain._LINKS: self.links, audit_chain._UNCHAINED: self.unchained}[sql]

        async def stream():
            for row in rows:
                yield row
        return stream()

    async def fetchval(self, sql, *args):
        assert sql == audit_chain._ENTRY_COUNT
        return self.entries

    async def fetch(self, sql, *args):
        assert sql == audit_chain._TRIGGERS
        return self.triggers


async def _check(rows, *anchors, **conn) -> audit_chain.ChainReport:
    return await verify_chain(_Conn(rows, **conn), anchors)


class TestAnIntactChain:
    @pytest.mark.req("REQ-AUDIT-007")
    async def test_it_passes_and_names_its_head(self):
        """Counter-probe for every refusal below: a check that failed everything
        would pass them all."""
        rows = _chain(_entries(7))
        report = await _check(rows)
        assert report.ok, report.problems
        assert report.head == Anchor(7, rows[-1]["hash"])
        assert (report.links, report.entries) == (7, 7)
        assert set(report.protections.values()) == {"on"}

    async def test_an_empty_log_has_no_head_and_no_problem(self):
        report = await _check([])
        assert report.ok and report.head is None

    @pytest.mark.req("REQ-AUDIT-008")
    async def test_an_anchor_taken_earlier_matches(self):
        rows = _chain(_entries(7))
        report = await _check(rows, Anchor(4, rows[3]["hash"]), Anchor(7, rows[6]["hash"]))
        assert report.ok
        assert [result.matches for result in report.anchors] == [True, True]


class TestDamageIsFoundWhereItIs:
    @pytest.mark.req("REQ-AUDIT-007")
    async def test_a_changed_entry_breaks_its_own_link_and_no_other(self):
        rows = _chain(_entries(7))
        rows[3]["payload_text"] = '{"n": 99}'
        report = await _check(rows)
        assert report.counts == Counter({LINK_CHANGED: 1})
        assert (report.problems[0].seq, report.problems[0].entry_id) == (4, rows[3]["entry_id"])

    @pytest.mark.req("REQ-AUDIT-007")
    async def test_a_changed_role_breaks_the_link_too(self):
        """The role at the time (050) is part of what the chain holds."""
        rows = _chain(_entries(4))
        rows[0]["actor_role"] = "admin"
        assert (await _check(rows)).counts == Counter({LINK_CHANGED: 1})

    async def test_a_link_that_names_another_predecessor_is_broken(self):
        rows = _chain(_entries(5))
        rows[2]["prev_hash"] = "c" * 64
        report = await _check(rows)
        # Its own hash no longer follows either: two findings at one place.
        assert report.counts == Counter({LINK_BROKEN: 1, LINK_CHANGED: 1})
        assert {problem.seq for problem in report.problems} == {3}

    @pytest.mark.req("REQ-AUDIT-007")
    async def test_a_removed_link_is_one_gap_not_a_broken_link_behind_it(self):
        rows = _chain(_entries(6))
        del rows[2:4]
        report = await _check(rows, entries=4)
        assert report.counts == Counter({LINK_MISSING: 1})
        assert report.problems[0].seq == 3
        assert "3 to 4" in report.problems[0].detail

    @pytest.mark.req("REQ-AUDIT-007")
    async def test_a_link_whose_entry_is_gone(self):
        rows = _chain(_entries(3))
        rows[1]["log_id"] = None
        assert (await _check(rows)).counts == Counter({ENTRY_MISSING: 1})

    @pytest.mark.req("REQ-AUDIT-007")
    async def test_an_entry_slipped_in_without_a_link(self):
        rows = _chain(_entries(3))
        stray = {"id": uuid4(), "action": "block.approved",
                 "created_at": datetime(2026, 12, 1, 9, 0, tzinfo=UTC)}
        report = await _check(rows, unchained=[stray], entries=4)
        assert report.counts == Counter({ENTRY_UNCHAINED: 1})
        assert report.problems[0].entry_id == stray["id"]

    async def test_a_first_link_must_start_from_nothing(self):
        """A chain rebuilt on another start agrees with itself from link 2 on;
        its first link names a predecessor nothing has."""
        rows = _chain(_entries(3))
        rows[0]["prev_hash"] = "d" * 64
        rows[0]["hash"] = link_hash("d" * 64, 1, ChainedEntry.from_row(rows[0], id_column="log_id"))
        _recompute_from(rows, 1)
        assert (await _check(rows)).counts == Counter({LINK_BROKEN: 1})

    async def test_a_link_of_an_unknown_form_is_not_guessed_at(self):
        rows = _chain(_entries(3))
        rows[1]["form"] = 2
        assert (await _check(rows)).counts == Counter({FORM_UNKNOWN: 1})

    @pytest.mark.req("REQ-AUDIT-007")
    @pytest.mark.parametrize("state", ["D", "R", None])
    async def test_a_protection_switched_off_or_gone_is_a_problem(self, state):
        """R fires only on a replica: in an ordinary session it is as good as off."""
        triggers = [dict(row) for row in _ALL_ON if row["trigger_name"] != "audit_log_no_update"]
        if state is not None:
            triggers.append({"table_name": "audit_log", "trigger_name": "audit_log_no_update",
                             "enabled": state})
        report = await _check(_chain(_entries(2)), triggers=triggers)
        assert report.counts == Counter({PROTECTION_OFF: 1})
        assert report.protections["audit_log.audit_log_no_update"] == (
            "missing" if state is None else "off")

    async def test_every_problem_is_counted_and_a_bounded_number_listed(self, monkeypatch):
        monkeypatch.setattr(audit_chain, "LISTED_PROBLEMS", 3)
        rows = _chain(_entries(6))
        for row in rows:
            row["payload_text"] = "{}"
        report = await _check(rows)
        assert report.counts == Counter({LINK_CHANGED: 6})
        assert len(report.problems) == 3
        assert report.as_dict()["problems_not_listed"] == 3


class TestTheAnchor:
    """E2: the chain alone cannot tell a careful rewrite from no change at all."""

    @pytest.mark.req("REQ-AUDIT-008")
    async def test_a_recomputed_chain_passes_alone_and_fails_against_an_earlier_anchor(self):
        rows = _chain(_entries(8))
        anchor = Anchor(8, rows[-1]["hash"])
        rows[2]["payload_text"] = '{"n": "rewritten"}'
        _recompute_from(rows, 2)

        alone = await _check(rows)
        assert alone.ok, "without an anchor the rewrite is invisible — that is the limit"

        anchored = await _check(rows, anchor)
        assert anchored.counts == Counter({ANCHOR_DIFFERS: 1})
        assert anchored.anchors[0].found == rows[-1]["hash"] != anchor.hash

    @pytest.mark.req("REQ-AUDIT-008")
    async def test_an_anchor_past_the_head_shows_a_chain_cut_at_its_end(self):
        """Removing the newest entries with their links leaves no gap; only an
        anchor taken before knows the chain was longer."""
        rows = _chain(_entries(8))
        anchor = Anchor(8, rows[-1]["hash"])
        report = await _check(rows[:5], anchor, entries=5)
        assert report.counts == Counter({ANCHOR_BEYOND_HEAD: 1})

    async def test_an_anchor_in_a_gap_finds_nothing_to_match(self):
        rows = _chain(_entries(6))
        anchor = Anchor(3, rows[2]["hash"])
        del rows[2]
        report = await _check(rows, anchor, entries=5)
        assert report.counts == Counter({LINK_MISSING: 1, ANCHOR_DIFFERS: 1})
        assert report.anchors[0].found is None


# ── the record of a check ─────────────────────────────────────────────────────

class TestTheRecord:
    @pytest.mark.req("REQ-AUDIT-007")
    async def test_a_check_is_recorded_with_its_head_and_without_a_person(self, monkeypatch):
        written = AsyncMock()
        monkeypatch.setattr(audit_chain, "write_audit", written)
        rows = _chain(_entries(3))
        report = await _check(rows, Anchor(3, rows[-1]["hash"]))

        await audit_chain.record_verification(
            object(), report, ok=False, runs={"sealed": 2}, problems={"run_trace_changed": 1})

        kwargs = written.await_args.kwargs
        assert kwargs["action"] == ACTION_AUDIT_CHAIN_VERIFIED
        assert kwargs["actor_id"] is None
        assert kwargs["payload"] == {
            "result": "problems_found", "head": f"3:{rows[-1]['hash']}", "links": 3,
            "entries": 3, "anchors_given": 1, "anchors_matched": 1,
            "problems": {"run_trace_changed": 1}, "runs": {"sealed": 2}}
