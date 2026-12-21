package postgres

import (
	"context"
	"errors"
	"fmt"

	"github.com/jackc/pgx/v5"

	"opspilot/control/internal/event"
	"opspilot/control/internal/routing"
)

// Pin the delivery identity across restarts, including jobs not yet claimed.
func (s *Store) BindRoutes(ctx context.Context, routes []routing.Route) error {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)
	for _, r := range routes {
		if r.Owner == "" {
			continue
		}
		tag, err := tx.Exec(ctx, `INSERT INTO opspilot_control.route_owners AS old(source,service,environment,tenant_id,owner_id)
    VALUES($1,$2,$3,$4,$5) ON CONFLICT(source,service,environment) DO UPDATE SET owner_id=old.owner_id
    WHERE old.owner_id=excluded.owner_id AND old.tenant_id=excluded.tenant_id`, r.Scope.Source, r.Scope.Service, r.Scope.Environment, r.Tenant, r.Owner)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return errors.New("route owner changed; use a new source")
		}
	}
	return tx.Commit(ctx)
}

// Old mixed-mode receivers could commit just the alert half of a change.
// The original upgrade time and job reason cannot be reconstructed safely
// from a recovery. Refuse to seal or sweep that history on startup.
func checkEventHistory(ctx context.Context, tx pgx.Tx, scope routing.Scope) error {
	var mismatch bool
	err := tx.QueryRow(ctx, `SELECT EXISTS(
        SELECT e.id FROM opspilot_control.events e
        LEFT JOIN opspilot_control.event_alerts m ON m.event_id=e.id
        LEFT JOIN opspilot_control.alerts a ON a.id=m.alert_id AND a.status='firing'
        WHERE e.source=$1 AND e.service=$2 AND e.environment=$3 AND e.active_count>0
        GROUP BY e.id
        HAVING count(a.id)<>e.active_count
            OR max(array_position($4::text[],a.severity::text)) IS DISTINCT FROM array_position($4::text[],e.severity)
            OR (e.severity IN ('high','critical','unknown') AND NOT EXISTS (
                SELECT FROM opspilot_control.incident_jobs j WHERE j.event_id=e.id))
    )`, scope.Source, scope.Service, scope.Environment, event.Levels).Scan(&mismatch)
	if err != nil {
		return err
	}
	if mismatch {
		return fmt.Errorf("event membership inconsistent for %s/%s/%s; reconcile before startup", scope.Source, scope.Service, scope.Environment)
	}
	return nil
}

// Reject configuration changes that silently reuse an existing policy revision.
// On rollback only the admission of NEW members stops. Historical associations
// continue to receive updates and active threshold groups keep their deadline.
func (s *Store) ConfigureEvents(ctx context.Context, routes []routing.Route, policies event.Config) error {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)
	if _, err = tx.Exec(ctx, "SELECT pg_advisory_xact_lock(2043579234,2)"); err != nil {
		return err
	}
	configured := event.Config{}
	for _, c := range routes {
		scope := c.Scope
		route := policies[scope]
		var history bool
		err = tx.QueryRow(ctx, `SELECT EXISTS(SELECT FROM opspilot_control.events WHERE source=$1 AND service=$2 AND environment=$3)`, scope.Source, scope.Service, scope.Environment).Scan(&history)
		if err != nil {
			return err
		}
		if c.Owner == "" || c.Tenant == "" {
			if history || route != nil {
				return errors.New("historical events require a registered owner")
			}
			continue
		}
		if route == nil {
			route = &event.Route{Tenant: c.Tenant, Owner: c.Owner}
		}
		// Another receiver may create the first member after this transaction.
		// Keep every owned route available for updates and deadline sweeps,
		// even when this process admits no new members.
		configured[scope] = route
		if !history && len(route.Policies) == 0 {
			continue
		}
		if history {
			if err = checkEventHistory(ctx, tx, scope); err != nil {
				return err
			}
		}
		current := map[string]int{}
		for _, p := range route.Policies {
			if current[p.Name] != 0 {
				continue
			}
			var conflict bool
			err = tx.QueryRow(ctx, `SELECT EXISTS(SELECT FROM opspilot_control.events
                WHERE source=$1 AND service=$2 AND environment=$3 AND policy=$4
                AND (policy_revision>$5 OR (policy_revision=$5 AND policy_snapshot<>$6::jsonb)))`,
				scope.Source, scope.Service, scope.Environment, p.Name, p.Revision, p).Scan(&conflict)
			if err != nil {
				return err
			}
			if conflict {
				return fmt.Errorf("event policy %s requires a new revision", p.Name)
			}
			current[p.Name] = p.Revision
		}
		_, err = tx.Exec(ctx, `WITH retired AS (
           UPDATE opspilot_control.events SET sealed_at=now(),seal_reason='policy_disabled',updated_at=now(),revision=revision+1
           WHERE source=$1 AND service=$2 AND environment=$3 AND sealed_at IS NULL
             AND (service_version<>$4 OR ($5::jsonb->>policy)::int IS DISTINCT FROM policy_revision)
           RETURNING id,revision)
           INSERT INTO opspilot_control.event_timeline(event_id,revision,action,reason,occurred_at)
           SELECT id,revision,'sealed','policy_disabled',now() FROM retired`, scope.Source, scope.Service, scope.Environment, scope.Version, current)
		if err != nil {
			return err
		}
	}
	if err = tx.Commit(ctx); err != nil {
		return err
	}
	s.events = configured
	return nil
}

// HasEventRoutes also covers routes maintaining historical events after rollback.
func (s *Store) HasEventRoutes() bool { return len(s.events) > 0 }
