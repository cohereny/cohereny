"""
kernel/errors.py

What can go wrong in the kernel, expressed without HTTP (ADR-030, CHY-101).

`core/authz.py` raised `HTTPException` — three times. That put a status code
decision inside the rules and made the rules unusable outside a request: a CLI
that wanted to check a role got a 403 object it had no idea what to do with.
The boundary guard flags it as "HTTPException below the transport layer".

The mapping to status codes now lives in api/main.py, where HTTP exists. The
codes are unchanged; only the place where they are chosen has moved.
"""
from __future__ import annotations


class KernelError(Exception):
    """Base class, so the transport layer can catch the family in one handler."""


class AccessDenied(KernelError):
    """The caller is known and is not permitted to do this."""

    def __init__(self, required: str, actual: str) -> None:
        self.required = required
        self.actual = actual
        super().__init__(f"Role '{required}' or higher required (caller has '{actual}')")


class ActorGone(KernelError):
    """The actor row vanished between resolving it and locking it.

    Reachable only if someone deleted the row mid-request. Kept distinct from
    AccessDenied because the cause is different even though both end in 403 —
    a caller who reads "actor no longer exists" knows to stop retrying.
    """

    def __init__(self) -> None:
        super().__init__("Actor no longer exists")


class ActorStateInconsistent(KernelError):
    """An anonymized row still carries an idp_sub, which the schema forbids.

    Migration 010 has a CHECK against exactly this. If it is ever raised, the
    database is in a state its own constraints rule out — that is a corruption
    report, not a race, and it deserves its own status code (409) rather than
    being folded into a generic failure.
    """

    def __init__(self) -> None:
        super().__init__("Actor record for this subject is in an inconsistent state.")


class ActorNotFound(KernelError):
    """No actor row with this id.

    Distinct from ActorGone, which means the row vanished mid-request: this one
    means the caller named an id that was never there.
    """

    def __init__(self) -> None:
        super().__init__("Actor not found")


class LastAdminProtected(KernelError):
    """Refusing to anonymize the only remaining active admin.

    The original reason was "clearing idp_sub means no JWT can ever match that
    row again". Since CHY-33 that is no longer true — the person would be
    provisioned as a new actor on their next request, with the role their
    groups give them.

    The guard stays for a better reason. Whether the admin comes back depends
    on the group mapping in Authentik: a system outside this transaction, which
    may not be configured, may have removed them at the same moment, or may not
    send groups at all. Making "can anyone still administer this installation"
    depend on that is not a bet worth taking when refusing costs one 409 and a
    sentence of explanation. `cc actor set-role` is the way back.
    """

    def __init__(self) -> None:
        super().__init__(
            "Refusing to anonymize the last active admin — the way back depends "
            "on a group mapping outside this system. Appoint another admin first."
        )


class UnknownRole(KernelError):
    """A role name that is not one of the five.

    kernel/roles.py is the single vocabulary. Every caller that used to carry
    its own list — the CLI did — is a second answer to the same question.
    """

    def __init__(self, role: str) -> None:
        self.role = role
        super().__init__(f"Unknown role {role!r}")


class ActorAnonymized(KernelError):
    """Refusing to reactivate an erased identity.

    An anonymized actor keeps its row so the audit log stays consistent, but
    the subject is gone. Bringing it back through the administrative door would
    undo the erasure the row is evidence of (GDPR Art. 17, ADR-025). A new
    subject is the way forward.
    """

    def __init__(self, idp_sub: str) -> None:
        self.idp_sub = idp_sub
        super().__init__(
            f"Actor {idp_sub!r} exists but is anonymized — refusing to "
            f"reactivate an erased identity. Provision a new subject instead."
        )


class ScopeNotFound(KernelError):
    """No scope with this id.

    Lived in contexts/repository/errors.py until CHY-121, because composition
    was the first thing that noticed a missing scope. `scope_nodes` belongs to
    the kernel, so the error does too — and there is now one of it rather than
    two that mean the same.

    A dedicated type rather than LookupError, which was the first attempt:
    KeyError and IndexError both inherit from it, so `except LookupError` in
    the endpoints turned any missing dictionary key inside the composition into
    a 404 saying the scope was unknown. A programming error disguised as a
    routine "not found" is the worst kind — it looks like data and gets
    investigated as data.
    """

    def __init__(self, scope_id: object = None) -> None:
        self.scope_id = scope_id
        super().__init__(
            f"Scope not found: {scope_id}" if scope_id is not None else "Scope not found"
        )


