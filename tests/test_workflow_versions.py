"""
tests/test_workflow_versions.py

Versions of a workflow at the API, and the pure parts under it (CHY-291).

Three things are proved without a database:
  - the canonical form and the comparison (`contexts/orchestration/definition.py`):
    ids out, order out, every content column in
  - the copy statement names its columns once — the INSERT list and the SELECT
    list are the same list, in the same order (the integration suite holds that
    list to information_schema)
  - the endpoints consult the rules: a draft is not copied, a line has one
    draft, a retired version is not reactivated, a node changes in a draft only,
    and an activation retires the active version and writes the digest

Each refusal asserts the *reason*, not only the code (CONVENTIONS.md §9): with
`== 409` alone the draft-only tests of test_workflows_api.py once stayed green
on a different rule.
"""
from __future__ import annotations

import json
from uuid import uuid4

import pytest

from contexts.orchestration import definition, store
from kernel import digest
from tests.conftest import actor_row, client_for, make_pool
from tests.test_workflows_api import _conn_row, _graph_answers, _node_row, _valid_graph, _workflow_row

_V2 = uuid4()
_LINE = _workflow_row()["id"]


def _v2_row(status: str = "draft") -> dict:
    return _workflow_row(status=status, id=_V2, version=2)


def _audit_writes(pool) -> list[tuple[str, dict]]:
    """(action, payload) of every audit entry the handler wrote, in order."""
    return [
        (call.args[2], json.loads(call.args[4]))
        for call in pool.conn.fetchval.call_args_list
        if "INSERT INTO audit_log" in call.args[0]
    ]


# ── the canonical form ────────────────────────────────────────────────────────

class TestCanonicalForm:
    def _form(self, nodes, conns, **definition_fields):
        return definition.canonical_definition(
            _workflow_row(**definition_fields), nodes, conns)

    def test_ids_are_not_part_of_it(self):
        """A copy has new ids and the same content: the same digest."""
        nodes, conns = _valid_graph()
        copied_nodes = [{**n, "id": uuid4(), "workflow_id": _V2} for n in nodes]
        by_ref = {n["node_ref"]: n["id"] for n in copied_nodes}
        refs = {n["id"]: n["node_ref"] for n in nodes}
        copied_conns = [{**c, "id": uuid4(), "workflow_id": _V2,
                         "source_node_id": by_ref[refs[c["source_node_id"]]],
                         "target_node_id": by_ref[refs[c["target_node_id"]]]} for c in conns]
        assert definition.definition_digest(self._form(nodes, conns)) == \
            definition.definition_digest(self._form(copied_nodes, copied_conns))

    def test_row_order_is_not_part_of_it(self):
        nodes, conns = _valid_graph()
        assert definition.definition_digest(self._form(nodes, conns)) == \
            definition.definition_digest(self._form(list(reversed(nodes)), list(reversed(conns))))

    def test_version_status_and_history_are_not_part_of_it(self):
        nodes, conns = _valid_graph()
        released = self._form(nodes, conns, version=2, status="active",
                              superseded_by_version=3, created_by=uuid4())
        assert definition.definition_digest(released) == \
            definition.definition_digest(self._form(nodes, conns))

    def test_a_changed_node_field_changes_it(self):
        nodes, conns = _valid_graph()
        before = self._form(nodes, conns)
        nodes[1] = {**nodes[1], "config": {"prompt": "Antworte knapp."}}
        assert definition.definition_digest(before) != \
            definition.definition_digest(self._form(nodes, conns))

    def test_the_scope_is_part_of_it(self):
        """The same graph in another scope composes other context."""
        nodes, conns = _valid_graph()
        assert definition.definition_digest(self._form(nodes, conns)) != \
            definition.definition_digest(self._form(nodes, conns, scope_id=uuid4()))

    def test_every_content_column_of_a_node_is_in_it(self):
        """What the copy carries is what the digest covers: one list."""
        nodes, conns = _valid_graph()
        form = self._form(nodes, conns)
        node_keys = set(form["nodes"][0])
        assert "id" not in node_keys and "workflow_id" not in node_keys
        assert node_keys == set(_node_row("x", "tool_call")) - {"id", "workflow_id",
                                                                 "signature_meaning"}

    def test_a_column_added_later_is_in_it_only_when_set(self):
        """Migration 053 (CHY-281): `signature_meaning` unset leaves the form —
        and the digest — of a definition activated before the column existed
        as its `workflow.activated` entry recorded it; set, it is content."""
        nodes, conns = _valid_graph()
        before = self._form(nodes, conns)
        assert all("signature_meaning" not in node for node in before["nodes"])
        gate = next(i for i, n in enumerate(nodes) if n["node_type"] == "human_review")
        nodes[gate] = {**nodes[gate], "signature_meaning": "approval"}
        after = self._form(nodes, conns)
        assert definition.definition_digest(after) != definition.definition_digest(before)
        assert [(c.node_ref, c.fields) for c in definition.compare_nodes(before, after)] == [
            (nodes[gate]["node_ref"], ["signature_meaning"])]

    def test_edges_name_their_ends_by_ref(self):
        nodes, conns = _valid_graph()
        form = self._form(nodes, conns)
        assert {(e["source_node_ref"], e["target_node_ref"]) for e in form["connections"]} == {
            ("compose", "summarize"), ("summarize", "approve")}
        assert all("source_node_id" not in e and "id" not in e for e in form["connections"])


