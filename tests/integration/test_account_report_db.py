"""
tests/integration/test_account_report_db.py

The account report on a real PostgreSQL, as the application role (CHY-288).

The unit tests show how the report is put together; this file shows that the
queries find what the kernel wrote: memberships granted, revoked and granted
again through kernel/scopes.py, a review area through kernel/review_areas.py,
a role and the technical-account flag moved by the identity provider's groups,
an erasure — each with its entries in the audit log, assigned to the account
they are about, in one snapshot.

The database is shared by every test of the run, so each test looks only at the
accounts it made.
"""
from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from kernel import account_report, identity, review_areas, scopes
from kernel.access import AccessDenied
from kernel.audit import (
    ACTION_ACCOUNT_REPORT_EXPORTED,
    ACTION_ACTOR_ANONYMIZED,
    ACTION_ACTOR_PROVISIONED,
    ACTION_ACTOR_ROLE_CHANGED,
    ACTION_ACTOR_SERVICE_ACCOUNT_CHANGED,
    ACTION_REVIEW_AREA_MEMBER_ADDED,
    ACTION_REVIEW_AREA_MEMBER_REVOKED,
    ACTION_SCOPE_MEMBER_ADDED,
    ACTION_SCOPE_MEMBER_REVOKED,
)
from kernel.errors import ServiceAccountMayNotReviewAccounts
from kernel.identity import resolve_actor
from kernel.roles import SERVICE_ACCOUNT_GROUP
from kernel.schema import ReviewAreaCreate, ReviewAreaMemberCreate, ScopeMemberCreate
from tests.integration._callers import Caller, caller
from tests.integration.test_run_isolation_db import _scope

pytestmark = pytest.mark.integration


def _account(report, actor_id: UUID):
    (found,) = [a for a in report.accounts if a.actor_id == actor_id]
    return found


async def _records_by(pool, reader: UUID) -> list:
    return await pool.fetch(
        "SELECT payload FROM audit_log WHERE actor_id = $1 AND action = $2",
        reader, ACTION_ACCOUNT_REPORT_EXPORTED)


