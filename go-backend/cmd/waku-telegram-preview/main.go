package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"regexp"
	"strings"
	"syscall"
	"time"

	"waku-go/internal/config"
	"waku-go/internal/provider"
	"waku-go/internal/telegram"
)

func run() error {
	settings := flag.String("settings", "settings.toml", "Waku settings to load model configuration from")
	business := flag.Bool("business", false, "enable replies on test Business connections if enabled in settings")
	flag.Parse()
	cfg, err := config.Load(*settings)
	if err != nil {
		return err
	}
	token := strings.TrimSpace(os.Getenv("WAKU_TELEGRAM_PREVIEW_TOKEN"))
	testID, _, _ := strings.Cut(token, ":")
	configID, _, _ := strings.Cut(strings.TrimSpace(cfg.Token), ":")
	if !regexp.MustCompile(`^[1-9][0-9]*:[A-Za-z0-9_-]+$`).MatchString(token) || testID == configID {
		return errors.New("set WAKU_TELEGRAM_PREVIEW_TOKEN to a separate test bot token")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	api := telegram.NewAPI(token)
	me, err := api.Me(ctx)
	if err != nil {
		return err
	}
	if !me.IsBot || me.Username == "" {
		return errors.New("Telegram did not return a bot identity")
	}
	runtime := telegram.NewRuntime(api, provider.Client{Config: cfg}, telegram.Options{
		Prompt: cfg.AgentPrompt, Timeout: time.Duration(cfg.AgentRunTimeout) * time.Second,
		BusinessEnabled: *business && cfg.BusinessChatEnabled, Username: me.Username,
	})
	fmt.Fprintln(os.Stderr, "Telegram text preview running; press Ctrl+C to stop")
	err = api.Poll(ctx, runtime)
	stop()
	runtime.Wait()
	if errors.Is(err, context.Canceled) {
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
