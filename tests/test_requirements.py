"""The requirements are traced to design and test, in both directions (CHY-294).

requirements/*.yaml says what Cohereny must do; `@pytest.mark.req` on a test says
which test fails without it; `design` says where it lives. scripts/requirements.py
holds the three to each other with eight rules, P1–P8, and this file does two
things with them:

  1. runs them against this repository, in the `test` job, so a requirement without
     evidence, a marker without a requirement, a design that moved or a matrix that
     lags behind its source fails the pipeline;
  2. shows against fixtures that every rule fires on the case it is for *and* stays
     quiet on the near-miss that would make it noise: an id in a docstring, a class
     marker over three methods counted once, a planned requirement without a test.

The scanner reads the syntax tree and knows exactly three forms. It is driven here
through the script's own functions, not a re-implementation (pattern of
test_changelog.py and test_quality_gate.py).
"""
from __future__ import annotations

import importlib
import pathlib
import sys
import textwrap
import tomllib

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

req = importlib.import_module("requirements")
snapshot = importlib.import_module("public_snapshot")

ROOT = req.ROOT


# ── fixtures ──────────────────────────────────────────────────────────────────

GATE_YAML = """\
function:
  en: Gate
  de: Gate
requirements:
  - id: REQ-GATE-001
    status: active
    criticality: critical
    verification: test
    text:
      en: No path leaves without a gate.
      de: Kein Pfad verlässt ohne Gate.
    regulation: "EU AI Act Art. 14"
    design: [ADR-004, module contexts/orchestration/graph.py]
  - id: REQ-GATE-002
    status: planned
    criticality: critical
    verification: test
    text:
      en: A fresh token is required.
      de: Nur ein frisches Token zählt.
    regulation: "21 CFR 11.200(a)(1)"
    design: [ADR-050, module api/deps.py]
    tickets: [CHY-280]
"""

TEST_A = '''\
import pytest

@pytest.mark.req("REQ-GATE-001")
def test_the_gate_holds():
    """Mentions REQ-GATE-002 in prose, which is not a marker."""

def test_unmarked():
    pass
'''

TEST_B = """\
import pytest

@pytest.mark.req("REQ-GATE-001")
class TestAll:
    def test_one(self): pass
    def test_two(self): pass
    def test_three(self): pass
"""

TEST_C = """\
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.req("REQ-GATE-001")]

async def test_in_the_database(pool): pass
"""

TRACKED = {"contexts/orchestration/graph.py", "api/deps.py", "tests/test_a.py"}


def _source(tmp_path, files: dict[str, str] | None = None) -> req.Source:
    source_dir = tmp_path / "requirements"
    source_dir.mkdir(exist_ok=True)
    for name, text in (files or {"gate.yaml": GATE_YAML}).items():
        (source_dir / name).write_text(textwrap.dedent(text), encoding="utf-8")
    return req.load(source_dir)


def _tests(tmp_path, files: dict[str, str]) -> list[tuple[pathlib.Path, str]]:
    out = []
    for rel, code in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(code), encoding="utf-8")
        out.append((path, rel))
    return out


def _markers(tmp_path, files: dict[str, str]) -> list[req.Marker]:
    markers, problems = req.scan(_tests(tmp_path, files))
    assert problems == []
    return markers


def _trace(tmp_path, yaml_files=None, test_files=None) -> list[str]:
    source = _source(tmp_path, yaml_files)
    assert source.problems == []
    markers, problems = req.scan(_tests(tmp_path, test_files or {"tests/test_a.py": TEST_A}))
    return problems + req.trace_problems(source, markers)