class ParentScopeNotFound(KernelError):
    """The parent a new scope was to hang under does not exist.

    Distinct from ScopeNotFound so the message can say which of the two ids the
    caller got wrong.
    """

    def __init__(self, parent_id: object) -> None:
        self.parent_id = parent_id
        super().__init__(f"Parent scope {parent_id} does not exist.")


class ScopeLoosensRiskClass(KernelError):
    """A scope would classify direct model calls looser than its ancestors do.

    Refused for the reason a looser data class is (ScopeLoosensPrivacy): the
    strictest class on the chain applies, so the looser one would be stored,
    shown and have no effect (CHY-199).
    """

    def __init__(self, declared: str, inherited: str) -> None:
        self.declared = declared
        self.inherited = inherited
        super().__init__(
            f"This scope would classify direct model calls as {declared!r}, but a "
            f"scope above it classifies them as {inherited!r}. A scope may be "
            f"stricter than the scopes above it, never looser — theirs would still "
            f"apply, and the classification would say something untrue."
        )


class ScopeLoosensSampleRate(KernelError):
    """A scope would draw a smaller share of direct calls than its ancestors do.

    The same rule as the class (CHY-269): along the chain the highest share
    applies, so a lower one would be stored, shown and have no effect.
    """

    def __init__(self, declared: float, inherited: float) -> None:
        self.declared = declared
        self.inherited = inherited
        super().__init__(
            f"This scope would draw {declared} of direct calls for review, but a scope "
            f"above it draws {inherited}. A scope may check more than the scopes above "
            f"it, never less — theirs would still apply."
        )


class ScopeLoosensPrivacy(KernelError):
    """A new scope declares a looser data class than its parent holds.

    Refused rather than stored. The strictest class on the chain wins, so the
    looser value would be ineffective — and a value that is stored, shown, and
    has no effect tells whoever reads it something false about where the data
    in that scope may go (CHY-160).
    """

    def __init__(self, declared: str, inherited: str) -> None:
        self.declared = declared
        self.inherited = inherited
        super().__init__(
            f"This scope would declare its data as {declared!r}, but its parent "
            f"holds {inherited!r} data. A scope may be stricter than its parent, "
            f"never looser — the parent's class would still apply, and the "
            f"declaration would say something untrue."
        )


class MembershipExists(KernelError):
    """This actor already holds a current role in this scope.

    The unique index on current memberships (migration 051; UNIQUE from 001
    before it) is the rule; this only translates it. Checking first would be a
    second round trip and a race.
    """

    def __init__(self, actor_id: object) -> None:
        self.actor_id = actor_id
        super().__init__(
            f"Actor {actor_id} already holds a role in this scope. "
            f"To change it, revoke the membership and grant a new one."
        )


class MemberManagementDenied(KernelError):
    """The caller may not manage the members of this scope (CHY-256).

    Two ways in: `admin` of the installation, or a current membership with
    role `scope_admin` in this scope or in one above it — a project lead
    manages the project and its sub-projects, not the team above and not the
    project next door. `AccessDenied` would say "role admin required", and
    that is only half the rule; a project lead reading it would look in the
    wrong place.
    """

    def __init__(self, actual: str) -> None:
        self.actual = actual
        super().__init__(
            f"Managing the members of this scope takes admin of the installation, or a "
            f"current membership with role 'scope_admin' in this scope or one above it "
            f"(caller has role '{actual}' and no such membership)."
        )


class MembershipNotFound(KernelError):
    """The actor holds no current membership in this scope — nothing to revoke (CHY-256).

    A 404 rather than a quiet success or a 409, for the reason the review areas
    give: revoking somebody who does not belong usually means the wrong scope
    or the wrong person, and the caller should learn that. A second revocation
    lands here too — the first one ended the membership, so the thing addressed
    no longer exists; 409 would claim a conflict of state where there is none.
    """

    def __init__(self, actor_id: object) -> None:
        self.actor_id = actor_id
        super().__init__(
            f"Actor {actor_id} holds no current membership in this scope."
        )


