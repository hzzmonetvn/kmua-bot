package storage

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"encoding/binary"
	"errors"
	"fmt"
	"math"
	"net/url"
	"path/filepath"
	"time"

	"github.com/mattn/go-sqlite3"
)

type StickerStore struct {
	db         *sql.DB
	dimensions int
}

// The shared library path is operator configuration only, never chat input.
// Use an existing copy of the legacy database; this does not migrate it.
func OpenStickerStore(ctx context.Context, path, extension string, dimensions int, writable bool) (*StickerStore, error) {
	if path == "" || !filepath.IsAbs(extension) || dimensions < 1 || dimensions > 4096 {
		return nil, errors.New("sticker storage needs a DB path, absolute vec0 library path and valid dimensions")
	}
	absolute, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	mode := "ro"
	if writable {
		mode = "rw"
	}
	dsn := (&url.URL{Scheme: "file", Path: absolute, RawQuery: "mode=" + mode + "&_busy_timeout=3000"}).String()
	db := sql.OpenDB(stickerConnector{dsn, &sqlite3.SQLiteDriver{ConnectHook: func(conn *sqlite3.SQLiteConn) error {
		return conn.LoadExtension(extension, "sqlite3_vec_init")
	}}})
	db.SetMaxOpenConns(1)
	// Catch dimension mismatches and unavailable extensions at startup, even on an empty DB.
	var count int64
	err = db.QueryRowContext(ctx, `SELECT count(*) FROM (SELECT rowid FROM sticker_embeddings WHERE embedding MATCH ? AND k = 1)`, packVector(make([]float32, dimensions))).Scan(&count)
	if err != nil {
		db.Close()
		return nil, fmt.Errorf("validate legacy sticker index: %w", err)
	}
	return &StickerStore{db: db, dimensions: dimensions}, nil
}

type stickerConnector struct {
	dsn    string
	driver *sqlite3.SQLiteDriver
}

func (c stickerConnector) Connect(ctx context.Context) (driver.Conn, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return c.driver.Open(c.dsn)
}
func (c stickerConnector) Driver() driver.Driver { return c.driver }

func (s *StickerStore) Close() error { return s.db.Close() }

func packVector(vector []float32) []byte {
	b := make([]byte, 4*len(vector))
	for i, v := range vector {
		binary.LittleEndian.PutUint32(b[4*i:], math.Float32bits(v))
	}
	return b
}

func (s *StickerStore) Touch(ctx context.Context, chat int64, unique, file string) (bool, error) {
	result, err := s.db.ExecContext(ctx, `UPDATE stickers SET file_id=?, last_seen=? WHERE chat_id=? AND file_unique_id=?`, file, time.Now().Unix(), chat, unique)
	if err != nil {
		return false, err
	}
	n, err := result.RowsAffected()
	return n > 0, err
}

func (s *StickerStore) Save(ctx context.Context, chat int64, unique, file, description string, vector []float32) error {
	if len(vector) != s.dimensions {
		return errors.New("invalid sticker vector dimensions")
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	var id int64
	err = tx.QueryRowContext(ctx, `INSERT INTO stickers(file_unique_id,file_id,chat_id,description,last_seen) VALUES(?,?,?,?,?)
ON CONFLICT(file_unique_id,chat_id) DO UPDATE SET file_id=excluded.file_id,description=excluded.description,last_seen=excluded.last_seen RETURNING id`, unique, file, chat, description, time.Now().Unix()).Scan(&id)
	if err != nil {
		return err
	}
	if _, err = tx.ExecContext(ctx, `DELETE FROM sticker_embeddings WHERE rowid=?`, id); err != nil {
		return err
	}
	if _, err = tx.ExecContext(ctx, `INSERT INTO sticker_embeddings(rowid,embedding) VALUES(?,?)`, id, packVector(vector)); err != nil {
		return err
	}
	return tx.Commit()
}

func (s *StickerStore) Search(ctx context.Context, chat int64, vector []float32) (string, error) {
	if len(vector) != s.dimensions {
		return "", errors.New("invalid sticker vector dimensions")
	}
	var file string
	err := s.db.QueryRowContext(ctx, `SELECT s.file_id FROM sticker_embeddings e JOIN stickers s ON s.id=e.rowid
WHERE e.embedding MATCH ? AND k = 1 AND e.rowid IN (SELECT id FROM stickers WHERE chat_id=?) ORDER BY e.distance`, packVector(vector), chat).Scan(&file)
	if errors.Is(err, sql.ErrNoRows) {
		return "", nil
	}
	return file, err
}
