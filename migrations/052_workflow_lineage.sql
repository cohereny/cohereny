-- 052_workflow_lineage.sql — versions of a workflow as one line, and a graph that
-- the database itself keeps frozen once released (CHY-291, US-060)
--
-- A workflow row has been one *version* since 018, and `superseded_by_version`
-- has existed just as long — written by nothing. Nothing connected the versions
-- of one workflow: nodes and edges hang on the row id, and "version 2" had
-- nothing to hang on. arc42 §5.6 listed the lineage as planned since CHY-127.
--
-- Four things, in dependency order:
--
--   1. lineage_id — the stable id of a workflow across its versions. Every
--      existing row becomes its own line (lineage_id = id), which is what each
--      of them is today: a version 1 without successors. A new line starts the
--      same way; the trigger below fills the column when an INSERT leaves it
--      out, so the fixtures and the seed that write rows directly keep working.
--      lineage_id references the first version of its line, and a version
--      joins a line only in that line's scope (decided by Thomas, 12.11.2026):
--      the application copies both from the source, the database holds it
--      against a bug or a direct statement too.
--
--   2. Three unique indexes on the line: one row per version number, at most
--      one active version, at most one draft. The last one is a decision, not
--      a necessity: with two drafts the versions would be numbered at creation
--      and released in another order, and `superseded_by_version` could point
--      downwards. One change in progress per workflow is what change control
--      means anyway.
--
--   3. The guard on workflow_definitions. Identity columns never change; name,
--      description and the risk classification only while draft — a changed
--      risk class would change the minimum review level of every gate under
--      runs nobody re-released; status only along draft → active → deprecated,
--      and draft → deprecated for an abandoned draft. No way back to draft
--      (CHY-248) and no way back from deprecated: a retired version is not
--      reinstated, a new version is made from it, validated and audited like
--      any other. `superseded_by_version` is set exactly once, when an active
--      version is retired by the successor it names (E9, 11.11.2026). DELETE
--      never: runs pin their version by foreign key.
--
--   4. The guard on workflow_nodes and workflow_connections. Until now the
--      application alone refused to change a released graph
--      (WorkflowNotEditable, service.py); the role it runs as holds INSERT on
--      the nodes and INSERT and DELETE on the edges, so a bug or a direct
--      statement could change a running workflow's graph without a trace. From
--      here on every INSERT, UPDATE and DELETE on either table is refused unless
--      the workflow is a draft — against the application and against the owner.
--      Statement order in the application is unchanged: it locks the definition
--      FOR UPDATE before it writes the graph, so an edit and an activation
--      serialize and the trigger reads the status the lock protects.
--
-- The guards run as the caller and read workflow_definitions, on which the
-- application holds SELECT. No SECURITY DEFINER is needed anywhere here.
--
-- Free of data migration beyond the backfill in step 1: no installation has a
-- second version of anything, because nothing could create one.

-- ── 1. the line ───────────────────────────────────────────────────────────────

ALTER TABLE workflow_definitions ADD COLUMN lineage_id UUID;

UPDATE workflow_definitions SET lineage_id = id WHERE lineage_id IS NULL;

ALTER TABLE workflow_definitions ALTER COLUMN lineage_id SET NOT NULL;

-- The first version of a line is the row whose id the line carries; a version 1
-- references itself, which PostgreSQL checks after the row is in place.
ALTER TABLE workflow_definitions ADD CONSTRAINT workflow_definitions_lineage_fk
    FOREIGN KEY (lineage_id) REFERENCES workflow_definitions (id);

COMMENT ON COLUMN workflow_definitions.lineage_id IS
    'The workflow across its versions (CHY-291): every row with the same lineage_id '
    'is a version of one workflow. Equal to id for a version 1.';
COMMENT ON COLUMN workflow_definitions.superseded_by_version IS
    'Set once, when this active version is retired by the successor it names '
    '(CHY-291, E9). NULL on a draft, on the active version and on a version '
    'retired without a successor.';
COMMENT ON TABLE workflow_definitions IS
    'One row per workflow *version*; the versions of one workflow share a '
    'lineage_id. A workflow is a directed graph, not a DAG and not an ordered '
    'list (ADR-026). Released versions are frozen by trigger (CHY-291).';

-- ── 2. one number, one active, one draft per line ─────────────────────────────

