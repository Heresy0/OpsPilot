-- name: InsertDeployment :execrows
INSERT INTO opspilot_control.deployments (
    source, service, environment, deployment_id, version, occurred_at, occurred_at_ns, url
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
ON CONFLICT (source, service, environment, deployment_id) DO NOTHING;

-- name: DeploymentMatches :one
SELECT (version = $5 AND occurred_at = $6 AND occurred_at_ns = $7 AND url = $8)::bool AS matches
FROM opspilot_control.deployments
WHERE source = $1 AND service = $2 AND environment = $3 AND deployment_id = $4;

-- name: ListDeployments :many
SELECT deployment_id, version, occurred_at, occurred_at_ns, url
FROM opspilot_control.deployments
WHERE source = $1 AND service = $2 AND environment = $3
  AND (occurred_at, occurred_at_ns) >= (sqlc.arg(start_at)::timestamptz, sqlc.arg(start_ns)::smallint)
  AND (occurred_at, occurred_at_ns) <= (sqlc.arg(end_at)::timestamptz, sqlc.arg(end_ns)::smallint)
ORDER BY occurred_at DESC, occurred_at_ns DESC, deployment_id DESC
LIMIT 10;
