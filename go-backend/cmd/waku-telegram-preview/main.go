package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"time"

	"waku-go/internal/config"
	"waku-go/internal/provider"
	"waku-go/internal/sandbox"
	"waku-go/internal/skills"
	"waku-go/internal/storage"
	"waku-go/internal/telegram"
)

func run() error {
	settings := flag.String("settings", "settings.toml", "Waku settings to load model configuration from")
	business := flag.Bool("business", false, "enable replies on test Business connections if enabled in settings")
	chatPolicy := flag.Bool("chat-policy", false, "read chat switches from test PostgreSQL and enable text triggers")
	skillFile := flag.String("skills", "data/go-skills.json", "persistent Markdown skill library")
	handoffFile := flag.String("handoff", "data/go-handoff.json", "persistent memory of opted-in groups")
	stickerExtension := flag.String("sticker-extension", "", "absolute path to trusted sqlite-vec library; enables stickers on a test database copy")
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
	registry, err := skills.Open(*skillFile)
	if err != nil {
		return fmt.Errorf("open skill library: %w", err)
	}
	var handoff *telegram.Handoff
	if len(cfg.HandoffChats) > 0 {
		if *skillFile == *handoffFile {
			return errors.New("skill library and handoff must use different files")
		}
		handoff, err = telegram.OpenHandoff(*handoffFile, cfg.HandoffChats)
		if err != nil {
			return fmt.Errorf("open handoff memory: %w", err)
		}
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
	opts := telegram.Options{
		Prompt: cfg.AgentPrompt, Timeout: time.Duration(cfg.AgentRunTimeout) * time.Second,
		BusinessEnabled: *business && cfg.BusinessChatEnabled, Username: me.Username,
		Skills: registry, SkillInstallers: append(append([]int64(nil), cfg.Owners...), cfg.SkillInstallers...),
		Handoff: handoff, BotID: me.ID,
	}
	if *chatPolicy {
		policy, err := storage.OpenChatPolicy(cfg)
		if err != nil {
			return err
		}
		defer policy.Close()
		opts.ChatAllowed = policy.Allowed
		opts.BusinessEnabled = opts.BusinessEnabled && cfg.AgentEnabled
		opts.WakeKeywords = slices.DeleteFunc(slices.Clone(cfg.BotKeywords), func(s string) bool { return strings.TrimSpace(s) == "" })
		if len(opts.WakeKeywords) == 0 {
			opts.WakeKeywords = []string{cfg.Nickname}
		}
	}
	model := provider.Client{Config: cfg}
	if cfg.SandboxHost != "" {
		runner, err := sandbox.New(sandbox.Config{
			Host: cfg.SandboxHost, Port: cfg.SandboxPort, User: cfg.SandboxUser,
			Token: cfg.SandboxToken, KeyPath: cfg.SandboxKeyPath,
			Fingerprint: cfg.SandboxFingerprint, Timeout: time.Duration(cfg.SandboxTimeout) * time.Second,
		})
		if err != nil {
			return err
		}
		opts.Run = runner.Run
		opts.Owners = append([]int64(nil), cfg.Owners...)
	}
	if *stickerExtension != "" {
		if !*chatPolicy || !cfg.AgentEnabled || !cfg.StickerMemory {
			return errors.New("sticker preview requires -chat-policy, agent and agent_sticker_memory")
		}
		if !(cfg.StickerSampleRate >= 0 && cfg.StickerSampleRate <= 1) {
			return errors.New("sticker sample rate must be between 0 and 1")
		}
		probe, cancel := context.WithTimeout(ctx, 5*time.Second)
		index, err := storage.OpenStickerStore(probe, cfg.StickerDBPath, *stickerExtension, cfg.StickerDimensions, true)
		cancel()
		if err != nil {
			return err
		}
		defer index.Close()
		if cfg.StickerDescModel == "" {
			cfg.StickerDescModel = cfg.MultimodalModel
		}
		opts.Stickers = telegram.NewStickerMemory(index, model, api, telegram.StickerOptions{
			DescriptionModel: cfg.StickerDescModel, DescriptionPrompt: cfg.StickerDescPrompt,
			EmbeddingModel: cfg.StickerEmbedModel, Dimensions: cfg.StickerDimensions, SampleRate: cfg.StickerSampleRate,
		})
	}
	runtime := telegram.NewRuntime(api, model, opts)
	compressionDone := make(chan struct{})
	go func() {
		defer close(compressionDone)
		runtime.RunIdleCompression(ctx)
	}()
	fmt.Fprintln(os.Stderr, "Telegram text preview running; press Ctrl+C to stop")
	err = api.Poll(ctx, runtime)
	stop()
	runtime.Wait()
	<-compressionDone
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
