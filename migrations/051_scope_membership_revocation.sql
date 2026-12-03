-- 051_scope_membership_revocation.sql — a scope membership ends by revocation, never by deletion (CHY-256)
--
-- Since 035 a membership grants something: the member sees the runs of the
-- scope and of every scope below it. Until now nothing ended it. The
-- application holds SELECT and INSERT on scope_memberships (033) and no code
-- path revokes — whoever left a project kept reading its runs, and a lock at
-- the identity provider does not help while the person still signs in for
-- the rest of their work. For a regulated operator this is the access review
-- that cannot be done (EU GMP Annex 11 §12, GAMP: periodic review of accounts).
--
-- The pattern is the one review_area_members has had since 043 (Thomas,
-- 09.11.2026): revoked with a date and a person, never deleted, so what the
-- member saw and decided while they belonged stays provable. Where this
-- departs from 043: a membership granted again is a NEW row, not the old row
-- made current again. The account review of CHY-288 asks "who belonged when,
-- granted and revoked by whom", and that is answered from this table alone
-- when every period is a row of its own — the audit log then confirms the
-- table instead of being the only place the earlier period survives.
--
-- Three things hold the rule in the database, not only in kernel/scopes.py:
--
--   UNIQUE INDEX ... WHERE revoked_at IS NULL   one current membership per
--                                               person and scope; revoked ones
--                                               are history and may repeat
--   CHECK (revoked_at IS NULL) = (revoked_by IS NULL)
--                                               a revocation names who did it
--   TRIGGER                                     an UPDATE may only revoke:
--                                               identity, role and grant stay
--                                               as written, and a revoked row
--                                               never becomes current again
--
-- The application gains UPDATE for the revocation and still has no DELETE.
--
-- And a sixth value for scope_memberships.role: `scope_admin` (Thomas,
-- 11.11.2026). Who may add and revoke members was `admin` of the installation
-- alone, and a project lead could not manage their own project. Now a current
-- membership with role `scope_admin` in the scope or in one above it does too
-- (kernel/scopes.py, may_manage_members). A value of its own and not the
-- existing `admin`, because "admin" in a membership would be read as admin of
-- the installation — and because the membership role had no effect until
-- today: an existing `admin` membership gets no right out of this migration.
-- Nobody is handed a new right in silence. The other five values stay
-- without effect; what they mean is CHY-243.
--
-- cc_acting_member_of (035) counts current memberships only from now on. It is
-- replaced here rather than edited in 035: migrations go only forward
-- (CONVENTIONS.md §6, CHY-113). Every policy that calls it — workflow runs and
-- their children, drawn direct calls (048) — follows without a change of its
-- own: the day a membership is revoked, the runs are gone for that person.
--
-- Free of data migration: every existing row is current, which is what a NULL
-- revoked_at says.

ALTER TABLE scope_memberships
    ADD COLUMN revoked_at TIMESTAMPTZ,
    ADD COLUMN revoked_by UUID REFERENCES actors (id);

ALTER TABLE scope_memberships ADD CONSTRAINT scope_memberships_revoked_after_granted
    CHECK (revoked_at IS NULL OR revoked_at >= granted_at);

ALTER TABLE scope_memberships ADD CONSTRAINT scope_memberships_revocation_names_a_person
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL));

COMMENT ON COLUMN scope_memberships.revoked_at IS
    'When the membership ended (CHY-256). NULL while it is current. A revoked row '
    'stays: the runs the member saw under it stay provable. Granted again, a new row.';
COMMENT ON COLUMN scope_memberships.revoked_by IS
    'Who revoked it; set together with revoked_at. For the account review (CHY-288).';

-- UNIQUE (scope_id, actor_id) from 001 made every period of a person in a
-- scope one row, so a second grant after a revocation would have been refused.
-- The partial index keeps what the constraint guarded — one *current*
-- membership — and lets the history accumulate. The constraint's name is the
-- one PostgreSQL derives for an unnamed UNIQUE: <table>_<columns>_key.
ALTER TABLE scope_memberships DROP CONSTRAINT scope_memberships_scope_id_actor_id_key;

