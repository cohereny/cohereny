#!/usr/bin/env python3
"""
scripts/requirements.py

The requirements of the GxP-critical functions, traced to design and test (CHY-294).

One source, `requirements/*.yaml`: a file per function, a record per requirement,
both languages in the same record. From it this script writes REQUIREMENTS.md and
REQUIREMENTS.de.md — the two are committed, and --check regenerates them and demands
that the committed files are byte for byte what the source yields. Two generated
files cannot drift apart the way two hand-written ones do (compare scripts/changelog.py,
whose --check can only count sections and entries).

A requirement does not list its tests. The tests point at the requirement with
`@pytest.mark.req("REQ-GATE-001")`, next to the test and in the same commit — a
renamed test takes its marker along, where a name written into a document breaks.
The marker is read from the syntax tree, never by collecting the suite: no database,
no imports, well under a second. Exactly three forms are recognised, a decorator on
a function, a decorator on a class, and `pytestmark` at module level; an id in a
docstring or a marker built at run time does not count, and the tests of this script
show that it does not.

--check holds the source and the tests to eight rules (P1 to P8, CONVENTIONS §9):

  P1  schema, unique ids, `REQ-<PREFIX>-NNN` with the file name as prefix, both texts
  P2  every active requirement verified by test carries at least one marker
  P3  every marked id exists and is active — not planned, not withdrawn
  P4  every marker sits on something pytest collects, not on a helper
  P5  every design entry has a known form; for active requirements, migrations and
      modules exist (modules by `git ls-files`); ADRs only with --arc42, because the
      arc42 document lives in another repository: locally and on the `publish` branch,
      where docs/cohereny-arc42.md is part of the snapshot. A module that stays in
      GitLab (INTERNAL in scripts/public_snapshot.py) may be absent from the public
      export only — the generated files say it is internal (CHY-360)
  P6  REQUIREMENTS.md and REQUIREMENTS.de.md are what --write produces
  P7  `inspection` has `evidence`, `planned` has `tickets`, `withdrawn` has
      `withdrawn_reason`
  P8  a floor on what was found — files, requirements, markers. A parser that finds
      nothing makes P2 to P5 true of an empty set

tests/test_requirements.py runs the same functions in the `test` job, against this
repository and against fixtures that show each rule firing and staying quiet on its
near-miss. Only tracked test files are scanned, the ruler of every other count here
(CONVENTIONS §12): a marker in a file git does not know is not evidence yet.

Usage:
    python scripts/requirements.py --check [--arc42 PATH]
    python scripts/requirements.py --write

The customer's traceability CSV and the per-release report with test results come
with CHY-293 (part 2 of CHY-294) and are not options yet.
"""
from __future__ import annotations

import argparse
import ast
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# Next to this file: the list of paths that stay in GitLab (CHY-360). Standard
# library only, so the publish branch's job still needs nothing but pyyaml.
import public_snapshot

ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIR = ROOT / "requirements"
TESTS_DIR = ROOT / "tests"
MIGRATIONS_DIR = ROOT / "migrations"
EN_FILE = ROOT / "REQUIREMENTS.md"
DE_FILE = ROOT / "REQUIREMENTS.de.md"

#: The marker name registered in pyproject.toml.
MARKER = "req"

STATUSES = ("active", "planned", "withdrawn")
CRITICALITIES = ("critical", "supporting")
VERIFICATIONS = ("test", "inspection", "operator")
#: The seven protection goals of the Standard-Datenschutzmodell; `sdm_goal` decides
#: whether a requirement also appears in DATA-PROTECTION.md §4 (part 4 of CHY-294).
SDM_GOALS = ("data_minimisation", "availability", "integrity", "confidentiality",
             "unlinkability", "transparency", "intervenability")