class TestComparison:
    def _forms(self):
        nodes, conns = _valid_graph()
        before = definition.canonical_definition(_workflow_row(), nodes, conns)
        return nodes, conns, before

    def test_a_changed_node_names_its_fields(self):
        nodes, conns, before = self._forms()
        nodes[1] = {**nodes[1], "config": {"prompt": "x"}, "name": "Entwurf"}
        after = definition.canonical_definition(_workflow_row(), nodes, conns)
        changes = definition.compare_nodes(before, after)
        assert [(c.node_ref, c.change, c.fields) for c in changes] == [
            ("summarize", "changed", ["config", "name"])]

    def test_added_and_removed_nodes(self):
        nodes, conns, before = self._forms()
        extra = _node_row("extra", "tool_call")
        after = definition.canonical_definition(_workflow_row(), [*nodes[1:], extra], conns[1:])
        assert [(c.node_ref, c.change) for c in definition.compare_nodes(before, after)] == [
            ("compose", "removed"), ("extra", "added")]

    def test_a_changed_edge_and_a_removed_one(self):
        nodes, conns, before = self._forms()
        changed = [{**conns[0], "loop_limit": 3}]
        after = definition.canonical_definition(_workflow_row(), nodes, changed)
        changes = definition.compare_connections(before, after)
        assert [(c.source_node_ref, c.target_node_ref, c.change, c.fields) for c in changes] == [
            ("compose", "summarize", "changed", ["loop_limit"]),
            ("summarize", "approve", "removed", []),
        ]

    def test_two_edges_between_the_same_nodes_are_told_apart_by_text(self):
        """Neither became the other: one removed, one added."""
        nodes, conns, before = self._forms()
        ctx, call = nodes[0], nodes[1]
        twice = [_conn_row(ctx, call, condition={"field": "a", "op": "eq", "value": 1}),
                 _conn_row(ctx, call, condition={"field": "b", "op": "eq", "value": 1})]
        before = definition.canonical_definition(_workflow_row(), nodes, twice)
        after = definition.canonical_definition(_workflow_row(), nodes, [
            twice[0], _conn_row(ctx, call, condition={"field": "c", "op": "eq", "value": 1})])
        changes = definition.compare_connections(before, after)
        assert sorted(c.change for c in changes) == ["added", "removed"]

    def test_identical_forms_report_nothing(self):
        _nodes, _conns, before = self._forms()
        assert definition.compare_nodes(before, before) == []
        assert definition.compare_connections(before, before) == []
        assert definition.changed_fields(before, before) == []


class TestTheCopyStatement:
    def test_insert_and_select_name_the_same_columns_in_the_same_order(self):
        """Two lists in one literal; a column added to one and not the other
        would shift every value after it into the wrong column."""
        assert store.copied_node_columns() == store.selected_node_columns()

    def test_the_parser_finds_the_columns(self):
        """Counter-probe: a parser that finds nothing makes the test above
        compare two empty tuples. 018 to 045 added columns to 001's four."""
        assert len(store.copied_node_columns()) >= 20
        assert store.copied_node_columns()[:2] == ("node_ref", "node_type")
        assert store.copied_connection_columns() == (
            "condition", "label", "execution_mode", "loop_limit")


