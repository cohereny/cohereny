"""Every service function that writes is audited, or says why not (CHY-285).

The audit log is complete only if nothing changes state without an entry. The
GxP review of 10.11.2026 found five writers without one — the graph of a draft
workflow, the end of a run, every direct call, the old value of a role set from
the command line — all of them added since the log existed, none of them
noticed. A review notices such a gap once; this test notices it every time.

How a writer is found, by syntax tree and never by grep (CONVENTIONS.md §10):

  - A store function writes if one of its string constants holds INSERT,
    UPDATE, DELETE or TRUNCATE, or calls a `cc_*` function (the SQL functions of
    012/013/016 write inside the database). SQL comments are cut first.
  - A service function writes if it, or a private helper of its module it
    calls, calls such a store function or holds such SQL itself (the kernel
    modules hold their SQL inline).
  - It is audited if the same closure calls `write_audit`, or a store function
    whose SQL writes `audit_log` or calls `cc_supersede_block`, which writes
    its entry itself (016).

Only public `async def` functions are judged: a private helper is judged as
part of every public function that reaches it, and a function without a
connection cannot write.

A writer that is not audited must be in EXEMPT with a reason. An EXEMPT entry
that is no longer a writer, or is audited now, fails too: a list that is not
checked against the code is a second place to keep in step (CONVENTIONS.md §3).
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: The modules that change state, each with the store that holds its SQL.
MODULES: dict[str, str | None] = {
    "contexts/orchestration/service.py": "contexts/orchestration/store.py",
    "contexts/repository/service.py": "contexts/repository/store.py",
    "contexts/pilots/service.py": "contexts/pilots/store.py",
    "contexts/learning/service.py": "contexts/learning/store.py",
    "kernel/identity.py": None,
    "kernel/scopes.py": None,
    "kernel/gxp_mode.py": None,
    "kernel/review_areas.py": None,
    "kernel/retention.py": None,
}

#: Writers without an entry of their own, and why that is right.
EXEMPT: dict[str, str] = {
    "contexts/orchestration/service.py::purge_runs":
        "one of the four steps of a purge; the purge is one transaction composed in "
        "cli/retention.py and audited once there by kernel.retention.record_purge, with the "
        "ids this step returns (CHY-285)",
    "contexts/orchestration/service.py::purge_direct_samples":
        "as purge_runs: a step of the purge, audited once by record_purge",
    "contexts/pilots/service.py::purge_runs":
        "as orchestration.purge_runs: a step of the purge, audited once by record_purge",
    "contexts/learning/service.py::purge_feedback":
        "as orchestration.purge_runs: a step of the purge, audited once by record_purge",
    "contexts/orchestration/service.py::draw_direct_call":
        "keeps a drawn direct call for review; the call is audited in api/v1/complete.py as "
        "direct_call.answered, with the sample id (CHY-285). An entry here would be the same "
        "call twice",
}

_WRITES = re.compile(r"\b(INSERT|UPDATE|DELETE|TRUNCATE)\b|\bcc_\w+\s*\(", re.IGNORECASE)
_AUDITS = re.compile(r"\baudit_log\b|\bcc_supersede_block\s*\(", re.IGNORECASE)


def _functions(path: Path) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _statements(fn) -> list[ast.stmt]:
    """The body without its docstring — by position, not by value (§10)."""
    body = fn.body
    if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        return body[1:]
    return body


def _sql(fn) -> str:
    """Every string constant of the function, SQL comments cut off."""
    text = "\n".join(node.value for stmt in _statements(fn) for node in ast.walk(stmt)
                     if isinstance(node, ast.Constant) and isinstance(node.value, str))
    return "\n".join(line.split("--", 1)[0] for line in text.splitlines())


def _calls(fn) -> tuple[set[str], set[str]]:
    """Names called directly, and names called as `store.<name>`."""
    local, store = set(), set()
    for stmt in _statements(fn):
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Call):
                continue
            callee = node.func
            if isinstance(callee, ast.Name):
                local.add(callee.id)
            elif (isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name)
                  and callee.value.id == "store"):
                store.add(callee.attr)
    return local, store


def _closure(functions, name: str) -> set[str]:
    """`name` and every function of its module it reaches."""
    seen: set[str] = set()
    todo = [name]
    while todo:
        current = todo.pop()
        if current in seen or current not in functions:
            continue
        seen.add(current)
        todo.extend(_calls(functions[current])[0])
    return seen


def _judge(service: Path, store: Path | None) -> dict[str, bool]:
    """Public async functions that write, each with whether they are audited."""
    functions = _functions(service)
    store_functions = _functions(store) if store else {}
    store_writes = {name for name in store_functions
                    if any(_WRITES.search(_sql(store_functions[c]))
                           for c in _closure(store_functions, name))}
    store_audits = {name for name in store_functions
                    if any(_AUDITS.search(_sql(store_functions[c]))
                           for c in _closure(store_functions, name))}

    verdict: dict[str, bool] = {}
    for name, fn in functions.items():
        if name.startswith("_") or not isinstance(fn, ast.AsyncFunctionDef):
            continue
        closure = _closure(functions, name)
        stores: set[str] = set()
        for member in closure:
            stores |= _calls(functions[member])[1]
        writes = bool(stores & store_writes) or any(
            _WRITES.search(_sql(functions[c])) for c in closure)
        if not writes:
            continue
        audits = bool(stores & store_audits) or any(
            "write_audit" in _calls(functions[c])[0] or _AUDITS.search(_sql(functions[c]))
            for c in closure)
        verdict[name] = audits
    return verdict


def _all_writers() -> dict[str, bool]:
    writers: dict[str, bool] = {}
    for service, store in MODULES.items():
        for name, audited in _judge(ROOT / service, ROOT / store if store else None).items():
            writers[f"{service}::{name}"] = audited
    return writers


def test_the_analysis_finds_writers():
    """Counter-probe: a parser that finds nothing makes every claim below empty."""
    writers = _all_writers()
    assert len(writers) >= 30, sorted(writers)
    assert len(MODULES) == len({ROOT / m for m in MODULES}) and all(
        (ROOT / m).is_file() for m in MODULES), "a module moved"


def test_the_analysis_sees_through_a_helper():
    """create_workflow writes through store.insert_workflow → _insert_workflow,
    two hops the analysis has to follow, or it would judge the function a
    reader. Shown on the orchestration context."""
    verdict = _judge(ROOT / "contexts/orchestration/service.py",
                     ROOT / "contexts/orchestration/store.py")
    assert "create_workflow" in verdict
    assert "get_workflow" not in verdict, "a reader is not judged"


@pytest.mark.parametrize("writer", sorted(_all_writers()))
def test_every_writer_is_audited_or_exempt_with_a_reason(writer):
    audited = _all_writers()[writer]
    if audited:
        assert writer not in EXEMPT, f"{writer} is audited now — take it out of EXEMPT"
    else:
        assert writer in EXEMPT, (
            f"{writer} changes state and writes no audit entry. Add write_audit in its "
            f"transaction, or name it in EXEMPT with the reason (CHY-285)")
        assert len(EXEMPT[writer]) > 20, "a reason, not a word"


def test_no_exempt_entry_is_stale():
    """A name that is no longer a writer would stay in the list for good."""
    stale = sorted(set(EXEMPT) - set(_all_writers()))
    assert not stale, stale


#: Modules of kernel/ and contexts/ that hold writing SQL and are not judged above.
NOT_JUDGED: dict[str, str] = {
    "kernel/audit.py":
        "writes the audit log itself; every writer above calls it, and judging it would ask "
        "an entry to audit its own insert",
}


def _module_writes(path: Path) -> bool:
    """Whether any function of the module holds writing SQL, docstrings left out."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return any(_WRITES.search(_sql(fn)) for fn in ast.walk(tree)
               if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)))