#: Every key a record may carry. An unknown key is an error, not ignored: `ticket:`
#: for `tickets:` would otherwise be a planned requirement without a ticket that P7
#: never sees.
RECORD_KEYS = frozenset({
    "id", "status", "criticality", "verification", "text", "regulation", "catalog",
    "design", "tickets", "sdm_goal", "since", "evidence", "withdrawn_reason",
})
REQUIRED_KEYS = ("id", "status", "criticality", "verification", "text", "regulation", "design")

_ID = re.compile(r"^REQ-(?P<prefix>[A-Z]+)-(?P<number>\d{3})$")
_CATALOG = re.compile(r"^(EU|US|IND)-\d{3}$")
_TICKET = re.compile(r"^[A-Z]+-\d+$")
_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_ADR = re.compile(r"^ADR-(\d{3})$")
_MIGRATION = re.compile(r"^migration (\d{3})$")
_MODULE = re.compile(r"^module (?P<path>[\w][\w./-]*)$")

#: P8. Raised with the initial stock (part 4 of CHY-294, ≈ 100 requirements and
#: ≈ 100 markers); until then the stock is the 14 requirements of the draft, five of
#: them active with 13 markers. The floor is not the stock: it is the number below
#: which "nothing found" is the likelier explanation than "nothing there". Lowering
#: it is a change to this file, visible in a diff.
MIN_FILES = 2
MIN_REQUIREMENTS = 10
MIN_MARKERS = 10


# ── the source ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Requirement:
    """One record of requirements/<function>.yaml, already validated."""

    id: str
    status: str
    criticality: str
    verification: str
    text_en: str
    text_de: str
    regulation: str
    design: tuple[str, ...]
    catalog: tuple[str, ...] = ()
    tickets: tuple[str, ...] = ()
    sdm_goal: str | None = None
    since: str | None = None
    evidence: str | None = None
    withdrawn_reason: str | None = None


@dataclass(frozen=True)
class Function:
    """One file: its prefix (the file name), its name in both languages, its records."""

    prefix: str
    name_en: str
    name_de: str
    requirements: tuple[Requirement, ...]
    path: Path


@dataclass
class Source:
    """Everything requirements/ holds, plus what was wrong with it (P1, P7)."""

    functions: list[Function] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def requirements(self) -> list[Requirement]:
        return [r for f in self.functions for r in f.requirements]

    def by_id(self) -> dict[str, Requirement]:
        return {r.id: r for r in self.requirements}


def _non_empty_string(value: object) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _string_list(value: object) -> list[str] | None:
    """A list of non-empty strings, or None when it is anything else."""
    if isinstance(value, list) and all(_non_empty_string(v) for v in value):
        return list(value)
    return None


def _record_problems(raw: object, prefix: str, where: str) -> list[str]:
    """P1 and P7 for one record. Every finding names the file and the id."""
    if not isinstance(raw, dict):
        return [f"{where}: a requirement must be a mapping, got {type(raw).__name__}"]
    rid = raw.get("id")
    label = f"{where} {rid}" if _non_empty_string(rid) else where
    found = [f"{label}: `{key}` is required" for key in REQUIRED_KEYS if key not in raw]
    unknown = sorted(set(raw) - RECORD_KEYS)
    if unknown:
        found.append(f"{label}: unknown keys {unknown}; allowed are {sorted(RECORD_KEYS)}")
    found += _id_problems(raw, prefix, label)
    found += _scalar_problems(raw, label)
    found += _list_problems(raw, label)
    found += _status_problems(raw, label)
    return found


def _id_problems(raw: dict, prefix: str, label: str) -> list[str]:
    if "id" not in raw:
        return []
    rid = raw["id"]
    match = _ID.match(rid) if isinstance(rid, str) else None
    if match is None:
        return [f"{label}: id {rid!r} must look like REQ-{prefix}-001"]
    if match["prefix"] != prefix:
        return [f"{label}: prefix {match['prefix']} is not the file name {prefix}"]
    return []


