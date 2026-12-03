"""The event catalog of the audit log says what the log holds, and the code keeps to it (CHY-298).

kernel/audit_events.py is what the supplier documentation tells a customer the
audit trail records: per action, what it means, who acts, what it points at and
which fields it carries. Three ways it could stop being true, each held here:

  - an action without an entry, or an entry without an action: the constants
    of kernel/audit.py against EVENTS, both directions;
  - a call site writing a field, an actor or a target the catalog does not
    name: every `write_audit` call, read by syntax tree, and every SQL function
    of the migrations that inserts into audit_log;
  - a payload built where no syntax tree sees its keys (`**detail`): write_audit
    checks each entry against the catalog when it is written. The refusals are
    shown here one by one, each next to the entry that must pass.
"""
from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from contexts.orchestration import service as orchestration
from kernel import audit
from kernel.audit_events import (
    ANY_TARGET,
    CONNECTION_FIELDS,
    EVENTS,
    NODE_FIELDS,
    NO_TARGET,
    Actor,
    Event,
    UndeclaredAuditEntryError,
    check_entry,
)

ROOT = Path(__file__).resolve().parents[1]

_ACTIONS = {name: value for name, value in vars(audit).items() if name.startswith("ACTION_")}


# ── the catalog against the constants ─────────────────────────────────────────

class TestEveryActionHasItsEntry:
    def test_the_constants_are_found(self):
        """Counter-probe: an empty set would make the next two tests vacuous."""
        assert len(_ACTIONS) >= 50

    @pytest.mark.req("REQ-AUDIT-011")
    def test_every_constant_has_an_entry(self):
        missing = sorted(v for v in _ACTIONS.values() if v not in EVENTS)
        assert missing == [], f"declare in kernel/audit_events.py EVENTS: {missing}"

    @pytest.mark.req("REQ-AUDIT-011")
    def test_every_entry_has_a_constant(self):
        stale = sorted(set(EVENTS) - set(_ACTIONS.values()))
        assert stale == [], f"entries without an action in kernel/audit.py: {stale}"

    def test_a_field_is_either_always_there_or_sometimes(self):
        both = {a: sorted(set(e.fields) & set(e.optional)) for a, e in EVENTS.items()}
        assert {a: f for a, f in both.items() if f} == {}


class TestTheNodeFieldsAreTheContextsFields:
    """The kernel may not import the context (ADR-030), so the names stand twice."""

    def test_the_node_fields(self):
        assert NODE_FIELDS == orchestration._NODE_AUDIT_FIELDS

    def test_the_connection_fields(self):
        row = {"id": uuid4(), "label": None, "execution_mode": "sequential",
               "loop_limit": None, "condition": None}
        payload = orchestration.connection_audit_payload(
            row, source_node_ref="a", target_node_ref="b")
        assert tuple(payload) == CONNECTION_FIELDS


# ── every call site, read by syntax tree ──────────────────────────────────────

def _tracked_python() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout.split()
    return [ROOT / f for f in out if not f.startswith("tests/")]


def _call_sites() -> list[tuple[str, ast.Call]]:
    sites = []
    for path in _tracked_python():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                if name == "write_audit":
                    sites.append((f"{path.relative_to(ROOT)}:{node.lineno}", node))
    return sites


_SITES = _call_sites()


def _action(call: ast.Call) -> str | None:
    """The action a call names, if it names a constant; None for a variable."""
    value = next((k.value for k in call.keywords if k.arg == "action"), None)
    if isinstance(value, ast.Name) and value.id in _ACTIONS:
        return _ACTIONS[value.id]
    if isinstance(value, ast.Constant):
        return value.value
    return None


def _target_kind(call: ast.Call) -> str | None:
    """`target_ref("kind", …)` or f"kind:{…}" — the kind; None when built otherwise."""
    value = next((k.value for k in call.keywords if k.arg == "target"), None)
    if (isinstance(value, ast.Call) and getattr(value.func, "id", None) == "target_ref"
            and isinstance(value.args[0], ast.Constant)):
        return value.args[0].value
    if isinstance(value, ast.JoinedStr) and isinstance(value.values[0], ast.Constant):
        return value.values[0].value.split(":", 1)[0]
    return None


#: The call sites whose action is a variable, by function: the one place a
#: block changes status (`_move`, four actions) and the one place the engine
#: ends a run (`_run_ended`, two). Not read here; the check at write time and
#: the integration suite cover them. Held to the code by the test below.
_ACTION_IS_A_VARIABLE = {"contexts/repository/service.py": "_move",
                         "contexts/orchestration/service.py": "_run_ended"}

_JUDGED = [(site, call) for site, call in _SITES if _action(call) is not None]


def test_the_call_sites_are_found():
    """Counter-probe: the parser must see the calls, and see most of their actions."""
    assert len(_SITES) >= 50
    assert len(_JUDGED) >= 45