# ── POST /versions ────────────────────────────────────────────────────────────

def _copy_answers(line: list[dict], nodes: list[dict], conns: list[dict]):
    """The line, then what the two copy statements return."""
    def answer(sql, *args):
        if "WHERE lineage_id" in sql:
            return line
        if "INSERT INTO workflow_nodes" in sql:
            return nodes
        if "INSERT INTO workflow_connections" in sql:
            return conns
        return []
    return answer


def test_a_new_version_is_a_draft_with_the_copied_graph():
    nodes, conns = _valid_graph()
    copied = [{**n, "id": uuid4(), "workflow_id": _V2} for n in nodes]
    pool = make_pool(
        actor=actor_row(role="contributor"),
        conn_fetchrow=[_workflow_row(status="active"), _v2_row()],
        conn_fetch=_copy_answers([{"id": _LINE, "version": 1, "status": "active"}],
                                 copied, conns),
    )
    with client_for(pool) as client:
        response = client.post(f"/v1/workflows/{_LINE}/versions",
                               json={"reason": "neuer Prompt"})

    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["version"], body["status"], body["lineage_id"]) == (2, "draft", str(_LINE))
    assert {n["node_ref"] for n in body["nodes"]} == {"compose", "summarize", "approve"}
    assert len(body["connections"]) == 2
    # The INSERT ... SELECT takes the next number of the line.
    inserted = [c for c in pool.conn.fetchrow.call_args_list
                if "INSERT INTO workflow_definitions" in c.args[0]]
    assert inserted[0].args[2] == 2
    assert _audit_writes(pool) == [("workflow.version_created", {
        "lineage_id": str(_LINE), "from_workflow_id": str(_LINE), "from_version": 1,
        "to_version": 2, "nodes": 3, "connections": 2, "reason": "neuer Prompt"})]


def test_a_new_version_takes_the_number_after_the_highest_not_after_the_source():
    """From a retired version 1 while 3 is active: the copy is 4."""
    pool = make_pool(
        actor=actor_row(role="contributor"),
        conn_fetchrow=[_workflow_row(status="deprecated"), _v2_row()],
        conn_fetch=_copy_answers([{"id": _LINE, "version": 1, "status": "deprecated"},
                                  {"id": uuid4(), "version": 3, "status": "active"}], [], []),
    )
    with client_for(pool) as client:
        assert client.post(f"/v1/workflows/{_LINE}/versions").status_code == 201
    inserted = [c for c in pool.conn.fetchrow.call_args_list
                if "INSERT INTO workflow_definitions" in c.args[0]]
    assert inserted[0].args[2] == 4


def test_a_draft_is_not_copied():
    pool = make_pool(actor=actor_row(role="contributor"),
                     conn_fetchrow=[_workflow_row(status="draft")])
    with client_for(pool) as client:
        response = client.post(f"/v1/workflows/{_LINE}/versions")
    assert response.status_code == 409, response.text
    assert "draft" in response.json()["detail"] and "released" in response.json()["detail"]
    assert not [c for c in pool.conn.fetchrow.call_args_list if "INSERT" in c.args[0]]


def test_one_draft_per_line():
    pool = make_pool(
        actor=actor_row(role="contributor"),
        conn_fetchrow=[_workflow_row(status="active")],
        conn_fetch=_copy_answers([{"id": _LINE, "version": 1, "status": "active"},
                                  {"id": _V2, "version": 2, "status": "draft"}], [], []),
    )
    with client_for(pool) as client:
        response = client.post(f"/v1/workflows/{_LINE}/versions")
    assert response.status_code == 409, response.text
    assert "already has a draft" in response.json()["detail"]
    assert str(_V2) in response.json()["detail"]


def test_a_consumer_does_not_make_versions():
    pool = make_pool(actor=actor_row(role="consumer"))
    with client_for(pool) as client:
        assert client.post(f"/v1/workflows/{_LINE}/versions").status_code == 403


def test_a_missing_workflow_has_no_versions():
    pool = make_pool(actor=actor_row(role="contributor"), conn_fetchrow=[None])
    with client_for(pool) as client:
        assert client.post(f"/v1/workflows/{_LINE}/versions").status_code == 404


