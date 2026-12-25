// Package intake 定义接收、入库和派发共用的告警及发布记录。
package intake

import (
	"context"
	"errors"
	"time"

	"github.com/jackc/pgx/v5/pgtype"
)

type Alert struct {
	Fingerprint, Name, Status, Severity string
	StartsAt                            time.Time
	EndsAt                              *time.Time
}

type Deployment struct {
	ID          string    `json:"deployment_id"`
	Service     string    `json:"service"`
	Environment string    `json:"environment"`
	Version     string    `json:"version"`
	URL         string    `json:"url"`
	OccurredAt  time.Time `json:"occurred_at"`
}

type Filter struct {
	Status, Dispatch, Rule string
	After                  pgtype.UUID
	Incident               pgtype.UUID
}

type Record struct {
	EventID      *string    `json:"event_id,omitempty"`
	TicketReason *string    `json:"ticket_reason,omitempty"`
	TicketMode   *string    `json:"ticket_mode,omitempty"`
	ActiveCount  *int       `json:"active_count,omitempty"`
	Minimum      *int       `json:"min_active_instances,omitempty"`
	ID           string     `json:"id"`
	Name         string     `json:"name"`
	Fingerprint  string     `json:"fingerprint"`
	Version      string     `json:"version"`
	Severity     string     `json:"severity"`
	Status       string     `json:"status"`
	StartsAt     time.Time  `json:"starts_at"`
	EndsAt       *time.Time `json:"ends_at"`
	ReceivedAt   time.Time  `json:"received_at"`
	Dispatch     string     `json:"dispatch"`
	Attempts     int        `json:"attempts"`
	LastError    *string    `json:"last_error"`
	IncidentID   *string    `json:"incident_id"`
}

type Page struct {
	Items []Record `json:"items"`
	Next  *string  `json:"next"`
}

type Counts struct {
	NewInstances int64 `json:"new_instances"`
	NewMembers   int64 `json:"new_members"`
	NewEvents    int64 `json:"new_events"`
	Firing       int64 `json:"firing"`
	Resolved     int64 `json:"resolved"`
	NewJobs      int64 `json:"new_jobs"`
}

type receivedAtKey struct{}

// WithReceivedAt 保留 HTTP 到达时间，批处理和锁等待不会改变热点统计所属的时间桶。
func WithReceivedAt(ctx context.Context, at time.Time) context.Context {
	return context.WithValue(ctx, receivedAtKey{}, at)
}

func ReceivedAt(ctx context.Context) time.Time {
	if at, ok := ctx.Value(receivedAtKey{}).(time.Time); ok {
		return at
	}
	return time.Now()
}

func (c Counts) Plus(d Counts) Counts {
	return Counts{
		Firing:       c.Firing + d.Firing,
		Resolved:     c.Resolved + d.Resolved,
		NewJobs:      c.NewJobs + d.NewJobs,
		NewInstances: c.NewInstances + d.NewInstances,
		NewMembers:   c.NewMembers + d.NewMembers,
		NewEvents:    c.NewEvents + d.NewEvents,
	}
}

var ErrDeploymentConflict = errors.New("deployment ID already exists with different data")
