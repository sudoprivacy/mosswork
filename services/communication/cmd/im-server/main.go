package main

import (
	"context"
	"flag"
	"mosswork/communication/internal/config"
	"mosswork/communication/internal/deps"
	"mosswork/communication/internal/httpx"
	"mosswork/communication/internal/idgen"
	"mosswork/communication/internal/observability"
	"mosswork/communication/internal/serverapp"
	"mosswork/communication/internal/store"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/pkg/errors"
)

func main() {
	migrate := flag.Bool("migrate", false, "apply communication migrations and exit")
	healthcheck := flag.Bool("healthcheck", false, "check local HTTP and database readiness")
	flag.Parse()
	if *healthcheck {
		client := &http.Client{Timeout: 3 * time.Second, Transport: &http.Transport{}}
		response, err := client.Get("http://127.0.0.1:8090/healthz")
		if err != nil {
			os.Exit(1)
		}
		response.Body.Close()
		if response.StatusCode != http.StatusOK {
			os.Exit(1)
		}
		return
	}
	log := observability.NewLogger("info", os.Stdout)
	cfg, e := config.Load()
	if e != nil {
		log.Error("configuration failed", "error", e)
		os.Exit(2)
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	st, e := store.Open(ctx, cfg.DatabaseURL, cfg.Resource.PoolMaxConns)
	if e != nil {
		if os.Getenv("MOSSWORK_IM_DATABASE_URL_FILE") != "" {
			log.Error("communication database connection failed; check credentials, network and TLS")
		} else {
			log.Error("database unavailable", "error", e)
		}
		os.Exit(2)
	}
	defer st.Close()
	if expected := os.Getenv("MOSSWORK_OFFLINE_PG_FINGERPRINT"); expected != "" {
		var fingerprint string
		e = st.Pool.QueryRow(ctx, "SELECT fingerprint FROM public.mosswork_offline_binding WHERE purpose='communication'").Scan(&fingerprint)
		if e != nil || fingerprint != expected {
			log.Error("communication database binding missing or belongs to another site")
			os.Exit(2)
		}
	}
	if *migrate {
		if _, e = st.Migrate(ctx); e != nil {
			log.Error("migration failed", "error", e)
			os.Exit(2)
		}
		return
	}
	if e = st.CheckShape(ctx); e != nil {
		log.Error("schema mismatch", "error", e)
		os.Exit(2)
	}
	d := &deps.Deps{Cfg: cfg, Log: log, Store: st, Cursor: httpx.NewCursor(cfg.CursorKey), InstanceID: idgen.New("im")}
	a := serverapp.New(d)
	if e = a.Start(ctx); e != nil {
		log.Error("workers unavailable", "error", e)
		os.Exit(2)
	}
	defer a.Stop()
	srv := &http.Server{Addr: cfg.Listen, Handler: a.Handler(st), ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 120 * time.Second, IdleTimeout: 120 * time.Second}
	go func() {
		<-ctx.Done()
		c, stop := context.WithTimeout(context.Background(), 15*time.Second)
		defer stop()
		_ = srv.Shutdown(c)
	}()
	if e = srv.ListenAndServe(); e != nil && !errors.Is(e, http.ErrServerClosed) {
		log.Error("server failed", "error", e)
		os.Exit(2)
	}
}
