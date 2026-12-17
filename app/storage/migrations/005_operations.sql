CREATE TABLE IF NOT EXISTS service_edits (
 tenant_id text NOT NULL, service text NOT NULL, environment text NOT NULL,
 revision int NOT NULL, actor text NOT NULL, version text NOT NULL, enabled boolean NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(tenant_id,service,environment,revision)
);
CREATE TABLE IF NOT EXISTS diagnosis_queue (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), incident_id text NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
 tenant_id text NOT NULL, user_id text NOT NULL, service text NOT NULL, environment text NOT NULL,
 revision int NOT NULL, request_key text NOT NULL, execution jsonb NOT NULL,
 priority int NOT NULL, policy jsonb, rule text, reserved int NOT NULL DEFAULT 0, budget_day date,
 state text NOT NULL CHECK (state IN ('waiting','leased','running','completed','partial','failed','cancelled','skipped','review')),
 reason text, attempts int NOT NULL DEFAULT 0, lease uuid, expires_at timestamptz,
 cancel_requested boolean NOT NULL DEFAULT false, run_id text UNIQUE REFERENCES research_runs(run_id) ON DELETE CASCADE,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE (incident_id,request_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_queue_per_incident ON diagnosis_queue(incident_id)
 WHERE state IN ('waiting','leased','running');
CREATE INDEX IF NOT EXISTS queue_dispatch ON diagnosis_queue(state,created_at);
CREATE INDEX IF NOT EXISTS queue_budget ON diagnosis_queue(tenant_id,service,environment,rule,budget_day);
CREATE TABLE IF NOT EXISTS automation_pauses (
 tenant_id text NOT NULL, service text NOT NULL, environment text NOT NULL,
 actor text NOT NULL, paused boolean NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(tenant_id,service,environment)
);
INSERT INTO incident_schema_versions(version) VALUES (5) ON CONFLICT DO NOTHING;
