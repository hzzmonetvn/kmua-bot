package storage

import (
	"context"
	"database/sql"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"testing"
)

func TestPostgresDSN(t *testing.T) {
	for _, tc := range []struct{ input, ssl string }{
		{"postgresql+asyncpg://fixture@localhost/waku", "disable"},
		{"postgresql://fixture@db.example/waku", "verify-full"},
		{"postgres://fixture@localhost/waku?sslmode=require", "require"},
	} {
		got, err := postgresDSN(tc.input)
		if err != nil {
			t.Fatal(err)
		}
		u, err := url.Parse(got)
		if err != nil || u.Scheme != "postgresql" || u.Query().Get("sslmode") != tc.ssl {
			t.Fatalf("unexpected DSN conversion for %s", tc.input)
		}
	}
	if _, err := postgresDSN("sqlite+aiosqlite:///data/waku.db"); err == nil {
		t.Fatal("unsupported main storage accepted")
	}
}

func TestReadExistingSQLiteMetadataWithoutCreatingAFile(t *testing.T) {
	ctx := context.Background()
	path := filepath.Join(t.TempDir(), "sticker #1.db")
	if _, err := readStickers(ctx, path); err == nil {
		t.Fatal("missing database was accepted")
	}
	if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("read created a file, or stat failed: %v", err)
	}
	db, err := sql.Open("sqlite3", path)
	if err != nil {
		t.Fatal(err)
	}
	_, err = db.ExecContext(ctx, "CREATE TABLE stickers(id INTEGER PRIMARY KEY); INSERT INTO stickers VALUES (1), (2)")
	db.Close()
	if err != nil {
		t.Fatal(err)
	}
	report, err := readStickers(ctx, path)
	if err != nil || report.Count != 2 {
		t.Fatalf("unexpected metadata: %+v, %v", report, err)
	}
}
