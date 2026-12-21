-- Check both directions of the binding. Refuse to hide pre-existing drift
-- when upgrading a database that already has v6 links.
DO $$
BEGIN
    IF EXISTS (
        SELECT FROM event_ticket_links l JOIN incidents i ON i.id=l.incident_id
        WHERE (i.tenant_id,i.user_id,i.document->>'service',i.document->>'environment',i.document->>'service_version')
              IS DISTINCT FROM (l.tenant_id,l.user_id,l.service,l.environment,l.service_version)
    ) THEN
        RAISE EXCEPTION 'inconsistent event ticket scope, reconcile before migration' USING ERRCODE = '23514';
    END IF;
END
$$;

CREATE FUNCTION protect_event_ticket_scope() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM event_ticket_links WHERE incident_id = OLD.id) THEN
        RAISE EXCEPTION 'linked incident scope is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER linked_incident_scope BEFORE UPDATE OF tenant_id, user_id, document ON incidents
    FOR EACH ROW WHEN (
        (OLD.tenant_id,OLD.user_id,OLD.document->>'service',OLD.document->>'environment',OLD.document->>'service_version')
        IS DISTINCT FROM
        (NEW.tenant_id,NEW.user_id,NEW.document->>'service',NEW.document->>'environment',NEW.document->>'service_version')
    ) EXECUTE FUNCTION protect_event_ticket_scope();

INSERT INTO incident_schema_versions(version) VALUES (7);
