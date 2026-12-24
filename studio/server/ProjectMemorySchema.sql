-- Project memory, Stage 1: the Studio project context record and its per-run frozen copy.
-- Idempotent. Applies on plain PostgreSQL and on pgvector images; no vector objects are created here.
CREATE TABLE IF NOT EXISTS studio_project_context (
    project_id uuid PRIMARY KEY REFERENCES studio_projects(id) ON DELETE CASCADE,
    language text CHECK (language IS NULL OR language IN ('dotnet','python','node','go','rust','java','other')),
    framework text NOT NULL DEFAULT '',
    framework_version text NOT NULL DEFAULT '',
    stack_locked boolean NOT NULL DEFAULT false CHECK (NOT stack_locked OR language IS NOT NULL),
    build_command text NOT NULL DEFAULT '',
    test_command text NOT NULL DEFAULT '',
    conventions text NOT NULL DEFAULT '' CHECK (octet_length(conventions) <= 4096),
    source text NOT NULL DEFAULT 'detected' CHECK (source IN ('detected','manual')),
    detected jsonb NOT NULL DEFAULT '{}'::jsonb,
    memory_since timestamptz NOT NULL DEFAULT now(),
    revision integer NOT NULL DEFAULT 1,
    updated_by uuid REFERENCES studio_users(id) ON DELETE SET NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO studio_project_context(project_id) SELECT id FROM studio_projects ON CONFLICT (project_id) DO NOTHING;

ALTER TABLE studio_runs ADD COLUMN IF NOT EXISTS project_context jsonb;
