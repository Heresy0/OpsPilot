package postgres

import (
	"time"

	"github.com/jackc/pgx/v5/pgtype"
)

// PostgreSQL 只保留微秒。将纳秒余数单独存储，保证告警标识和回执载荷的时间精度。
func timeParts(t time.Time) (time.Time, int16) {
	return t.UTC().Truncate(time.Microsecond), int16(t.Nanosecond() % int(time.Microsecond))
}

func optionalTimeParts(t *time.Time) (*time.Time, *int16) {
	if t == nil {
		return nil, nil
	}
	at, ns := timeParts(*t)
	return &at, &ns
}

func timestamp(at time.Time, ns int16) time.Time {
	return at.UTC().Add(time.Duration(ns))
}

// 表约束保证结束时间和纳秒余数同时存在或同时为空。
func optionalTimestamp(at *time.Time, ns *int16) *time.Time {
	if at == nil {
		return nil
	}
	return new(timestamp(*at, *ns))
}

func uuidText(id pgtype.UUID) *string {
	if !id.Valid {
		return nil
	}
	return new(id.String())
}
