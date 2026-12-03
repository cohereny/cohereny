"""
contexts/orchestration/decider.py

Who may decide at a gate or judge a drawn sample, and who may release a
workflow version — the rules, without a database (CHY-275, CHY-284, CHY-338).

The role says who is allowed near a decision (`reviewer` and above). This
module says who is too close to it: a decision about a result is worth what the
distance between the person and the result is worth.

  technical account   never, in any scope (CHY-275 part 1, ADR-045 point 6).
                      Not a person; nobody answers for what it decides
  admin               never in GxP mode (CHY-284, decided 12.11.2026). Whoever
                      administers the installation does not also review its
                      results — whatever reviewer group the account holds too
  the starter         in GxP mode refused; outside it accepted and marked
                      `self_approved` (E4, decided 11.11.2026). For a
                      sub-workflow whoever started a run above counts as well

Pure on purpose, like `contexts/repository/four_eyes.py` for blocks and
`kernel/access.py` for roles: the service reads the facts — the mode of the
scope at the moment of the decision, the runs above — and this module decides,
so tests/test_decider.py exercises every branch by constructing values.

"The starter" has two sources. A run names who started it (`actor_id`); a
direct call drawn for review names who made it (`called_by`). `Starters` is
what both become, so there is one rule for the gate and both kinds of sample.

Releasing a workflow version (CHY-338) is the third decision of this kind: in
GxP mode whoever wrote the version does not activate it, and neither does an
admin. "Wrote" is read from the version row (`created_by`) and from the audit
log, the only place that knows who changed a draft's graph (CHY-285) — the
same source `contexts/repository/four_eyes.py` reads for blocks.

Called by:
  - contexts.orchestration.service (record_oversight, judge_sample,
    set_workflow_status)

Dependencies:
  - contexts.orchestration.errors
  - kernel.audit (the names of the entries that make an author)
  - kernel.roles (the name of the admin role)
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

from contexts.orchestration.errors import (
    AdminMayNotDecide,
    AdminMayNotRelease,
    AuthorMayNotRelease,
    AuthorsNotEstablished,
    ServiceAccountMayNotDecide,
    StarterMayNotDecide,
    StarterNotEstablished,
)
from kernel.audit import (
    ACTION_WORKFLOW_CONNECTION_ADDED,
    ACTION_WORKFLOW_CONNECTION_REMOVED,
    ACTION_WORKFLOW_CREATED,
    ACTION_WORKFLOW_NODE_ADDED,
    ACTION_WORKFLOW_NODE_CHANGED,
    ACTION_WORKFLOW_NODE_REMOVED,
    ACTION_WORKFLOW_VERSION_CREATED,
)
from kernel.roles import Role


@dataclass(frozen=True)
class Starters:
    """Whoever started what is being decided on, as far as it could be read."""

    ids: frozenset[UUID]
    #: False when the line of runs could not be read to its root, or a run on
    #: it names nobody. Then "not among `ids`" does not mean "did not start it".
    established: bool = True


def starters_of(runs: Iterable) -> Starters:
    """The starters of a run and of every run above it (E4).

    `runs` are rows with `id`, `actor_id` and `parent_run_id`: the run itself
    and what could be read above it, in any order. Read in the context of the
    person deciding, a run above that they may not see is simply missing — and
    with it everything further up, because the way there led through it. That
    is what `established` reports: every row names its starter, and every
    parent a row points to is among the rows.

    A missing parent was not started by the person deciding (their own runs
    are always visible to them, migration 035); what lies above it is unknown.
    """
    runs = list(runs)
    read = {run["id"] for run in runs}
    return Starters(
        ids=frozenset(run["actor_id"] for run in runs if run["actor_id"] is not None),
        established=bool(runs) and all(
            run["actor_id"] is not None
            and (run["parent_run_id"] is None or run["parent_run_id"] in read)
            for run in runs
        ),
    )


def caller_of_direct_call(called_by: UUID) -> Starters:
    """The one person behind a direct call: whoever made it. Nothing is above it."""
    return Starters(ids=frozenset({called_by}))


def require_person(actor) -> None:
    """Refuse a technical account where a person has to answer (CHY-275).

    At a gate and for a sample's verdict, in every scope. The mark comes from
    the identity provider's group chy-service-accounts and is refreshed on
    every request (CHY-163), so an account moved into the group is refused from
    its next call. Separate from `judge_decision` because the service asks it
    before it reads anything: the refusal then says nothing about whether the
    run exists.
    """
    if actor.is_service_account:
        raise ServiceAccountMayNotDecide


def judge_decision(actor, *, starters: Starters, gxp_mode: bool,
                   approves: bool) -> bool | None:
    """Refuse the decision, or say whether it is a self-approval.

    `actor` is a person of a sufficient role — `require` and `require_person`
    came first. `gxp_mode` is the mode of the scope the decision belongs to,
    read when the decision is taken (E5: a run that was already waiting when
    the mode was switched on is decided under it). `approves` is whether the
    decision lets the result stand: `approved` at a gate, `confirmed` for a
    sample.

    In GxP mode: an admin is refused, then the starter, then anyone while the
    starters are not established. The admin first — the coarser rule, and its
    sentence is the one an admin who also started the run can act on. Whoever
    passes did not start it, so the answer is False.

    Outside GxP mode nobody is refused here. True: the starter approved their
    own result, which the caller marks and warns about. False: somebody else
    decided, or the starter said no — a rejection releases nothing unchecked.
    None: an approval by someone who is not among the known starters while the
    line is not established; whether it is a self-approval cannot be said, and
    the audit entry says exactly that rather than a False nobody checked.
    """
    is_starter = actor.id in starters.ids
    if gxp_mode:
        if actor.role == Role.ADMIN:
            raise AdminMayNotDecide
        if is_starter:
            raise StarterMayNotDecide
        if not starters.established:
            raise StarterNotEstablished
        return False
    if not approves:
        return False
    if is_starter:
        return True
    return False if starters.established else None


# ── releasing a workflow version (CHY-338) ────────────────────────────────────

#: The entries that record a version coming into being: the first version of a
#: workflow, or a copy of a released one (CHY-291).
CREATING_ACTIONS: tuple[str, ...] = (ACTION_WORKFLOW_CREATED, ACTION_WORKFLOW_VERSION_CREATED)
#: Every entry whose actor counts as an author of the version it is about: its
#: creation, and each change to its graph while it was a draft (CHY-285). A
#: released version's graph is frozen (052), so after activation nobody joins.
AUTHORING_ACTIONS: tuple[str, ...] = (
    *CREATING_ACTIONS,
    ACTION_WORKFLOW_NODE_ADDED, ACTION_WORKFLOW_NODE_CHANGED, ACTION_WORKFLOW_NODE_REMOVED,
    ACTION_WORKFLOW_CONNECTION_ADDED, ACTION_WORKFLOW_CONNECTION_REMOVED,
)


@dataclass(frozen=True)
class Authors:
    """Whoever wrote a workflow version, as far as it could be read."""

    ids: frozenset[UUID]
    #: False when nothing names who created the version — no `created_by`, no
    #: creating entry. Then "not among `ids`" does not mean "did not write it".
    established: bool = True


def authors_of(entries: Iterable, *, created_by: UUID | None) -> Authors:
    """Everyone who created a version or changed its graph.

    `entries` are the version's audit entries of AUTHORING_ACTIONS, in any
    order (`kernel.audit.entries_for` on the version's target). Each version
    is a row of its own with a target of its own, so the entries of one
    version never speak for another: whoever wrote version 1 is no author of
    version 2 unless they made or edited the copy.

    `created_by` counts even without an entry: the column is set by the same
    statement that creates the row, the entry by the next one, and a row made
    before `workflow.created` existed (CHY-82) has only the column. Entries
    without an actor — none of these actions is written without one — are
    left out rather than counted as somebody.
    """
    entries = list(entries)
    ids = {entry.actor_id for entry in entries
           if entry.action in AUTHORING_ACTIONS and entry.actor_id is not None}
    if created_by is not None:
        ids.add(created_by)
    return Authors(
        ids=frozenset(ids),
        established=created_by is not None or any(
            entry.action in CREATING_ACTIONS and entry.actor_id is not None
            for entry in entries),
    )


def judge_release(actor, *, authors: Authors, gxp_mode: bool) -> bool | None:
    """Refuse the activation of a workflow version, or say whether it is a
    self-approval (CHY-338).

    `actor` is a person of a sufficient role — `require` and the refusal of
    technical accounts (`ServiceAccountMayNotActivate`) came first. `gxp_mode`
    is the mode of the version's scope, read in the transaction that activates.

    In GxP mode, in the order of `judge_decision`: an admin is refused, then an
    author, then anyone while the authors are not established. Whoever passes
    wrote nothing of this version, so the answer is False.

    Outside GxP mode nobody is refused here — the activation stays what it was
    before CHY-338 — and the answer is the mark for `workflow.activated`: True
    when an author released their own version, False when somebody else did,
    None when the authors are not established and the activating person is not
    among those known.
    """
    is_author = actor.id in authors.ids
    if gxp_mode:
        if actor.role == Role.ADMIN:
            raise AdminMayNotRelease
        if is_author:
            raise AuthorMayNotRelease
        if not authors.established:
            raise AuthorsNotEstablished
        return False
    if is_author:
        return True
    return False if authors.established else None
