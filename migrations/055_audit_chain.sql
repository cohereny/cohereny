-- 055_audit_chain.sql — a hash chain over the audit log, one link per entry (CHY-290)
--
-- Since 011 the audit log refuses UPDATE, DELETE and TRUNCATE, and since 033 the
-- application holds none of these rights and cannot switch a trigger off. Two
-- roles still can: the migration role, which owns the table, and a superuser.
-- Either may switch the trigger off, change an entry and switch it on again,
-- and until now nothing showed that it happened (SECURITY.md).
--
-- What this adds. Every entry gets a link in `audit_chain`: its position
-- (`seq`), the entry's id, the hash of the link before, and its own hash — a
-- SHA-256 over the hash before and the entry's columns. An entry that is
-- changed, removed or slipped in breaks the chain at that place, and
-- `cc verify` (cli/verify.py, kernel/audit_chain.py) recomputes every link
-- from the rows, in Python, outside the database.
--
-- What it does not do on its own. Whoever can change an entry can also
-- recompute every link after it, and the chain then agrees with itself again.
-- Only a head kept outside the database tells the two apart (E2, decided
-- 11.11.2026): `cc verify` prints the head as `seq:hash` and can send it by
-- ntfy, the export manifest carries it (CHY-289), and a later
-- `cc verify --expect seq:hash` fails when anything up to that link changed.
-- Without such an anchor the chain shows damage and clumsy changes, not a
-- careful one. Preventing a change by the owner or a superuser is beyond any
-- of this; noticing it is what the anchor makes possible.
--
-- The decisions behind the shape:
--
--   A link per entry (decided 10.11.2026), not a checkpoint every n entries:
--   between two checkpoints an entry could change unseen.
--
--   Computed in the database. cc_supersede_block (016) writes its entry in
--   SQL, and 41 call sites write through kernel/audit.py; a link made in
--   Python would miss the first, and a link made per call site could be
--   forgotten by the next.
--
--   A table of its own. An audit_log row cannot be updated after the insert
--   (011), so its hash cannot be stored in it at commit — and the entries
--   written before this migration could not get one at all. Here they get
--   their links as the start of the chain, in the order they were written.
--
--   At commit, not at the insert. Transactions write entries in parallel, and
--   a link needs the one before it, which is known only in commit order. A
--   constraint trigger DEFERRABLE INITIALLY DEFERRED runs as the transaction
--   commits: it locks audit_chain (EXCLUSIVE — readers go on, the next link
--   waits), reads the head, writes its links and holds the lock the few
--   statements until the commit is done; the next transaction then reads the
--   link this one wrote. A lock at the insert would make every transaction
--   wait for every other from its first entry on, and add deadlocks where a
--   writer locks rows after its entry (record_oversight: run, entry, release).
--
--   READ COMMITTED only. Under REPEATABLE READ or SERIALIZABLE the trigger
--   would read the head from the transaction's first snapshot and miss a
--   link committed since. Refused, with a message, every time — not only on
--   the day two transactions meet. Nothing in the code writes an entry under
--   another level (kernel/account_report.py reads in REPEATABLE READ, and
--   writes its entry in a transaction of its own). The primary key on `seq`
--   and the uniqueness of `prev_hash` are the second wall: two links with
--   one predecessor cannot both be stored, so the chain cannot fork.
--
--   SECURITY DEFINER, with the search path fixed and pg_temp last. The
--   application holds SELECT on audit_chain and nothing else; the trigger
--   writes the link as the owner. A link the application wrote itself would
--   be a link nobody can trust.
--
--   The form of a link is named in every row (`form`, 1 here) and written
--   twice: in cc_audit_chain_link below and in kernel/audit_chain.py, which
--   `cc verify` uses. Each field is prefixed with its length in bytes, a
--   missing one is `-`; no escaping rules, so both sides write the same bytes,
--   and no field can lend characters to the next. The time is UTC with
--   microseconds, the payload is jsonb as PostgreSQL writes it as text — the
--   one form of a jsonb value that does not depend on who reads it.
--   tests/test_audit_chain.py and tests/integration/test_audit_chain_db.py
--   hold the two to one value. A column added to audit_log later is outside
--   form 1: the test that holds the columns fails until a form 2 covers it.
--
--   The chain refuses UPDATE, DELETE and TRUNCATE as the log does (011). Its
--   foreign key to audit_log means an entry cannot be deleted while its link
--   exists, even with the log's own triggers off; dropping that check takes a
--   superuser. Should the audit log ever get a period (CHY-242), deleting old
--   entries needs a new start of the chain, decided then.
--
-- Forward only (CHY-113).

