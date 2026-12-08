package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"waku-go/internal/config"
	"waku-go/internal/miniauth"
	"waku-go/internal/panel"
	"waku-go/internal/storage"
)

func run() error {
	path := flag.String("settings", "settings.toml", "path to existing Waku settings")
	port := flag.Int("port", 8181, "local preview port")
	writeAccounts := flag.Bool("write-test-accounts", false, "enable login and profile writes against an isolated test database")
	flag.Parse()
	cfg, err := config.Load(*path)
	if err != nil {
		return err
	}
	key, err := miniauth.SigningKey(cfg.WebAppJWTSecret, cfg.Token)
	if err != nil {
		return err
	}
	store, err := storage.OpenPanelStore(cfg.DBURL, cfg.Owners)
	if err != nil {
		return err
	}
	defer store.Close()
	listener, err := net.Listen("tcp4", fmt.Sprintf("127.0.0.1:%d", *port))
	if err != nil {
		return err
	}
	handler := panel.Handler(store, key)
	mode := "Read-only"
	if *writeAccounts {
		if cfg.Token == "" || cfg.WebAppInitDataTTL <= 0 || cfg.WebAppJWTTTL <= 0 {
			return errors.New("account preview needs a bot token and positive initData/session lifetimes")
		}
		handler = panel.AccountHandler(store, key, cfg.Token, time.Duration(cfg.WebAppInitDataTTL)*time.Second, time.Duration(cfg.WebAppJWTTTL)*time.Second)
		mode = "Test-write"
	}
	server := &http.Server{
		Handler: handler, ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout: 10 * time.Second, WriteTimeout: 15 * time.Second, IdleTimeout: 30 * time.Second,
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	done := make(chan struct{})
	go func() {
		defer close(done)
		<-ctx.Done()
		shutdown, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if server.Shutdown(shutdown) != nil {
			_ = server.Close()
		}
	}()
	fmt.Fprintf(os.Stderr, "%s Mini App preview listening on %s\n", mode, listener.Addr())
	err = server.Serve(listener)
	stop()
	<-done
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
