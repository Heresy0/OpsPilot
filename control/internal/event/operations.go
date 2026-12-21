package event

import (
	"errors"
	"time"

	"github.com/jackc/pgx/v5/pgtype"
)

type Query struct {
	Status, Severity, Incident string
	Start, End                 *time.Time
	After                      pgtype.UUID
	Seq                        int64
}

type Change struct {
	Actor      string `json:"actor"`
	Reason     string `json:"reason"`
	Key        string `json:"request_key"`
	Revision   int64  `json:"expected_revision"`
	Misgrouped bool   `json:"misgrouped,omitempty"`
}

type Result struct {
	ID       string  `json:"event_id"`
	Revision int64   `json:"revision"`
	Job      *string `json:"job_id"`
	Created  bool    `json:"created"`
	Replayed bool    `json:"replayed"`
}

var ErrConflict = errors.New("event revision or request content conflict")

var ErrUnconfirmed = errors.New("delivery not confirmed")

var Levels = []string{"low", "medium", "unknown", "high", "critical"}
