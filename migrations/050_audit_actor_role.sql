-- 050_audit_actor_role.sql — the role a person held when the entry was written (CHY-285)
--
-- An audit entry named who acted (actor_id) and what they did, but not in
-- which role. The role lives in actors.role and changes: the next refresh from
-- the identity provider, or `cc actor set-role`, overwrites it. A reader who
-- asked a year later "was this approval given as a reviewer?" got today's
-- answer, not the one that was true at the time. GxP asks for the one that
-- was true at the time (PI 041-1 §9.6; Annex 11 draft §12.2).
--
-- A column, filled by a trigger, rather than a new argument at the 41 call
-- sites of write_audit: the trigger also covers the one entry that SQL writes
-- itself, cc_supersede_block (016), and a call site that forgets the argument
-- cannot exist. The trigger reads actors.role as it is at the moment of the
-- insert; a caller-supplied value is overwritten, so there is one source. For
-- a role change (actor.role_changed) the actors row is already updated when
-- the entry is written, so actor_role there is the NEW role; the payload
-- carries `from` and `to`, and that is where a reader looks for the change.
--
-- NULL where no person acted: the engine (gate reached, loop exhausted), the
-- purge, a gate's time limit. Those entries say so by naming no actor, and the
-- role column follows.
--
-- Existing rows keep NULL. The table has been append-only since 011 — UPDATE
-- raises for the owner too — and a backfill with today's role would be the
-- very error this column exists to prevent: it would claim knowledge of the
-- past the table never had.
--
-- No CHECK on the column: the value is a copy of actors.role, whose CHECK
-- already holds the vocabulary (001), and a second list of the five names
-- would be a second place to keep in step (CONVENTIONS.md §3).
--
-- Forward only (CHY-113): the column stays; its absence from a row says the
-- entry predates this migration.

ALTER TABLE audit_log ADD COLUMN actor_role TEXT;

COMMENT ON COLUMN audit_log.actor_role IS
    'The role actor_id held when the entry was written, copied from actors.role '
    'by a trigger; NULL for entries without a person and for entries written '
    'before migration 050 (CHY-285).';

CREATE OR REPLACE FUNCTION cc_audit_log_actor_role() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.actor_id IS NULL THEN
        NEW.actor_role := NULL;
    ELSE
        -- The foreign key guarantees the row; a missing one would make the
        -- insert fail on the constraint, not here.
        SELECT a.role INTO NEW.actor_role FROM actors a WHERE a.id = NEW.actor_id;
    END IF;
    RETURN NEW;
END;
$$;

COMMENT ON FUNCTION cc_audit_log_actor_role() IS
    'Fills audit_log.actor_role from actors.role at insert time (CHY-285). One '
    'source for the role at the time: a value the caller passes is overwritten.';

DROP TRIGGER IF EXISTS audit_log_actor_role ON audit_log;
CREATE TRIGGER audit_log_actor_role
    BEFORE INSERT ON audit_log
    FOR EACH ROW EXECUTE FUNCTION cc_audit_log_actor_role();