def test_only_the_known_call_sites_pass_their_action_as_a_variable():
    unjudged = sorted(site.split(":")[0] for site, call in _SITES if _action(call) is None)
    assert unjudged == sorted(_ACTION_IS_A_VARIABLE)
    for path, function in _ACTION_IS_A_VARIABLE.items():
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == function)
        assert any(isinstance(n, ast.Call) and getattr(n.func, "id", None) == "write_audit"
                   for n in ast.walk(fn)), f"{path}::{function} no longer writes"


@pytest.mark.req("REQ-AUDIT-011")
@pytest.mark.parametrize(("site", "call"), _JUDGED, ids=[s for s, _ in _JUDGED])
def test_every_call_site_writes_what_the_catalog_says(site, call):
    """The literal keys, the actor and the target of each call, against its entry.

    A spread (`**detail`) or a payload built beforehand is not read here; the
    check at write time covers it, and the integration suite drives those paths.
    """
    event = EVENTS[_action(call)]
    kw = {k.arg: k.value for k in call.keywords}
    payload = kw.get("payload")
    if isinstance(payload, ast.Dict):
        keys = {k.value for k in payload.keys if isinstance(k, ast.Constant)}
        assert keys <= set(event.fields) | set(event.optional), (
            f"{site}: {sorted(keys - set(event.fields) - set(event.optional))}")
        if None not in payload.keys:  # no spread: every field must be written here
            assert set(event.fields) <= keys, f"{site}: {sorted(set(event.fields) - keys)}"
    actor = kw.get("actor_id")
    names_none = isinstance(actor, ast.Constant) and actor.value is None
    if event.actor is Actor.ACCOUNT:
        assert actor is not None and not names_none, f"{site}: the catalog says an account acts"
    if event.actor is Actor.SYSTEM:
        assert names_none, f"{site}: the catalog says the system acts"
    target = kw.get("target")
    if target is None or (isinstance(target, ast.Constant) and target.value is None):
        assert NO_TARGET in event.targets, f"{site}: no target, and the catalog names one"
        return
    kind = _target_kind(call)
    if kind is None:
        # The target the person named (an export filtered to one object): only
        # where the catalog says any kind will do.
        assert ANY_TARGET in event.targets, f"{site}: the target kind is not readable"
        return
    assert kind in event.targets, f"{site}: {kind!r} not in {event.targets}"


# ── the SQL functions of the migrations ───────────────────────────────────────

_INSERT = re.compile(
    r"INSERT INTO audit_log\s*\([^)]*\)\s*VALUES\s*\((?P<values>.*?)\);", re.S | re.I)
_ACTION_LITERAL = re.compile(r"'([a-z_]+\.[a-z_]+)'")
_KEY = re.compile(r"'([a-z_]+)'\s*,")


def _sql_writes() -> list[tuple[str, str, set[str]]]:
    """(migration, action, payload keys) for each INSERT into audit_log in a migration."""
    found = []
    for path in sorted((ROOT / "migrations").glob("*.sql")):
        sql = "\n".join(line.split("--", 1)[0] for line in
                        path.read_text(encoding="utf-8").splitlines())
        for insert in _INSERT.finditer(sql):
            values = insert["values"]
            action = _ACTION_LITERAL.search(values)
            body = values[values.find("jsonb_build_object"):]
            found.append((path.name, action.group(1) if action else "?",
                          set(_KEY.findall(body))))
    return found


def test_the_sql_writes_are_found():
    """Counter-probe: 012, 013 and 016 each write `block.superseded`."""
    assert len(_sql_writes()) >= 3


@pytest.mark.req("REQ-AUDIT-011")
@pytest.mark.parametrize(("migration", "action", "keys"), _sql_writes(),
                         ids=[m for m, _, _ in _sql_writes()])
def test_every_sql_write_is_in_the_catalog(migration, action, keys):
    event = EVENTS.get(action)
    assert event is not None, f"{migration}: {action!r} has no entry"
    assert event.written_in_sql, f"{migration}: {action!r} is not marked as written in SQL"
    assert keys <= set(event.fields) | set(event.optional), (migration, sorted(keys))


def test_the_newest_sql_write_carries_every_field():
    """The newest definition is the one that runs; 012 wrote fewer fields."""
    migration, action, keys = _sql_writes()[-1]
    assert keys == set(EVENTS[action].fields), migration


def test_what_is_marked_as_sql_is_written_in_sql():
    marked = {a for a, e in EVENTS.items() if e.written_in_sql}
    assert marked == {a for _, a, _ in _sql_writes()}


# ── the check at write time ───────────────────────────────────────────────────

_ACTOR = uuid4()
_VALID = {"action": "block.edited", "actor_id": _ACTOR, "target": f"block:{uuid4()}",
          "payload": {"version": 2, "fields": ["content"]}}


def _with(**changes) -> dict:
    return {**_VALID, **changes}


