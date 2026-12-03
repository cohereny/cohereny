"""
kernel/schema.py

Transport shapes of the kernel (ADR-030, CHY-123).

Moved here from `domain/actor.py`. The kernel owns `actors`, so it owns the
shapes that describe them; `domain/` was a shared folder every zone reached
into, which is exactly the coupling ADR-030 dissolves.

`AuditLogEntry` is not here but in `kernel/audit.py`, next to the function that
writes the rows it describes — the audit log is one subject and reads better in
one file.

Two subjects live here, and both belong to the kernel: **actors** and
**scopes** (`domain/actor.py` with CHY-123, `domain/scope.py` with CHY-121).
They are one file rather than two because the layout has one `schema.py` per
zone — the same call as in `contexts/repository/`.

An actor is the internal identity of whoever acts. The identity provider knows
a subject; this row is what the audit log, the scope memberships and every
foreign key point at. The two are joined in `kernel/identity.py` and separated
again by an erasure (GDPR Art. 17), which clears the provider's subject and
keeps the row.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Literal, get_args
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from kernel.roles import MembershipRole, Role

# The roles come from domain/roles.py; they are not restated here.
#
# The old comment claimed this was "the single place to change when a role is
# added". It was not — the same alias, with the same list written out, also sat
# in domain/scope.py, and the ranking and the group mapping were two more
# copies. The consolidation in INFRA-92 caught the latter two and missed these,
# because it looked where roles were *used* rather than where they were
# *named*.
#
# Pydantic validates a StrEnum against its members, so nothing changes for
# callers: Role.ADMIN == "admin" is true.
ActorRole = Role

# What display_name is set to on erasure. A fixed string rather than something
# derived from the old name — a derivation would leak what it is meant to remove.
ANONYMIZED_DISPLAY_NAME = "[anonym]"


class Actor(BaseModel):
    """An actor as stored, including its anonymization state."""

    id: UUID
    idp_sub: str | None = Field(
        default=None,
        description="Authentik subject. NULL for local actors and anonymized ones.",
    )
    display_name: str
    role: ActorRole
    created_at: datetime
    is_anonymized: bool = False
    anonymized_at: datetime | None = None

    @model_validator(mode="after")
    def _anonymization_is_consistent(self) -> Actor:
        """Mirror the database CHECK constraints from migration 010.

        Duplicated deliberately. The database is the authority, but a model that
        can represent a state the database rejects turns a clear constraint
        violation into a confusing one — and lets a test construct an actor that
        could never exist.
        """
        if self.is_anonymized:
            if self.anonymized_at is None:
                raise ValueError(
                    "is_anonymized is set but anonymized_at is missing; the time of "
                    "erasure is evidence for the GDPR Art. 12(3) deadline"
                )
            if self.idp_sub is not None:
                raise ValueError(
                    "an anonymized actor must not carry an idp_sub — severing the "
                    "identity link is the point of the erasure"
                )
        elif self.anonymized_at is not None:
            raise ValueError(
                "anonymized_at is set but is_anonymized is False; an erasure cannot "
                "have a date and not have happened"
            )
        return self

    @property
    def is_identifiable(self) -> bool:
        """True when this actor can still be traced back to a person.

        A local actor without an idp_sub is not identifiable through the IdP, but
        its display_name may still name someone — so this asks about the IdP link
        specifically, not about the absence of all personal data.
        """
        return self.idp_sub is not None


class ActorOut(BaseModel):
    """Actor as returned by the API.

    `idp_sub` is deliberately absent: it is the IdP's identifier for a person and
    has no use outside authentication. Withholding it keeps the erasure surface
    small — there is no point anonymizing a column that was handed out earlier.
    """

    id: UUID
    display_name: str
    role: ActorRole
    created_at: datetime
    is_anonymized: bool
    anonymized_at: datetime | None = None

    @classmethod
    def from_actor(cls, actor: Actor) -> ActorOut:
        return cls(
            id=actor.id,
            display_name=actor.display_name,
            role=actor.role,
            created_at=actor.created_at,
            is_anonymized=actor.is_anonymized,
            anonymized_at=actor.anonymized_at,
        )


class AnonymizeResult(BaseModel):
    """Outcome of an erasure request.

    `already_anonymized` distinguishes "we did it just now" from "it was already
    done". Both are a success for the requester — repeating the request must not
    fail — but only the first is a state change worth writing to the audit log.
    """

    actor_id: UUID
    is_anonymized: bool = True
    anonymized_at: datetime
    already_anonymized: bool = False


# ── Scopes: the tree everything else is addressed in ────────────────────────


# ltree label convention, per ADR-008 (CHY-59): `{node_type}_{uuid}` with the
# UUID's hyphens turned into underscores, dots separating levels:
#
#     org_acme.team_it.project_study
#
# Deliberately stricter than what PostgreSQL accepts. ADR-008 justifies the
# underscore rule with "ltree labels are [A-Za-z0-9_] only" -- that stopped
# being true in PostgreSQL 16, which allows hyphens (verified 2026-08-07:
# 'org_acme.team-it'::ltree parses without complaint). The convention still
# stands, but for consistency now, not because the database enforces it.
# Validating here keeps one spelling of a scope path rather than two that
# silently address different rows.
_LABEL_RE = re.compile(r"^[A-Za-z0-9_]+$")
_PATH_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$")


def scope_label(node_type: str, node_id: UUID | str) -> str:
    """Build a single ltree label. Mirrors the SQL function cc_scope_label().

    Two implementations of one convention drift, and a drifted scope label is
    invisible: the lookup simply returns nothing. Both are covered by
    tests/test_scope_path.py.
    """
    return f"{node_type}_{str(node_id).replace('-', '_')}"

ScopeNodeType = Literal["org", "team", "workspace", "project", "sub_project", "personal"]

#: The largest value of a PostgreSQL INTEGER — the type of every version,
#: limit and counter column in the schema. Request fields that reach such a
#: column carry it as `le=` (CHY-165): without it an out-of-range value went
#: all the way to asyncpg, overflowed, and came back as a 500 for what was the
#: caller's mistake. Schemathesis found it with `page=2226…` on the first run.
#: One constant rather than the literal in six places, so the bound and its
#: reason are in one spot.
PG_INT_MAX = 2_147_483_647

#: Classes of data, low to high (CHY-160). The kernel owns the vocabulary
#: because two zones use it: a scope declares its class here, and the router
#: compares it with each model's ceiling (router/config.py imports this). It
#: lived in router/config.py alone until the scope needed it — a second copy
#: in the kernel would have been two lists that could drift.
PrivacyLevel = Literal["public", "internal", "confidential", "critical"]
PRIVACY_LEVELS: tuple[str, ...] = get_args(PrivacyLevel)

#: How risky direct model calls in a scope are (CHY-199, ADR-050), weakest
#: first. The three classes a workflow carries (migration 044); a scope where
#: nobody classified direct calls counts as `high`, as an unclassified workflow.
RiskClass = Literal["minimal", "limited", "high"]
RISK_CLASSES: tuple[str, ...] = get_args(RiskClass)

#: A share drawn for review is stored as NUMERIC(4, 3) — at a sample gate
#: (migration 045) and for direct calls (048): three decimal places, so the
#: smallest share there is is one in a thousand.
SMALLEST_SHARE = 0.001


def share_as_stored(rate: float | None) -> float | None:
    """A share drawn for review, as its column keeps it — or a ValueError.

    Refused rather than rounded: 0.0505 would be kept as 0.051 and nobody told,
    and a share small enough to round to 0 broke the CHECK — a 500 for direct
    calls (CHY-269), a misleading 422 at a sample gate (CHY-276). One rule for
    both places, so the two cannot drift. The lower bound itself is the
    caller's `ge=SMALLEST_SHARE`, which puts it into the contract too.
    """
    if rate is not None and round(rate, 3) != rate:
        msg = "a share has at most three decimal places, as it is stored (0.001 to 1)"
        raise ValueError(msg)
    return rate
# Second copy of the alias from domain/actor.py, list and all. Both are gone;
# the roles live in domain/roles.py (INFRA-92).
ActorRole = Role


class ScopeNode(BaseModel):
    """A node in the scope tree — represents an organizational or project level.

    scope_path is the full path from the root, stored as an ltree column in
    PostgreSQL (migration 009). Enables hierarchy queries without recursive
    CTEs: descendants via `scope_path <@ $1`, ancestors via `scope_path @> $1`.

    It is a dot-separated string, not a list -- that is what the driver returns
    for an ltree column, and splitting it here would mean joining it again for
    every query. Use .labels when the parts are needed.

    parent_id=None means root node (org level).
    """

    id: UUID
    scope_path: str
    node_type: ScopeNodeType
    name: str
    description: str | None = None
    parent_id: UUID | None = None
    #: Declared at this node, or None. Not the effective class — that is the
    #: strictest on the ancestor chain (kernel.scopes.effective_privacy_level).
    privacy_level: PrivacyLevel | None = None
    created_by: UUID | None = None
    created_at: datetime

    @field_validator("scope_path")
    @classmethod
    def _valid_ltree_path(cls, v: str) -> str:
        if not _PATH_RE.match(v):
            raise ValueError(
                f"scope_path {v!r} is not a valid ltree path per ADR-008 — "
                "dot-separated labels of [A-Za-z0-9_]. Build labels with scope_label()."
            )
        return v

    @property
    def labels(self) -> list[str]:
        """The path split into its levels, root first."""
        return self.scope_path.split(".")

    @property
    def depth(self) -> int:
        """Number of levels, matching ltree's nlevel()."""
        return len(self.labels)