-- No entry is written while the stock is chained and the trigger is created:
-- a writer that committed before this lock is in the stock, one after it waits
-- and is chained by the trigger.
LOCK TABLE audit_log IN SHARE ROW EXCLUSIVE MODE;

CREATE TABLE audit_chain (
    seq       BIGINT   PRIMARY KEY CHECK (seq > 0),
    form      SMALLINT NOT NULL CHECK (form = 1),
    entry_id  UUID     NOT NULL UNIQUE REFERENCES audit_log (id),
    prev_hash TEXT     NOT NULL UNIQUE CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
    hash      TEXT     NOT NULL CHECK (hash ~ '^[0-9a-f]{64}$')
);

COMMENT ON TABLE audit_chain IS
    'One link per audit_log entry, in commit order (CHY-290): hash = SHA-256 over the '
    'hash before and the entry''s columns. Written by the trigger audit_log_chain at '
    'commit; append-only. Recomputed by `cc verify`; only a head kept outside the '
    'database shows a chain that was recomputed after a change.';
COMMENT ON COLUMN audit_chain.seq IS
    'Position in the chain, from 1, without gaps.';
COMMENT ON COLUMN audit_chain.form IS
    'How the link was computed: 1 = the fields of cc_audit_chain_link (migration 055).';
COMMENT ON COLUMN audit_chain.prev_hash IS
    'The hash of link seq - 1; 64 zeros for the first. Unique: the chain cannot fork.';
COMMENT ON COLUMN audit_chain.hash IS
    'SHA-256, hex, of cc_audit_chain_link(form, prev_hash, seq, the entry''s columns).';

-- One field of a link: its length in bytes, a colon, the text, a semicolon;
-- `-;` where there is no value. Unambiguous without escaping: the length says
-- where the field ends, and a missing value is not the empty text (`0:;`).
CREATE FUNCTION cc_audit_chain_field(p_value TEXT) RETURNS TEXT
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN p_value IS NULL THEN '-;'
                ELSE octet_length(convert_to(p_value, 'UTF8'))::text || ':' || p_value || ';'
           END
$$;

