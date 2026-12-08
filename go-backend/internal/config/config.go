// Package config reads the deployment settings shared with the Python backend.
package config

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"

	"github.com/pelletier/go-toml/v2"
)

type Provider struct {
	URL             string `toml:"url"`
	Key             string `toml:"key"`
	Type            string `toml:"type"`
	KeepSpecAsModel bool   `toml:"keep_spec_as_model"`
}

type Config struct {
	Token               string              `toml:"token"`
	Owners              []int64             `toml:"owners"`
	DBURL               string              `toml:"db_url"`
	JobStoreDBURL       string              `toml:"jobstore_db_url"`
	StickerMemory       bool                `toml:"agent_sticker_memory"`
	StickerDBPath       string              `toml:"agent_sticker_db_path"`
	StickerSampleRate   float64             `toml:"agent_sticker_memory_sample_rate"`
	StickerEmbedModel   string              `toml:"agent_sticker_embed_model"`
	StickerDimensions   int                 `toml:"agent_sticker_embed_dimensions"`
	StickerDescModel    string              `toml:"agent_sticker_description_model"`
	StickerDescPrompt   string              `toml:"agent_sticker_description_prompt"`
	AgentModel          string              `toml:"agent_model"`
	MultimodalModel     string              `toml:"agent_model_multimodal"`
	Providers           map[string]Provider `toml:"agent_providers"`
	WebAppJWTSecret     string              `toml:"webapp_jwt_secret"`
	WebAppJWTTTL        int                 `toml:"webapp_jwt_ttl"`
	WebAppInitDataTTL   int                 `toml:"webapp_initdata_ttl"`
	AgentPrompt         string              `toml:"agent_prompt"`
	AgentRunTimeout     int                 `toml:"agent_run_timeout"`
	BusinessChatEnabled bool                `toml:"business_chat_enabled"`
	SkillInstallers     []int64             `toml:"agent_skill_installers"`
	HandoffChats        []int64             `toml:"agent_handoff_chats"`
	AgentEnabled        bool                `toml:"agent"`
	BotKeywords         []string            `toml:"bot_keywords"`
	Nickname            string              `toml:"nickname"`
	AgentWhitelistMode  bool                `toml:"agent_whitelist_mode"`
	AgentWhitelist      []int64             `toml:"agent_whitelist"`
	SandboxHost         string              `toml:"agent_sandbox_host"`
	SandboxPort         int                 `toml:"agent_sandbox_port"`
	SandboxUser         string              `toml:"agent_sandbox_user"`
	SandboxToken        string              `toml:"agent_sandbox_instabox_token"`
	SandboxKeyPath      string              `toml:"agent_sandbox_key_path"`
	SandboxFingerprint  string              `toml:"agent_sandbox_host_key_fingerprint"`
	SandboxTimeout      int                 `toml:"agent_sandbox_timeout"`
}

