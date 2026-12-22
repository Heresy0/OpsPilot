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

func run(ctx context.Context, routes []routing.Route, t dispatch.Tuning, hot hotspot.Config, policies event.Config) error {
	cfg := routes[0]
	startupCtx, cancelStartup := context.WithTimeout(ctx, 15*time.Second)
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
	workerCtx, stopWorker := context.WithCancel(ctx)
	defer stopWorker()
	var workers sync.WaitGroup
	store.BatchWrite = t.Batch
	var gate dispatch.Gate
	heat := hotspot.Open(hot, routes, store)
	if heat != nil {
		defer heat.Close()
		store.AfterCommit = heat.Record
		gate = heat
		workers.Go(func() { heat.Run(workerCtx) })
	}
	store.Wake = dispatch.Start(workerCtx, &workers, routes, t, store, gate)
	if store.HasEventRoutes() {
		workers.Go(func() { store.SweepEvents(workerCtx) })
	}
	server := &http.Server{
		Addr: cfg.Address, Handler: httpapi.New(routes, store, heat),
		ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second,
		WriteTimeout: 15 * time.Second, IdleTimeout: time.Minute,
		MaxHeaderBytes: 16 << 10,
	}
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
	shutdownCtx, cancelShutdown := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancelShutdown()
	if shutdownErr := server.Shutdown(shutdownCtx); shutdownErr != nil {
		_ = server.Close()
		if err == nil {
			err = shutdownErr
		}
	}
	workers.Wait()
	if heat != nil {
		// Include requests which committed during graceful HTTP shutdown.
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
		client := http.Client{Timeout: 3 * time.Second}
		for _, path := range []string{"/healthz", "/readyz"} {
			resp, err := client.Get("http://" + os.Getenv("OPSPILOT_CONTROL_ADDR") + path)
			if err != nil || resp.StatusCode != http.StatusOK {
				os.Exit(1)
			}
			resp.Body.Close()
		}
		return
	}
	cfg, err := routing.Load()
	if err != nil {
		slog.Error("invalid control configuration", "error", err)
		os.Exit(1)
	}
	t, err := dispatch.ParseTuning(os.Getenv)
	if err != nil {
		slog.Error("invalid control configuration", "error", err)
		os.Exit(1)
	}
	hot, err := hotspot.ParseConfig(os.Getenv, cfg)
	if err != nil {
		slog.Error("invalid hotspot configuration", "error", err)
		os.Exit(1)
	}
	policies, err := event.Load(cfg)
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
