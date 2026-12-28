CREATE TABLE IF NOT EXISTS studio_users (
    id uuid PRIMARY KEY,
    username text NOT NULL UNIQUE,
    password_hash text NOT NULL,
    is_admin boolean NOT NULL
);
CREATE TABLE IF NOT EXISTS studio_invites (
    token_hash bytea PRIMARY KEY,
    username text NOT NULL UNIQUE,
    is_admin boolean NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS studio_sessions (
    token_hash bytea PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES studio_users(id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS studio_sessions_user ON studio_sessions(user_id);
CREATE INDEX IF NOT EXISTS studio_sessions_expiry ON studio_sessions(expires_at);
CREATE TABLE IF NOT EXISTS studio_projects (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    source jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS studio_members (
    project_id uuid NOT NULL REFERENCES studio_projects(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES studio_users(id),
    role text NOT NULL CHECK (role IN ('owner','member')),
    PRIMARY KEY (project_id,user_id)
);
CREATE INDEX IF NOT EXISTS studio_members_user ON studio_members(user_id,project_id);
CREATE TABLE IF NOT EXISTS studio_connections (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES studio_projects(id) ON DELETE CASCADE,
    owner_id uuid REFERENCES studio_users(id),
    name text NOT NULL,
    provider text NOT NULL,
    endpoint text,
    secret bytea NOT NULL,
    UNIQUE NULLS NOT DISTINCT (project_id,owner_id,name)
);
CREATE INDEX IF NOT EXISTS studio_connections_owner ON studio_connections(owner_id);
ALTER TABLE studio_connections
    ADD COLUMN IF NOT EXISTS auth_mode text NOT NULL DEFAULT 'key';
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_constraint WHERE conrelid='studio_connections'::regclass AND conname='studio_connection_auth_mode_check'
    ) THEN
        ALTER TABLE studio_connections DROP CONSTRAINT IF EXISTS studio_connections_check;
        ALTER TABLE studio_connections ADD CONSTRAINT studio_connection_auth_mode_check CHECK (
            auth_mode = 'key' OR
            (auth_mode = 'device' AND owner_id IS NOT NULL AND provider IN ('codex','copilot') AND endpoint IS NULL) OR
            (auth_mode = 'github_app' AND owner_id IS NOT NULL AND provider = 'github' AND endpoint IS NULL AND octet_length(secret) = 0)
        );
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS studio_connection_defaults (
    project_id uuid NOT NULL REFERENCES studio_projects(id) ON DELETE CASCADE,
    user_id uuid,
    purpose text NOT NULL,
    connection_id uuid NOT NULL REFERENCES studio_connections(id) ON DELETE CASCADE,
    UNIQUE NULLS NOT DISTINCT (project_id,user_id,purpose),
    FOREIGN KEY (project_id,user_id) REFERENCES studio_members(project_id,user_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS studio_connection_defaults_connection ON studio_connection_defaults(connection_id);
ALTER TABLE studio_connection_defaults ADD COLUMN IF NOT EXISTS repository text;
CREATE TABLE IF NOT EXISTS studio_github_app_setups (
    project_id uuid NOT NULL,
    owner_id uuid NOT NULL,
    source jsonb NOT NULL,
    owner_type text NOT NULL CHECK (owner_type IN ('personal','organization')),
    state_hash bytea NOT NULL CHECK (octet_length(state_hash) = 32),
    expires_at timestamptz NOT NULL,
    lease_id uuid,
    lease_expires_at timestamptz,
    PRIMARY KEY (project_id,owner_id),
    FOREIGN KEY (project_id,owner_id) REFERENCES studio_members(project_id,user_id) ON DELETE CASCADE,
    CHECK ((lease_id IS NULL) = (lease_expires_at IS NULL))
);
CREATE TABLE IF NOT EXISTS studio_github_apps (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL,
    owner_id uuid NOT NULL,
    repository text NOT NULL,
    app_id bigint NOT NULL UNIQUE CHECK (app_id > 0),
    slug text NOT NULL,
    private_key bytea NOT NULL,
    installation_id bigint CHECK (installation_id > 0),
    connection_id uuid UNIQUE REFERENCES studio_connections(id) ON DELETE CASCADE,
    UNIQUE (project_id,owner_id,repository),
    FOREIGN KEY (project_id,owner_id) REFERENCES studio_members(project_id,user_id) ON DELETE CASCADE,
    CHECK ((installation_id IS NULL) = (connection_id IS NULL))
);
CREATE TABLE IF NOT EXISTS studio_github_source_choices (
    project_id uuid NOT NULL,
    user_id uuid NOT NULL,
    source jsonb NOT NULL,
    connection_id uuid NOT NULL REFERENCES studio_connections(id) ON DELETE CASCADE,
    PRIMARY KEY (project_id,user_id),
    FOREIGN KEY (project_id,user_id) REFERENCES studio_members(project_id,user_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS studio_github_source_choices_connection ON studio_github_source_choices(connection_id);
CREATE TABLE IF NOT EXISTS studio_device_logins (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES studio_projects(id) ON DELETE CASCADE,
    owner_id uuid NOT NULL REFERENCES studio_users(id),
    name text NOT NULL,
    provider text NOT NULL CHECK (provider IN ('codex','copilot')),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','connected','expired','failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '15 minutes'),
    cleanup_at timestamptz,
    cleanup_version bigint NOT NULL DEFAULT 0
);
ALTER TABLE studio_device_logins ADD COLUMN IF NOT EXISTS cleanup_version bigint NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS studio_device_logins_user ON studio_device_logins(owner_id, created_at);
CREATE INDEX IF NOT EXISTS studio_device_logins_project ON studio_device_logins(project_id);
CREATE INDEX IF NOT EXISTS studio_device_logins_pending ON studio_device_logins(expires_at) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS studio_device_logins_cleanup ON studio_device_logins(cleanup_at) WHERE cleanup_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS studio_agent_profiles (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES studio_projects(id) ON DELETE CASCADE,
    name text NOT NULL,
    spec jsonb NOT NULL,
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    UNIQUE (project_id,name)
);
CREATE TABLE IF NOT EXISTS studio_flows (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES studio_projects(id) ON DELETE CASCADE,
    name text NOT NULL,
    draft jsonb NOT NULL,
    bindings jsonb NOT NULL DEFAULT '{}',
    revision integer NOT NULL DEFAULT 1,
    published_version integer,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project_id,id)
);
CREATE TABLE IF NOT EXISTS studio_versions (
    project_id uuid NOT NULL,
    flow_id uuid NOT NULL,
    version integer NOT NULL,
    revision integer NOT NULL,
    graph jsonb NOT NULL,
    bindings jsonb NOT NULL,
    published_by uuid NOT NULL REFERENCES studio_users(id),
    published_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id,flow_id,version),
    FOREIGN KEY (project_id,flow_id) REFERENCES studio_flows(project_id,id) ON DELETE CASCADE,
    UNIQUE (project_id,flow_id,revision)
);
ALTER TABLE studio_versions ADD COLUMN IF NOT EXISTS agent_profiles jsonb NOT NULL DEFAULT '{}';
CREATE TABLE IF NOT EXISTS studio_flow_personal_defaults (
    project_id uuid NOT NULL,
    flow_id uuid NOT NULL,
    user_id uuid NOT NULL REFERENCES studio_users(id),
    bindings jsonb NOT NULL,
    PRIMARY KEY (project_id,flow_id,user_id),
    FOREIGN KEY (project_id,flow_id) REFERENCES studio_flows(project_id,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS studio_flow_defaults_user ON studio_flow_personal_defaults(user_id);
CREATE TABLE IF NOT EXISTS studio_version_personal_defaults (
    project_id uuid NOT NULL,
    flow_id uuid NOT NULL,
    version integer NOT NULL,
    user_id uuid NOT NULL REFERENCES studio_users(id),
    bindings jsonb NOT NULL,
    PRIMARY KEY (project_id,flow_id,version,user_id),
    FOREIGN KEY (project_id,flow_id,version) REFERENCES studio_versions(project_id,flow_id,version) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS studio_version_defaults_user ON studio_version_personal_defaults(user_id);
ALTER TABLE studio_flows ADD COLUMN IF NOT EXISTS git_default_sources jsonb;
ALTER TABLE studio_versions ADD COLUMN IF NOT EXISTS git_default_sources jsonb;
ALTER TABLE studio_flow_personal_defaults ADD COLUMN IF NOT EXISTS git_default_sources jsonb;
ALTER TABLE studio_version_personal_defaults ADD COLUMN IF NOT EXISTS git_default_sources jsonb;
CREATE TABLE IF NOT EXISTS studio_runs (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL,
    flow_id uuid NOT NULL,
    version integer NOT NULL,
    actor_id uuid REFERENCES studio_users(id),
    parent_run_id uuid REFERENCES studio_runs(id),
    source jsonb NOT NULL,
    input jsonb NOT NULL,
    origin jsonb NOT NULL DEFAULT '{"provider":"manual"}',
    bindings jsonb NOT NULL,
    steps jsonb NOT NULL DEFAULT '{}',
    approvals jsonb NOT NULL DEFAULT '{}',
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','waiting_approval','waiting_connection','waiting_external','succeeded','failed','canceled','interrupted')),
    pending_node text,
    error text,
    claim_id uuid,
    claim_expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (project_id,flow_id,version) REFERENCES studio_versions(project_id,flow_id,version)
);
CREATE INDEX IF NOT EXISTS studio_runs_project_recent ON studio_runs(project_id,created_at DESC,id);
ALTER TABLE studio_runs ADD COLUMN IF NOT EXISTS github_source_connection_id uuid;
ALTER TABLE studio_runs ADD COLUMN IF NOT EXISTS action_poll_at timestamptz;
-- NULL until retirement is claimed, then the next cleanup attempt. Infinity records completion.
ALTER TABLE studio_runs ADD COLUMN IF NOT EXISTS volume_cleanup_at timestamptz;
-- Step timing spans use only the database clock. A span without finishedAt is not closed; status "interrupted" stays unclosed.
ALTER TABLE studio_runs ADD COLUMN IF NOT EXISTS step_spans jsonb NOT NULL DEFAULT '[]';
CREATE OR REPLACE FUNCTION studio_interrupt_spans(spans jsonb) RETURNS jsonb LANGUAGE sql STABLE AS $fn$
    SELECT coalesce(jsonb_agg(CASE WHEN s.value ? 'finishedAt' OR s.value->>'status'='interrupted' THEN s.value
        ELSE s.value || '{"status":"interrupted"}'::jsonb END ORDER BY s.ord),'[]'::jsonb)
    FROM jsonb_array_elements(CASE WHEN jsonb_typeof(spans)='array' THEN spans ELSE '[]'::jsonb END) WITH ORDINALITY s(value,ord)
$fn$;
-- Interrupts every open span, then opens one span per node. Recording stops at 200 entries.
CREATE OR REPLACE FUNCTION studio_open_spans(spans jsonb, nodes text[], kind text, round integer) RETURNS jsonb
LANGUAGE sql STABLE AS $fn$
    SELECT base.value || coalesce((
        SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object('node',n.node,'kind',coalesce(kind,'step'),'round',round,
            'startedAt',to_jsonb(now()),'status','unknown')) ORDER BY n.ord)
        FROM unnest(nodes) WITH ORDINALITY n(node,ord) WHERE n.ord <= 200 - jsonb_array_length(base.value)
    ),'[]'::jsonb)
    FROM (SELECT studio_interrupt_spans(spans) AS value) base
$fn$;
-- Polling a waiting_external step re-executes its node. The last closed waiting_external span of that node and kind is reopened
-- (finishedAt removed, startedAt kept) so one waiting period stays one span. Otherwise this opens a new span.
CREATE OR REPLACE FUNCTION studio_open_span(spans jsonb, node text, kind text, round integer) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $fn$
DECLARE
    base jsonb := studio_interrupt_spans(spans);
    last integer;
BEGIN
    SELECT max(s.ord) - 1 INTO last FROM jsonb_array_elements(base) WITH ORDINALITY s(value,ord) WHERE s.value->>'node' = node;
    IF last IS NOT NULL AND base->last->>'status' = 'waiting_external' AND base->last ? 'finishedAt'
        AND coalesce(base->last->>'kind','step') = coalesce(kind,'step') AND base->last->>'round' IS NOT DISTINCT FROM round::text THEN
        RETURN jsonb_set(base, ARRAY[last::text], (base->last) - 'finishedAt' || '{"status":"unknown"}'::jsonb);
    END IF;
    RETURN studio_open_spans(base, ARRAY[node], kind, round);
END $fn$;
-- Closes open spans (all, or only those of one node) with the executed status. Unknown statuses are recorded as "unknown".
CREATE OR REPLACE FUNCTION studio_close_spans(spans jsonb, node text, status text) RETURNS jsonb LANGUAGE sql STABLE AS $fn$
    SELECT coalesce(jsonb_agg(CASE
        WHEN s.value ? 'finishedAt' OR s.value->>'status'='interrupted' OR node IS NOT NULL AND s.value->>'node' IS DISTINCT FROM node
            THEN s.value
        WHEN norm.status='interrupted' THEN s.value || '{"status":"interrupted"}'::jsonb
        ELSE s.value || jsonb_build_object('status',norm.status,'finishedAt',to_jsonb(now())) END ORDER BY s.ord),'[]'::jsonb)
    FROM jsonb_array_elements(CASE WHEN jsonb_typeof(spans)='array' THEN spans ELSE '[]'::jsonb END) WITH ORDINALITY s(value,ord)
    CROSS JOIN (SELECT CASE WHEN status IN ('succeeded','failed','waiting_approval','waiting_connection','waiting_external',
        'interrupted','skipped','queued') THEN status ELSE 'unknown' END AS status) norm
$fn$;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='studio_runs'::regclass AND conname='studio_runs_status_check'
        AND pg_get_constraintdef(oid) NOT LIKE '%waiting_external%') THEN
        ALTER TABLE studio_runs DROP CONSTRAINT studio_runs_status_check;
        ALTER TABLE studio_runs ADD CONSTRAINT studio_runs_status_check CHECK
            (status IN ('queued','running','waiting_approval','waiting_connection','waiting_external','succeeded','failed','canceled','interrupted'));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS studio_runs_version ON studio_runs(project_id,flow_id,version);
CREATE INDEX IF NOT EXISTS studio_runs_parent ON studio_runs(parent_run_id);
CREATE INDEX IF NOT EXISTS studio_runs_queue ON studio_runs(updated_at,id) WHERE status='queued';
CREATE INDEX IF NOT EXISTS studio_runs_lease ON studio_runs(claim_expires_at) WHERE status='running';
CREATE INDEX IF NOT EXISTS studio_runs_action_poll ON studio_runs(action_poll_at,id) WHERE status='waiting_external';
CREATE INDEX IF NOT EXISTS studio_runs_volume_cleanup ON studio_runs(updated_at,id)
    WHERE status IN ('succeeded','failed','canceled','interrupted') AND volume_cleanup_at IS DISTINCT FROM 'infinity'::timestamptz;
CREATE TABLE IF NOT EXISTS studio_action_operations (
    run_id uuid NOT NULL REFERENCES studio_runs(id) ON DELETE CASCADE,
    node_id text NOT NULL,
    attempt integer NOT NULL CHECK (attempt BETWEEN 1 AND 9),
    correction_cycle integer NOT NULL DEFAULT 0 CHECK (correction_cycle BETWEEN 0 AND 2),
    cycle_attempt integer NOT NULL DEFAULT 1 CHECK (cycle_attempt BETWEEN 1 AND 3),
    operation_id uuid NOT NULL UNIQUE,
    stage text NOT NULL CHECK (stage IN ('ready','dispatching','pending','succeeded','failed','blocked','uncertain','waiting_connection')),
    action text NOT NULL,
    action_version integer NOT NULL,
    resource_id uuid NOT NULL,
    inputs jsonb NOT NULL,
    receipt jsonb,
    output jsonb,
    lease_owner uuid,
    poll_count integer NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id,node_id,attempt)
);
ALTER TABLE studio_action_operations ADD COLUMN IF NOT EXISTS correction_cycle integer NOT NULL DEFAULT 0 CHECK (correction_cycle BETWEEN 0 AND 2);
ALTER TABLE studio_action_operations ADD COLUMN IF NOT EXISTS cycle_attempt integer CHECK (cycle_attempt BETWEEN 1 AND 3);
UPDATE studio_action_operations SET cycle_attempt=attempt WHERE cycle_attempt IS NULL;
ALTER TABLE studio_action_operations ALTER COLUMN cycle_attempt SET NOT NULL;
ALTER TABLE studio_action_operations ALTER COLUMN cycle_attempt SET DEFAULT 1;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='studio_action_operations'::regclass AND conname='studio_action_operations_attempt_check'
        AND pg_get_constraintdef(oid) NOT LIKE '%<= 9%') THEN
        ALTER TABLE studio_action_operations DROP CONSTRAINT studio_action_operations_attempt_check;
        ALTER TABLE studio_action_operations ADD CONSTRAINT studio_action_operations_attempt_check CHECK (attempt BETWEEN 1 AND 9);
    END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS studio_action_operations_cycle_attempt
    ON studio_action_operations(run_id,node_id,correction_cycle,cycle_attempt);
CREATE TABLE IF NOT EXISTS studio_run_retries (
    run_id uuid NOT NULL REFERENCES studio_runs(id) ON DELETE CASCADE,
    request_id uuid NOT NULL,
    node_id text NOT NULL,
    PRIMARY KEY (run_id,request_id)
);
ALTER TABLE studio_run_retries ADD COLUMN IF NOT EXISTS mode text;
ALTER TABLE studio_run_retries ADD COLUMN IF NOT EXISTS history_length integer;
ALTER TABLE studio_run_retries ADD COLUMN IF NOT EXISTS connection_id uuid;
CREATE TABLE IF NOT EXISTS studio_run_subflows (
    parent_run_id uuid NOT NULL REFERENCES studio_runs(id) ON DELETE CASCADE,
    node_id text NOT NULL,
    child_run_id uuid NOT NULL UNIQUE REFERENCES studio_runs(id) ON DELETE CASCADE,
    PRIMARY KEY (parent_run_id,node_id)
);
CREATE TABLE IF NOT EXISTS studio_run_restarts (
    parent_run_id uuid NOT NULL REFERENCES studio_runs(id) ON DELETE CASCADE,
    request_id uuid NOT NULL,
    run_id uuid NOT NULL UNIQUE REFERENCES studio_runs(id) ON DELETE CASCADE,
    PRIMARY KEY (parent_run_id,request_id)
);
CREATE TABLE IF NOT EXISTS studio_triggers (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL,
    flow_id uuid NOT NULL,
    name text NOT NULL,
    provider text NOT NULL CHECK (provider IN ('github','jira','azure','task','generic')),
    secret bytea NOT NULL,
    filter jsonb NOT NULL DEFAULT '{}',
    FOREIGN KEY (project_id,flow_id) REFERENCES studio_flows(project_id,id) ON DELETE CASCADE
);
ALTER TABLE studio_triggers ADD COLUMN IF NOT EXISTS filter jsonb NOT NULL DEFAULT '{}';
ALTER TABLE studio_triggers ADD COLUMN IF NOT EXISTS github_automation_callback text;
ALTER TABLE studio_triggers ADD COLUMN IF NOT EXISTS github_automation_registered boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS studio_triggers_flow ON studio_triggers(project_id,flow_id);
CREATE UNIQUE INDEX IF NOT EXISTS studio_triggers_github_automation ON studio_triggers
    (project_id,flow_id,lower(filter->>'repository')) WHERE github_automation_callback IS NOT NULL;
CREATE TABLE IF NOT EXISTS studio_deliveries (
    trigger_id uuid NOT NULL REFERENCES studio_triggers(id) ON DELETE CASCADE,
    event_key text NOT NULL,
    event_digest bytea,
    run_id uuid NOT NULL REFERENCES studio_runs(id),
    PRIMARY KEY (trigger_id,event_key),
    UNIQUE (trigger_id,event_digest)
);
CREATE INDEX IF NOT EXISTS studio_deliveries_run ON studio_deliveries(run_id);

CREATE TABLE IF NOT EXISTS studio_run_clarifications (
    run_id uuid NOT NULL REFERENCES studio_runs(id) ON DELETE CASCADE,
    node_id text NOT NULL,
    round integer NOT NULL CHECK (round BETWEEN 1 AND 2),
    request_id uuid NOT NULL,
    gate_token uuid NOT NULL,
    question jsonb NOT NULL,
    answer jsonb NOT NULL,
    answered_by uuid NOT NULL REFERENCES studio_users(id),
    answered_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id,node_id,round),
    UNIQUE (run_id,request_id)
);
ALTER TABLE studio_run_clarifications ALTER COLUMN answered_by DROP NOT NULL;
