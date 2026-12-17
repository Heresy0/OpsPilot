CREATE SCHEMA IF NOT EXISTS opspilot_control;

CREATE TABLE IF NOT EXISTS opspilot_control.alerts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source varchar(128) NOT NULL,
    service varchar(80) NOT NULL,
    environment varchar(40) NOT NULL,
    version varchar(40) NOT NULL,
    fingerprint varchar(128) NOT NULL,
    name varchar(120) NOT NULL,
    severity varchar(40) NOT NULL,
    status text NOT NULL CHECK (status IN ('firing', 'resolved')),
    starts_at timestamptz NOT NULL,
    starts_at_ns smallint NOT NULL CHECK (starts_at_ns BETWEEN 0 AND 999),
    ends_at timestamptz,
    ends_at_ns smallint CHECK (ends_at_ns BETWEEN 0 AND 999),
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((ends_at IS NULL) = (ends_at_ns IS NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS alerts_occurrence_key ON opspilot_control.alerts
    (source, service, environment, fingerprint, starts_at, starts_at_ns);
CREATE INDEX IF NOT EXISTS alerts_scope_time ON opspilot_control.alerts
    (source, service, environment, starts_at DESC, starts_at_ns DESC, id DESC);

CREATE TABLE IF NOT EXISTS opspilot_control.incident_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    alert_id uuid NOT NULL UNIQUE REFERENCES opspilot_control.alerts(id) ON DELETE CASCADE,
    trigger_name varchar(120) NOT NULL,
    trigger_severity varchar(40) NOT NULL,
    trigger_ends_at timestamptz,
    trigger_ends_at_ns smallint CHECK (trigger_ends_at_ns BETWEEN 0 AND 999),
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'completed', 'failed')),
    attempt integer NOT NULL DEFAULT 0,
    available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_token uuid,
    lease_expires_at timestamptz,
    last_error varchar(240),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((trigger_ends_at IS NULL) = (trigger_ends_at_ns IS NULL)),
    CHECK ((state = 'running') = (lease_token IS NOT NULL)),
    CHECK ((state = 'running') = (lease_expires_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS incident_jobs_pending
    ON opspilot_control.incident_jobs (available_at, id) WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS incident_jobs_running
    ON opspilot_control.incident_jobs (lease_expires_at, id) WHERE state = 'running';

CREATE TABLE IF NOT EXISTS opspilot_control.deployments (
    source varchar(128) NOT NULL,
    service varchar(80) NOT NULL,
    environment varchar(40) NOT NULL,
    deployment_id varchar(256) NOT NULL,
    version varchar(40) NOT NULL,
    occurred_at timestamptz NOT NULL,
    occurred_at_ns smallint NOT NULL CHECK (occurred_at_ns BETWEEN 0 AND 999),
    url varchar(2048) NOT NULL,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (source, service, environment, deployment_id)
);

CREATE INDEX IF NOT EXISTS deployments_scope_time ON opspilot_control.deployments
    (source, service, environment, occurred_at DESC, occurred_at_ns DESC, deployment_id DESC);

CREATE TABLE IF NOT EXISTS opspilot_control.schema_versions (
    version integer PRIMARY KEY CHECK (version > 0)
);
INSERT INTO opspilot_control.schema_versions (version) VALUES (1) ON CONFLICT DO NOTHING;
