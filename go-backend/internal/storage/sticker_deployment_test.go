package storage

import (
	"context"
	"os"
	"strconv"
	"testing"
)

// A read-only smoke check; use only with an operator-supplied trusted extension.
func TestReadLegacyStickerIndex(t *testing.T) {
	path, ext := os.Getenv("WAKU_TEST_LEGACY_STICKERS"), os.Getenv("WAKU_TEST_SQLITE_VEC")
	if path == "" || ext == "" {
		t.Skip("set WAKU_TEST_LEGACY_STICKERS and WAKU_TEST_SQLITE_VEC")
	}
	dims, err := strconv.Atoi(os.Getenv("WAKU_TEST_STICKER_DIMENSIONS"))
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	s, err := OpenStickerStore(ctx, path, ext, dims, false)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	var chat int64
	if err := s.db.QueryRowContext(ctx, `SELECT chat_id FROM stickers WHERE id IN (SELECT rowid FROM sticker_embeddings) LIMIT 1`).Scan(&chat); err != nil {
		t.Fatal(err)
	}
	if file, err := s.Search(ctx, chat, make([]float32, dims)); err != nil || file == "" {
		t.Fatalf("expected a match from the legacy index: %v", err)
	}
}
