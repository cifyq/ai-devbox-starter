CREATE TABLE IF NOT EXISTS studio_external_resources (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES studio_projects(id) ON DELETE CASCADE,
    owner_id uuid,
    connection_id uuid REFERENCES studio_connections(id) ON DELETE SET NULL,
    name text NOT NULL,
    kind text NOT NULL,
    provider text NOT NULL,
    config jsonb NOT NULL CHECK (jsonb_typeof(config) = 'object'),
    UNIQUE NULLS NOT DISTINCT (project_id,owner_id,name),
    FOREIGN KEY (project_id,owner_id) REFERENCES studio_members(project_id,user_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS studio_external_resources_connection ON studio_external_resources(connection_id);
