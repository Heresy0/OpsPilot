ALTER TABLE incidents ADD COLUMN IF NOT EXISTS alert_delivery_digest TEXT;
INSERT INTO incident_schema_versions(version) VALUES (4) ON CONFLICT DO NOTHING;
