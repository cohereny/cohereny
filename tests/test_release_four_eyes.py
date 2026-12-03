"""
tests/test_release_four_eyes.py

Who may release a workflow version — the rule, and the activation that applies
it (CHY-338).

Two layers, each with the failure it catches:

  the rule        `decider.authors_of` and `decider.judge_release`, pure: built
                  from values, no database. Every refusal has its counterpart
                  that must pass — a rule that refuses everyone passes every
                  refusal test
  the activation  `PUT /v1/workflows/{id}` against the pool double of
                  tests/test_workflow_versions.py: the authors are read from the
                  audit log of *this* version, a refusal writes nothing and
                  changes no status, and `workflow.activated` carries the mark

What this file cannot see: the mode read from a real scope chain, the entries
written by the real editing endpoints. tests/integration/test_release_four_eyes_db.py
shows both.
"""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from contexts.orchestration import decider
from contexts.orchestration.errors import (
    AdminMayNotRelease,
    AuthorMayNotRelease,
    AuthorsNotEstablished,
)
from kernel.audit import (
    ACTION_WORKFLOW_ACTIVATED,
    ACTION_WORKFLOW_CONNECTION_ADDED,
    ACTION_WORKFLOW_CONNECTION_REMOVED,
    ACTION_WORKFLOW_CREATED,
    ACTION_WORKFLOW_NODE_ADDED,
    ACTION_WORKFLOW_NODE_CHANGED,
    ACTION_WORKFLOW_NODE_REMOVED,
    ACTION_WORKFLOW_VERSION_CREATED,
)
from tests.conftest import DEFAULT_ACTOR_ID, actor_row, client_for, make_pool
from tests.test_workflow_versions import _audit_writes
from tests.test_workflows_api import _SCOPE, _graph_answers, _valid_graph, _workflow_row

_NOW = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)
GRAPH_EDITS = (ACTION_WORKFLOW_NODE_ADDED, ACTION_WORKFLOW_NODE_CHANGED,
               ACTION_WORKFLOW_NODE_REMOVED, ACTION_WORKFLOW_CONNECTION_ADDED,
               ACTION_WORKFLOW_CONNECTION_REMOVED)


def _person(role: str = "reviewer") -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), role=role, is_service_account=False)


def _entry(action: str, actor_id: UUID | None) -> SimpleNamespace:
    return SimpleNamespace(action=action, actor_id=actor_id)


# ── who wrote a version ───────────────────────────────────────────────────────

class TestTheAuthorsOfAVersion:
    def test_the_creator_counts_without_an_entry(self):
        """A row made before `workflow.created` existed has only the column."""
        creator = uuid4()
        assert decider.authors_of([], created_by=creator) == decider.Authors(
            frozenset({creator}), True)

    @pytest.mark.req("REQ-GXP-007")
    @pytest.mark.parametrize("action", GRAPH_EDITS)
    def test_whoever_changed_the_graph_counts(self, action):
        creator, editor = uuid4(), uuid4()
        found = decider.authors_of([_entry(action, editor)], created_by=creator)
        assert found.ids == {creator, editor}
        assert found.established

    @pytest.mark.req("REQ-GXP-007")
    def test_whoever_made_the_copy_counts(self):
        """The ticket's "bei Kopien `workflow.version_created`": the entry
        counts even where the column says somebody else."""
        copier = uuid4()
        found = decider.authors_of([_entry(ACTION_WORKFLOW_VERSION_CREATED, copier)],
                                   created_by=uuid4())
        assert copier in found.ids

    def test_releasing_and_retiring_make_nobody_an_author(self):
        """An activation of another version — or of this one, which is the
        decision being judged — is not writing."""
        creator, other = uuid4(), uuid4()
        found = decider.authors_of(
            [_entry(ACTION_WORKFLOW_ACTIVATED, other), _entry("workflow.deprecated", other)],
            created_by=creator)
        assert found.ids == {creator}

    def test_an_entry_without_an_actor_is_nobody(self):
        found = decider.authors_of([_entry(ACTION_WORKFLOW_NODE_ADDED, None)],
                                   created_by=uuid4())
        assert None not in found.ids

    @pytest.mark.req("REQ-GXP-007")
    def test_no_creator_anywhere_is_not_established(self):
        """No column and no creating entry: who wrote it is unknown, and an
        edit entry alone does not say who created the version."""
        found = decider.authors_of([_entry(ACTION_WORKFLOW_NODE_ADDED, uuid4())],
                                   created_by=None)
        assert not found.established

    @pytest.mark.parametrize("action", [ACTION_WORKFLOW_CREATED, ACTION_WORKFLOW_VERSION_CREATED])
    def test_a_creating_entry_establishes_a_row_without_a_creator(self, action):
        creator = uuid4()
        found = decider.authors_of([_entry(action, creator)], created_by=None)
        assert found == decider.Authors(frozenset({creator}), True)