class ReviewAreaNotFound(KernelError):
    """No area of this name on this scope (CHY-180).

    Members are added on the scope that defines the area, not on one below it
    that only inherits it: whoever maintains the competence order of the bank
    does so where it is written down.
    """

    def __init__(self, scope_id: object, name: str) -> None:
        self.scope_id = scope_id
        self.name = name
        super().__init__(f"Scope {scope_id} defines no review area {name!r}.")


class ReviewAreaExists(KernelError):
    """This scope already defines an area of this name. UNIQUE (scope_id, name)."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"This scope already defines the review area {name!r}.")


class AreaMembershipExists(KernelError):
    """The actor is already a current member of this area."""

    def __init__(self, actor_id: object, name: str) -> None:
        self.actor_id = actor_id
        self.name = name
        super().__init__(f"Actor {actor_id} already belongs to the review area {name!r}.")


class AreaMembershipNotFound(KernelError):
    """The actor is not a current member of this area — nothing to revoke.

    A 404 rather than a quiet success, as for a retention override: revoking
    somebody who does not belong usually means the wrong area was named.
    """

    def __init__(self, actor_id: object, name: str) -> None:
        self.actor_id = actor_id
        self.name = name
        super().__init__(f"Actor {actor_id} is not a current member of the review area {name!r}.")


class HighRiskPeriodTooShort(KernelError):
    """A high-risk workflow and a period under six months would meet (CHY-266).

    Art. 26(6) AI Act: whoever deploys a high-risk AI system keeps its logs
    for at least six months. Decided by Thomas, 10.11.2026: in a scope with an
    active workflow classified `high` — or not classified, which counts as
    `high` (ADR-050) — neither the run trace nor the run content may be kept
    for less than 183 days. Refused when a workflow would be activated into
    such a scope, and when a period would be shortened below it there. A
    conflict with the installation's state, so 409 — retrying changes nothing.

    `shortfalls` maps each scope to the classes that fall short and the days
    they would have.
    """

    def __init__(self, shortfalls: dict, minimum: int, *, activating: bool) -> None:
        self.shortfalls = shortfalls
        self.minimum = minimum
        parts = "; ".join(
            f"scope {scope_id}: " + ", ".join(f"{cls} {days} days" for cls, days in classes.items())
            for scope_id, classes in shortfalls.items()
        )
        if activating:
            message = (
                f"This workflow counts as high-risk (risk_class high, or none), and its scope "
                f"keeps logs for less than {minimum} days ({parts}). The AI Act asks a "
                f"deployer to keep them at least six months (Art. 26(6)): set run_trace and "
                f"run_content to at least {minimum} days there "
                f"(PUT /v1/admin/retention/{{class}}), then activate."
            )
        else:
            message = (
                f"An active workflow that counts as high-risk (risk_class high, or none) "
                f"would keep its logs for less than {minimum} days ({parts}). The AI Act asks "
                f"a deployer to keep them at least six months (Art. 26(6)). Keep at least "
                f"{minimum} days there, or retire the workflow first."
            )
        super().__init__(message)


class RetentionOverrideNotFound(KernelError):
    """The scope has no period of its own for this retention class (CHY-17).

    A 404 rather than a quiet success: removing an override that is not there
    usually means the wrong scope was named, and the inherited period the
    caller expected to restore is already the one that applies.
    """

    def __init__(self, retention_class: str, scope_id: object) -> None:
        self.retention_class = retention_class
        self.scope_id = scope_id
        super().__init__(
            f"Scope {scope_id} has no period of its own for {retention_class}; "
            "it already inherits one."
        )


class InvalidIdentifiers(KernelError, ValueError):
    """What a caller named for redaction cannot be used (CHY-63).

    Also a ValueError, so that a pydantic validator turns it into a 422 without
    a handler of its own; the kernel mapping says 422 as well, for any path
    that raises it outside a request model. The runner turns it into a failed
    node: a run whose list is malformed must not send its data out unredacted.
    """


class RedactionRuleNotApprovable(KernelError):
    """A redaction rule that cannot become active, with the reason (CHY-63).

    Raised where a person is approving and the fix is cheap: a pattern that
    does not compile, a shipped rule switched off below the top of the tree, a
    loosening that does not declare itself. 422, like a routing rule that
    cannot be approved.
    """

    def __init__(self, block_id: object, reason: str) -> None:
        self.block_id = block_id
        self.reason = reason
        super().__init__(f"Redaction rule {block_id} cannot be approved: {reason}")


class MalformedRedactionRule(KernelError):
    """An active redaction rule that cannot be read (CHY-63).

    Reached only when a row became active without the check at approval. The
    call is refused rather than made without the rule: a rule that was meant
    to protect something and is silently skipped protects nothing. 500, like a
    malformed routing rule -- the fault is in the stored configuration, not in
    the request.
    """

    def __init__(self, block_id: object, reason: str) -> None:
        self.block_id = block_id
        self.reason = reason
        super().__init__(f"Redaction rule {block_id} cannot be read: {reason}")


class GxpModeAlreadyOn(KernelError):
    """The scope is in GxP mode already, itself or through a scope above (CHY-279).

    Nothing to request and nothing to approve: once on, the mode stays on, and
    a scope below a GxP scope is in it whether it asks or not. A 409 — the
    state of the installation refuses it, and asking again changes nothing.
    `enabled_by_scope_id` names where the switch was set, so a caller reading
    the refusal on a child learns that it was the parent.
    """

    def __init__(self, scope_id: object, enabled_by_scope_id: object) -> None:
        self.scope_id = scope_id
        self.enabled_by_scope_id = enabled_by_scope_id
        where = ("itself" if enabled_by_scope_id == scope_id
                 else f"scope {enabled_by_scope_id} above it")
        super().__init__(
            f"Scope {scope_id} is in GxP mode already, switched on at {where}. The "
            f"mode is never switched off; a scope that should be outside it is a "
            f"new scope."
        )


class GxpModeRequestPending(KernelError):
    """A request to switch this scope into GxP mode is open already (CHY-279).

    One request at a time: a second one would leave two open and make it
    unclear which an approval answers. The way forward is the approval of the
    open one by a second person. 409, like a membership granted twice.
    """

    def __init__(self, scope_id: object, request_id: object, requested_by: object) -> None:
        self.scope_id = scope_id
        self.request_id = request_id
        self.requested_by = requested_by
        super().__init__(
            f"Scope {scope_id} has an open request for GxP mode ({request_id}, by actor "
            f"{requested_by}). A second person approves it with "
            f"POST /v1/scopes/{scope_id}/gxp-mode/approval."
        )


class GxpModeRequestNotFound(KernelError):
    """Nothing to approve: no open request for GxP mode on this scope (CHY-279).

    A 404 rather than a quiet success or an approval out of thin air: the
    switch needs two decisions, and the first one is missing.
    """

    def __init__(self, scope_id: object) -> None:
        self.scope_id = scope_id
        super().__init__(
            f"Scope {scope_id} has no open request for GxP mode. One person requests it "
            f"with POST /v1/scopes/{scope_id}/gxp-mode/request, another approves."
        )


class GxpModeSecondPersonRequired(KernelError):
    """The person approving GxP mode is the person who requested it (CHY-279).

    Four eyes, as for a block that lets data leave the installation (ADR-045):
    the second decision is a second person's. 403 — the caller may approve,
    only not their own request. Unlike a data-flow block there is no single-
    operator exception: a scope whose GxP mode one person switched on alone
    would carry a claim its records could not support.
    """

    def __init__(self, scope_id: object) -> None:
        self.scope_id = scope_id
        super().__init__(
            f"The request for GxP mode on scope {scope_id} is your own. A different "
            f"person approves it; four eyes are the point of the two steps."
        )


class ServiceAccountMayNotSwitchGxpMode(KernelError):
    """A technical account tried to request, approve or withdraw GxP mode (CHY-279).

    A CI account holds the role its jobs need and is still not a person
    (ADR-045 point 6). Switching a scope into GxP mode is a decision somebody
    answers for, on both sides — and a technical account as either of the two
    would make four eyes two. 403, like ServiceAccountMayNotApprove for blocks
    and ServiceAccountMayNotDecide at a gate.
    """

    def __init__(self) -> None:
        super().__init__(
            "A technical account (group chy-service-accounts) neither requests, "
            "approves nor withdraws GxP mode. Each of these decisions is a person's."
        )


class GxpModeRequestWithdrawn(KernelError):
    """The newest request for GxP mode on this scope was withdrawn (CHY-279).

    Nothing left to approve and nothing left to withdraw: a withdrawn request
    is closed, and it stays closed — the withdrawal is a row, not a state that
    flips back. A 409: the way forward is a new request, not the same call
    again.
    """

    def __init__(self, scope_id: object, request_id: object) -> None:
        self.scope_id = scope_id
        self.request_id = request_id
        super().__init__(
            f"The request for GxP mode on scope {scope_id} ({request_id}) was withdrawn. "
            f"It can be neither approved nor withdrawn again; a new request starts over "
            f"with POST /v1/scopes/{scope_id}/gxp-mode/request."
        )


class ReasonCarriesIdentifiers(KernelError):
    """A free-text reason bound for the audit log looks like it carries personal data (CHY-279).

    The audit log is kept for good, and a reason written into it is kept with
    it. So before such a reason is stored, the shipped redaction rules read it
    (kernel.redaction.identifier_categories_in): an e-mail address, an IBAN, a
    phone number, a tax id, a health insurance number, a labelled date of
    birth. Found, the request is refused and nothing is written — the person
    rewrites the note without it. 422: the body is the problem, and the way
    out is a different body.

    What the rules do not find is not found: a name without a list (CHY-235).
    The refusal is a wall against the cases it names, not a proof of absence.
    `categories` are the rule names, `found` the readable phrase for them.
    """

    def __init__(self, categories: tuple[str, ...], found: str) -> None:
        self.categories = categories
        self.found = found
        super().__init__(
            f"The reason contains what looks like {found} — an administrative note "
            f"must not carry personal data. Remove it and send again."
        )


# ── GxP mode: a reason at every decision, and periods somebody set (CHY-283, CHY-302) ──

class ReasonRequiredInGxpMode(KernelError):
    """A decision or change in a GxP scope came without a reason (CHY-283).

    Annex 11 §9 asks that the reason of a GMP-relevant change is documented;
    outside GxP mode a reason is offered, in it the API refuses to go on
    without one. Whitespace is not a reason. 422: the body is the problem, and
    the way out is the same request with the reason in it.

    `what` names the decision as the sentence needs it ("a decision at a
    gate"), `field` where the reason is sent.
    """

    def __init__(self, what: str, *, field: str = "reason") -> None:
        self.what = what
        self.field = field
        super().__init__(
            f"This scope is in GxP mode: {what} needs a reason. Send it in `{field}`."
        )


def _scopes(scope_ids) -> str:
    """Scope ids as a refusal lists them, in one order whatever set they came from."""
    return ", ".join(sorted(str(scope_id) for scope_id in scope_ids))


def _days(days: int | None) -> str:
    """A period as a sentence says it; None keeps without limit."""
    return "without limit" if days is None else f"{days} days"


class GxpContentPeriodNotSet(KernelError):
    """A GxP scope would run a workflow on the shipped content period (CHY-302).

    Decided by Thomas, 11.11.2026 (E3): GxP mode asks for no fixed number of
    days — how long a record is kept is the regulated user's to decide, per
    kind of record. What the product prevents is that the default it ships (30
    days) applies without anybody having decided it: reasons at a gate and the
    outputs a reviewer judged are run content, and gone when that period ends.

    Raised on three occasions, and the sentence says which: `activating` a
    workflow in such a scope, `switching` GxP mode on above an active workflow,
    and `changing` a period so that an active workflow falls back to the
    default. A conflict with the installation's state, so 409.
    """

    def __init__(self, scope_ids, *, occasion: str) -> None:
        self.scope_ids = sorted(scope_ids, key=str)
        self.occasion = occasion
        opening = {
            "activating": "This workflow's scope is in GxP mode, and nobody has set how long "
                          "the content of its runs is kept",
            "switching": "GxP mode would apply to active workflows whose scope keeps run "
                         "content for the shipped default",
            "changing": "The change would leave active workflows in GxP mode on the shipped "
                        "default for run content",
        }[occasion]
        super().__init__(
            f"{opening} (scope {_scopes(scope_ids)}). In GxP mode the period is a decision, "
            f"not a default: set run_content for the scope, a scope above it or the "
            f"installation (PUT /v1/admin/retention/run_content, with a reason), then try again."
        )


class GxpTraceShorterThanContent(KernelError):
    """In a GxP scope the run trace would be gone before the run content (CHY-302).

    The trace is the row: who started the run, who decided at the gate. The
    content hangs on it, so a trace deleted first takes the content along
    before its own period ends — and the record of who decided would not live
    as long as what was decided (21 CFR 11.10(e): the audit trail is kept at
    least as long as the record). 409.

    `shortfalls` maps each scope to (trace days, content days); None keeps
    without limit.
    """

    def __init__(self, shortfalls: dict, *, occasion: str) -> None:
        self.shortfalls = shortfalls
        self.occasion = occasion
        parts = "; ".join(
            f"scope {scope_id}: run_trace {_days(trace)}, run_content {_days(content)}"
            for scope_id, (trace, content) in sorted(shortfalls.items(), key=lambda i: str(i[0]))
        )
        opening = {
            "activating": "This workflow's scope is in GxP mode and keeps the run trace for "
                          "less time than the run content",
            "switching": "GxP mode would apply to scopes that keep the run trace for less "
                         "time than the run content",
            "changing": "The change would keep the run trace of a scope in GxP mode for less "
                        "time than its run content",
        }[occasion]
        super().__init__(
            f"{opening} ({parts}). Keep run_trace at least as long as run_content there "
            f"(PUT /v1/admin/retention/run_trace)."
        )


class GxpPeriodShortened(KernelError):
    """A period would get shorter under an active workflow in GxP mode (CHY-302).

    A period that was set is what the runs of that workflow were started
    under; cutting it while the workflow is in service would let records go
    earlier than whoever set it decided. Lengthening is always taken. 409 —
    the way out is to keep the period, or to retire the workflow first.

    `shortened` maps each scope to the classes that would shrink, each as
    (days before, days after).
    """

    def __init__(self, shortened: dict) -> None:
        self.shortened = shortened
        parts = "; ".join(
            f"scope {scope_id}: " + ", ".join(
                f"{retention_class} from {_days(old)} to {_days(new)}"
                for retention_class, (old, new) in classes.items())
            for scope_id, classes in sorted(shortened.items(), key=lambda i: str(i[0]))
        )
        super().__init__(
            f"An active workflow in GxP mode would keep its runs for less time than now "
            f"({parts}). In GxP mode a period is lengthened, not shortened, while a workflow "
            f"is active there: keep it, or retire the workflow first."
        )


# ── CHY-286: paging by key ────────────────────────────────────────────────────

class CursorUnknown(KernelError):
    """The entry a page should continue after does not exist for this caller.

    Raised by the audit search and by the run list (CHY-286) when `after` names
    no audit entry, or no run the caller sees. Refused rather than answered
    with an empty page: an empty page means "nothing further", and a cursor
    that names nothing would make a mistyped id look like the end of the trail.
    A run outside the caller's view gets the same answer as one that does not
    exist, so the refusal says nothing about runs elsewhere. 422, as for any
    query parameter that cannot be used.
    """

    def __init__(self, what: str) -> None:
        self.what = what
        super().__init__(
            f"No {what} with this id to continue after. Pass the id of the last item of "
            f"the previous page, unchanged."
        )

    @classmethod
    def audit_entry(cls) -> CursorUnknown:
        return cls("audit entry")

    @classmethod
    def run(cls) -> CursorUnknown:
        return cls("run")


# ── CHY-288: the account review ───────────────────────────────────────────────

class ServiceAccountMayNotReviewAccounts(KernelError):
    """A technical account asked for the account report (CHY-288).

    The periodic review of who has access is a person's task (PIC/S PI 041-1
    §9.5): somebody looks at the list and answers for what stays. The report
    holds every account, its memberships and their history at once; handed to
    an automation, that copy goes wherever the automation writes, and no person
    has looked. Refused even with the role `admin` — as a technical account
    neither approves nor decides at a gate. 403.
    """

    def __init__(self) -> None:
        super().__init__(
            "A technical account (group chy-service-accounts) does not take the account "
            "report. Reviewing who has access is a person's task; sign in as one."
        )
