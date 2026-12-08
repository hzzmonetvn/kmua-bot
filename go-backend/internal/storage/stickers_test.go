package storage

import (
	"context"
	"database/sql"
	"os"
	"path/filepath"
	"testing"

	"github.com/mattn/go-sqlite3"
)

func TestStickerStoreLegacySchema(t *testing.T) {
	ext := os.Getenv("WAKU_TEST_SQLITE_VEC")
	if ext == "" {
		t.Skip("set WAKU_TEST_SQLITE_VEC to a trusted sqlite-vec extension")
	}
	ctx := context.Background()
	path := filepath.Join(t.TempDir(), "stickers.db")
	db := sql.OpenDB(stickerConnector{path, &sqlite3.SQLiteDriver{ConnectHook: func(conn *sqlite3.SQLiteConn) error {
		return conn.LoadExtension(ext, "sqlite3_vec_init")
	}}})
	_, err := db.ExecContext(ctx, `CREATE TABLE stickers (
		id INTEGER PRIMARY KEY AUTOINCREMENT, file_unique_id TEXT NOT NULL,
		file_id TEXT NOT NULL, chat_id INTEGER NOT NULL, description TEXT,
		last_seen INTEGER NOT NULL, UNIQUE(file_unique_id,chat_id));
		CREATE VIRTUAL TABLE sticker_embeddings USING vec0(embedding float[2]);`)
	db.Close()
	if err != nil {
		t.Fatal(err)
	}
	if bad, err := OpenStickerStore(ctx, path, ext, 3, false); err == nil {
		bad.Close()
		t.Fatal("accepted mismatched dimensions")
	}
	s, err := OpenStickerStore(ctx, path, ext, 2, true)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	for _, entry := range []struct {
		chat int64
		file string
		v    []float32
	}{
		{-1, "smile", []float32{0, 1}}, {-1, "sad", []float32{1, 0}}, {-2, "other", []float32{0, 0.9}},
	} {
		if err := s.Save(ctx, entry.chat, entry.file, entry.file, "test", entry.v); err != nil {
			t.Fatal(err)
		}
	}
	if found, err := s.Touch(ctx, -1, "smile", "refreshed"); err != nil || !found {
		t.Fatalf("touch found=%v err=%v", found, err)
	}
	if err := s.Save(ctx, -1, "sad", "sad", "updated", []float32{1, 1}); err != nil {
		t.Fatal(err)
	}
	ro, err := OpenStickerStore(ctx, path, ext, 2, false)
	if err != nil {
		t.Fatal(err)
	}
	defer ro.Close()
	for _, entry := range []struct {
		chat int64
		want string
	}{{-1, "refreshed"}, {-2, "other"}, {-3, ""}} {
		if file, err := ro.Search(ctx, entry.chat, []float32{0, 0.9}); err != nil || file != entry.want {
			t.Fatalf("search chat %d: file=%q err=%v", entry.chat, file, err)
		}
	}
	if _, err := ro.Touch(ctx, -1, "smile", "cannot write"); err == nil {
		t.Fatal("read-only index accepted an update")
	}
}