def _scalar_problems(raw: dict, label: str) -> list[str]:
    """The enumerations, the two texts and the single strings."""
    found: list[str] = []
    for key, allowed in (("status", STATUSES), ("criticality", CRITICALITIES),
                         ("verification", VERIFICATIONS), ("sdm_goal", SDM_GOALS)):
        if key in raw and raw[key] not in allowed:
            found.append(f"{label}: {key} {raw[key]!r} must be one of {list(allowed)}")
    text = raw.get("text")
    if "text" in raw and (not isinstance(text, dict) or set(text) != {"en", "de"}):
        found.append(f"{label}: text needs exactly the keys en and de")
    elif "text" in raw:
        found.extend(f"{label}: text.{lang} is empty" for lang in ("en", "de")
                     if not _non_empty_string(text[lang]))
    found.extend(f"{label}: {key} is empty" for key in ("regulation", "evidence", "withdrawn_reason")
                 if key in raw and not _non_empty_string(raw[key]))
    if "since" in raw and not (isinstance(raw["since"], str) and _VERSION.match(raw["since"])):
        found.append(f"{label}: since must be a version such as 0.3.0 (quote it in YAML)")
    return found


def _list_problems(raw: dict, label: str) -> list[str]:
    """design, catalog and tickets: lists of strings with a form each."""
    found: list[str] = []
    if "design" in raw:
        design = _string_list(raw["design"])
        if not design:
            found.append(f"{label}: design must be a non-empty list of strings")
        else:
            found.extend(
                f"{label}: design entry {entry!r} has no known form — use `ADR-NNN`, "
                f"`migration NNN` or `module <path>`; a ticket says when something was "
                f"decided, not where it lives"
                for entry in design if design_kind(entry) is None)
    for key, pattern, example in (("catalog", _CATALOG, "EU-030"), ("tickets", _TICKET, "CHY-294")):
        if key not in raw:
            continue
        values = _string_list(raw[key])
        if values is None:
            found.append(f"{label}: {key} must be a list of strings")
        else:
            found.extend(f"{label}: {key} entry {v!r} must look like {example}"
                         for v in values if not pattern.match(v))
    return found


def _status_problems(raw: dict, label: str) -> list[str]:
    """P7: what each status and verification kind must bring along."""
    found: list[str] = []
    status, verification = raw.get("status"), raw.get("verification")
    if status == "planned" and not _string_list(raw.get("tickets")):
        found.append(f"{label}: planned needs `tickets` — where it will be built")
    if status == "withdrawn" and not _non_empty_string(raw.get("withdrawn_reason")):
        found.append(f"{label}: withdrawn needs `withdrawn_reason` — the customer may carry the id")
    if verification == "inspection" and not _non_empty_string(raw.get("evidence")):
        found.append(f"{label}: verification inspection needs `evidence` with where to look")
    return found


def _to_requirement(raw: dict) -> Requirement:
    return Requirement(
        id=raw["id"], status=raw["status"], criticality=raw["criticality"],
        verification=raw["verification"], text_en=raw["text"]["en"].strip(),
        text_de=raw["text"]["de"].strip(), regulation=raw["regulation"].strip(),
        design=tuple(raw["design"]), catalog=tuple(raw.get("catalog") or ()),
        tickets=tuple(raw.get("tickets") or ()), sdm_goal=raw.get("sdm_goal"),
        since=raw.get("since"), evidence=raw.get("evidence"),
        withdrawn_reason=raw.get("withdrawn_reason"),
    )


def load_file(path: Path) -> tuple[Function | None, list[str]]:
    """One requirements file: the function it describes, or why it could not be read.

    Only records without a finding become Requirements; a file with a finding yields
    no function, so a broken record cannot leak into the generated matrix.
    """
    prefix = path.stem.upper()
    where = path.name
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return None, [f"{where}: not valid YAML: {exc}"]
    if not isinstance(data, dict) or set(data) != {"function", "requirements"}:
        return None, [f"{where}: top level needs exactly the keys function and requirements"]
    problems: list[str] = []
    name = data["function"]
    if not isinstance(name, dict) or set(name) != {"en", "de"} \
            or not all(_non_empty_string(name[k]) for k in ("en", "de")):
        problems.append(f"{where}: function needs non-empty en and de")
    records = data["requirements"]
    if not isinstance(records, list) or not records:
        return None, [*problems, f"{where}: requirements must be a non-empty list"]
    for raw in records:
        problems.extend(_record_problems(raw, prefix, where))
    if problems:
        return None, problems
    return Function(prefix, name["en"].strip(), name["de"].strip(),
                    tuple(_to_requirement(r) for r in records), path), []