class TestTheCheckAtWriteTime:
    @pytest.mark.req("REQ-AUDIT-011")
    def test_an_entry_as_the_catalog_describes_it_passes(self):
        """The positive case: a check that refused everything would pass every test below."""
        check_entry(**_VALID)

    def test_an_optional_field_may_be_there_or_not(self):
        entry = {"action": "block.rejected", "actor_id": _ACTOR, "target": "block:x",
                 "payload": {"from_status": "pending_review", "to_status": "rejected",
                             "version": 1}}
        check_entry(**entry)
        check_entry(**{**entry, "payload": {**entry["payload"], "reason": "unclear"}})

    @pytest.mark.req("REQ-AUDIT-011")
    def test_an_unknown_action_is_refused(self):
        with pytest.raises(UndeclaredAuditEntryError, match="not in the event catalog"):
            check_entry(**_with(action="block.renamed"))

    @pytest.mark.req("REQ-AUDIT-011")
    def test_a_field_the_catalog_does_not_name_is_refused(self):
        with pytest.raises(UndeclaredAuditEntryError, match=r"fields not in the catalog: \['content'\]"):
            check_entry(**_with(payload={**_VALID["payload"], "content": "the text"}))

    @pytest.mark.req("REQ-AUDIT-011")
    def test_a_field_the_catalog_promises_is_required(self):
        with pytest.raises(UndeclaredAuditEntryError, match=r"are missing: \['fields'\]"):
            check_entry(**_with(payload={"version": 2}))

    @pytest.mark.req("REQ-AUDIT-011")
    def test_an_account_event_without_an_actor_is_refused(self):
        with pytest.raises(UndeclaredAuditEntryError, match="an account acts, and no actor"):
            check_entry(**_with(actor_id=None))

    @pytest.mark.req("REQ-AUDIT-011")
    def test_a_system_event_with_an_actor_is_refused(self):
        entry = {"action": "workflow.run_completed", "target": "workflow_run:x",
                 "payload": {"from_status": "running", "workflow_version": 1}}
        check_entry(**entry, actor_id=None)
        with pytest.raises(UndeclaredAuditEntryError, match="the system acts, and an actor"):
            check_entry(**entry, actor_id=_ACTOR)

    def test_either_takes_both(self):
        entry = {"action": "routing.fell_back", "target": "task_type:summary",
                 "payload": {"chosen": "a", "answered": "b", "attempts": []}}
        check_entry(**entry, actor_id=None)
        check_entry(**entry, actor_id=_ACTOR)

    @pytest.mark.req("REQ-AUDIT-011")
    def test_a_target_of_another_kind_is_refused(self):
        with pytest.raises(UndeclaredAuditEntryError, match="target kind 'workflow'"):
            check_entry(**_with(target=f"workflow:{uuid4()}"))
        with pytest.raises(UndeclaredAuditEntryError, match="target kind None"):
            check_entry(**_with(target=None))

    @pytest.mark.req("REQ-AUDIT-011")
    def test_no_target_passes_only_where_the_catalog_says_so(self):
        """The account report names no object (CHY-288); every other event does."""
        report = {"action": "account_report.exported", "actor_id": _ACTOR,
                  "payload": {"format": "json", "changes_since": None, "accounts": 3}}
        check_entry(**report, target=None)
        with pytest.raises(UndeclaredAuditEntryError, match="target kind 'actor'"):
            check_entry(**report, target=f"actor:{uuid4()}")

    @pytest.mark.req("REQ-AUDIT-011")
    def test_any_target_takes_every_kind(self):
        """An export of one object's history points at that object, whatever
        its kind (CHY-286); without a filter at nothing."""
        export = {"action": "audit_log.exported", "actor_id": _ACTOR,
                  "payload": {"format": "csv", "query": {}}}
        for target in (f"workflow_run:{uuid4()}", f"block:{uuid4()}", "task_type:summary", None):
            check_entry(**export, target=target)

    def test_any_target_is_not_no_target(self, monkeypatch):
        """Counter-probe: ANY_TARGET alone still wants a target."""
        monkeypatch.setitem(EVENTS, "test.any_kind", Event(Actor.ACCOUNT, (ANY_TARGET,)))
        check_entry("test.any_kind", actor_id=_ACTOR, target="block:x", payload={})
        with pytest.raises(UndeclaredAuditEntryError, match="target kind None"):
            check_entry("test.any_kind", actor_id=_ACTOR, target=None, payload={})

    def test_every_finding_is_named_at_once(self):
        with pytest.raises(UndeclaredAuditEntryError) as caught:
            check_entry(**_with(actor_id=None, target=None, payload={"x": 1}))
        assert str(caught.value).count(";") == 3


class TestWriteAuditChecksBeforeItWrites:
    """Driven through write_audit, not through the check (CONVENTIONS §9)."""

    @pytest.mark.req("REQ-AUDIT-011")
    @pytest.mark.asyncio
    async def test_an_undeclared_field_is_never_inserted(self):
        conn = MagicMock()
        conn.fetchval = AsyncMock()
        with pytest.raises(UndeclaredAuditEntryError):
            await audit.write_audit(conn, action="block.edited", actor_id=_ACTOR,
                                    target="block:x",
                                    payload={"version": 2, "fields": [], "content": "text"})
        conn.fetchval.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_declared_entry_is_inserted(self):
        conn = MagicMock()
        conn.fetchval = AsyncMock(return_value=uuid4())
        await audit.write_audit(conn, **_VALID)
        conn.fetchval.assert_awaited_once()
