package postgres

import (
	"time"

	"github.com/jackc/pgx/v5/pgtype"
)

// PostgreSQL 只保留微秒。读取时补回 timeParts 拆出的纳秒余数。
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
