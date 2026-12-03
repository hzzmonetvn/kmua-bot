package config

import (
	"os"
	"path/filepath"
	"testing"
)

func TestLoadSettingsAndOverrides(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "settings.toml")
	for file, body := range map[string]string{
		path: `token = "fixture"
owners = [9007199254740993]
agent_sticker_memory = true
[agent_providers.cx]
url = "https://example.invalid/v1"
`,
		filepath.Join(dir, "settings.dev.toml"): `agent_sticker_db_path = "fixtures/stickers.db"`,
	} {
		if err := os.WriteFile(file, []byte(body), 0600); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("WAKU_TOKEN", "override")
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Token != "override" || len(cfg.Owners) != 1 || cfg.Owners[0] != 9007199254740993 || !cfg.StickerMemory || cfg.StickerDBPath != "fixtures/stickers.db" {
		t.Fatal("legacy settings, dev overlay or environment override did not load")
	}
	t.Setenv("WAKU_OWNERS", "[101, 202]")
	cfg, err = Load(path)
	if err != nil || len(cfg.Owners) != 2 || cfg.Owners[1] != 202 {
		t.Fatalf("owners environment override failed: %v", err)
	}
}