def _edit(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, f"anchor {old!r} found {text.count(old)} times"
    return text.replace(old, new)


# ── this repository ───────────────────────────────────────────────────────────

class TestThisRepository:
    """P1–P8 against the committed state. The messages are the instructions."""

    def test_the_source_is_well_formed(self):
        assert req.load().problems == []

    def test_every_rule_holds(self):
        """P2–P6 and P8 in one run, the way `--check` runs them. ADRs are not
        checked here: the arc42 document is in another repository (see --arc42)."""
        assert req.check() == []

    def test_the_cli_agrees(self, capsys):
        """Driven through the caller: `python scripts/requirements.py --check`."""
        assert req.main(["--check"]) == 0
        assert "ok" in capsys.readouterr().out

    def test_every_rule_holds_on_the_public_export_too(self):
        """The publish branch runs --check on the export, which lacks every
        internal path. On 03.12.2026 that stopped release 0.3.0: REQ-QUALITY-005
        cites renovate.json, which stays in GitLab (CHY-360). The design check of
        this repository, seen as the export sees it."""
        assert not snapshot.is_export(req.tracked_files())
        exported = {t for t in req.tracked_files() if not snapshot.is_internal(t)}
        exported.add(".gitlab-ci.yml")  # the export carries the publish CI at its root
        assert snapshot.is_export(exported)
        assert req.design_problems(req.load(), exported) == []

    def test_enough_was_found_to_mean_anything(self):
        """P8 stated on its own, so a scanner that goes blind is named as such and
        not as a dozen missing markers."""
        source = req.load()
        markers, _ = req.scan(req.tracked_test_files(req.tracked_files()))
        assert len(source.functions) >= req.MIN_FILES
        assert len(source.requirements) >= req.MIN_REQUIREMENTS
        assert len(markers) >= req.MIN_MARKERS

    def test_the_marker_is_registered_and_markers_are_strict(self):
        """Without --strict-markers a misspelt `req` is a warning and the evidence
        is silently gone."""
        with (ROOT / "pyproject.toml").open("rb") as f:
            options = tomllib.load(f)["tool"]["pytest"]["ini_options"]
        assert "--strict-markers" in options["addopts"]
        assert any(m.startswith(f"{req.MARKER}(") for m in options["markers"])


# ── P1 and P7: the source ─────────────────────────────────────────────────────

class TestSchema:
    def test_the_fixture_is_accepted(self, tmp_path):
        """Counter-probe to every refusal below."""
        source = _source(tmp_path)
        assert source.problems == []
        assert [r.id for r in source.requirements] == ["REQ-GATE-001", "REQ-GATE-002"]

    def test_the_prefix_must_be_the_file_name(self, tmp_path):
        source = _source(tmp_path, {"audit.yaml": GATE_YAML})
        assert any("prefix GATE is not the file name AUDIT" in p for p in source.problems)

    def test_an_id_appears_once(self, tmp_path):
        twice = _edit(GATE_YAML, "id: REQ-GATE-002", "id: REQ-GATE-001")
        source = _source(tmp_path, {"gate.yaml": twice})
        assert any("REQ-GATE-001 appears twice" in p for p in source.problems)

    def test_both_texts_are_required(self, tmp_path):
        empty = _edit(GATE_YAML, "de: Kein Pfad verlässt ohne Gate.", 'de: ""')
        source = _source(tmp_path, {"gate.yaml": empty})
        assert any("REQ-GATE-001: text.de is empty" in p for p in source.problems)

    def test_an_unknown_key_is_refused(self, tmp_path):
        typo = _edit(GATE_YAML, "tickets: [CHY-280]", "ticket: [CHY-280]")
        source = _source(tmp_path, {"gate.yaml": typo})
        assert any("unknown keys ['ticket']" in p for p in source.problems)

    def test_a_malformed_id_is_refused(self, tmp_path):
        short = _edit(GATE_YAML, "id: REQ-GATE-002", "id: REQ-GATE-2")
        source = _source(tmp_path, {"gate.yaml": short})
        assert any("must look like REQ-GATE-001" in p for p in source.problems)

    def test_a_ticket_is_not_a_design(self, tmp_path):
        ticket = _edit(GATE_YAML, "design: [ADR-004, module contexts/orchestration/graph.py]",
                       "design: [CHY-102]")
        source = _source(tmp_path, {"gate.yaml": ticket})
        assert any("'CHY-102' has no known form" in p for p in source.problems)

    def test_planned_needs_a_ticket(self, tmp_path):
        """P7."""
        source = _source(tmp_path, {"gate.yaml": _edit(GATE_YAML, "    tickets: [CHY-280]\n", "")})
        assert any("REQ-GATE-002: planned needs `tickets`" in p for p in source.problems)

    def test_withdrawn_needs_a_reason_and_inspection_needs_evidence(self, tmp_path):
        """P7, the other two kinds."""
        withdrawn = _edit(GATE_YAML, "status: planned", "status: withdrawn")
        source = _source(tmp_path, {"gate.yaml": withdrawn})
        assert any("withdrawn needs `withdrawn_reason`" in p for p in source.problems)
        inspection = _edit(GATE_YAML, "verification: test\n    text:\n      en: No path",
                           "verification: inspection\n    text:\n      en: No path")
        source = _source(tmp_path, {"gate.yaml": inspection})
        assert any("inspection needs `evidence`" in p for p in source.problems)

    def test_the_optional_fields_pass_when_well_formed(self, tmp_path):
        """Near-miss: the full record is accepted, including a quoted version."""
        full = _edit(GATE_YAML, "    tickets: [CHY-280]\n",
                     "    tickets: [CHY-280]\n    catalog: [US-025]\n    sdm_goal: integrity\n"
                     '    since: "0.3.0"\n')
        source = _source(tmp_path, {"gate.yaml": full})
        assert source.problems == []
        assert source.by_id()["REQ-GATE-002"].since == "0.3.0"

    def test_a_broken_file_yields_no_function(self, tmp_path):
        """A record with a finding must not reach the matrix half-read."""
        source = _source(tmp_path, {"gate.yaml": _edit(GATE_YAML, "status: planned", "status: maybe")})
        assert source.functions == []
        assert any("status 'maybe' must be one of" in p for p in source.problems)


# ── the scanner: three forms and their near-misses ────────────────────────────

class TestScanner:
    def test_a_decorated_function_is_found_with_its_node_id(self, tmp_path):
        markers = _markers(tmp_path, {"tests/test_a.py": TEST_A})
        assert [(m.node, m.ids, m.collected) for m in markers] == [
            ("tests/test_a.py::test_the_gate_holds", ("REQ-GATE-001",), True)]

    def test_an_id_in_a_docstring_or_a_string_is_not_a_marker(self, tmp_path):
        """TEST_A mentions REQ-GATE-002 in a docstring; nothing points at it."""
        code = TEST_A + '\nEVIDENCE = "REQ-GATE-002"\n'
        ids = {i for m in _markers(tmp_path, {"tests/test_a.py": code}) for i in m.ids}
        assert ids == {"REQ-GATE-001"}

    def test_a_decorated_class_counts_once(self, tmp_path):
        markers = _markers(tmp_path, {"tests/test_b.py": TEST_B})
        assert [(m.node, m.collected) for m in markers] == [("tests/test_b.py::TestAll", True)]

    def test_a_module_level_pytestmark_is_found_next_to_other_markers(self, tmp_path):
        markers = _markers(tmp_path, {"tests/integration/test_c.py": TEST_C})
        assert [(m.node, m.ids) for m in markers] == [("tests/integration/test_c.py", ("REQ-GATE-001",))]

    def test_a_marker_with_several_ids_names_them_all(self, tmp_path):
        code = TEST_A.replace('req("REQ-GATE-001")', 'req("REQ-GATE-001", "REQ-ROLE-004")')
        assert _markers(tmp_path, {"tests/test_a.py": code})[0].ids == ("REQ-GATE-001", "REQ-ROLE-004")

    def test_a_marker_built_at_run_time_is_reported_not_guessed(self, tmp_path):
        code = TEST_A.replace('req("REQ-GATE-001")', "req(ID)")
        _, problems = req.scan(_tests(tmp_path, {"tests/test_a.py": code}))
        assert any("must be string literals" in p for p in problems)

    def test_other_markers_are_left_alone(self, tmp_path):
        code = TEST_A.replace('req("REQ-GATE-001")', "integration")
        assert _markers(tmp_path, {"tests/test_a.py": code}) == []

    def test_a_marker_on_a_helper_is_seen_as_not_collected(self, tmp_path):
        """P4: the marker sits on `def helper`, which pytest never runs."""
        code = TEST_A.replace("def test_the_gate_holds", "def helper")
        markers = _markers(tmp_path, {"tests/test_a.py": code})
        assert [(m.node, m.collected) for m in markers] == [("tests/test_a.py::helper", False)]

    def test_a_marker_in_a_file_pytest_does_not_collect(self, tmp_path):
        """P4: `pytestmark` in conftest.py or a test inside a plain class."""
        markers = _markers(tmp_path, {"tests/conftest.py": TEST_C})
        assert [m.collected for m in markers] == [False]
        plain = TEST_B.replace("class TestAll", "class Helpers")
        markers = _markers(tmp_path, {"tests/test_b.py": plain})
        assert [(m.node, m.collected) for m in markers] == [("tests/test_b.py::Helpers", False)]

    def test_a_nested_test_class_is_collected(self, tmp_path):
        """Near-miss of P4: pytest collects Test* inside Test*."""
        code = """\
        import pytest
        class TestOuter:
            class TestInner:
                @pytest.mark.req("REQ-GATE-001")
                def test_deep(self): pass
        """
        markers = _markers(tmp_path, {"tests/test_n.py": code})
        assert [(m.node, m.collected) for m in markers] == [
            ("tests/test_n.py::TestOuter::TestInner::test_deep", True)]

    def test_only_tracked_test_files_are_scanned(self, tmp_path):
        """The ruler of every other count (CONVENTIONS §12): a marker in a file
        git does not know is not evidence yet."""
        tracked = {"tests/test_a.py", "tests/helpers.py", "api/deps.py", "tests/data.json"}
        assert [rel for _, rel in req.tracked_test_files(tracked, tmp_path)] == [
            "tests/helpers.py", "tests/test_a.py"]


# ── P2, P3, P4: both directions ───────────────────────────────────────────────

class TestBothDirections:
    def test_the_fixture_traces_cleanly(self, tmp_path):
        """Counter-probe: active with a marker, planned without one — nothing to say."""
        assert _trace(tmp_path) == []

    def test_an_active_requirement_without_a_marker_is_named(self, tmp_path):
        """P2 — the marker is removed, the message says what to do."""
        unmarked = TEST_A.replace('@pytest.mark.req("REQ-GATE-001")\n', "")
        problems = _trace(tmp_path, test_files={"tests/test_a.py": unmarked})
        assert len(problems) == 1
        assert "REQ-GATE-001 is active and verified by test, but no tracked test carries" in problems[0]
        assert "mark the test that fails without it" in problems[0]

    def test_a_marker_for_an_unknown_requirement_is_named(self, tmp_path):
        """P3."""
        wrong = TEST_A.replace('"REQ-GATE-001"', '"REQ-GATE-001", "REQ-GATE-999"')
        problems = _trace(tmp_path, test_files={"tests/test_a.py": wrong})
        assert problems == [(
            "REQ-GATE-999 is marked at tests/test_a.py::test_the_gate_holds:3 but exists in "
            "no requirements/*.yaml — add the requirement, or fix the id in the marker")]

    def test_a_marker_on_a_planned_requirement_is_refused(self, tmp_path):
        """P3: planned means no evidence yet; a marker there is a promise dressed as proof."""
        early = TEST_A.replace('"REQ-GATE-001"', '"REQ-GATE-001", "REQ-GATE-002"')
        problems = _trace(tmp_path, test_files={"tests/test_a.py": early})
        assert len(problems) == 1
        assert "REQ-GATE-002 is planned, but tests/test_a.py::test_the_gate_holds:3 carries" in problems[0]

    def test_a_marker_on_a_withdrawn_requirement_is_refused(self, tmp_path):
        withdrawn = _edit(GATE_YAML, "status: planned", "status: withdrawn\n    withdrawn_reason: superseded")
        late = TEST_A.replace('"REQ-GATE-001"', '"REQ-GATE-001", "REQ-GATE-002"')
        problems = _trace(tmp_path, {"gate.yaml": withdrawn}, {"tests/test_a.py": late})
        assert any("REQ-GATE-002 is withdrawn, but" in p for p in problems)

    def test_a_marker_on_a_helper_is_refused(self, tmp_path):
        """P4 — and P2 fires too, because the helper's marker is no evidence."""
        helper = TEST_A.replace("def test_the_gate_holds", "def helper")
        problems = _trace(tmp_path, test_files={"tests/test_a.py": helper})
        assert any("tests/test_a.py::helper:3: @pytest.mark.req sits on something pytest does not collect" in p
                   for p in problems)

    def test_a_class_marker_over_three_methods_satisfies_p2_once(self, tmp_path):
        assert _trace(tmp_path, test_files={"tests/test_b.py": TEST_B}) == []

    def test_operator_and_inspection_need_no_marker(self, tmp_path):
        """Near-miss of P2: only `verification: test` asks for a test."""
        operator = _edit(GATE_YAML, "verification: test\n    text:\n      en: No path",
                         "verification: operator\n    text:\n      en: No path")
        unmarked = TEST_A.replace('@pytest.mark.req("REQ-GATE-001")\n', "")
        assert _trace(tmp_path, {"gate.yaml": operator}, {"tests/test_a.py": unmarked}) == []


# ── P5: the design ────────────────────────────────────────────────────────────

class TestDesign:
    def _source(self, tmp_path, design: str, status: str = "active") -> req.Source:
        text = _edit(GATE_YAML, "design: [ADR-004, module contexts/orchestration/graph.py]", f"design: [{design}]")
        if status != "active":
            text = _edit(text, "status: active", f"status: {status}\n    tickets: [CHY-282]")
        source = _source(tmp_path, {"gate.yaml": text})
        assert source.problems == []
        return source

    @pytest.fixture
    def migrations(self, tmp_path):
        d = tmp_path / "migrations"
        d.mkdir()
        (d / "035_run_isolation.sql").write_text("-- x")
        (d / "044_a.sql").write_text("-- x")
        (d / "044_b.sql").write_text("-- x")
        return d

    def test_a_tracked_module_and_an_existing_migration_pass(self, tmp_path, migrations):
        source = self._source(tmp_path, "module api/deps.py, migration 035, ADR-004")
        assert req.design_problems(source, TRACKED, migrations) == []

    def test_a_module_that_moved_is_named(self, tmp_path, migrations):
        source = self._source(tmp_path, "module contexts/orchestration/validation.py")
        problems = req.design_problems(source, TRACKED, migrations)
        assert problems == [("REQ-GATE-001: design `module contexts/orchestration/validation.py` — "
                             "contexts/orchestration/validation.py is not a tracked file or directory "
                             "(renamed? then rename it here too)")]

    def test_a_directory_counts_when_it_holds_tracked_files(self, tmp_path, migrations):
        source = self._source(tmp_path, "module contexts/orchestration")
        assert req.design_problems(source, TRACKED, migrations) == []

    def test_an_internal_module_may_be_absent_from_the_public_export(self, tmp_path, migrations):
        """CHY-360: renovate.json stays in GitLab. TRACKED holds no internal path,
        so it is a tree the way the publish branch sees it."""
        assert snapshot.is_internal("renovate.json")
        source = self._source(tmp_path, "module renovate.json")
        assert req.design_problems(source, TRACKED, migrations) == []

    def test_an_internal_module_must_exist_in_the_internal_repository(self, tmp_path, migrations):
        """Counter-probe: a tree that tracks the source of the publish CI is the
        internal repository, and there a missing internal module is named like
        any other."""
        source = self._source(tmp_path, "module renovate.json")
        problems = req.design_problems(source, TRACKED | {snapshot.PUBLISH_CI}, migrations)
        assert problems == [("REQ-GATE-001: design `module renovate.json` — renovate.json is not a "
                             "tracked file or directory (renamed? then rename it here too)")]

    def test_the_export_carries_its_own_ci_and_is_still_the_export(self, tmp_path, migrations):
        """The publish branch has a .gitlab-ci.yml of its own — internal by name
        here. The first version of CHY-360 took that for the internal repository
        and failed on the real export; only the missing PUBLISH_CI decides."""
        source = self._source(tmp_path, "module renovate.json")
        assert req.design_problems(source, TRACKED | {".gitlab-ci.yml"}, migrations) == []

    def test_the_export_excuses_internal_modules_only(self, tmp_path, migrations):
        """Counter-probe: in the export a missing public module is still named."""
        source = self._source(tmp_path, "module renovate.json, module scripts/gone.py")
        problems = req.design_problems(source, TRACKED, migrations)
        assert problems == [("REQ-GATE-001: design `module scripts/gone.py` — scripts/gone.py is not a "
                             "tracked file or directory (renamed? then rename it here too)")]

    def test_a_migration_must_exist_exactly_once(self, tmp_path, migrations):
        missing = self._source(tmp_path, "migration 099")
        assert any("expected exactly one migrations/099_*.sql, found 0" in p
                   for p in req.design_problems(missing, TRACKED, migrations))
        twice = self._source(tmp_path, "migration 044")
        assert any("found 2" in p for p in req.design_problems(twice, TRACKED, migrations))

    def test_a_planned_requirement_may_name_what_does_not_exist_yet(self, tmp_path, migrations):
        """Near-miss: `planned` says where it will live; only `active` claims it is there."""
        source = self._source(tmp_path, "module kernel/digest.py, migration 099", status="planned")
        assert req.design_problems(source, TRACKED, migrations) == []

    def test_an_adr_is_checked_only_with_the_arc42_document(self, tmp_path, migrations):
        source = self._source(tmp_path, "ADR-004")
        assert req.design_problems(source, TRACKED, migrations, adrs=None) == []
        # ADR-050 is cited by the planned REQ-GATE-002 of the fixture; ADRs count
        # whatever the status (12.11.2026), so the document must have both.
        assert req.design_problems(source, TRACKED, migrations, adrs={"ADR-004", "ADR-050"}) == []
        problems = req.design_problems(source, TRACKED, migrations, adrs={"ADR-050"})
        assert problems == ["REQ-GATE-001: design `ADR-004` — no heading `### ADR-004:` in the arc42 document"]

    def test_a_planned_requirement_cites_only_adrs_that_exist(self, tmp_path, migrations):
        """A decision exists before the code: an ADR is checked whatever the status
        (decided by Thomas, 12.11.2026), a module of a planned one is not."""
        source = self._source(tmp_path, "module kernel/digest.py, ADR-999", status="planned")
        problems = req.design_problems(source, TRACKED, migrations, adrs={"ADR-050"})
        assert problems == ["REQ-GATE-001: design `ADR-999` — no heading `### ADR-999:` in the arc42 document"]
        assert req.design_problems(source, TRACKED, migrations, adrs=None) == []

    def test_adr_headings_come_from_headings_not_prose(self):
        text = "### ADR-050: Das Gate (neu in v2.67)\n\nErsetzt Teile von ADR-004 und ADR-028.\n#### ADR-051: no\n"
        assert req.adr_headings(text) == {"ADR-050"}


# ── P6: the generated files ───────────────────────────────────────────────────

class TestGenerated:
    def _render(self, tmp_path, yaml_text=GATE_YAML, test_files=None):
        source = _source(tmp_path, {"gate.yaml": yaml_text})
        assert source.problems == []
        markers = _markers(tmp_path, test_files or {"tests/test_a.py": TEST_A})
        return source, markers, req.render(source, markers, "en", "0.3.0"), req.render(source, markers, "de", "0.3.0")

    def test_both_languages_have_the_same_shape(self, tmp_path):
        _, _, en, de = self._render(tmp_path)
        assert len(en.splitlines()) == len(de.splitlines())
        assert en.count("\n## ") == de.count("\n## ")
        assert "| REQ-GATE-001 | No path leaves without a gate. | EU AI Act Art. 14 | ADR-004, `contexts/orchestration/graph.py` | `tests/test_a.py::test_the_gate_holds` |" in en
        assert "| REQ-GATE-002 | Nur ein frisches Token zählt. | 21 CFR 11.200(a)(1) | ADR-050, `api/deps.py` | *geplant (CHY-280)* |" in de
        assert "Version 0.3.0: 1 active, 1 planned, 0 withdrawn." in en

    def test_a_committed_file_that_lags_is_named(self, tmp_path):
        source, markers, en, de = self._render(tmp_path)
        (tmp_path / "REQUIREMENTS.md").write_text(en, encoding="utf-8")
        (tmp_path / "REQUIREMENTS.de.md").write_text(de + "\nhand-written line\n", encoding="utf-8")
        problems = req.generated_problems(source, markers, "0.3.0", tmp_path / "REQUIREMENTS.md",
                                          tmp_path / "REQUIREMENTS.de.md")
        assert problems == [("REQUIREMENTS.de.md is not what requirements/ yields — run "
                             "`python scripts/requirements.py --write` and commit the result")]

    def test_matching_files_pass(self, tmp_path):
        source, markers, en, de = self._render(tmp_path)
        (tmp_path / "REQUIREMENTS.md").write_text(en, encoding="utf-8")
        (tmp_path / "REQUIREMENTS.de.md").write_text(de, encoding="utf-8")
        assert req.generated_problems(source, markers, "0.3.0", tmp_path / "REQUIREMENTS.md",
                                      tmp_path / "REQUIREMENTS.de.md") == []

    def test_withdrawn_keeps_its_trace_in_a_section_of_its_own(self, tmp_path):
        withdrawn = _edit(GATE_YAML, "status: planned", "status: withdrawn\n    withdrawn_reason: moved to REQ-ROLE-009")
        _, _, en, de = self._render(tmp_path, withdrawn)
        assert "## Withdrawn\n" in en and "| REQ-GATE-002 | A fresh token is required. | moved to REQ-ROLE-009 |" in en
        assert "## Zurückgezogen\n" in de
        assert "*planned" not in en

    def test_operator_duties_say_so(self, tmp_path):
        operator = _edit(GATE_YAML, "verification: test\n    text:\n      en: No path",
                         "verification: operator\n    text:\n      en: No path")
        _, _, en, de = self._render(tmp_path, operator)
        assert "| *The operator* |" in en and "| *Der Betreiber* |" in de

    def test_an_internal_module_says_so_and_a_public_one_does_not(self, tmp_path):
        """CHY-360: the reader of the public repository is told the file is not
        there, in both languages; the mark comes from the list, not the tree."""
        internal = _edit(GATE_YAML, "design: [ADR-004, module contexts/orchestration/graph.py]",
                         "design: [ADR-004, module renovate.json]")
        _, _, en, de = self._render(tmp_path, internal)
        assert "| ADR-004, `renovate.json` *(internal, not in the public repository)* |" in en
        assert "| ADR-004, `renovate.json` *(intern, nicht im öffentlichen Repository)* |" in de
        assert "| ADR-050, `api/deps.py` |" in en

    def test_a_pipe_in_a_text_does_not_break_the_table(self, tmp_path):
        piped = _edit(GATE_YAML, "en: No path leaves without a gate.", "en: Either a | or nothing.")
        _, _, en, _ = self._render(tmp_path, piped)
        assert r"Either a \| or nothing." in en


# ── P8: the floor ─────────────────────────────────────────────────────────────

class TestFloor:
    def test_nothing_found_is_three_problems(self):
        problems = req.floor_problems(req.Source(), [])
        assert len(problems) == 3
        assert all("a parser that finds nothing" in p for p in problems)

    def test_the_floor_itself_passes(self, tmp_path):
        files = {f"{name}.yaml": GATE_YAML.replace("REQ-GATE", f"REQ-{name.upper()}")
                 for name in ("gate", "audit", "role", "ret", "pii")}
        source = _source(tmp_path, files)
        assert source.problems == []
        marker = req.Marker("tests/test_x.py::test_y", ("REQ-GATE-001",), True, 1)
        assert req.floor_problems(source, [marker] * req.MIN_MARKERS) == []
        assert req.floor_problems(source, [marker] * (req.MIN_MARKERS - 1)) != []
