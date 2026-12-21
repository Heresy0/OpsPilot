package postgres

import (
	"context"
	"errors"

	"github.com/jackc/pgx/v5"

	"opspilot/control/internal/event"
	"opspilot/control/internal/routing"
)

func (s *Store) MutateEvent(ctx context.Context, c routing.Route, id, op string, a event.Change) (event.Result, error) {
	var result event.Result
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return result, err
	}
	defer tx.Rollback(ctx)
	e, err := readEvent(tx.QueryRow(ctx, "SELECT "+eventColumns+" FROM opspilot_control.events e WHERE "+
		eventScopeSQL+" AND e.id=$6 FOR UPDATE OF e", eventArgs(c, id)...))
	if err != nil {
		return result, err
	}
	result.ID = e.id
	action := "ticket_requested"
	if op == "seal" {
		action = "sealed"
		if a.Misgrouped {
			action = "misgrouped"
		}
	}
	// The scope and identity have already been checked. A successful operation
	// increments exactly once, so the stored revision also binds its precondition.
	var prior, reason string
	err = tx.QueryRow(ctx, `SELECT action,reason,revision,job_id::text FROM opspilot_control.event_timeline
        WHERE event_id=$1 AND actor=$2 AND request_key=$3 AND (action='ticket_requested')=$4`,
		e.id, a.Actor, a.Key, op == "ticket").Scan(&prior, &reason, &result.Revision, &result.Job)
	if err == nil {
		if action != prior || reason != a.Reason || result.Revision-1 != a.Revision {
			return result, event.ErrConflict
		}
		result.Replayed = true
		return result, nil
	}
	if !errors.Is(err, pgx.ErrNoRows) {
		return result, err
	}
	if a.Revision != e.revision {
		return result, event.ErrConflict
	}
	b := eventBatch{scope: c.Scope}
	if err = tx.QueryRow(ctx, `SELECT clock_timestamp(),(SELECT id::text FROM opspilot_control.incident_jobs WHERE event_id=$1)`, e.id).Scan(&b.now, &result.Job); err != nil {
		return result, err
	}
	e.revision++
	result.Revision = e.revision
	if op == "ticket" && result.Job == nil {
		e.ticketed = false
		job := b.ticket(e, e.primary, "manual")
		result.Job = &job
		result.Created = true
	}
	if op == "seal" && e.sealed == nil {
		e.sealed = &b.now
		e.seal = "manual"
		if a.Misgrouped {
			e.seal = "misgrouped"
		}
	}
	b.persist(e)
	b.sql.Queue(`INSERT INTO opspilot_control.event_timeline
        (event_id,revision,action,job_id,actor,reason,request_key,occurred_at,received_at)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$8)`, e.id, e.revision, action, result.Job, a.Actor, a.Reason, a.Key, b.now)
	return result, b.commit(ctx, s, tx, b.now)
}
