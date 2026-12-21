-- name: BindRouteOwner :execrows
INSERT INTO opspilot_control.route_owners AS existing (
    source, service, environment, tenant_id, owner_id
) VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (source, service, environment) DO UPDATE SET owner_id = existing.owner_id
WHERE existing.owner_id = excluded.owner_id AND existing.tenant_id = excluded.tenant_id;