# ── the rule ──────────────────────────────────────────────────────────────────

@pytest.mark.req("REQ-GXP-007")
class TestTheReleaseInGxpMode:
    def test_the_author_is_refused(self):
        me = _person()
        with pytest.raises(AuthorMayNotRelease):
            decider.judge_release(me, authors=decider.Authors(frozenset({me.id})), gxp_mode=True)

    def test_an_architect_who_wrote_it_is_refused_too(self):
        """The role does not buy distance."""
        me = _person("architect")
        with pytest.raises(AuthorMayNotRelease):
            decider.judge_release(me, authors=decider.Authors(frozenset({me.id})), gxp_mode=True)

    def test_an_admin_is_refused_even_if_they_wrote_nothing(self):
        with pytest.raises(AdminMayNotRelease):
            decider.judge_release(_person("admin"), authors=decider.Authors(frozenset({uuid4()})),
                                  gxp_mode=True)

    def test_an_admin_who_wrote_it_hears_about_the_role(self):
        """The coarser rule first, as at the gate: its sentence is the one an
        admin can act on."""
        me = _person("admin")
        with pytest.raises(AdminMayNotRelease):
            decider.judge_release(me, authors=decider.Authors(frozenset({me.id})), gxp_mode=True)

    def test_authors_not_established_are_refused(self):
        with pytest.raises(AuthorsNotEstablished):
            decider.judge_release(_person(), authors=decider.Authors(frozenset(), False),
                                  gxp_mode=True)

    @pytest.mark.parametrize("role", ["reviewer", "architect"])
    def test_a_second_person_releases(self, role):
        """The counterpart: without it, a rule that refuses everyone passes."""
        assert decider.judge_release(_person(role), authors=decider.Authors(frozenset({uuid4()})),
                                     gxp_mode=True) is False


class TestTheReleaseOutsideGxpMode:
    """Outside GxP mode nobody is refused here; the answer is the mark."""

    @pytest.mark.req("REQ-GXP-007")
    def test_the_author_releases_and_is_marked(self):
        me = _person()
        assert decider.judge_release(me, authors=decider.Authors(frozenset({me.id})),
                                     gxp_mode=False) is True

    def test_an_admin_releases(self):
        assert decider.judge_release(_person("admin"), authors=decider.Authors(frozenset({uuid4()})),
                                     gxp_mode=False) is False

    def test_a_second_person_is_not_marked(self):
        assert decider.judge_release(_person(), authors=decider.Authors(frozenset({uuid4()})),
                                     gxp_mode=False) is False

    def test_unknown_authors_say_so(self):
        assert decider.judge_release(_person(), authors=decider.Authors(frozenset(), False),
                                     gxp_mode=False) is None


# ── the activation ────────────────────────────────────────────────────────────

def _audit_row(action: str, actor_id: UUID, target: UUID) -> dict:
    return {"id": uuid4(), "actor_id": actor_id, "actor_role": "contributor", "action": action,
            "target_ref": f"workflow:{target}", "payload": {}, "created_at": _NOW}


def _answers(nodes, conns, *, gxp: bool, entries: list[dict], asked: list):
    """The set-returning queries of an activation: the line, the graph, the
    scope chain (in GxP mode or not), and the audit entries of the version."""
    graph = _graph_answers(nodes, conns)

    def answer(sql, *args):
        if "WHERE lineage_id" in sql:
            return [{"id": _workflow_row()["id"], "version": 1, "status": "draft"}]
        if "FROM audit_log" in sql:
            asked.append(args)
            return entries
        if "FROM scope_nodes" in sql:
            return [{"id": _SCOPE, "scope_path": "org", "node_type": "org", "name": "it",
                     "privacy_level": "internal", "depth": 1,
                     "gxp_mode_since": _NOW if gxp else None}]
        return graph(sql, *args)
    return answer