CREATE UNIQUE INDEX scope_memberships_one_current
    ON scope_memberships (scope_id, actor_id) WHERE revoked_at IS NULL;

COMMENT ON INDEX scope_memberships_one_current IS
    'One current membership per person and scope (CHY-256). Replaces UNIQUE '
    '(scope_id, actor_id) from 001, which left no room for a grant after a revocation.';

-- An UPDATE may only revoke. The columns a grant was written with do not move,
-- and a revocation is not taken back — the way back in is a new grant, with
-- its own date and granter. Same ERRCODE as the audit log and the blocks use
-- for their immutability (011, 013), so a caller tells it from a CHECK.
CREATE OR REPLACE FUNCTION cc_scope_membership_revoke_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.id         IS DISTINCT FROM NEW.id
    OR OLD.scope_id   IS DISTINCT FROM NEW.scope_id
    OR OLD.actor_id   IS DISTINCT FROM NEW.actor_id
    OR OLD.role       IS DISTINCT FROM NEW.role
    OR OLD.granted_at IS DISTINCT FROM NEW.granted_at
    OR OLD.granted_by IS DISTINCT FROM NEW.granted_by
    THEN
        RAISE EXCEPTION
            'scope_memberships: a membership is not edited (id, scope_id, actor_id, '
            'role, granted_at, granted_by) — revoke it and grant a new one'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF OLD.revoked_at IS NOT NULL THEN
        RAISE EXCEPTION
            'scope_memberships: membership % was revoked at % and does not change — '
            'grant a new one', OLD.id, OLD.revoked_at
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$;

COMMENT ON FUNCTION cc_scope_membership_revoke_only() IS
    'An UPDATE on scope_memberships may only set revoked_at and revoked_by on a '
    'current row (CHY-256). Nothing else moves; a revocation is not undone.';

CREATE TRIGGER scope_memberships_revoke_only
    BEFORE UPDATE ON scope_memberships
    FOR EACH ROW EXECUTE FUNCTION cc_scope_membership_revoke_only();

-- Who sees a run: a current member of the scope or of any scope above it. The
-- one line that changes against 035 is `m.revoked_at IS NULL`.
CREATE OR REPLACE FUNCTION cc_acting_member_of(p_scope uuid) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT 1
          FROM scope_memberships m
          JOIN scope_nodes granted ON granted.id = m.scope_id
          JOIN scope_nodes target  ON target.id = p_scope
         WHERE m.actor_id = cc_acting_actor()
           AND m.revoked_at IS NULL
           AND granted.scope_path @> target.scope_path)
$$;

COMMENT ON FUNCTION cc_acting_member_of(uuid) IS
    'Row-level security (035): the acting person currently belongs to this scope '
    'or to one above it. Revoked memberships do not count (CHY-256).';

-- The sixth value. Without IF EXISTS, as in 041: a different name would have
-- to fail here rather than leave the old list in place beside the new one. The
-- name is the one PostgreSQL derives for the inline CHECK of 001.
ALTER TABLE scope_memberships DROP CONSTRAINT scope_memberships_role_check;
ALTER TABLE scope_memberships ADD CONSTRAINT scope_memberships_role_check
    CHECK (role IN ('scope_admin', 'admin', 'architect', 'reviewer', 'contributor', 'consumer'));

COMMENT ON COLUMN scope_memberships.role IS
    'The role in the scope. scope_admin manages the members of this scope and of '
    'every scope below (CHY-256) and nothing else; the other five values are '
    'recorded and have no effect yet (CHY-243). Not the installation role.';

-- UPDATE for the revocation; no DELETE, as before.
GRANT UPDATE ON scope_memberships TO cohereny_app;