class ScopeCreate(BaseModel):
    """What a caller may say when creating a scope.

    Deliberately no `scope_path`. The ltree path is derived from `parent_id`
    plus the new node's own id (ADR-008, CHY-59) — a client-supplied path can
    dismantle the hierarchy with a typo, and a wrong path does not fail loudly:
    the lookup simply returns nothing, which reads as "no context here".
    """

    name: str
    node_type: ScopeNodeType
    description: str | None = None
    parent_id: UUID | None = None
    privacy_level: PrivacyLevel | None = Field(
        default=None,
        description="The class of data this scope holds. Omit it to inherit: the "
                    "effective class is the strictest on the ancestor chain, and "
                    "critical when nobody declared one. May not be looser than "
                    "the parent's effective class (CHY-160).",
    )

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, v: str) -> str:
        if not v.strip():
            msg = "name must not be blank"
            raise ValueError(msg)
        return v.strip()


class ScopeMemberCreate(BaseModel):
    """Grant an actor a role inside one scope.

    The role vocabulary is `MembershipRole` from kernel/roles.py, and the CHECK
    on scope_memberships.role lists the same six values (migration 051). Since
    CHY-92 a membership grants something: the runs of the scope's workflows and
    of every scope below it become visible to the member (migration 035).

    The role inside the scope does one thing (CHY-256): `scope_admin` means
    "manages the members of this scope and of everything below it" — adds and
    revokes them, `scope_admin` memberships included, so a project lead may
    name a sub-project lead. It is not admin of the installation and gives no
    other right: gate decisions, roles, periods and the audit log follow the
    installation role (kernel/access.py). The other five values are recorded
    and do nothing yet.
    """

    actor_id: UUID
    role: MembershipRole