CREATE UNIQUE INDEX workflow_definitions_one_row_per_version
    ON workflow_definitions (lineage_id, version);

CREATE UNIQUE INDEX workflow_definitions_one_active_per_lineage
    ON workflow_definitions (lineage_id) WHERE status = 'active';

CREATE UNIQUE INDEX workflow_definitions_one_draft_per_lineage
    ON workflow_definitions (lineage_id) WHERE status = 'draft';

-- ── 3. the definition ─────────────────────────────────────────────────────────

CREATE OR REPLACE FUNCTION cc_workflow_definitions_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        -- A new line starts with its first version; a further version names the
        -- line it joins. Nothing else to check on an insert: a row inserted
        -- as `active` by a fixture bypasses the validator, which the database
        -- cannot run, not this guard.
        NEW.lineage_id := COALESCE(NEW.lineage_id, NEW.id);
        -- A further version joins its line only in that line's scope: the scope
        -- decides who sees and releases a workflow, and a version moved to
        -- another scope would carry the history of one into the other.
        IF NEW.lineage_id IS DISTINCT FROM NEW.id AND NOT EXISTS (
               SELECT 1 FROM workflow_definitions
               WHERE id = NEW.lineage_id AND scope_id = NEW.scope_id) THEN
            RAISE EXCEPTION
                'workflow_definitions: a version joins its line only in the scope of that line'
                USING ERRCODE = 'integrity_constraint_violation',
                      HINT    = 'New versions come from POST /v1/workflows/{id}/versions, '
                                'which copies the line and its scope (CHY-291).';
        END IF;
        RETURN NEW;
    END IF;

    IF TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION
            'workflow_definitions is append-only: % is not permitted', TG_OP
            USING
                ERRCODE = 'integrity_constraint_violation',
                HINT    = 'A workflow version is retired with status = ''deprecated'', '
                          'never removed: its runs name it (CHY-291).';
    END IF;

    IF OLD.id         IS DISTINCT FROM NEW.id
    OR OLD.lineage_id IS DISTINCT FROM NEW.lineage_id
    OR OLD.version    IS DISTINCT FROM NEW.version
    OR OLD.scope_id   IS DISTINCT FROM NEW.scope_id
    OR OLD.created_by IS DISTINCT FROM NEW.created_by
    OR OLD.created_at IS DISTINCT FROM NEW.created_at
    THEN
        RAISE EXCEPTION
            'workflow_definitions: identity columns are immutable (id, lineage_id, '
            'version, scope_id, created_by, created_at)'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    -- What a reviewer released stays as released. The risk class is in this
    -- list on purpose: it sets the minimum review level of every gate (044),
    -- so changing it on an active version changes what runs without a release.
    IF OLD.status <> 'draft'
       AND (OLD.name                IS DISTINCT FROM NEW.name
         OR OLD.description         IS DISTINCT FROM NEW.description
         OR OLD.risk_classification IS DISTINCT FROM NEW.risk_classification
         OR OLD.risk_class          IS DISTINCT FROM NEW.risk_class)
    THEN
        RAISE EXCEPTION
            'workflow_definitions: a % version is immutable', OLD.status
            USING
                ERRCODE = 'integrity_constraint_violation',
                HINT    = 'Create a new version (POST /v1/workflows/{id}/versions) '
                          'and change that one while it is a draft (CHY-291).';
    END IF;

    IF OLD.status IS DISTINCT FROM NEW.status THEN
        IF NOT (
               (OLD.status = 'draft'  AND NEW.status IN ('active', 'deprecated'))
            OR (OLD.status = 'active' AND NEW.status = 'deprecated')
        ) THEN
            RAISE EXCEPTION
                'workflow_definitions: % → % is not a valid transition', OLD.status, NEW.status
                USING
                    ERRCODE = 'integrity_constraint_violation',
                    HINT    = 'draft → active → deprecated, or draft → deprecated. A released '
                              'version does not return to draft (CHY-248), a retired one is '
                              'not reinstated — a new version is made from it (CHY-291).';
        END IF;
    END IF;

    IF OLD.superseded_by_version IS DISTINCT FROM NEW.superseded_by_version THEN
        IF OLD.superseded_by_version IS NOT NULL THEN
            RAISE EXCEPTION
                'workflow_definitions: version % is already superseded by %',
                OLD.version, OLD.superseded_by_version
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        IF NOT (OLD.status = 'active' AND NEW.status = 'deprecated') THEN
            RAISE EXCEPTION
                'workflow_definitions: superseded_by_version is set only when an active '
                'version is retired by its successor'
                USING
                    ERRCODE = 'integrity_constraint_violation',
                    HINT    = 'Activate the successor; the activation retires this version '
                              'and names it (CHY-291, E9).';
        END IF;
        IF NEW.superseded_by_version <= OLD.version THEN
            RAISE EXCEPTION
                'workflow_definitions: version % can only be superseded by a later version, not %',
                OLD.version, NEW.superseded_by_version
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM workflow_definitions
                       WHERE lineage_id = OLD.lineage_id
                         AND version = NEW.superseded_by_version) THEN
            RAISE EXCEPTION
                'workflow_definitions: no version % in this line to be superseded by',
                NEW.superseded_by_version
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
    END IF;

    RETURN NEW;