def load(source_dir: Path = SOURCE_DIR) -> Source:
    """All of requirements/, files in name order so the output is the same everywhere."""
    source = Source()
    paths = sorted(source_dir.glob("*.yaml")) if source_dir.is_dir() else []
    for path in paths:
        if not re.fullmatch(r"[a-z]+", path.stem):
            source.problems.append(f"{path.name}: file name must be lower-case letters — it is the id prefix")
            continue
        function, problems = load_file(path)
        source.problems.extend(problems)
        if function is not None:
            source.functions.append(function)
    seen: dict[str, str] = {}
    for function in source.functions:
        for r in function.requirements:
            if r.id in seen:
                source.problems.append(f"{r.id} appears twice: {seen[r.id]} and {function.path.name}")
            seen[r.id] = function.path.name
    return source


# ── the design ────────────────────────────────────────────────────────────────

def design_kind(entry: str) -> str | None:
    """'adr', 'migration' or 'module' — or None for a form the check does not know."""
    if _ADR.match(entry):
        return "adr"
    if _MIGRATION.match(entry):
        return "migration"
    if _MODULE.match(entry):
        return "module"
    return None


def adr_headings(arc42_text: str) -> set[str]:
    """The ADR numbers the arc42 document heads a section with (`### ADR-050: …`)."""
    return set(re.findall(r"^### (ADR-\d{3}):", arc42_text, flags=re.MULTILINE))


def _module_present(path: str, tracked: set[str], exported: bool) -> bool:
    """A design module is there: a tracked file, a directory holding tracked
    files, or — in the public export only — a path that stays in GitLab (CHY-360)."""
    if path in tracked or any(t.startswith(path.rstrip("/") + "/") for t in tracked):
        return True
    return exported and public_snapshot.is_internal(path)


def design_problems(source: Source, tracked: set[str], migrations_dir: Path = MIGRATIONS_DIR,
                    adrs: set[str] | None = None) -> list[str]:
    """P5: every design entry of an active requirement exists, and every ADR any
    requirement cites.

    A module or migration of a `planned` requirement names where something will
    live, of a `withdrawn` one where it lived; only `active` claims that it is
    there now. An ADR is different: it is a decision, and a decision a
    requirement rests on exists before the code does — a cited ADR that the
    arc42 document does not have is a wrong citation whatever the status
    (decided by Thomas, 12.11.2026). `adrs` is None when no arc42 document was
    given, and ADRs are then not checked — the publish branch and the local
    snapshot routine pass --arc42.

    A module that stays in GitLab (`public_snapshot.is_internal`) is left out of
    the public export on purpose, and the publish branch runs this check on that
    export. There, and only there, its absence is no problem
    (`public_snapshot.is_export`); in the internal repository a missing internal
    module is named like any other (CHY-360).
    """
    exported = public_snapshot.is_export(tracked)
    found: list[str] = []
    for r in source.requirements:
        for entry in r.design:
            kind = design_kind(entry)
            if kind == "adr":
                if adrs is not None and entry not in adrs:
                    found.append(f"{r.id}: design `{entry}` — no heading `### {entry}:` in the arc42 document")
                continue
            if r.status != "active":
                continue
            if kind == "migration":
                number = _MIGRATION.match(entry).group(1)
                files = sorted(migrations_dir.glob(f"{number}_*.sql"))
                if len(files) != 1:
                    found.append(f"{r.id}: design `{entry}` — expected exactly one "
                                 f"migrations/{number}_*.sql, found {len(files)}")
            elif kind == "module" and not _module_present(path := _MODULE.match(entry)["path"], tracked,
                                                          exported):
                found.append(f"{r.id}: design `{entry}` — {path} is not a tracked file or "
                             f"directory (renamed? then rename it here too)")
    return found