// Load uses the deployment order: settings, the optional dev overlay in
// the same directory, then WAKU_ environment variables for the supported keys.
func Load(path string) (Config, error) {
	cfg := Config{
		DBURL:             "sqlite+aiosqlite:///./data/waku.db",
		StickerDBPath:     "data/sticker_vec.db",
		StickerSampleRate: 0.5,
		StickerDimensions: 1024,
		StickerDescPrompt: "Describe the emotion or meaning this sticker conveys in one or two sentences. Focus on how it would be used in conversation.",
		AgentModel:        "default/gpt-4.1",
		AgentRunTimeout:   180,
		Nickname:          "waku",
		WebAppJWTTTL:      21600,
		WebAppInitDataTTL: 300,
	}
	if err := loadFile(path, &cfg); err != nil {
		return Config{}, err
	}
	dev := filepath.Join(filepath.Dir(path), "settings.dev.toml")
	if filepath.Clean(path) != dev {
		if err := loadFile(dev, &cfg); err != nil && !errors.Is(err, os.ErrNotExist) {
			return Config{}, err
		}
	}
	for key, field := range map[string]*string{
		"TOKEN": &cfg.Token, "DB_URL": &cfg.DBURL, "JOBSTORE_DB_URL": &cfg.JobStoreDBURL,
		"AGENT_STICKER_DB_PATH":            &cfg.StickerDBPath,
		"AGENT_STICKER_EMBED_MODEL":        &cfg.StickerEmbedModel,
		"AGENT_STICKER_DESCRIPTION_MODEL":  &cfg.StickerDescModel,
		"AGENT_STICKER_DESCRIPTION_PROMPT": &cfg.StickerDescPrompt,
		"AGENT_MODEL":                      &cfg.AgentModel, "AGENT_MODEL_MULTIMODAL": &cfg.MultimodalModel,
		"WEBAPP_JWT_SECRET": &cfg.WebAppJWTSecret, "AGENT_PROMPT": &cfg.AgentPrompt,
		"NICKNAME": &cfg.Nickname,
	} {
		if value, ok := os.LookupEnv("WAKU_" + key); ok {
			*field = value
		}
	}
	if raw, ok := os.LookupEnv("WAKU_OWNERS"); ok {
		var value struct{ Owners []int64 }
		if err := toml.Unmarshal([]byte("Owners = "+raw), &value); err != nil {
			return Config{}, errors.New("WAKU_OWNERS must be a TOML array of integers")
		}
		cfg.Owners = value.Owners
	}
	for key, field := range map[string]*bool{
		"WAKU_AGENT":                 &cfg.AgentEnabled,
		"WAKU_AGENT_WHITELIST_MODE":  &cfg.AgentWhitelistMode,
		"WAKU_AGENT_STICKER_MEMORY":  &cfg.StickerMemory,
		"WAKU_BUSINESS_CHAT_ENABLED": &cfg.BusinessChatEnabled,
	} {
		if raw, ok := os.LookupEnv(key); ok {
			value, err := strconv.ParseBool(raw)
			if err != nil {
				return Config{}, fmt.Errorf("%s must be a boolean", key)
			}
			*field = value
		}
	}
	for key, field := range map[string]*int{
		"WAKU_AGENT_RUN_TIMEOUT":              &cfg.AgentRunTimeout,
		"WAKU_AGENT_STICKER_EMBED_DIMENSIONS": &cfg.StickerDimensions,
		"WAKU_WEBAPP_JWT_TTL":                 &cfg.WebAppJWTTTL,
		"WAKU_WEBAPP_INITDATA_TTL":            &cfg.WebAppInitDataTTL,
	} {
		if raw, ok := os.LookupEnv(key); ok {
			value, err := strconv.Atoi(raw)
			if err != nil {
				return Config{}, fmt.Errorf("%s must be an integer", key)
			}
			*field = value
		}
	}
	if raw, ok := os.LookupEnv("WAKU_AGENT_STICKER_MEMORY_SAMPLE_RATE"); ok {
		rate, err := strconv.ParseFloat(raw, 64)
		if err != nil || !(rate >= 0 && rate <= 1) {
			return Config{}, errors.New("WAKU_AGENT_STICKER_MEMORY_SAMPLE_RATE must be between 0 and 1")
		}
		cfg.StickerSampleRate = rate
	}
	if raw, ok := os.LookupEnv("WAKU_AGENT_WHITELIST"); ok {
		var value struct{ IDs []int64 }
		if err := toml.Unmarshal([]byte("IDs = "+raw), &value); err != nil {
			return Config{}, errors.New("WAKU_AGENT_WHITELIST must be a TOML array of integers")
		}
		cfg.AgentWhitelist = value.IDs
	}
	if raw, ok := os.LookupEnv("WAKU_BOT_KEYWORDS"); ok {
		var value struct{ Keywords []string }
		if err := toml.Unmarshal([]byte("Keywords = "+raw), &value); err != nil {
			return Config{}, errors.New("WAKU_BOT_KEYWORDS must be a TOML array of strings")
		}
		cfg.BotKeywords = value.Keywords
	}
	if cfg.Providers == nil {
		cfg.Providers = map[string]Provider{"default": {}}
	}
	return cfg, nil
}

func loadFile(path string, cfg *Config) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("read %s: %w", filepath.Base(path), err)
	}
	if err := toml.Unmarshal(data, cfg); err != nil {
		var line *toml.DecodeError
		if errors.As(err, &line) {
			row, column := line.Position()
			return fmt.Errorf("invalid settings in %s at line %d, column %d", filepath.Base(path), row, column)
		}
		return fmt.Errorf("invalid settings in %s", filepath.Base(path))
	}
	return nil
}