@pytest.mark.parametrize(("reason", "found"), [
    ("Rückfragen an erika@example.de", "an e-mail address"),
    ("Erstattung auf DE89 3704 0044 0532 0130 00", "an IBAN"),
])
def test_a_reason_that_looks_like_personal_data_is_refused_before_anything_is_read(reason, found):
    """The reason lands in the audit log for good, as the withdrawal of a GxP
    request does (CHY-279), and is read with the same rules first: refused with
    what was found, in words, never with the value — and before the caller is
    resolved or the line is locked."""
    pool = make_pool(actor=actor_row(role="contributor"),
                     conn_fetchrow=[_workflow_row(status="active"), _v2_row()])
    with client_for(pool) as client:
        response = client.post(f"/v1/workflows/{_LINE}/versions", json={"reason": reason})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert f"what looks like {found}" in detail
    assert "Remove it and send again" in detail
    assert "example.de" not in detail and "3704" not in detail
    pool.acquire.assert_not_called()
    assert not _audit_writes(pool)


# ── GET /versions, GET /compare ───────────────────────────────────────────────

def test_the_line_is_listed_oldest_first():
    pool = make_pool(fetchrow=_v2_row("active"))
    pool.fetch.side_effect = lambda sql, *a: (
        [_workflow_row(status="deprecated", superseded_by_version=2), _v2_row("active")]
        if "WHERE lineage_id" in sql else [])
    with client_for(pool) as client:
        body = client.get(f"/v1/workflows/{_V2}/versions").json()
    assert body["lineage_id"] == str(_LINE)
    assert [(i["version"], i["status"], i["superseded_by_version"]) for i in body["items"]] == [
        (1, "deprecated", 2), (2, "active", None)]
    assert body["total"] == 2


