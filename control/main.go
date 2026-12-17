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
)

func run(ctx context.Context, routes []config) error {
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
	workerCtx, stopWorker := context.WithCancel(ctx)
	defer stopWorker()
	var workers sync.WaitGroup
	for _, route := range routes {
		workers.Go(func() { dispatchLoop(workerCtx, store, route.scope, newBridgeClient(route)) })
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
	if len(os.Args) == 2 && os.Args[1] == "--check-config" {
		slog.Info("configuration validated", "routes", len(cfg))
		return
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, cfg); err != nil {
		slog.Error("control service stopped", "error", err)
		os.Exit(1)
	}
}