-- The hash of one link, form 1. kernel/audit_chain.py::link_hash writes the
-- same bytes; a change here without one there fails both test files.
CREATE FUNCTION cc_audit_chain_link(
    p_form       INTEGER,
    p_prev_hash  TEXT,
    p_seq        BIGINT,
    p_id         UUID,
    p_actor_id   UUID,
    p_actor_role TEXT,
    p_action     TEXT,
    p_target_ref TEXT,
    p_created_at TIMESTAMPTZ,
    p_payload    JSONB
) RETURNS TEXT
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT encode(sha256(convert_to(
               'cohereny-audit-chain/' || p_form::text || E'\n' || p_prev_hash || E'\n'
               || cc_audit_chain_field(p_seq::text)
               || cc_audit_chain_field(p_id::text)
               || cc_audit_chain_field(p_actor_id::text)
               || cc_audit_chain_field(p_actor_role)
               || cc_audit_chain_field(p_action)
               || cc_audit_chain_field(p_target_ref)
               || cc_audit_chain_field(to_char(p_created_at AT TIME ZONE 'UTC',
                                               'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
               || cc_audit_chain_field(p_payload::text),
           'UTF8')), 'hex')
$$;

COMMENT ON FUNCTION cc_audit_chain_link(INTEGER, TEXT, BIGINT, UUID, UUID, TEXT, TEXT, TEXT,
                                        TIMESTAMPTZ, JSONB) IS
    'The hash of one link of the audit chain (CHY-290). Form 1; kernel/audit_chain.py '
    'computes the same bytes, and `cc verify` uses that copy, not this one.';

-- The stock: every entry written before this migration, in the order it was
-- written, as the start of the chain.
DO $$
DECLARE
    v_entry audit_log;
    v_seq   BIGINT := 0;
    v_prev  TEXT   := repeat('0', 64);
    v_hash  TEXT;
BEGIN
    FOR v_entry IN SELECT * FROM audit_log ORDER BY created_at, id LOOP
        v_seq  := v_seq + 1;
        v_hash := cc_audit_chain_link(1, v_prev, v_seq, v_entry.id, v_entry.actor_id,
                                      v_entry.actor_role, v_entry.action,
                                      v_entry.target_ref, v_entry.created_at,
                                      v_entry.payload);
        INSERT INTO audit_chain (seq, form, entry_id, prev_hash, hash)
        VALUES (v_seq, 1, v_entry.id, v_prev, v_hash);
        v_prev := v_hash;
    END LOOP;
END;
$$;

CREATE FUNCTION cc_audit_chain_append() RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_seq  BIGINT;
    v_prev TEXT;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION
            'audit_log entries are chained at commit under READ COMMITTED only, not %',
            current_setting('transaction_isolation')
            USING
                ERRCODE = 'invalid_transaction_state',
                HINT    = 'Under another isolation level the head of the chain would be '
                          'read from an old snapshot. Write the entry in a READ COMMITTED '
                          'transaction (migration 055, CHY-290).';
    END IF;

    -- Held until the commit ends; the next transaction reads this link.
    LOCK TABLE audit_chain IN EXCLUSIVE MODE;

    SELECT c.seq, c.hash INTO v_seq, v_prev
      FROM audit_chain c
     ORDER BY c.seq DESC
     LIMIT 1;
    IF NOT FOUND THEN
        v_seq  := 0;
        v_prev := repeat('0', 64);
    END IF;

    INSERT INTO audit_chain (seq, form, entry_id, prev_hash, hash)
    VALUES (v_seq + 1, 1, NEW.id, v_prev,
            cc_audit_chain_link(1, v_prev, v_seq + 1, NEW.id, NEW.actor_id,
                                NEW.actor_role, NEW.action, NEW.target_ref,
                                NEW.created_at, NEW.payload));
    RETURN NULL;
END;
$$;

COMMENT ON FUNCTION cc_audit_chain_append() IS
    'Appends the link of one audit_log entry at commit, under a lock on audit_chain '
    '(CHY-290). SECURITY DEFINER: the application cannot write a link itself.';

-- A trigger function cannot be called directly; revoked anyway, so nobody
-- needs to know that to see it is closed.
REVOKE ALL ON FUNCTION cc_audit_chain_append() FROM PUBLIC;

CREATE CONSTRAINT TRIGGER audit_log_chain
    AFTER INSERT ON audit_log
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION cc_audit_chain_append();

-- Append-only, as the log it follows (011).
CREATE FUNCTION cc_audit_chain_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION
        'audit_chain is append-only: % is not permitted', TG_OP
        USING
            ERRCODE = 'integrity_constraint_violation',
            HINT    = 'A link is written once, by the trigger audit_log_chain '
                      '(migration 055, CHY-290).';
END;
$$;

CREATE TRIGGER audit_chain_no_update
    BEFORE UPDATE ON audit_chain
    FOR EACH STATEMENT EXECUTE FUNCTION cc_audit_chain_immutable();

CREATE TRIGGER audit_chain_no_delete
    BEFORE DELETE ON audit_chain
    FOR EACH STATEMENT EXECUTE FUNCTION cc_audit_chain_immutable();

CREATE TRIGGER audit_chain_no_truncate
    BEFORE TRUNCATE ON audit_chain
    FOR EACH STATEMENT EXECUTE FUNCTION cc_audit_chain_immutable();

-- The application reads the chain (`cc verify`, the export) and writes nothing
-- into it (CHY-85, kernel/retention.py).
GRANT SELECT ON audit_chain TO cohereny_app;