def _activate(*, role="reviewer", gxp: bool, created_by: UUID | None = None,
              entries=(), asked=None, meaning: str | None = "approval"):
    """PUT status=active for a version 1 draft; returns (response, pool).

    The gate fixes the meaning of a signature, as GxP mode asks (CHY-281);
    `meaning=None` leaves it out.
    """
    nodes, conns = _valid_graph()
    nodes = [{**node, "signature_meaning": meaning} if node["node_type"] == "human_review"
             else node for node in nodes]
    draft = _workflow_row(created_by=created_by or uuid4())
    pool = make_pool(actor=actor_row(role=role),
                     conn_fetchrow=[draft, draft, _workflow_row(status="active")])
    pool.conn.fetch.side_effect = _answers(
        nodes, conns, gxp=gxp, entries=list(entries), asked=asked if asked is not None else [])
    with client_for(pool) as client:
        response = client.put(f"/v1/workflows/{draft['id']}", json={"status": "active"})
    return response, pool


def _status_changed(pool) -> bool:
    return any("SET status = $1" in call.args[0] for call in pool.conn.fetchrow.call_args_list)


class TestTheActivation:
    @pytest.mark.req("REQ-GATE-007")
    def test_in_gxp_mode_a_gate_without_a_meaning_is_not_released(self):
        """CHY-281 (E6): a decision there would be a signature that cannot say
        what it means. Refused at activation, before anything is written."""
        response, pool = _activate(gxp=True, meaning=None)
        assert response.status_code == 409, response.text
        assert "fixes no signature_meaning" in response.json()["detail"]
        assert not _status_changed(pool)
        assert not _audit_writes(pool)

    def test_outside_gxp_mode_a_gate_without_a_meaning_is_released(self):
        """The positive case: outside GxP mode a decision is no signature, and
        the gate needs no meaning."""
        response, _ = _activate(gxp=False, meaning=None)
        assert response.status_code == 200, response.text

    @pytest.mark.req("REQ-GXP-007")
    def test_in_gxp_mode_the_creator_is_refused_and_nothing_is_written(self):
        response, pool = _activate(gxp=True, created_by=DEFAULT_ACTOR_ID)
        assert response.status_code == 403, response.text
        assert "does not activate it" in response.json()["detail"]
        assert not _status_changed(pool)
        assert not _audit_writes(pool)

    @pytest.mark.req("REQ-GXP-007")
    def test_in_gxp_mode_an_editor_is_refused(self):
        wf = _workflow_row()["id"]
        response, pool = _activate(
            gxp=True, entries=[_audit_row(ACTION_WORKFLOW_NODE_CHANGED, DEFAULT_ACTOR_ID, wf)])
        assert response.status_code == 403, response.text
        assert "changed its graph" in response.json()["detail"]
        assert not _status_changed(pool)

    @pytest.mark.req("REQ-GXP-007")
    def test_in_gxp_mode_an_admin_is_refused(self):
        response, pool = _activate(role="admin", gxp=True)
        assert response.status_code == 403, response.text
        assert "an admin does not activate" in response.json()["detail"]
        assert not _status_changed(pool)

    @pytest.mark.req("REQ-GXP-007")
    def test_in_gxp_mode_a_second_person_releases_and_the_entry_says_so(self):
        asked = []
        wf = _workflow_row()["id"]
        response, pool = _activate(
            gxp=True, entries=[_audit_row(ACTION_WORKFLOW_NODE_ADDED, uuid4(), wf)], asked=asked)
        assert response.status_code == 200, response.text
        assert asked and asked[0][0] == f"workflow:{wf}", "the entries of this version"
        assert set(asked[0][1]) == set(decider.AUTHORING_ACTIONS)
        writes = _audit_writes(pool)
        assert [action for action, _ in writes] == [ACTION_WORKFLOW_ACTIVATED]
        assert writes[0][1]["self_approved"] is False

    @pytest.mark.req("REQ-GXP-007")
    def test_outside_gxp_mode_the_author_releases_and_is_marked(self):
        response, pool = _activate(gxp=False, created_by=DEFAULT_ACTOR_ID)
        assert response.status_code == 200, response.text
        assert _audit_writes(pool)[-1][1]["self_approved"] is True

    def test_outside_gxp_mode_an_admin_still_releases(self):
        response, pool = _activate(role="admin", gxp=False)
        assert response.status_code == 200, response.text
        assert _audit_writes(pool)[-1][1]["self_approved"] is False

    @pytest.mark.parametrize("error", [AdminMayNotRelease, AuthorMayNotRelease,
                                       AuthorsNotEstablished])
    def test_each_refusal_is_a_403_that_says_why(self, monkeypatch, error):
        from contexts.orchestration import service

        async def set_workflow_status(*_a, **_k):
            raise error

        monkeypatch.setattr(service, "set_workflow_status", set_workflow_status)
        with client_for(make_pool()) as client:
            response = client.put(f"/v1/workflows/{uuid4()}", json={"status": "active"})
        assert response.status_code == 403, response.text
        assert "GxP mode" in response.text
