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

	"github.com/redis/go-redis/v9"
)

func run(ctx context.Context, routes []config, t tuning, hot hotspotConfig, policies eventConfig) error {
	cfg := routes[0]
	startupCtx, cancelStartup := context.WithTimeout(ctx, 15*time.Second)
	store, err := openStore(startupCtx, cfg.dsn)
	cancelStartup()
	if err != nil {
		if errors.Is(err, ErrSchemaVersion) {
			return err
		}
		return fmt.Errorf("control database initialization failed")
	}
	defer store.Close()
	if err := store.bindRoutes(ctx, routes); err != nil {
		return err
	}
	if err := store.configureEvents(ctx, routes, policies); err != nil {
		return err
	}
	workerCtx, stopWorker := context.WithCancel(ctx)
	defer stopWorker()
	var workers sync.WaitGroup
	store.batchWrite = t.batch
	var gate dispatchGate
	if hot.mode != "off" {
		backend := redisBackend{client: redis.NewClient(hot.options)}
		defer backend.client.Close()
		store.heat = newHotspots(hot, routes, backend, backend, store, time.Now())
		store.afterCommit = store.heat.record
		gate = store.heat
		workers.Go(func() { store.heat.run(workerCtx) })
	}
	if t.workers > 0 {
		pool := newPool(routes, t, store, gate)
		store.wake = pool.notify
		for range t.workers {
			workers.Go(func() { pool.worker(workerCtx) })
		}
	} else {
		for _, route := range routes {
			workers.Go(func() { dispatchLoop(workerCtx, store, route.scope, newBridgeClient(route), gate) })
		}
	}
	if len(store.events) > 0 {
		workers.Go(func() { store.sweepEvents(workerCtx) })
	}
	server := &http.Server{
		Addr: cfg.address, Handler: routedAPI(routes, store),
		ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second,
		WriteTimeout: 15 * time.Second, IdleTimeout: time.Minute,
		MaxHeaderBytes: 16 << 10,
	}
	serverError := make(chan error, 1)
	go func() {
		slog.Info("control API listening", "address", cfg.address)
		serverError <- server.ListenAndServe()
	}()

	select {
	case <-ctx.Done():
	case err = <-serverError:
	}
	stopWorker()
	shutdownCtx, cancelShutdown := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancelShutdown()
	if shutdownErr := server.Shutdown(shutdownCtx); shutdownErr != nil {
		_ = server.Close()
		if err == nil {
			err = shutdownErr
		}
	}
	workers.Wait()
	if store.heat != nil {
		// Include requests which committed during graceful HTTP shutdown.
		store.heat.flush(context.Background(), time.Now())
	}
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

func main() {
	cfg, err := loadRoutes()
	if err != nil {
		slog.Error("invalid control configuration", "error", err)
		os.Exit(1)
	}
	t, err := parseTuning(os.Getenv)
	if err != nil {
		slog.Error("invalid control configuration", "error", err)
		os.Exit(1)
	}
	hot, err := parseHotspots(os.Getenv, cfg)
	if err != nil {
		slog.Error("invalid hotspot configuration", "error", err)
		os.Exit(1)
	}
	policies, err := loadEvents(cfg)
	if err != nil {
		slog.Error("invalid event configuration", "error", err)
		os.Exit(1)
	}
	if len(os.Args) == 2 && os.Args[1] == "--check-config" {
		slog.Info("configuration validated", "routes", len(cfg))
		return
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, cfg, t, hot, policies); err != nil {
		slog.Error("control service stopped", "error", err)
		os.Exit(1)
	}
}