class ScopeMembership(BaseModel):
    """One period of a person in a scope (CHY-256).

    Current while `revoked_at` is NULL. A revoked membership keeps its row with
    the date and the person who revoked it, as a review-area membership does
    (CHY-180): the runs the member saw under it stay provable, and the account
    review (CHY-288) reads "granted when, by whom; revoked when, by whom" from
    here. Granted again, a new row — so one person may appear twice in a
    scope's list, once revoked and once current.

    Revoked rows are shown to `admin` of the installation only
    (`include_revoked`): who had access where and when is personal data.
    `role` is the role in the scope — `scope_admin` manages its members and
    those of every scope below, nothing more; see ScopeMemberCreate.
    """

    actor_id: UUID
    role: MembershipRole
    granted_at: datetime
    granted_by: UUID | None = None
    revoked_at: datetime | None = None
    revoked_by: UUID | None = None


class MembershipOut(BaseModel):
    """One scope the caller currently belongs to, and the role recorded there.

    Revoked memberships are not listed here (CHY-256): `/v1/me` answers what
    the caller is, not what they were; the history is on the scope.
    """

    scope_id: UUID
    role: MembershipRole


class MeOut(BaseModel):
    """Who the caller is to Cohereny (CHY-92).

    `actor_id` is what an admin needs to add someone to a scope, and the API
    named it nowhere before: the identity provider knows a person by their
    subject, Cohereny by this id.
    """

    actor_id: UUID
    role: ActorRole
    is_service_account: bool
    memberships: list[MembershipOut]