class TestTheReportReadsWhatWasWritten:
    @pytest.mark.req("REQ-ACCOUNT-001")
    async def test_periods_areas_role_flag_and_erasure_with_their_history(self, pool):
        admin = caller("admin")
        admin_id = (await resolve_actor(pool, admin)).id
        person = caller("consumer")
        person_id = (await resolve_actor(pool, person)).id
        scope = await _scope(pool)

        # In, out, in again: two periods, each a row (051).
        grant = ScopeMemberCreate(actor_id=person_id, role="reviewer")
        await scopes.add_member(pool, admin, scope, grant)
        await scopes.revoke_member(pool, admin, scope, person_id)
        await scopes.add_member(pool, admin, scope, grant)
        # A review area, granted and revoked.
        await review_areas.create_area(pool, admin, scope, ReviewAreaCreate(name="qa"))
        await review_areas.add_member(pool, admin, scope, "qa",
                                      ReviewAreaMemberCreate(actor_id=person_id))
        await review_areas.revoke_member(pool, admin, scope, "qa", person_id)
        # The identity provider moves the person up a role.
        await resolve_actor(pool, Caller(person.sub, person.username, ["chy-reviewers"]))

        report = await account_report.report(pool, admin)
        found = _account(report, person_id)

        assert (found.name, found.role, found.is_service_account) == ("it consumer", "reviewer",
                                                                       False)
        revoked, current = found.scope_memberships
        assert (revoked.is_current, current.is_current) == (False, True)
        assert revoked.revoked_by == admin_id and revoked.revoked_by_name == "it admin"
        assert revoked.revoked_at <= current.granted_at
        assert (current.scope_id, current.role, current.granted_by) == (scope, "reviewer", admin_id)
        (area,) = found.review_areas
        assert (area.area_name, area.scope_id, area.is_current) == ("qa", scope, False)
        assert area.scope_name == "it" and area.revoked_by_name == "it admin"

        assert [c.action for c in found.changes] == [
            ACTION_ACTOR_PROVISIONED,
            ACTION_SCOPE_MEMBER_ADDED, ACTION_SCOPE_MEMBER_REVOKED, ACTION_SCOPE_MEMBER_ADDED,
            ACTION_REVIEW_AREA_MEMBER_ADDED, ACTION_REVIEW_AREA_MEMBER_REVOKED,
            ACTION_ACTOR_ROLE_CHANGED,
        ]
        granted_again = found.changes[3]
        assert granted_again.payload["again"] is True
        assert (granted_again.actor_id, granted_again.actor_name) == (admin_id, "it admin")
        assert granted_again.target_name == "it"
        assert found.changes[-1].payload == {"from": "consumer", "to": "reviewer",
                                             "source": "oidc_groups"}
        # The newest entry the person wrote: the role change on their own request.
        assert found.last_action_at == found.changes[-1].created_at
        # The admin's own history holds none of the person's changes.
        assert [c.action for c in _account(report, admin_id).changes] \
            == [ACTION_ACTOR_PROVISIONED]

    @pytest.mark.req("REQ-ACCOUNT-001")
    async def test_a_technical_account_is_marked_and_an_erased_one_has_no_name(self, pool):
        admin = caller("admin")
        robot = caller("contributor")
        robot_id = (await resolve_actor(pool, robot)).id
        await resolve_actor(pool, Caller(robot.sub, robot.username,
                                         [*robot.groups, SERVICE_ACCOUNT_GROUP]))
        leaver_id = (await resolve_actor(pool, caller("reviewer"))).id
        await identity.anonymize_actor(pool, admin, leaver_id)

        report = await account_report.report(pool, admin)

        marked = _account(report, robot_id)
        assert marked.is_service_account is True
        assert marked.changes[-1].action == ACTION_ACTOR_SERVICE_ACCOUNT_CHANGED
        erased = _account(report, leaver_id)
        assert (erased.name, erased.is_anonymized, erased.role) == (None, True, "reviewer")
        assert erased.anonymized_at is not None
        assert erased.changes[-1].action == ACTION_ACTOR_ANONYMIZED
        # Who erased it is named; whom it erased is not.
        assert erased.changes[-1].actor_name == "it admin"

    async def test_changes_since_narrows_the_changes_not_the_memberships(self, pool):
        admin = caller("admin")
        person_id = (await resolve_actor(pool, caller("consumer"))).id
        scope = await _scope(pool)
        await scopes.add_member(pool, admin, scope,
                                ScopeMemberCreate(actor_id=person_id, role="consumer"))
        later = await pool.fetchval("SELECT now()") + timedelta(seconds=1)
        report = await account_report.report(pool, admin, changes_since=later)
        found = _account(report, person_id)
        assert found.changes == []
        assert [p.scope_id for p in found.scope_memberships] == [scope]
        assert report.changes_since == later


class TestWhoTakesIt:
    @pytest.mark.req("REQ-ACCOUNT-002")
    async def test_every_retrieval_is_recorded_with_format_and_count(self, pool):
        admin = caller("admin")
        admin_id = (await resolve_actor(pool, admin)).id
        report = await account_report.report(pool, admin, report_format="csv")
        (record,) = await _records_by(pool, admin_id)
        assert record["payload"] == {"format": "csv", "changes_since": None,
                                     "accounts": len(report.accounts)}
        await account_report.report(pool, admin)
        assert len(await _records_by(pool, admin_id)) == 2

    @pytest.mark.req("REQ-ACCOUNT-002")
    async def test_a_reviewer_and_a_technical_admin_get_nothing_and_leave_no_record(self, pool):
        reviewer = caller("reviewer")
        reviewer_id = (await resolve_actor(pool, reviewer)).id
        with pytest.raises(AccessDenied):
            await account_report.report(pool, reviewer)
        robot = Caller(f"it-robot-{uuid4().hex}", "it robot",
                       ["chy-admins", SERVICE_ACCOUNT_GROUP])
        robot_id = (await resolve_actor(pool, robot)).id
        with pytest.raises(ServiceAccountMayNotReviewAccounts):
            await account_report.report(pool, robot)
        assert await _records_by(pool, reviewer_id) == []
        assert await _records_by(pool, robot_id) == []