# ── the tests ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Marker:
    """One `@pytest.mark.req(...)` and where it sits.

    `node` is the pytest node id of the function or class, or the file for a
    module-level `pytestmark`. `collected` says whether pytest would run what the
    marker sits on (P4); `ids` are the requirement ids it names.
    """

    node: str
    ids: tuple[str, ...]
    collected: bool
    line: int


def _req_call(node: ast.AST) -> ast.Call | None:
    """The call if `node` is `pytest.mark.req(...)`, else None."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == MARKER and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "mark" and isinstance(node.func.value.value, ast.Name)
            and node.func.value.value.id == "pytest"):
        return node
    return None


def _ids_of(call: ast.Call, where: str, problems: list[str]) -> tuple[str, ...]:
    ids: list[str] = []
    for arg in call.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            ids.append(arg.value)
        else:
            problems.append(f"{where}:{call.lineno}: req marker arguments must be string "
                            f"literals — the scanner reads the file, not the running suite")
    if not ids and not call.keywords and not call.args:
        problems.append(f"{where}:{call.lineno}: req marker names no requirement")
    if call.keywords:
        problems.append(f"{where}:{call.lineno}: req marker takes ids only, no keywords")
    return tuple(ids)


def _is_test_module(rel: str) -> bool:
    return Path(rel).name.startswith("test_") and rel.endswith(".py")


_Definition = ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef


@dataclass
class _FileScan:
    """The markers of one file as they are found, with the node id built the way
    pytest builds it: `tests/<file>.py::<Class>::<function>`."""

    rel: str
    markers: list[Marker] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def add(self, call: ast.Call, node_id: str, collected: bool) -> None:
        self.markers.append(Marker(node_id, _ids_of(call, self.rel, self.problems), collected, call.lineno))

    def module_marks(self, body: list[ast.stmt], collected: bool) -> None:
        """`pytestmark = pytest.mark.req(...)` or a list of markers, at module level."""
        for stmt in body:
            if not (isinstance(stmt, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "pytestmark" for t in stmt.targets)):
                continue
            values = stmt.value.elts if isinstance(stmt.value, (ast.List, ast.Tuple)) else [stmt.value]
            for call in filter(None, map(_req_call, values)):
                self.add(call, self.rel, collected)

    def definitions(self, body: list[ast.stmt], prefix: str, parent_collected: bool) -> None:
        """Decorated classes and functions, nested the way pytest nests them: a
        Test* class inside a Test* class is collected, anything inside a function
        is not."""
        for stmt in body:
            if not isinstance(stmt, _Definition):
                continue
            is_class = isinstance(stmt, ast.ClassDef)
            collected = parent_collected and stmt.name.startswith("Test" if is_class else "test")
            node_id = f"{prefix}::{stmt.name}"
            for call in filter(None, map(_req_call, stmt.decorator_list)):
                self.add(call, node_id, collected)
            self.definitions(stmt.body, node_id, collected and is_class)


def scan_file(path: Path, rel: str) -> tuple[list[Marker], list[str]]:
    """The req markers of one file, in the three forms, and what could not be read."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError as exc:
        return [], [f"{rel}: cannot be parsed: {exc.msg} (line {exc.lineno})"]
    found = _FileScan(rel)
    collected = _is_test_module(rel)
    found.module_marks(tree.body, collected)
    found.definitions(tree.body, rel, collected)
    return found.markers, found.problems


def scan(files: Iterable[tuple[Path, str]]) -> tuple[list[Marker], list[str]]:
    """Every req marker in the given (path, repository-relative name) pairs."""
    markers: list[Marker] = []
    problems: list[str] = []
    for path, rel in files:
        found, bad = scan_file(path, rel)
        markers.extend(found)
        problems.extend(bad)
    return markers, problems