# ── GxP mode (CHY-279) ────────────────────────────────────────────────────────

class GxpModeRequest(BaseModel):
    """An open request to switch a scope into GxP mode: the first of two decisions."""

    id: UUID
    requested_by: UUID
    requested_at: datetime


#: The longest reason a withdrawal takes; the CHECK in migration 049 says the same.
GXP_WITHDRAWAL_REASON_MAX = 500


class GxpModeWithdrawal(BaseModel):
    """Drop an open request for GxP mode, with the reason.

    The reason is an administrative note — why the request is dropped — and
    is repeated in the audit log, which is kept for good. It is no place for
    personal data. The API reads it with the shipped redaction rules and
    refuses it where they find an identifier (ReasonCarriesIdentifiers, 422);
    a name nobody lists they do not find (CHY-235), so for that the person
    writing it is the only check.
    """

    reason: str = Field(
        min_length=1, max_length=GXP_WITHDRAWAL_REASON_MAX,
        description="Why the request is dropped, 1 to 500 characters, not blank. An "
                    "administrative note that lands in the audit log: no personal data. "
                    "Refused with 422 where it contains what looks like an e-mail "
                    "address, an IBAN, a phone number, a tax id, a health insurance "
                    "number or a labelled date of birth; names are not detected, so "
                    "leave them out yourself.",
    )

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, reason: str) -> str:
        """Whitespace is not a reason; the CHECK in migration 049 agrees, and a
        422 here is kinder than its violation."""
        if not reason.strip():
            msg = "reason must not be blank"
            raise ValueError(msg)
        return reason


class GxpModeState(BaseModel):
    """Whether a scope is in GxP mode, since when, and where that was decided.

    Read off the scope's ancestor chain, as the data class is: the mode is on
    where the scope itself or any scope above it was switched on, and it has
    no off. `pending_request` is the first half of a switch that is not yet
    complete — null where the mode is on, because there is nothing left to
    decide there.
    """

    scope_id: UUID
    enabled: bool = Field(
        description="True where this scope or a scope above it is in GxP mode. "
                    "Once true, it stays true.")
    enabled_since: datetime | None = Field(
        description="When the approval that switched it on was given; null while off.")
    enabled_by_scope_id: UUID | None = Field(
        description="The scope whose approval switched it on — this one, or the "
                    "highest ancestor in GxP mode; null while off.")
    inherited: bool = Field(
        description="True where the switch was set on a scope above this one.")
    pending_request: GxpModeRequest | None = Field(
        description="An open request on this scope that a second person has not "
                    "approved yet; null where there is none or the mode is on already.")


# ── review areas (CHY-180, ADR-050) ───────────────────────────────────────────

#: The name of a review area, as a gate names it in `review_areas`. The same
#: pattern as the CHECKs of migration 043, for the same reason as a document
#: name: a definition is written by people and read by a reviewer.
REVIEW_AREA_NAME = r"^[a-z][a-z0-9_]{0,62}$"


class ReviewAreaCreate(BaseModel):
    """An area that votes at a gate, defined on a scope and valid below it.

    Front office, back office, credit committee: the names are the
    organisation's. A gate names the areas whose vote it needs; each casts one.
    """

    name: str = Field(pattern=REVIEW_AREA_NAME, examples=["marktfolge"])


class ReviewAreaMemberCreate(BaseModel):
    """Add an actor to a review area. The id comes from `GET /v1/me`."""

    actor_id: UUID


class ReviewAreaMember(BaseModel):
    """One person in a review area. A revoked membership keeps its row and its
    date: a vote cast under it stays provable, and no new vote is accepted."""

    actor_id: UUID
    granted_at: datetime
    granted_by: UUID | None = None
    revoked_at: datetime | None = None
    revoked_by: UUID | None = None


class ReviewArea(BaseModel):
    """A review area of a scope, with its members, revoked ones included."""

    id: UUID
    scope_id: UUID
    name: str
    created_at: datetime
    created_by: UUID | None = None
    members: list[ReviewAreaMember] = []


