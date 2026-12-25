package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"opspilot/control/internal/dispatch"
	"opspilot/control/internal/event"
	"opspilot/control/internal/hotspot"
	"opspilot/control/internal/httpapi"
	"opspilot/control/internal/postgres"
	"opspilot/control/internal/routing"
)

const (
	startupTimeout     = 15 * time.Second
	shutdownTimeout    = 10 * time.Second
	healthCheckTimeout = 3 * time.Second
	maxHeaderBytes     = 16 << 10
)

func run(ctx context.Context, routes []routing.Route, tuning dispatch.Tuning, hotspotConfig hotspot.Config, policies event.Config) error {
	// routing.Load 保证至少有一条路由。所有路由共用监听地址和控制库，这里只取公共配置。
	cfg := routes[0]
	// 启动超时只覆盖 Open 中的连接和建表过程。Open 返回后就能释放计时器，连接池由 store.Close 关闭。
	startupCtx, cancelStartup := context.WithTimeout(ctx, startupTimeout)
	store, err := postgres.Open(startupCtx, cfg.DSN)
	cancelStartup()
	if err != nil {
		if errors.Is(err, postgres.ErrSchemaVersion) {
			return err
		}
		return fmt.Errorf("control database initialization failed")
	}
	defer store.Close()
	if err := store.BindRoutes(ctx, routes); err != nil {
		return err
	}
	if err := store.ConfigureEvents(ctx, routes, policies); err != nil {
		return err
	}
	// workerCtx 和 startupCtx 都从 ctx 派生，后台任务不受启动超时的影响。
	workerCtx, stopWorker := context.WithCancel(ctx)
	defer stopWorker()
	var workers sync.WaitGroup
	store.BatchWrite = tuning.Batch
	var gate dispatch.Gate
	heat := hotspot.Open(hotspotConfig, routes, store)
	if heat != nil {
		defer heat.Close()
		// 这里只登记回调，等告警事务提交成功后再统计热点，避免把回滚的数据算进去。
		store.AfterCommit = heat.Record
		gate = heat
		workers.Go(func() { heat.Run(workerCtx) })
	}
	// Start 启动派发协程，并在启用共享池时返回唤醒函数。任务本身保存在 PostgreSQL。
	store.Wake = dispatch.Start(workerCtx, &workers, routes, tuning, store, gate)
	if store.HasEventRoutes() {
		workers.Go(func() { store.SweepEvents(workerCtx) })
	}
	server := &http.Server{
		Addr:              cfg.Address,
		Handler:           httpapi.New(routes, store, heat),
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      15 * time.Second,
		IdleTimeout:       time.Minute,
		MaxHeaderBytes:    maxHeaderBytes,
	}
	// 即使主协程先收到退出信号，监听协程也能把最后一次结果写入缓冲区并退出。
	serverError := make(chan error, 1)
	go func() {
		slog.Info("control API listening", "address", cfg.Address)
		serverError <- server.ListenAndServe()
	}()

	select {
	case <-ctx.Done():
	case err = <-serverError:
	}
	stopWorker()
	// 父 ctx 此时可能已取消，用独立的超时给正在处理的 HTTP 请求留出收尾时间。
	shutdownCtx, cancelShutdown := context.WithTimeout(context.Background(), shutdownTimeout)
	defer cancelShutdown()
	if shutdownErr := server.Shutdown(shutdownCtx); shutdownErr != nil {
		_ = server.Close()
		if err == nil {
			err = shutdownErr
		}
	}
	workers.Wait()
	if heat != nil {
		// HTTP 停机期间仍可能有请求提交，最后再刷一次热点计数。
		heat.Flush(context.Background(), time.Now())
	}
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--schema-version" {
		fmt.Println(postgres.SchemaVersion())
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--healthcheck" {
		client := http.Client{Timeout: healthCheckTimeout}
		for _, path := range []string{"/healthz", "/readyz"} {
			resp, err := client.Get("http://" + os.Getenv("OPSPILOT_CONTROL_ADDR") + path)
			if err != nil || resp.StatusCode != http.StatusOK {
				os.Exit(1)
			}
			resp.Body.Close()
		}
		return
	}
	routes, err := routing.Load()
	if err != nil {
		slog.Error("invalid control configuration", "error", err)
		os.Exit(1)
	}
	tuning, err := dispatch.ParseTuning(os.Getenv)
	if err != nil {
		slog.Error("invalid control configuration", "error", err)
		os.Exit(1)
	}
	hotspotConfig, err := hotspot.ParseConfig(os.Getenv, routes)
	if err != nil {
		slog.Error("invalid hotspot configuration", "error", err)
		os.Exit(1)
	}
	policies, err := event.Load(routes)
	if err != nil {
		slog.Error("invalid event configuration", "error", err)
		os.Exit(1)
	}
	// 启动脚本用这个入口校验配置，到这里就返回，不连接控制库或监听端口。
	if len(os.Args) == 2 && os.Args[1] == "--check-config" {
		slog.Info("configuration validated", "routes", len(routes))
		return
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, routes, tuning, hotspotConfig, policies); err != nil {
		slog.Error("control service stopped", "error", err)
		os.Exit(1)
	}
}