def _git() -> str:
    git = shutil.which("git")
    if git is None:
        sys.exit("git is required: tests and modules count when `git ls-files` knows them, "
                 "so the result is the same on every machine (CONVENTIONS §12)")
    return git


def tracked_files(root: Path = ROOT) -> set[str]:
    """Every file git tracks, repository-relative."""
    out = subprocess.run([_git(), "ls-files"], cwd=root, capture_output=True, text=True, check=True)
    return {line for line in out.stdout.splitlines() if line}


def tracked_test_files(tracked: set[str], root: Path = ROOT) -> list[tuple[Path, str]]:
    return [(root / rel, rel) for rel in sorted(tracked)
            if rel.startswith("tests/") and rel.endswith(".py")]


# ── both directions ───────────────────────────────────────────────────────────

def trace_problems(source: Source, markers: list[Marker]) -> list[str]:
    """P2, P3 and P4: the requirements against the markers and back."""
    found: list[str] = []
    by_id = source.by_id()
    marked: dict[str, list[Marker]] = {}
    for m in markers:
        if not m.collected:
            found.append(
                f"{m.node}:{m.line}: @pytest.mark.req sits on something pytest does not "
                f"collect — move it to the test_* function, Test* class or test module "
                f"that fails without the requirement")
        for rid in m.ids:
            marked.setdefault(rid, []).append(m)

    for r in source.requirements:
        if r.status == "active" and r.verification == "test" and r.id not in marked:
            found.append(
                f'{r.id} is active and verified by test, but no tracked test carries '
                f'@pytest.mark.req("{r.id}") — mark the test that fails without it '
                f'(git add a new test file first), or set status planned with its ticket')
    for rid, sites in sorted(marked.items()):
        where = ", ".join(sorted(f"{m.node}:{m.line}" for m in sites))
        r = by_id.get(rid)
        if r is None:
            found.append(f"{rid} is marked at {where} but exists in no requirements/*.yaml — "
                         f"add the requirement, or fix the id in the marker")
        elif r.status == "planned":
            found.append(f"{rid} is planned, but {where} carries its marker — set it active "
                         f"(its design must exist), or remove the marker until the ticket lands")
        elif r.status == "withdrawn":
            found.append(f"{rid} is withdrawn, but {where} still carries its marker — remove the "
                         f"marker; a withdrawn requirement is evidence of nothing")
    return found


def floor_problems(source: Source, markers: list[Marker]) -> list[str]:
    """P8: enough found that an empty result would have been noticed."""
    found: list[str] = []
    counts = ((len(source.functions), MIN_FILES, "requirements files"),
              (len(source.requirements), MIN_REQUIREMENTS, "requirements"),
              (len(markers), MIN_MARKERS, "req markers in tests/"))
    for n, floor, what in counts:
        if n < floor:
            found.append(f"only {n} {what} found, at least {floor} expected — a parser that "
                         f"finds nothing makes every other check true of nothing")
    return found


# ── the generated files ───────────────────────────────────────────────────────

