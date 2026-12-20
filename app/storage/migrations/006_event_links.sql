-- A second unique index on incidents can break concurrent V1.1 deliveries
-- using ON CONFLICT (id). Verify scope only when writing the new link.
CREATE FUNCTION check_event_ticket_scope() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM incidents
        WHERE id = NEW.incident_id AND tenant_id = NEW.tenant_id AND user_id = NEW.user_id
          AND document->>'service' = NEW.service AND document->>'environment' = NEW.environment
          AND document->>'service_version' = NEW.service_version
        FOR SHARE
    ) THEN
        RAISE EXCEPTION 'event ticket scope mismatch' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;

CREATE TABLE event_ticket_links (
    incident_id text PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    source text NOT NULL,
    service text NOT NULL,
    environment text NOT NULL,
    service_version text NOT NULL,
    event_id uuid NOT NULL,
    event_revision bigint NOT NULL CHECK (event_revision > 0),
    ticket_reason text NOT NULL CHECK (ticket_reason IN
        ('critical', 'high', 'unknown', 'immediate', 'threshold', 'expiry', 'manual')),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (incident_id) REFERENCES incidents(id),
    UNIQUE (tenant_id, user_id, source, service, environment, event_id)
);
CREATE TRIGGER event_ticket_scope BEFORE INSERT OR UPDATE ON event_ticket_links
    FOR EACH ROW EXECUTE FUNCTION check_event_ticket_scope();

INSERT INTO incident_schema_versions(version) VALUES (6);
