-- 049_gxp_mode.sql — the GxP mode of a scope (CHY-279)
--
-- A scope in GxP mode is one whose runs are evidence in a regulated process
-- (GMP/GLP/GCP; 21 CFR Part 11 for the signatures). The measures that follow
-- from it come each in their own change and ask one question of the kernel:
-- is this scope in GxP mode? This migration holds the answer and nothing of
-- the measures — a reason at every decision (CHY-283), the approval at a gate
-- as an electronic signature (CHY-280 to CHY-282), the separation of
-- administration and review (CHY-284), minimum retention periods (CHY-302).
--
-- Decided by Thomas, 11.11.2026:
--
--   - Switched on by `architect` or `admin`, with four eyes: one person asks,
--     a different person approves. A technical account (chy-service-accounts,
--     migration 029) does neither.
--   - Inherited: a scope below a GxP scope is a GxP scope. Below, the mode
--     can only be switched on, never off — the ratchet of the data class
--     (ADR-041) and of the risk class of direct calls (047).
--   - Once on, always on. There is no off switch; whoever wants out creates a
--     new scope. It applies at once, also to runs already waiting at a gate.
--
-- Three tables, all append-only, as every setting of a scope is: the request,
-- the approval and the withdrawal are decisions by people, and each keeps who
-- and when. The approval names the request's scope and requester again, bound
-- to the request by a composite foreign key, so that the second-person rule is
-- a CHECK over two columns of one row instead of a trigger that reads another
-- table — the database is the last wall, the application gives the readable
-- answer (kernel/gxp_mode.py).
--
-- `UNIQUE (scope_id)` on the approvals is the switch: a scope has at most one,
-- and the application holds SELECT and INSERT only, so no row that says "on"
-- can be changed or removed. Along the chain a scope is in GxP mode when it or
-- any ancestor has an approval; nothing on a lower scope can take that away.
--
-- A request that nobody approves can be withdrawn, with a reason, by the person
-- who asked or by an architect (decided by Thomas, 11.11.2026). The withdrawal
-- is a row of its own, never a change to the request. An open request is one
-- with neither an approval nor a withdrawal; only an open one is approved or
-- withdrawn, and after a withdrawal a new request may follow.
--
-- "Never approve a withdrawn request" is held by kernel/gxp_mode.py under the
-- scope's advisory lock, and not here. Two tables cannot exclude each other by
-- CHECK, UNIQUE or FOREIGN KEY. A second wall in the database would be
-- possible: a trigger that reads the other table and serialises by locking
-- the request row (SELECT ... FOR UPDATE) — but only with raised rights,
-- SECURITY DEFINER, because the application has no UPDATE right on
-- gxp_mode_requests and a row lock needs one. Every writer goes through
-- kernel/gxp_mode.py and takes the same lock per scope; decided by Thomas,
-- 11.11.2026, to leave it at that.
--
-- The reason of a withdrawal is kept here and repeated in the audit log, for
-- good. Before it is stored, kernel/gxp_mode.py reads it with the shipped
-- redaction rules (kernel/redaction.py) and refuses what looks like an
-- identifier; the CHECK below holds what the database can hold — present and
-- bounded.
--
-- Free of data migration: no scope is in GxP mode.

CREATE TABLE gxp_mode_requests (
    id           UUID        PRIMARY KEY DEFAULT uuid_generate_v4(),
    scope_id     UUID        NOT NULL REFERENCES scope_nodes (id),
    requested_by UUID        NOT NULL REFERENCES actors (id),
    requested_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    -- The targets of the approval's and the withdrawal's foreign keys:
    -- redundant to the primary key, and the reason both can carry the scope
    -- (and the approval the requester) consistently.
    UNIQUE (id, scope_id, requested_by),
    UNIQUE (id, scope_id)
);

-- The newest request of a scope is the one an approval answers.
CREATE INDEX gxp_mode_requests_scope_idx ON gxp_mode_requests (scope_id, requested_at DESC);

COMMENT ON TABLE gxp_mode_requests IS
    'Requests to switch a scope into GxP mode, who and when; answered by a row in '
    'gxp_mode_approvals or left open (CHY-279).';

CREATE TABLE gxp_mode_approvals (
    request_id   UUID        PRIMARY KEY,
    scope_id     UUID        NOT NULL REFERENCES scope_nodes (id),
    requested_by UUID        NOT NULL REFERENCES actors (id),
    approved_by  UUID        NOT NULL REFERENCES actors (id),
    approved_at  TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    -- One switch per scope; once on, always on.
    CONSTRAINT gxp_mode_approvals_one_per_scope UNIQUE (scope_id),
    -- Scope and requester are the request's own, not a claim of the approval.
    CONSTRAINT gxp_mode_approvals_request_fkey
        FOREIGN KEY (request_id, scope_id, requested_by)
        REFERENCES gxp_mode_requests (id, scope_id, requested_by),
    -- Four eyes: the person who approves is not the person who asked.
    CONSTRAINT gxp_mode_approvals_second_person CHECK (approved_by <> requested_by)
);

COMMENT ON TABLE gxp_mode_approvals IS
    'The switch: a scope is in GxP mode from the moment a second person approved a '
    'request, for itself and every scope below, for good (CHY-279).';
COMMENT ON COLUMN gxp_mode_approvals.requested_by IS
    'The requester, copied from the request under a composite foreign key so the '
    'CHECK can hold the approver apart from them.';

CREATE TABLE gxp_mode_withdrawals (
    request_id   UUID        PRIMARY KEY,
    scope_id     UUID        NOT NULL REFERENCES scope_nodes (id),
    withdrawn_by UUID        NOT NULL REFERENCES actors (id),
    withdrawn_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    -- An administrative note — why the request is dropped — and no place for
    -- personal data; kernel/gxp_mode.py says so to whoever writes it. Bounded,
    -- so the audit entry that repeats it stays an entry.
    reason       TEXT        NOT NULL,
    CONSTRAINT gxp_mode_withdrawals_reason_given
        CHECK (length(btrim(reason)) > 0 AND length(reason) <= 500),
    -- The scope is the request's own, not a claim of the withdrawal.
    CONSTRAINT gxp_mode_withdrawals_request_fkey
        FOREIGN KEY (request_id, scope_id)
        REFERENCES gxp_mode_requests (id, scope_id)
);

CREATE INDEX gxp_mode_withdrawals_scope_idx ON gxp_mode_withdrawals (scope_id);

COMMENT ON TABLE gxp_mode_withdrawals IS
    'A request for GxP mode dropped before anyone approved it, by whom, when and why; '
    'at most one per request, and a withdrawn request is never approved (CHY-279).';
COMMENT ON COLUMN gxp_mode_withdrawals.reason IS
    'Why the request is dropped, 1 to 500 characters; an administrative note, no '
    'personal data.';

GRANT SELECT, INSERT ON gxp_mode_requests TO cohereny_app;
GRANT SELECT, INSERT ON gxp_mode_approvals TO cohereny_app;
GRANT SELECT, INSERT ON gxp_mode_withdrawals TO cohereny_app;