_TEXT = {
    "en": {
        "title": "Requirements",
        "intro": ("What Cohereny must do in the functions that matter under GxP, each with "
                  "the regulation it answers, where it is designed and the tests that fail if "
                  "it is removed. The Regulation column names the rule a requirement answers; "
                  "it does not say that Cohereny is subject to every one of them — whether and "
                  "how they apply depends on how the operator uses it. "
                  "Generated from `requirements/` by `scripts/requirements.py`; "
                  "do not edit here. Auf Deutsch: [REQUIREMENTS.de.md](REQUIREMENTS.de.md)."),
        "stand": "Version {version}: {active} active, {planned} planned, {withdrawn} withdrawn.",
        "columns": ("ID", "Requirement", "Regulation", "Design", "Shown failing by"),
        "planned": "*planned ({tickets})*",
        "operator": "*The operator*",
        "inspection": "*Inspection:* {evidence}",
        "no_test": "*no test marked*",
        "internal": "*(internal, not in the public repository)*",
        "withdrawn": "Withdrawn",
        "withdrawn_columns": ("ID", "Requirement", "Reason"),
        "status": {"active": "active", "planned": "planned", "withdrawn": "withdrawn"},
    },
    "de": {
        "title": "Anforderungen",
        "intro": ("Was Cohereny in den Funktionen tut, auf die es unter GxP ankommt — je "  # codespell:ignore
                  "Anforderung die Norm, die sie beantwortet, wo sie entworfen ist und die "  # codespell:ignore
                  "Tests, die ohne sie fehlschlagen. Die Spalte Norm nennt die Vorschrift, "  # codespell:ignore
                  "auf die eine Anforderung antwortet; sie sagt nicht, dass Cohereny jeder "  # codespell:ignore
                  "dieser Vorschriften unterliegt — ob und wie sie greifen, hängt vom Einsatz "  # codespell:ignore
                  "beim Betreiber ab. Erzeugt aus `requirements/` durch "  # codespell:ignore
                  "`scripts/requirements.py`; hier nicht bearbeiten. In English: "
                  "[REQUIREMENTS.md](REQUIREMENTS.md)."),
        "stand": "Version {version}: {active} aktiv, {planned} geplant, {withdrawn} zurückgezogen.",
        "columns": ("ID", "Anforderung", "Norm", "Design", "Schlägt fehl ohne sie"),  # codespell:ignore
        "planned": "*geplant ({tickets})*",
        "operator": "*Der Betreiber*",
        "inspection": "*Prüfung von Hand:* {evidence}",
        "no_test": "*kein Test markiert*",
        "internal": "*(intern, nicht im öffentlichen Repository)*",
        "withdrawn": "Zurückgezogen",
        "withdrawn_columns": ("ID", "Anforderung", "Grund"),
        "status": {"active": "aktiv", "planned": "geplant", "withdrawn": "zurückgezogen"},
    },
}


def project_version(pyproject: Path = ROOT / "pyproject.toml") -> str:
    """The version in pyproject.toml, read here so the publish branch needs no package."""
    with pyproject.open("rb") as f:
        return tomllib.load(f)["project"]["version"]


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _design_cell(entries: tuple[str, ...], lang: str) -> str:
    """The design column. A module that stays in GitLab says so: the reader of
    the public repository would otherwise look for a file that is not there
    (CHY-360). The mark depends on the list alone, never on the tree, so the
    internal and the public check render the same bytes."""
    parts = []
    for entry in entries:
        if design_kind(entry) != "module":
            parts.append(entry)
            continue
        path = _MODULE.match(entry)["path"]
        mark = f" {_TEXT[lang]['internal']}" if public_snapshot.is_internal(path) else ""
        parts.append(f"`{path}`{mark}")
    return ", ".join(parts)


def _evidence_cell(r: Requirement, sites: list[Marker], lang: str) -> str:
    t = _TEXT[lang]
    if r.status == "planned":
        return t["planned"].format(tickets=", ".join(r.tickets))
    if r.verification == "operator":
        return t["operator"]
    if r.verification == "inspection":
        return t["inspection"].format(evidence=_cell(r.evidence or ""))
    if not sites:
        return t["no_test"]
    return ", ".join(f"`{node}`" for node in sorted({m.node for m in sites}))


