-- 056_actor_last_seen.sql — when an account last asked Cohereny for something (CHY-288)
--
-- The account review (kernel/account_report.py) has listed `last_action_at`,
-- the newest audit entry an account wrote. That misses every account that only
-- reads: a reviewer who looks at runs every day, or a technical account that
-- only fetches, would look unused, and an account nobody uses is what the
-- periodic review of access is looking for (EU GMP Annex 11 §12, PIC/S PI 041-1
-- §9.5). Thomas chose the column over the audit log alone on 01.12.2026
-- (B3, open decision 3).
--
-- One value per account, overwritten, no history. kernel/identity.py writes it
-- on a caller's request, at most once per LAST_SEEN_RESOLUTION, with a single
-- conditional UPDATE — no read before it, and no audit entry: this is a usage
-- datum, not an act, and an entry per request would turn the audit log into a
-- record of when each person works. Nothing here touches audit_log or the run
-- tables, so the hash chain (055) and the seals of the runs see none of it.
--
-- What it is not: the last sign-in at the identity provider. A session can
-- live without a request, and a request can come from a token issued days
-- before. The IdP keeps its own sign-ins.
--
-- Erasure (GDPR Art. 17): the value goes with the person. Its only purpose is
-- the review of an account that can still be used; an erased account cannot,
-- so the anonymization clears it (kernel/identity.py, anonymize_actor), and the
-- CHECK below makes that hold even against a later UPDATE — the same wall 010
-- put around idp_sub.
--
-- Rights: until now the application held UPDATE on the whole table (033). A
-- grant on the table covers every column, this one and any added later, so a
-- column grant next to it would say nothing. The table grant goes, and UPDATE
-- comes back on exactly the columns kernel/identity.py writes. `id` and
-- `created_at` are left out: nothing in the application changes them, and
-- `created_at` is what the account review reports as the account's first day.

ALTER TABLE actors ADD COLUMN last_seen_at TIMESTAMPTZ;

COMMENT ON COLUMN actors.last_seen_at IS
    'The last request this account made to Cohereny, to within an hour '
    '(kernel/identity.py, LAST_SEEN_RESOLUTION). Not the last sign-in at the '
    'identity provider. One value, overwritten, no history; NULL before the '
    'first request after migration 056 and after an erasure (CHY-288).';

-- An erased account keeps no trace of when it was used. Without this a race
-- between a request and the erasure, or a later hand-written UPDATE, could put
-- a usage datum back on a row whose person is gone.
ALTER TABLE actors ADD CONSTRAINT actors_anonymized_has_no_last_seen
    CHECK (is_anonymized = FALSE OR last_seen_at IS NULL);

-- The application's UPDATE, column by column (CHY-288). Revoking the table
-- privilege revokes the column privileges with it, so the GRANT comes second.
REVOKE UPDATE ON actors FROM cohereny_app;
GRANT UPDATE (idp_sub, display_name, role, is_service_account, is_anonymized, anonymized_at, last_seen_at) ON actors TO cohereny_app;
