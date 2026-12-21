-- Route ownership is pinned by bindRoutes. No backfill of V1.1 alerts or jobs.
CREATE TABLE opspilot_control.events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id text NOT NULL,
    owner_id text NOT NULL,
    source text NOT NULL,
    service text NOT NULL,
    environment text NOT NULL,
    service_version text NOT NULL,
    policy text NOT NULL,
    policy_revision integer NOT NULL CHECK (policy_revision > 0),
    policy_snapshot jsonb NOT NULL CHECK (jsonb_typeof(policy_snapshot) = 'object'),
    primary_alert_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN ('firing', 'resolved')),
    severity text NOT NULL CHECK (severity IN ('unknown', 'low', 'medium', 'high', 'critical')),
    peak_severity text NOT NULL CHECK (peak_severity IN ('unknown', 'low', 'medium', 'high', 'critical')),
    active_count integer NOT NULL,
    total_count integer NOT NULL CHECK (total_count > 0),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    opened_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    accept_until timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    sealed_at timestamptz,
    seal_reason text,
    resolved_at timestamptz,
    FOREIGN KEY (source, service, environment)
        REFERENCES opspilot_control.route_owners (source, service, environment),
    CHECK (active_count BETWEEN 0 AND total_count),
    CHECK ((status = 'resolved') = (active_count = 0)),
    CHECK ((status = 'resolved') = (resolved_at IS NOT NULL)),
    CHECK (resolved_at IS NULL OR sealed_at IS NOT NULL),
    CHECK ((sealed_at IS NULL) = (seal_reason IS NULL)),
    CHECK (accept_until > opened_at)
);

-- Reuse the existing route primary key. A redundant unique index would
-- compete with bindRoutes' ON CONFLICT target during concurrent startup.
CREATE FUNCTION opspilot_control.check_event_owner() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM opspilot_control.route_owners
        WHERE source = NEW.source AND service = NEW.service AND environment = NEW.environment
          AND tenant_id = NEW.tenant_id AND owner_id = NEW.owner_id
        FOR SHARE
    ) THEN
        RAISE EXCEPTION 'event owner mismatch' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER event_owner BEFORE INSERT OR UPDATE OF source, service, environment, tenant_id, owner_id
    ON opspilot_control.events FOR EACH ROW EXECUTE FUNCTION opspilot_control.check_event_owner();

-- Writers must seal an expired event before admitting a new group.
CREATE UNIQUE INDEX events_accepting ON opspilot_control.events
    (tenant_id, owner_id, source, service, environment, service_version, policy, policy_revision)
    WHERE sealed_at IS NULL;
CREATE INDEX events_expiry ON opspilot_control.events (accept_until, id) WHERE sealed_at IS NULL;
CREATE INDEX events_scope_time ON opspilot_control.events
    (tenant_id, owner_id, source, service, environment, opened_at DESC, id DESC);

CREATE TABLE opspilot_control.event_alerts (
    event_id uuid NOT NULL REFERENCES opspilot_control.events(id),
    alert_id uuid NOT NULL UNIQUE REFERENCES opspilot_control.alerts(id),
    joined_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    join_reason text NOT NULL,
    trigger_name varchar(120) NOT NULL,
    trigger_severity varchar(40) NOT NULL,
    PRIMARY KEY (event_id, alert_id)
);
CREATE INDEX event_alerts_page ON opspilot_control.event_alerts (event_id, joined_at, alert_id);
-- Insert the event and its first member together, in that order.
ALTER TABLE opspilot_control.events ADD CONSTRAINT primary_is_member
    FOREIGN KEY (id, primary_alert_id) REFERENCES opspilot_control.event_alerts(event_id, alert_id)
    DEFERRABLE INITIALLY DEFERRED;

-- Check immutable route columns only on association; avoid a new covering
-- index over the entire V1.1 alerts table. Ownership follows route_owners.
CREATE FUNCTION opspilot_control.check_member_scope() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM opspilot_control.events e JOIN opspilot_control.alerts a
          ON (e.source, e.service, e.environment, e.service_version)
           = (a.source, a.service, a.environment, a.version)
        WHERE e.id = NEW.event_id AND a.id = NEW.alert_id
    ) THEN
        RAISE EXCEPTION 'event member scope mismatch' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER event_member_scope BEFORE INSERT OR UPDATE OF event_id, alert_id
    ON opspilot_control.event_alerts FOR EACH ROW EXECUTE FUNCTION opspilot_control.check_member_scope();

ALTER TABLE opspilot_control.incident_jobs
    ADD COLUMN event_id uuid,
    ADD COLUMN event_revision bigint,
    ADD COLUMN ticket_reason text,
    ADD FOREIGN KEY (event_id, alert_id) REFERENCES opspilot_control.event_alerts(event_id, alert_id),
    ADD CHECK ((event_id IS NULL AND event_revision IS NULL AND ticket_reason IS NULL)
            OR (event_id IS NOT NULL AND event_revision IS NOT NULL AND event_revision > 0
                AND ticket_reason IS NOT NULL AND ticket_reason IN
                ('critical', 'high', 'unknown', 'immediate', 'threshold', 'expiry', 'manual')));
CREATE UNIQUE INDEX incident_jobs_event ON opspilot_control.incident_jobs(event_id) WHERE event_id IS NOT NULL;

CREATE TABLE opspilot_control.event_timeline (
    event_id uuid NOT NULL REFERENCES opspilot_control.events(id),
    seq bigint GENERATED ALWAYS AS IDENTITY,
    revision bigint NOT NULL CHECK (revision > 0),
    action text NOT NULL,
    alert_id uuid,
    job_id uuid REFERENCES opspilot_control.incident_jobs(id),
    actor text,
    reason text NOT NULL,
    request_key text,
    occurred_at timestamptz NOT NULL,
    occurred_at_ns smallint NOT NULL DEFAULT 0 CHECK (occurred_at_ns BETWEEN 0 AND 999),
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (event_id, seq),
    FOREIGN KEY (event_id, alert_id) REFERENCES opspilot_control.event_alerts(event_id, alert_id),
    CHECK (request_key IS NULL OR actor IS NOT NULL)
);
CREATE UNIQUE INDEX event_timeline_request ON opspilot_control.event_timeline
    (event_id, actor, action, request_key) WHERE request_key IS NOT NULL;

-- A job ID is globally unique, but audit rows must not point into another
-- event. Check only timeline writes, without indexing every legacy job again.
CREATE FUNCTION opspilot_control.check_timeline() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'event timeline is append-only' USING ERRCODE = '23514';
    END IF;
    IF NEW.job_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM opspilot_control.incident_jobs
        WHERE id = NEW.job_id AND event_id = NEW.event_id
    ) THEN
        RAISE EXCEPTION 'event job mismatch' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER event_timeline_append BEFORE INSERT OR UPDATE OR DELETE
    ON opspilot_control.event_timeline FOR EACH ROW EXECUTE FUNCTION opspilot_control.check_timeline();

INSERT INTO opspilot_control.schema_versions(version) VALUES (3);
