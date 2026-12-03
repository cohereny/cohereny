-- 053_gate_signatures.sql — a decision at a gate as an electronic signature (CHY-281, CHY-282)
--
-- In GxP mode a decision at a gate counts as an electronic signature under
-- 21 CFR Part 11 (decided 10.11.2026). Until now a vote held who, what and
-- when (027), and nothing else: not what the signature meant, not the name of
-- the person in plain text, not which content it was given on. And the
-- application role could rewrite every column of it (033).
--
-- 1. The meaning, fixed per gate (E6). `workflow_nodes.signature_meaning`
--    says what a decision at this gate states — review, approval or
--    responsibility, the examples 21 CFR 11.50(a)(3) gives, without
--    authorship: nobody at a gate wrote what they decide on. On the node, so
--    it is part of the version a reviewer released (052 freezes it with the
--    rest of the graph). Only on human_review nodes.
--
-- 2. The manifestation, copied into the vote (21 CFR 11.50, Annex 11 draft
--    §13.6). Full name, username and role as they were at the vote: the actors
--    row holds today's username and role, and after an erasure (ADR-016) not
--    even that. Copied **only in GxP mode** (E6): a plain name in a run's
--    trace leaves the pseudonymous design, and outside GxP nothing asks for
--    it. The CHECK holds both halves: a signature has all of it, a vote that
--    is no signature has none of the personal part. The meaning is copied
--    whenever the gate has one — it says nothing about a person.
--
-- 3. The link to what was signed (21 CFR 11.70, PI 041-1 §9.5 item 4, E7).
--    `content_sha256` is the checksum of the gate's input as the run stored it
--    when it reached the gate (`node_executions.input_data`, with
--    placeholders), in the canonical form of kernel/digest.py. Written on
--    every vote, read back on every reading: once the input no longer matches,
--    the signature is shown as unsigned (Thomas, 12.11.2026;
--    kernel/signatures.py).
--
-- 4. The proof of a fresh sign-in, for CHY-280 (REQ-GATE-006): when and how
--    the person authenticated for this decision, from the token's auth_time,
--    amr and acr. The columns come now so the signature has one migration;
--    they are filled once the API checks them, and NULL says "not checked".
--
-- 5. The application may change a vote's reason and nothing else. The purge
--    clears it (ADR-046); no other statement updates a vote. UPDATE on the
--    whole row (033) let the API role rewrite a decision, its time and from
--    now on its checksum. DELETE stays: the run's trace period deletes votes
--    with their run, leaf first (store.delete_runs).
--
-- What this does not stop: the owner of the tables can rewrite the input and
-- the checksum together. That boundary is the hash chain's (CHY-290), and
-- SECURITY.md names it.
--
-- Free of data migration: existing votes keep NULL — no meaning, no checksum,
-- not a signature. They read as `not_bound`, which is what they are.

-- ── 1. the meaning of a gate ─────────────────────────────────────────────────

ALTER TABLE workflow_nodes ADD COLUMN signature_meaning TEXT CHECK (signature_meaning IS NULL OR signature_meaning IN ('review', 'approval', 'responsibility'));

ALTER TABLE workflow_nodes ADD CONSTRAINT workflow_nodes_signature_meaning_on_gate
    CHECK (signature_meaning IS NULL OR node_type = 'human_review');

COMMENT ON COLUMN workflow_nodes.signature_meaning IS
    'human_review only: what a decision at this gate states when it is signed — '
    'review, approval or responsibility (21 CFR 11.50(a)(3); E6, CHY-281). '
    'Required in GxP mode.';

-- ── 2.-4. the signature in the vote ──────────────────────────────────────────

ALTER TABLE review_votes ADD COLUMN meaning TEXT CHECK (meaning IS NULL OR meaning IN ('review', 'approval', 'responsibility'));
ALTER TABLE review_votes ADD COLUMN content_sha256 TEXT CHECK (content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$');
ALTER TABLE review_votes ADD COLUMN is_electronic_signature BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE review_votes ADD COLUMN signer_name TEXT;
ALTER TABLE review_votes ADD COLUMN signer_username TEXT;
ALTER TABLE review_votes ADD COLUMN signer_role TEXT;
ALTER TABLE review_votes ADD COLUMN authenticated_at TIMESTAMPTZ;
ALTER TABLE review_votes ADD COLUMN authentication_methods TEXT[];
ALTER TABLE review_votes ADD COLUMN authentication_context TEXT;

-- A signature is complete, and a vote that is none carries no plain name.
-- No CHECK on signer_role's values: it is a copy of actors.role, whose CHECK
-- holds the vocabulary (001) — the stance of 050.
ALTER TABLE review_votes ADD CONSTRAINT review_votes_signature_complete
    CHECK (CASE WHEN is_electronic_signature
                THEN meaning IS NOT NULL AND content_sha256 IS NOT NULL
                     AND btrim(coalesce(signer_name, '')) <> ''
                     AND btrim(coalesce(signer_username, '')) <> ''
                     AND signer_role IS NOT NULL
                ELSE signer_name IS NULL AND signer_username IS NULL
                     AND signer_role IS NULL
           END);

COMMENT ON COLUMN review_votes.meaning IS
    'What the decision states, copied from the gate''s signature_meaning at the '
    'vote (CHY-281). NULL where the gate had none.';
COMMENT ON COLUMN review_votes.content_sha256 IS
    'SHA-256 of the gate''s input with placeholders, canonical form of '
    'kernel/digest.py, at the vote (CHY-282, E7). A reading that finds the input '
    'changed shows the signature as unsigned. NULL for votes before 053.';
COMMENT ON COLUMN review_votes.is_electronic_signature IS
    'Cast in GxP mode, as an electronic signature under 21 CFR Part 11 (CHY-281).';
COMMENT ON COLUMN review_votes.signer_name IS
    'Full name from the token''s name claim at the vote; GxP mode only (E6).';
COMMENT ON COLUMN review_votes.signer_username IS
    'Username (preferred_username) at the vote; GxP mode only (E6).';
COMMENT ON COLUMN review_votes.signer_role IS
    'The signer''s installation role at the vote; GxP mode only (E6).';
COMMENT ON COLUMN review_votes.authenticated_at IS
    'auth_time of the sign-in this decision was signed with (CHY-280); NULL '
    'until the API checks it.';
COMMENT ON COLUMN review_votes.authentication_methods IS
    'amr of that sign-in (CHY-280); NULL until the API checks it.';
COMMENT ON COLUMN review_votes.authentication_context IS
    'acr of that sign-in (CHY-280); NULL until the API checks it.';

-- ── 5. a vote is written once ────────────────────────────────────────────────

REVOKE UPDATE ON review_votes FROM cohereny_app;
GRANT UPDATE (reason) ON review_votes TO cohereny_app;
