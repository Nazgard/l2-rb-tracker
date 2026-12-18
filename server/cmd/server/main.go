// Command server — точка сборки (composition root): единственное место,
// где внутренние слои связываются с конкретными реализациями.
package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/doo9/l2-rb-tracker/server/internal/application"
	"github.com/doo9/l2-rb-tracker/server/internal/infrastructure/sqlite"
	"github.com/doo9/l2-rb-tracker/server/internal/interfaces/httpapi"
)

func main() {
	log := slog.New(slog.NewTextHandler(os.Stdout, nil))
	if err := run(log); err != nil {
		log.Error("fatal", "err", err)
		os.Exit(1)
	}
}

func run(log *slog.Logger) error {
	addr := env("RB_LISTEN", "127.0.0.1:8080") // наружу — через nginx/caddy с TLS
	dbPath := env("RB_DB", "data/rb.db")
	keys, err := parseKeys(os.Getenv("RB_INGEST_KEYS"))
	if err != nil {
		return err
	}

	if err := os.MkdirAll(filepath.Dir(dbPath), 0o755); err != nil {
		return err
	}
	store, err := sqlite.Open(dbPath)
	if err != nil {
		return err
	}
	defer store.Close()

	clock := application.ClockFunc(func() time.Time { return time.Now().UTC() })
	query := application.NewQueryService(store, store, clock)
	query.Images = store
	api := &httpapi.Server{
		Ingest: application.NewIngestService(store, store, clock),
		Query:  query,
		Images: application.NewImageService(store, store),
		Keys:   keys,
		Log:    log,
	}
	srv := &http.Server{
		Addr:              addr,
		Handler:           api.Handler(),
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      15 * time.Second,
		IdleTimeout:       60 * time.Second,
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	go func() {
		<-ctx.Done()
		sctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = srv.Shutdown(sctx)
	}()

	log.Info("listening", "addr", addr, "db", dbPath, "clients", len(keys))
	if err := srv.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}

// parseKeys разбирает RB_INGEST_KEYS="home-pc:токен,laptop:токен2" в map токен -> клиент.
func parseKeys(s string) (map[string]string, error) {
	keys := map[string]string{}
	for _, part := range strings.Split(s, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		name, tok, ok := strings.Cut(part, ":")
		if !ok || name == "" || len(tok) < 16 {
			return nil, fmt.Errorf("RB_INGEST_KEYS: ожидается имя:токен (токен не короче 16 символов)")
		}
		keys[tok] = name
	}
	if len(keys) == 0 {
		return nil, errors.New("RB_INGEST_KEYS не задан: без ключа никто не сможет присылать данные")
	}
	return keys, nil
}

func env(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}