END;
$$;

COMMENT ON FUNCTION cc_workflow_definitions_guard() IS
    'Lineage default on INSERT and a line only within its scope, and the guard of a '
    'workflow version (CHY-291): identity columns never change, name/description/risk '
    'only while draft, status only draft → active → deprecated or draft → deprecated, '
    'superseded_by_version once, by a later version of the line, and only as an active '
    'version is retired by its successor, DELETE never.';

DROP TRIGGER IF EXISTS workflow_definitions_guard ON workflow_definitions;
CREATE TRIGGER workflow_definitions_guard
    BEFORE INSERT OR UPDATE OR DELETE ON workflow_definitions
    FOR EACH ROW EXECUTE FUNCTION cc_workflow_definitions_guard();

-- ── 4. the graph ──────────────────────────────────────────────────────────────

CREATE OR REPLACE FUNCTION cc_workflow_graph_frozen() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_workflow UUID := CASE WHEN TG_OP = 'DELETE' THEN OLD.workflow_id ELSE NEW.workflow_id END;
    v_status   TEXT;
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.workflow_id IS DISTINCT FROM NEW.workflow_id THEN
        RAISE EXCEPTION
            '%: a row does not move to another workflow', TG_TABLE_NAME
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;

    SELECT status INTO v_status FROM workflow_definitions WHERE id = v_workflow;

    -- IS DISTINCT FROM, so a missing definition refuses as well instead of
    -- comparing NULL and letting the row through (the lesson of 013).
    IF v_status IS DISTINCT FROM 'draft' THEN
        RAISE EXCEPTION
            '%: the graph of a % workflow is frozen, % is not permitted',
            TG_TABLE_NAME, COALESCE(v_status, 'missing'), TG_OP
            USING
                ERRCODE = 'integrity_constraint_violation',
                HINT    = 'A released graph changes by a new version: POST '
                          '/v1/workflows/{id}/versions copies it into a draft (CHY-291).';
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

COMMENT ON FUNCTION cc_workflow_graph_frozen() IS
    'Refuses INSERT, UPDATE and DELETE on workflow_nodes and workflow_connections '
    'unless their workflow is a draft (CHY-291). Until now only the application '
    'refused it (WorkflowNotEditable), and the application role holds the rights.';

DROP TRIGGER IF EXISTS workflow_nodes_frozen ON workflow_nodes;
CREATE TRIGGER workflow_nodes_frozen
    BEFORE INSERT OR UPDATE OR DELETE ON workflow_nodes
    FOR EACH ROW EXECUTE FUNCTION cc_workflow_graph_frozen();

DROP TRIGGER IF EXISTS workflow_connections_frozen ON workflow_connections;
CREATE TRIGGER workflow_connections_frozen
    BEFORE INSERT OR UPDATE OR DELETE ON workflow_connections
    FOR EACH ROW EXECUTE FUNCTION cc_workflow_graph_frozen();

-- The application's rights: SELECT, INSERT, UPDATE on the definitions (status
-- transitions and the retirement by a successor) and SELECT, INSERT, DELETE on
-- the edges, as before; on the nodes UPDATE and DELETE are new, for editing and
-- rebuilding a draft (decided by Thomas, 11.11.2026: a draft is rebuilt freely,
-- the validator judges it afterwards). The triggers above bound every one of
-- them to the draft. kernel/retention.py INVENTORY names the same set.
GRANT UPDATE, DELETE ON workflow_nodes TO cohereny_app;