def test_the_comparison_names_the_changes_by_ref():
    nodes, conns = _valid_graph()
    other_nodes = [{**n, "id": uuid4(), "workflow_id": _V2} for n in nodes]
    other_nodes[1] = {**other_nodes[1], "config": {"prompt": "Antworte knapp."}}
    other_nodes.append(_node_row("extra", "tool_call", workflow_id=_V2))
    by_ref = {n["node_ref"]: n for n in other_nodes}
    other_conns = [{**_conn_row(by_ref["compose"], by_ref["summarize"]), "workflow_id": _V2},
                   {**_conn_row(by_ref["summarize"], by_ref["approve"], loop_limit=2),
                    "workflow_id": _V2}]

    def answer(sql, *args):
        mine = args and args[0] == _LINE
        if "FROM workflow_nodes" in sql:
            return nodes if mine else other_nodes
        if "FROM workflow_connections" in sql:
            return conns if mine else other_conns
        return []

    pool = make_pool(fetchrow=[_workflow_row(status="active"), _v2_row()])
    pool.fetch.side_effect = answer
    with client_for(pool) as client:
        response = client.get(f"/v1/workflows/{_LINE}/compare/{_V2}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["version"], body["other_version"], body["same_lineage"]) == (1, 2, True)
    assert body["identical"] is False
    assert body["definition_digest"] != body["other_definition_digest"]
    assert len(body["definition_digest"]) == 64
    assert body["definition_fields"] == []
    assert [(n["node_ref"], n["change"], n["fields"]) for n in body["nodes"]] == [
        ("extra", "added", []), ("summarize", "changed", ["config"])]
    assert [(c["source_node_ref"], c["target_node_ref"], c["change"], c["fields"])
            for c in body["connections"]] == [("summarize", "approve", "changed", ["loop_limit"])]


def test_the_comparison_of_a_version_with_itself_is_identical():
    nodes, conns = _valid_graph()
    pool = make_pool(fetchrow=[_workflow_row(), _workflow_row()])
    pool.fetch.side_effect = _graph_answers(nodes, conns)
    with client_for(pool) as client:
        body = client.get(f"/v1/workflows/{_LINE}/compare/{_LINE}").json()
    assert body["identical"] is True
    assert body["nodes"] == [] and body["connections"] == []
    expected = definition.definition_digest(
        definition.canonical_definition(_workflow_row(), nodes, conns))
    assert body["definition_digest"] == expected == body["other_definition_digest"]


def test_the_other_workflow_missing_is_a_404_that_names_it():
    pool = make_pool(fetchrow=[_workflow_row(), None])
    with client_for(pool) as client:
        response = client.get(f"/v1/workflows/{_LINE}/compare/{_V2}")
    assert response.status_code == 404, response.text
    assert str(_V2) in response.json()["detail"]


# ── PUT /nodes/{id} ───────────────────────────────────────────────────────────

_NODE = uuid4()


def _put(client, workflow_id, body: dict | None = None):
    return client.put(f"/v1/workflows/{workflow_id}/nodes/{_NODE}", json=body or {
        "node_type": "llm_call", "task_type": "summarize",
        "config": {"prompt": "Fasse zusammen."}})


def test_a_node_of_a_draft_is_replaced_and_the_changed_fields_audited():
    before = _node_row("summarize", "llm_call", id=_NODE)
    after = {**before, "config": {"prompt": "Fasse zusammen."}}
    pool = make_pool(actor=actor_row(role="contributor"),
                     conn_fetchrow=[_workflow_row(), before, after])
    with client_for(pool) as client:
        response = _put(client, _LINE)

    assert response.status_code == 200, response.text
    assert response.json()["config"] == {"prompt": "Fasse zusammen."}
    updates = [c for c in pool.conn.fetchrow.call_args_list if "UPDATE workflow_nodes" in c.args[0]]
    assert updates and updates[0].args[1:3] == (_LINE, _NODE)
    assert _audit_writes(pool) == [("workflow.node_changed", {
        "node_ref": "summarize", "node_id": str(_NODE), "fields": ["config"]})]


@pytest.mark.parametrize("status", ["active", "deprecated"])
def test_a_node_of_a_released_version_is_not_changed(status):
    pool = make_pool(actor=actor_row(role="contributor"),
                     conn_fetchrow=[_workflow_row(status=status), _node_row("summarize", "llm_call")])
    with client_for(pool) as client:
        response = _put(client, _LINE)
    assert response.status_code == 409, response.text
    assert status in response.json()["detail"] and "draft" in response.json()["detail"]
    assert not [c for c in pool.conn.fetchrow.call_args_list if c.args[0].startswith("UPDATE")]


def test_a_node_that_is_not_in_the_workflow_is_404():
    pool = make_pool(actor=actor_row(role="contributor"), conn_fetchrow=[_workflow_row(), None])
    with client_for(pool) as client:
        assert _put(client, _LINE).status_code == 404


def test_the_ref_is_not_part_of_the_replacement():
    """The contract has no `node_ref` on a PUT: edges and traces name the node
    by it. A ref in the body is not read, and the statement sets none."""
    before = _node_row("summarize", "llm_call", id=_NODE)
    pool = make_pool(actor=actor_row(role="contributor"),
                     conn_fetchrow=[_workflow_row(), before, before])
    with client_for(pool) as client:
        response = _put(client, _LINE, {"node_ref": "renamed", "node_type": "llm_call",
                                        "task_type": "summarize"})
    assert response.status_code == 200, response.text
    assert response.json()["node_ref"] == "summarize"
    updates = [c for c in pool.conn.fetchrow.call_args_list if "UPDATE workflow_nodes" in c.args[0]]
    assert updates and all("node_ref =" not in c.args[0] for c in updates)
    assert "renamed" not in str(updates[0].args)


# ── activation retires the predecessor and writes the digest (E9) ─────────────

def _line_and_graph(line: list[dict], nodes, conns):
    graph = _graph_answers(nodes, conns)

    def answer(sql, *args):
        if "WHERE lineage_id" in sql:
            return line
        return graph(sql, *args)
    return answer


def test_activating_a_version_retires_the_active_one_and_records_the_digest():
    nodes, conns = _valid_graph()
    v1 = _workflow_row(status="active")
    pool = make_pool(
        actor=actor_row(role="reviewer"),
        conn_fetchrow=[_v2_row(), _v2_row(),
                       {**v1, "status": "deprecated", "superseded_by_version": 2},
                       _v2_row("active")],
    )
    pool.conn.fetch.side_effect = _line_and_graph(
        [{"id": _LINE, "version": 1, "status": "active"},
         {"id": _V2, "version": 2, "status": "draft"}], nodes, conns)
    with client_for(pool) as client:
        response = client.put(f"/v1/workflows/{_V2}", json={"status": "active"})

    assert response.status_code == 200, response.text
    retire = [c for c in pool.conn.fetchrow.call_args_list
              if "superseded_by_version = $2" in c.args[0]]
    assert retire and retire[0].args[1:] == (_LINE, 2), "version 1 is retired, named by 2"
    statements = [c.args[0] for c in pool.conn.fetchrow.call_args_list]
    assert statements.index(retire[0].args[0]) < statements.index(
        next(s for s in statements if "SET status = $1" in s)), "retire first, then activate"

    writes = _audit_writes(pool)
    assert [action for action, _ in writes] == ["workflow.deprecated", "workflow.activated"]
    retired, activated = writes[0][1], writes[1][1]
    assert retired == {"from_status": "active", "to_status": "deprecated", "version": 1,
                       "lineage_id": str(_LINE), "superseded_by_version": 2,
                       "superseded_by": str(_V2)}
    assert activated["supersedes_version"] == 1
    assert activated["digest_algorithm"] == digest.ALGORITHM
    assert activated["warnings"] == []
    assert activated["definition_digest"] == definition.definition_digest(
        definition.canonical_definition(_v2_row(), nodes, conns))


def test_a_first_activation_supersedes_nothing_and_still_records_the_digest():
    nodes, conns = _valid_graph()
    pool = make_pool(actor=actor_row(role="reviewer"),
                     conn_fetchrow=[_workflow_row(), _workflow_row(), _workflow_row(status="active")])
    pool.conn.fetch.side_effect = _line_and_graph(
        [{"id": _LINE, "version": 1, "status": "draft"}], nodes, conns)
    with client_for(pool) as client:
        assert client.put(f"/v1/workflows/{_LINE}", json={"status": "active"}).status_code == 200
    writes = _audit_writes(pool)
    assert [action for action, _ in writes] == ["workflow.activated"]
    assert writes[0][1]["supersedes_version"] is None
    assert len(writes[0][1]["definition_digest"]) == 64


@pytest.mark.req("REQ-RUN-008")
def test_an_activation_records_what_the_release_was_warned_about():
    """CHY-325: a wait_all join with a branch that may not be taken does not
    stop the release, and the entry says the person releasing was told."""
    nodes, conns = _valid_graph()
    ctx, call, review = nodes
    left, right = _node_row("left", "tool_call"), _node_row("right", "tool_call")
    join = _node_row("join", "join_gateway", join_policy="wait_all")
    conns = [conns[0],
             _conn_row(call, left, condition={"field": "x", "op": "eq", "value": 1}),
             {**_conn_row(call, right), "label": "default"},
             _conn_row(left, join), _conn_row(right, join), _conn_row(join, review)]
    pool = make_pool(actor=actor_row(role="reviewer"),
                     conn_fetchrow=[_workflow_row(), _workflow_row(), _workflow_row(status="active")])
    pool.conn.fetch.side_effect = _line_and_graph(
        [{"id": _LINE, "version": 1, "status": "draft"}],
        [ctx, call, left, right, join, review], conns)
    with client_for(pool) as client:
        assert client.put(f"/v1/workflows/{_LINE}", json={"status": "active"}).status_code == 200
    writes = _audit_writes(pool)
    assert writes[0][1]["warnings"] == [{"rule": "join_may_never_fire", "node_ref": "join"}]


def test_a_technical_account_does_not_activate_a_version():
    """Releasing a change is a person's answer (decided by Thomas, 12.11.2026):
    refused before anything is read or written, with the reason."""
    pool = make_pool(actor=actor_row(role="admin", is_service_account=True),
                     conn_fetchrow=[_v2_row()])
    with client_for(pool) as client:
        response = client.put(f"/v1/workflows/{_V2}", json={"status": "active"})
    assert response.status_code == 403, response.text
    assert "cannot activate a workflow version" in response.json()["detail"]
    assert not pool.conn.fetchrow.call_args_list
    assert not _audit_writes(pool)


def test_a_technical_account_may_still_retire_a_version():
    """Retiring without a successor is no release; automation may do it."""
    pool = make_pool(actor=actor_row(role="reviewer", is_service_account=True),
                     conn_fetchrow=[_workflow_row(status="active"),
                                    _workflow_row(status="deprecated")])
    with client_for(pool) as client:
        response = client.put(f"/v1/workflows/{_LINE}", json={"status": "deprecated"})
    assert response.status_code == 200, response.text


def test_a_retired_version_is_not_reactivated():
    pool = make_pool(actor=actor_row(role="reviewer"),
                     conn_fetchrow=[_workflow_row(status="deprecated")])
    with client_for(pool) as client:
        response = client.put(f"/v1/workflows/{_LINE}", json={"status": "active"})
    assert response.status_code == 409, response.text
    assert "not reactivated" in response.json()["detail"]
    assert "new version" in response.json()["detail"]
    assert not [c for c in pool.conn.fetchrow.call_args_list if c.args[0].startswith("UPDATE")]


def test_retiring_names_the_line_and_supersedes_nothing():
    pool = make_pool(actor=actor_row(role="reviewer"),
                     conn_fetchrow=[_workflow_row(status="active"), _workflow_row(status="deprecated")])
    with client_for(pool) as client:
        assert client.put(f"/v1/workflows/{_LINE}", json={"status": "deprecated"}).status_code == 200
    assert _audit_writes(pool) == [("workflow.deprecated", {
        "from_status": "active", "to_status": "deprecated", "version": 1,
        "lineage_id": str(_LINE)})]


# ── DELETE /nodes/{id} ────────────────────────────────────────────────────────

def _delete(client, workflow_id):
    return client.delete(f"/v1/workflows/{workflow_id}/nodes/{_NODE}")


def test_a_node_of_a_draft_is_removed_with_its_edges_and_audited():
    ctx, call, review = _node_row("compose", "context_compose"), _node_row(
        "summarize", "llm_call", id=_NODE), _node_row("approve", "human_review")
    edges = [_conn_row(ctx, call), _conn_row(call, review)]

    def answer(sql, *args):
        if sql.startswith("DELETE FROM workflow_connections"):
            return [{"source_node_id": e["source_node_id"], "target_node_id": e["target_node_id"]}
                    for e in edges]
        if "FROM workflow_nodes" in sql:
            return [ctx, call, review]
        return []

    pool = make_pool(actor=actor_row(role="contributor"),
                     conn_fetchrow=[_workflow_row(), call], conn_fetch=answer, execute="DELETE 1")
    pool.conn.execute = pool.execute
    with client_for(pool) as client:
        response = _delete(client, _LINE)

    assert response.status_code == 204, response.text
    edge_deletes = [c for c in pool.conn.fetch.call_args_list
                    if c.args[0].startswith("DELETE FROM workflow_connections")]
    node_deletes = [c for c in pool.conn.execute.call_args_list
                    if c.args[0].startswith("DELETE FROM workflow_nodes")]
    assert edge_deletes and edge_deletes[0].args[1:] == (_LINE, _NODE)
    assert node_deletes and node_deletes[0].args[1:] == (_LINE, _NODE)
    assert _audit_writes(pool) == [("workflow.node_removed", {
        "node_ref": "summarize", "node_type": "llm_call", "node_id": str(_NODE),
        "connections_removed": [
            {"source_node_ref": "compose", "target_node_ref": "summarize"},
            {"source_node_ref": "summarize", "target_node_ref": "approve"}]})]


@pytest.mark.parametrize("status", ["active", "deprecated"])
def test_a_node_of_a_released_version_is_not_removed(status):
    pool = make_pool(actor=actor_row(role="contributor"),
                     conn_fetchrow=[_workflow_row(status=status), _node_row("summarize", "llm_call")])
    pool.conn.execute = pool.execute
    with client_for(pool) as client:
        response = _delete(client, _LINE)
    assert response.status_code == 409, response.text
    assert status in response.json()["detail"] and "draft" in response.json()["detail"]
    assert not [c for c in pool.conn.execute.call_args_list if c.args[0].startswith("DELETE")]
    assert not [c for c in pool.conn.fetch.call_args_list if c.args[0].startswith("DELETE")]


def test_removing_a_node_that_is_not_in_the_workflow_is_404():
    pool = make_pool(actor=actor_row(role="contributor"), conn_fetchrow=[_workflow_row(), None])
    with client_for(pool) as client:
        assert _delete(client, _LINE).status_code == 404


def test_a_consumer_does_not_remove_nodes():
    pool = make_pool(actor=actor_row(role="consumer"))
    with client_for(pool) as client:
        assert _delete(client, _LINE).status_code == 403