def test_every_module_that_writes_is_judged():
    """MODULES is a list, and a list nobody checks against the code is a second
    place to keep in step (CONVENTIONS.md §3). On 16.11.2026 it was one: CHY-279
    brought kernel/gxp_mode.py while this file was built beside it, and the merge
    left its three writers unjudged — green because unseen, not because audited.

    Zones 2 and 3 hold every service (ADR-030), so they are searched. Outside them,
    writing SQL lives in the LangGraph pilots and in scripts/, neither of them a
    service; what else matches there are log texts ("update failed")."""
    judged = set(MODULES) | {store for store in MODULES.values() if store}
    unjudged = sorted(
        rel for path in [*ROOT.glob("kernel/**/*.py"), *ROOT.glob("contexts/**/*.py")]
        if (rel := path.relative_to(ROOT).as_posix()) not in judged
        and rel not in NOT_JUDGED and _module_writes(path))
    assert not unjudged, (
        f"{unjudged} hold writing SQL, and the analysis above does not read them. Add each "
        f"to MODULES (a service, with its store if it has one), or to NOT_JUDGED with the "
        f"reason (CHY-285)")
    stale = sorted(rel for rel in NOT_JUDGED
                   if rel in judged or not _module_writes(ROOT / rel))
    assert not stale, f"{stale} no longer belong in NOT_JUDGED"
    assert all(len(reason) > 20 for reason in NOT_JUDGED.values()), "a reason, not a word"
