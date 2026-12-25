// Package postgres 管理控制库迁移和事务，提交后才通知派发池和热点计数器。
package postgres

import (
	"context"
	_ "embed"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"opspilot/control/internal/event"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
)

//go:embed schema.sql
var postgresSchema string

//go:embed v2.sql
var upgradeV2 string

//go:embed v3.sql
var upgradeV3 string

const (
	controlSchemaVersion = 3
	maxAlertWriters      = 12
	reservedConns        = 2
)

// SchemaVersion 供发布预检使用，检查版本时无需连接数据库。
func SchemaVersion() int { return controlSchemaVersion }

var ErrSchemaVersion = errors.New("unsupported control schema version")

// Store 管理控制库连接池。批写开关和提交回调需在接收请求前配置好。
type Store struct {
	events      event.Config
	memberStats memberStatsCache
	intakes     intakeBatches
	pool        *pgxpool.Pool
	writers     chan struct{}
	BatchWrite  bool
	AfterCommit func(routing.Scope, time.Time, map[string]intake.Counts)
	Wake        func(routing.Scope, uint64)
}

func Open(ctx context.Context, dsn string) (*Store, error) {
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		return nil, fmt.Errorf("open control database: %w", err)
	}
	if err := bootstrapStore(ctx, pool); err != nil {
		pool.Close()
		return nil, fmt.Errorf("initialize control schema: %w", err)
	}
	// 尽量给派发和健康检查留出连接余量。小连接池也至少允许一个写入请求。
	maxConns := int(pool.Config().MaxConns)
	writerLimit := max(1, min(maxAlertWriters, maxConns-reservedConns))
	return &Store{
		pool:    pool,
		writers: make(chan struct{}, writerLimit),
	}, nil
}

func bootstrapStore(ctx context.Context, pool *pgxpool.Pool) error {
	tx, err := pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)
	// 多个接收器可能同时启动。先取得事务级咨询锁，再检查版本，避免重复执行同一轮迁移。
	if _, err := tx.Exec(ctx, "SELECT pg_advisory_xact_lock(2043579234, 1)"); err != nil {
		return err
	}
	var hasVersions bool
	if err := tx.QueryRow(ctx, "SELECT to_regclass('opspilot_control.schema_versions') IS NOT NULL").Scan(&hasVersions); err != nil {
		return err
	}
	var installed int
	if hasVersions {
		var count int
		err := tx.QueryRow(ctx, "SELECT COALESCE(MAX(version), 0), count(*) FROM opspilot_control.schema_versions").Scan(&installed, &count)
		if err != nil {
			return err
		}
		if installed != count || installed > controlSchemaVersion {
			return fmt.Errorf("%w: installed %d (%d migrations), expected %d", ErrSchemaVersion, installed, count, controlSchemaVersion)
		}
	}
	migrations := [controlSchemaVersion]string{postgresSchema, upgradeV2, upgradeV3}
	for _, migration := range migrations[installed:] {
		if _, err := tx.Exec(ctx, migration); err != nil {
			return err
		}
	}
	return tx.Commit(ctx)
}

func (s *Store) Close() {
	s.pool.Close()
}

func (s *Store) Ready(ctx context.Context) error {
	return s.pool.Ping(ctx)
}
