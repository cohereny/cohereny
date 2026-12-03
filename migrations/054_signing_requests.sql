-- 054_signing_requests.sql — a sign-in of its own for every signature at a gate (CHY-280)
--
-- In GxP mode a decision at a gate is an electronic signature (053). Each one
-- has to be signed with an authentication at the identity provider made for
-- that decision; an earlier sign-in does not count, not even in the same
-- session (Thomas, 12.11.2026; 21 CFR 11.200(a)(1), Annex 11 draft §13.3;
-- REQ-GATE-006). How the identity provider is set up is the customer's
-- (CHY-277), so the API checks it itself, from the access token's auth_time.
--
-- A freshness window ("auth_time at most N seconds old") would not do: it lets
-- a sign-in count that happened before anyone meant to sign — the "previous
-- system authentication" the Annex rules out. What shows that a sign-in was
-- made *for* a decision is that it came after the person said which decision
-- they are about to sign. That statement is a signing request:
--
--   1. The person asks to sign: this gate pass, this decision, this checksum
--      of the gate's input. The row keeps when, by the database's clock, and
--      until when it may be used.
--   2. They sign in again at the identity provider (prompt=login; Authentik
--      ignores max_age=0, measured 17.11.2026). The new token's auth_time is
--      after the request.
--   3. The decision names the request. The vote keeps the sign-in's auth_time,
--      amr and acr (columns of 053) and the request's id.
--
-- The application checks all of it and answers 401 with the reason
-- (contexts/orchestration/service.py). This migration is the last wall:
--
--   - A signature has a sign-in and a request; a vote that is no signature has
--     neither (CHECK). NULL keeps meaning "not checked", as 053 said.
--   - The request a signature names is for this gate pass, this person, this
--     decision and this checksum (composite foreign key, as 049 binds an
--     approval to its request).
--   - A request signs once. No constraint of its own says so: the foreign key
--     fixes the request's gate pass and person, and the primary key of 027
--     lets that person vote there once.
--   - One sign-in signs once per person (partial UNIQUE over actor and
--     auth_time): two requests opened before one sign-in do not let it sign
--     twice.
--   - The request's time is the database's, whatever the INSERT says
--     (trigger): an application that could backdate a request could make any
--     sign-in look as if it came after it.
--   - The sign-in came after the request, and the vote before the request
--     expired (trigger: a CHECK cannot read another row).
--
-- What this does not stop: the owner of the tables can write anything, and an
-- identity provider whose clock runs ahead makes an earlier sign-in look
-- later. The first is the hash chain's (CHY-290), the second the operator's
-- (SECURITY.md, clocks synchronised).
--
-- No data migration: no signature without a sign-in exists. 053 and this
-- migration come in the same release, and 053 alone wrote no signature
-- outside a test database.

CREATE TABLE signing_requests (
    id             UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    -- Goes with the gate pass, which goes with its run: an unused request is
    -- part of the run's trace and nothing more. A used one is held by its vote,
    -- and store.delete_runs deletes the votes first.
    execution_id   UUID        NOT NULL REFERENCES node_executions (id) ON DELETE CASCADE,
    actor_id       UUID        NOT NULL REFERENCES actors (id),
    decision       TEXT        NOT NULL CHECK (decision IN ('approved', 'rejected')),
    content_sha256 TEXT        NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    requested_at   TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    expires_at     TIMESTAMPTZ NOT NULL,
    CONSTRAINT signing_requests_expire_after_request CHECK (expires_at > requested_at),
    -- The target of the vote's composite foreign key. id alone is unique; the
    -- other columns are here so the vote can be bound to all of them.
    CONSTRAINT signing_requests_what_is_signed
        UNIQUE (id, execution_id, actor_id, decision, content_sha256)
);

CREATE INDEX signing_requests_execution_idx ON signing_requests (execution_id);

COMMENT ON TABLE signing_requests IS
    'A person''s statement that they are about to sign one decision at one gate pass, '
    'made before they sign in again at the identity provider (CHY-280, REQ-GATE-006). '
    'A signature counts only with a sign-in after requested_at and before expires_at; '
    'each request signs once. Written once, never changed.';
COMMENT ON COLUMN signing_requests.requested_at IS
    'When the request was made, by the database''s clock. The sign-in a signature '
    'is given with must be at or after it (auth_time).';