def render(source: Source, markers: list[Marker], lang: str, version: str) -> str:
    """One language of the matrix. Both languages come from the same list, in the
    same order, so they have the same headings and the same number of rows."""
    t = _TEXT[lang]
    marked: dict[str, list[Marker]] = {}
    for m in markers:
        for rid in m.ids:
            marked.setdefault(rid, []).append(m)
    counts = {s: sum(1 for r in source.requirements if r.status == s) for s in STATUSES}

    lines = [f"# {t['title']}", "", t["intro"], "", t["stand"].format(version=version, **counts), ""]
    withdrawn: list[tuple[Function, Requirement]] = []
    for function in source.functions:
        rows = [r for r in function.requirements if r.status != "withdrawn"]
        withdrawn.extend((function, r) for r in function.requirements if r.status == "withdrawn")
        if not rows:
            continue
        lines += [f"## {function.name_en if lang == 'en' else function.name_de}", "",
                  "| " + " | ".join(t["columns"]) + " |", "|---|---|---|---|---|"]
        for r in rows:
            text = r.text_en if lang == "en" else r.text_de
            lines.append(f"| {r.id} | {_cell(text)} | {_cell(r.regulation)} | "
                         f"{_design_cell(r.design, lang)} | {_evidence_cell(r, marked.get(r.id, []), lang)} |")
        lines.append("")
    if withdrawn:
        lines += [f"## {t['withdrawn']}", "", "| " + " | ".join(t["withdrawn_columns"]) + " |", "|---|---|---|"]
        for _, r in withdrawn:
            text = r.text_en if lang == "en" else r.text_de
            lines.append(f"| {r.id} | {_cell(text)} | {_cell(r.withdrawn_reason or '')} |")
        lines.append("")
    return "\n".join(lines)


def generated_problems(source: Source, markers: list[Marker], version: str,
                       en_file: Path = EN_FILE, de_file: Path = DE_FILE) -> list[str]:
    """P6: the committed files are byte for byte what render yields."""
    found: list[str] = []
    for path, lang in ((en_file, "en"), (de_file, "de")):
        expected = render(source, markers, lang, version)
        actual = path.read_text(encoding="utf-8") if path.exists() else None
        if actual != expected:
            found.append(f"{path.name} is not what requirements/ yields — run "
                         f"`python scripts/requirements.py --write` and commit the result")
    return found


# ── check and write ───────────────────────────────────────────────────────────

def check(root: Path = ROOT, arc42: Path | None = None) -> list[str]:
    """P1 to P8 for this repository. Empty is good."""
    source = load(root / "requirements")
    if source.problems:
        # P2 to P6 against a half-read source would blame the wrong thing.
        return source.problems
    tracked = tracked_files(root)
    markers, problems = scan(tracked_test_files(tracked, root))
    adrs = adr_headings(arc42.read_text(encoding="utf-8")) if arc42 is not None else None
    problems += trace_problems(source, markers)
    problems += design_problems(source, tracked, root / "migrations", adrs)
    problems += generated_problems(source, markers, project_version(root / "pyproject.toml"),
                                   root / EN_FILE.name, root / DE_FILE.name)
    problems += floor_problems(source, markers)
    return problems


def write(root: Path = ROOT) -> list[str]:
    """Write both generated files. Refuses on a source problem: a matrix rendered
    from a broken source would commit the breakage in three places."""
    source = load(root / "requirements")
    if source.problems:
        return source.problems
    markers, problems = scan(tracked_test_files(tracked_files(root), root))
    if problems:
        return problems
    version = project_version(root / "pyproject.toml")
    for path, lang in ((root / EN_FILE.name, "en"), (root / DE_FILE.name, "de")):
        path.write_text(render(source, markers, lang, version), encoding="utf-8")
    return []


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Requirements, traced to design and test (CHY-294).")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="P1 to P8; exit 1 on any finding")
    mode.add_argument("--write", action="store_true", help="write REQUIREMENTS.md and REQUIREMENTS.de.md")
    ap.add_argument("--arc42", type=Path, metavar="PATH",
                    help="the arc42 document; with it, every ADR named in design must have a heading there")
    args = ap.parse_args(argv)

    problems = write() if args.write else check(arc42=args.arc42)
    for problem in problems:
        print(problem)
    if problems:
        print(f"\n{len(problems)} problem(s)")
        return 1
    if args.write:
        print(f"written: {EN_FILE.name}, {DE_FILE.name}")
    else:
        source = load()
        print(f"requirements: {len(source.requirements)} in {len(source.functions)} files — ok"
              + ("" if args.arc42 else " (ADRs not checked: no --arc42)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