# ── retention (CHY-17, ADR-046) ───────────────────────────────────────────────

#: The retention classes that take a period today. The CHECK on
#: retention_policies.retention_class lists the same two values;
#: tests/test_retention.py holds the two together.
ConfigurableRetentionClass = Literal["run_content", "run_trace"]

#: The longest finite period: a hundred years. Not PG_INT_MAX — a value that
#: fits the column still breaks the purge, whose `now() - make_interval(days =>
#: keep_days)` leaves the timestamp range long before int32 ends. Schemathesis
#: found the unbounded field on 05.11.2026 (1,204,274,781,580 days → 500). Longer
#: than a century is what `null` is for.
MAX_KEEP_DAYS = 36_500

#: The longest reason a period change takes (CHY-283). An administrative note,
#: as the reason of a withdrawn GxP request is; the audit log carries it for good.
RETENTION_REASON_MAX = 500


class RetentionPolicySet(BaseModel):
    """Set how long a retention class is kept — installation-wide or for one scope.

    `keep_days` is required and may be null: null keeps without limit, which a
    credit file can need. Leaving it out is a malformed request, not a way to
    say "unlimited" by accident.
    """

    scope_id: UUID | None = None
    keep_days: int | None = Field(..., ge=1, le=MAX_KEEP_DAYS)
    reason: str | None = Field(
        default=None, max_length=RETENTION_REASON_MAX,
        description="Why the period is set. Required where the change reaches a scope in "
                    "GxP mode — that scope, a scope above one, or the installation-wide "
                    "period while any scope is in GxP mode (CHY-283); optional otherwise. "
                    "Goes into the audit entry `retention.policy_changed` and is kept with "
                    "the audit log: no personal data. Refused with 422 where it contains "
                    "what looks like an e-mail address, an IBAN, a phone number, a tax id, a "
                    "health insurance number or a labelled date of birth; names are not "
                    "detected, so leave them out yourself.",
    )


class RetentionOverrideRemoval(BaseModel):
    """Take a scope's own period away, so the inherited one applies again —
    which scope, and why. The reason as in RetentionPolicySet (CHY-283)."""

    scope_id: UUID
    reason: str | None = Field(default=None, max_length=RETENTION_REASON_MAX)


class RetentionPolicy(BaseModel):
    """One stored period. `scope_id` null is the installation-wide one."""

    retention_class: ConfigurableRetentionClass
    scope_id: UUID | None
    keep_days: int | None
    set_by: UUID | None
    set_at: datetime


class RetentionTable(BaseModel):
    """A table of a retention class, and the columns that are its content."""

    table: str
    owner: str
    content_columns: list[str]


class RetentionClassOut(BaseModel):
    """One retention class as an operator or a supervisor reads it."""

    retention_class: str
    description: str
    #: What a purge does to it: clear the content columns, delete the rows, or
    #: nothing — with `reason` saying why nothing.
    action: Literal["clear", "delete", "none"]
    configurable: bool
    reason: str | None
    tables: list[RetentionTable]
    #: Stored periods: the installation-wide one first, then scope overrides.
    policies: list[RetentionPolicy]
    #: For the scope asked about: the period that applies there, and where it
    #: was declared (null: installation-wide). Absent without a scope.
    effective_keep_days: int | None = None
    effective_from_scope: UUID | None = None
    #: For the scope asked about: true where nobody set the period that applies
    #: — it is the one Cohereny shipped. In GxP mode no workflow is activated
    #: while this is true for `run_content` (CHY-302). Absent without a scope.
    effective_is_shipped_default: bool | None = None


class ExternalStoreOut(BaseModel):
    """Data Cohereny writes outside its own tables, and who keeps it how long."""

    name: str
    retention_class: str
    handled_by: str


class RetentionOverview(BaseModel):
    """Every retention class, every table in it, every period that is set."""

    scope_id: UUID | None
    classes: list[RetentionClassOut]
    external_stores: list[ExternalStoreOut]
    #: The newest `retention.purged` entry: when the purge last ran and what it
    #: removed. Null until it ran once — the periods are then set, not applied.
    last_purge_at: datetime | None = None
    last_purge_counts: dict[str, int] | None = None