COMMENT ON COLUMN signing_requests.expires_at IS
    'Until when a signature may name this request (kernel/signatures.py, '
    'SIGNING_REQUEST_LIFETIME).';

-- The time of a request is the database's (CHY-280). A default alone would let
-- an INSERT name an earlier one, and with it make the session's sign-in count.
CREATE OR REPLACE FUNCTION cc_signing_request_time() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.requested_at := clock_timestamp();
    RETURN NEW;
END;
$$;

COMMENT ON FUNCTION cc_signing_request_time() IS
    'Sets signing_requests.requested_at to the database''s clock on every insert, '
    'whatever the statement says (CHY-280).';

CREATE TRIGGER signing_requests_time
    BEFORE INSERT ON signing_requests
    FOR EACH ROW EXECUTE FUNCTION cc_signing_request_time();

-- Visible to whoever sees the gate pass, as the votes are (035).
ALTER TABLE signing_requests ENABLE ROW LEVEL SECURITY;
CREATE POLICY signing_requests_visible ON signing_requests FOR ALL TO cohereny_app
    USING (EXISTS (SELECT 1 FROM node_executions e WHERE e.id = signing_requests.execution_id))
    WITH CHECK (EXISTS (SELECT 1 FROM node_executions e WHERE e.id = signing_requests.execution_id));

-- Written once and read; it goes with its run by the cascade above, which runs
-- as the owner. Nothing updates or deletes a request.
GRANT SELECT, INSERT ON signing_requests TO cohereny_app;

-- ── the vote names its request and its sign-in ──────────────────────────────

ALTER TABLE review_votes ADD COLUMN signing_request_id UUID;

ALTER TABLE review_votes ADD CONSTRAINT review_votes_signed_as_requested
    FOREIGN KEY (signing_request_id, execution_id, actor_id, decision, content_sha256)
    REFERENCES signing_requests (id, execution_id, actor_id, decision, content_sha256);

CREATE UNIQUE INDEX review_votes_one_signature_per_sign_in
    ON review_votes (actor_id, authenticated_at) WHERE is_electronic_signature;

-- A signature names its sign-in and its request. A vote that is no signature
-- carries no sign-in at all: NULL says "not checked" (053), and outside GxP
-- mode nothing is.
ALTER TABLE review_votes ADD CONSTRAINT review_votes_signature_reauthenticated
    CHECK (CASE WHEN is_electronic_signature
                THEN authenticated_at IS NOT NULL AND signing_request_id IS NOT NULL
                ELSE authenticated_at IS NULL AND signing_request_id IS NULL
                     AND authentication_methods IS NULL AND authentication_context IS NULL
           END);

COMMENT ON COLUMN review_votes.signing_request_id IS
    'The signing request this signature was given under (CHY-280); GxP mode only.';

CREATE OR REPLACE FUNCTION cc_review_vote_signed_in_for_it() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    requested TIMESTAMPTZ;
    expires   TIMESTAMPTZ;
BEGIN
    IF NEW.signing_request_id IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT r.requested_at, r.expires_at INTO requested, expires
    FROM signing_requests r WHERE r.id = NEW.signing_request_id;
    -- No such request: the foreign key above refuses the row, by its name.
    IF NOT FOUND THEN
        RETURN NEW;
    END IF;
    IF NEW.authenticated_at < requested THEN
        RAISE EXCEPTION 'signature % signed with a sign-in from before its request',
                        NEW.signing_request_id
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'review_votes_signed_in_after_request';
    END IF;
    IF NEW.cast_at > expires THEN
        RAISE EXCEPTION 'signature % cast after its request expired', NEW.signing_request_id
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'review_votes_signed_before_expiry';
    END IF;
    RETURN NEW;
END;
$$;

COMMENT ON FUNCTION cc_review_vote_signed_in_for_it() IS
    'A signature''s sign-in is at or after its request, and the vote is cast before '
    'the request expired (CHY-280). Raises under the names '
    'review_votes_signed_in_after_request and review_votes_signed_before_expiry, '
    'which contexts/orchestration/store.py translates.';

-- INSERT only: the application may update a vote's reason and nothing else (053).
CREATE TRIGGER review_votes_signed_in_for_it
    BEFORE INSERT ON review_votes
    FOR EACH ROW EXECUTE FUNCTION cc_review_vote_signed_in_for_it();
