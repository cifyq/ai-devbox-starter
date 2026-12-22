ALTER TABLE studio_triggers ADD COLUMN IF NOT EXISTS task_resource_id uuid;
CREATE INDEX IF NOT EXISTS studio_triggers_task_resource ON studio_triggers(task_resource_id) WHERE task_resource_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS studio_task_status_expectations (
    operation_id uuid PRIMARY KEY REFERENCES studio_action_operations(operation_id) ON DELETE CASCADE,
    resource_id uuid NOT NULL,
    task_id text NOT NULL,
    previous_status text NOT NULL,
    target_status text NOT NULL,
    actor_key text,
    provider_revision integer,
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '2 minutes'),
    CHECK (actor_key IS NOT NULL OR provider_revision IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS studio_task_status_expectation_match ON studio_task_status_expectations(resource_id,task_id,expires_at);
ALTER TABLE studio_task_status_expectations ADD COLUMN IF NOT EXISTS azure_outcome text NOT NULL DEFAULT 'unverified'
    CHECK (azure_outcome IN ('unverified','pending','applied','released'));
ALTER TABLE studio_task_status_expectations ADD COLUMN IF NOT EXISTS azure_marker text;
ALTER TABLE studio_task_status_expectations ADD COLUMN IF NOT EXISTS azure_probe_at timestamptz;
CREATE INDEX IF NOT EXISTS studio_task_status_azure_recovery ON studio_task_status_expectations(azure_probe_at)
    WHERE azure_outcome='pending' AND azure_marker IS NOT NULL;

CREATE TABLE IF NOT EXISTS studio_task_webhook_suppressions (
    operation_id uuid NOT NULL REFERENCES studio_task_status_expectations(operation_id) ON DELETE CASCADE,
    trigger_id uuid NOT NULL REFERENCES studio_triggers(id) ON DELETE CASCADE,
    event_key text NOT NULL,
    event_digest bytea,
    PRIMARY KEY (trigger_id,operation_id),
    UNIQUE (trigger_id,event_key),
    UNIQUE (trigger_id,event_digest)
);

CREATE TABLE IF NOT EXISTS studio_azure_pending_webhooks (
    trigger_id uuid NOT NULL REFERENCES studio_triggers(id) ON DELETE CASCADE,
    operation_id uuid NOT NULL REFERENCES studio_task_status_expectations(operation_id) ON DELETE CASCADE,
    event_key text NOT NULL,
    project_id uuid NOT NULL,
    flow_id uuid NOT NULL,
    version integer NOT NULL,
    source jsonb NOT NULL,
    bindings jsonb NOT NULL,
    input jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trigger_id,operation_id),
    UNIQUE (trigger_id,event_key)
);
CREATE INDEX IF NOT EXISTS studio_azure_pending_webhooks_operation ON studio_azure_pending_webhooks(operation_id);

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='studio_connections'::regclass AND conname='studio_connection_oauth_check') THEN
        ALTER TABLE studio_connections DROP CONSTRAINT studio_connection_auth_mode_check;
        ALTER TABLE studio_connections ADD CONSTRAINT studio_connection_auth_mode_check CHECK (
            auth_mode='key' OR
            (auth_mode='device' AND owner_id IS NOT NULL AND provider IN ('codex','copilot') AND endpoint IS NULL) OR
            (auth_mode='github_app' AND owner_id IS NOT NULL AND provider='github' AND endpoint IS NULL AND octet_length(secret)=0) OR
            (auth_mode='oauth' AND provider IN ('github','azure-devops','jira','teams','slack') AND endpoint IS NULL AND octet_length(secret)=0)
        );
        ALTER TABLE studio_connections ADD CONSTRAINT studio_connection_oauth_check CHECK (auth_mode<>'oauth' OR octet_length(secret)=0);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS studio_oauth_apps (
    provider text PRIMARY KEY CHECK (provider IN ('github','azure-devops','jira','teams','slack')),
    revision uuid NOT NULL UNIQUE,
    client_id text NOT NULL,
    client_secret bytea NOT NULL,
    redirect_uri text NOT NULL,
    tenant_id uuid
);
ALTER TABLE studio_oauth_apps ADD COLUMN IF NOT EXISTS github_slug text;

CREATE TABLE IF NOT EXISTS studio_github_oauth_setups (
    state_hash bytea PRIMARY KEY,
    project_id uuid NOT NULL,
    user_id uuid NOT NULL,
    session_hash bytea NOT NULL REFERENCES studio_sessions(token_hash) ON DELETE CASCADE,
    origin text NOT NULL,
    organization text,
    expires_at timestamptz NOT NULL,
    UNIQUE (session_hash,project_id),
    FOREIGN KEY (project_id,user_id) REFERENCES studio_members(project_id,user_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS studio_github_oauth_setups_expiry ON studio_github_oauth_setups(expires_at);
CREATE INDEX IF NOT EXISTS studio_github_oauth_setups_member ON studio_github_oauth_setups(project_id,user_id);

CREATE TABLE IF NOT EXISTS studio_oauth_logins (
    state_hash bytea PRIMARY KEY,
    proof_hash bytea NOT NULL,
    verifier bytea NOT NULL,
    app_revision uuid NOT NULL,
    provider text NOT NULL REFERENCES studio_oauth_apps(provider) ON DELETE CASCADE,
    project_id uuid NOT NULL,
    user_id uuid NOT NULL,
    session_hash bytea NOT NULL REFERENCES studio_sessions(token_hash) ON DELETE CASCADE,
    is_shared boolean NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '10 minutes'),
    UNIQUE (provider,session_hash),
    FOREIGN KEY (project_id,user_id) REFERENCES studio_members(project_id,user_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS studio_oauth_logins_expiry ON studio_oauth_logins(expires_at);
CREATE INDEX IF NOT EXISTS studio_oauth_logins_member ON studio_oauth_logins(project_id,user_id);
CREATE INDEX IF NOT EXISTS studio_oauth_logins_session ON studio_oauth_logins(session_hash);
CREATE INDEX IF NOT EXISTS studio_oauth_logins_app ON studio_oauth_logins(app_revision);

CREATE TABLE IF NOT EXISTS studio_oauth_grants (
    connection_id uuid PRIMARY KEY REFERENCES studio_connections(id) ON DELETE CASCADE,
    app_revision uuid NOT NULL,
    access_token bytea NOT NULL,
    refresh_token bytea NOT NULL,
    expires_at timestamptz NOT NULL,
    reauthorize boolean NOT NULL DEFAULT false
);
