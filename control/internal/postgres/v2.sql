CREATE TABLE IF NOT EXISTS opspilot_control.route_owners (
 source text NOT NULL, service text NOT NULL, environment text NOT NULL,
 tenant_id text NOT NULL, owner_id text NOT NULL, PRIMARY KEY(source,service,environment)
);
CREATE TABLE IF NOT EXISTS opspilot_control.retry_audit (
 job_id uuid NOT NULL, actor text NOT NULL, reason text NOT NULL,
 previous_error text, attempt integer NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS alerts_scope_time ON opspilot_control.alerts
    (source, service, environment, starts_at DESC, starts_at_ns DESC, id DESC);
INSERT INTO opspilot_control.schema_versions(version) VALUES (2) ON CONFLICT DO NOTHING;
