// Package storage checks persisted Python data without mutating its schema.
package storage

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net"
	"net/url"
	"path/filepath"
	"strings"

	_ "github.com/lib/pq"
	_ "github.com/mattn/go-sqlite3"

	"waku-go/internal/config"
)

// StickerReport describes existing metadata only. The vec0 table requires the
// matching SQLite extension and is not part of this preflight.
type StickerReport struct {
	Count int64 `json:"count"`
}

type Report struct {
	SchemaRevision string         `json:"schema_revision"`
	ScheduledJobs  int64          `json:"scheduled_jobs"`
	Stickers       *StickerReport `json:"stickers,omitempty"`
}

func postgresDSN(value string) (string, error) {
	u, err := url.Parse(value)
	if err != nil || u.Hostname() == "" || u.Path == "" || u.Path == "/" {
		return "", errors.New("expected a PostgreSQL URL with a host and database")
	}
	switch u.Scheme {
	case "postgresql+asyncpg", "postgresql+psycopg", "postgresql", "postgres":
		u.Scheme = "postgresql"
	default:
		return "", errors.New("preflight currently supports PostgreSQL only")
	}
	q := u.Query()
	if q.Get("sslmode") == "" {
		host := u.Hostname()
		if strings.EqualFold(host, "localhost") || net.ParseIP(host).IsLoopback() {
			q.Set("sslmode", "disable")
		} else {
			q.Set("sslmode", "verify-full")
		}
	}
	u.RawQuery = q.Encode()
	return u.String(), nil
}

func openPostgres(dsn string) (*sql.DB, error) {
	wireURL, err := postgresDSN(dsn)
	if err != nil {
		return nil, err
	}
	db, err := sql.Open("postgres", wireURL)
	if err != nil {
		return nil, errors.New("could not configure PostgreSQL connection")
	}
	return db, nil
}

func readOnlyPostgres(ctx context.Context, dsn string, read func(*sql.Tx) error) error {
	db, err := openPostgres(dsn)
	if err != nil {
		return err
	}
	defer db.Close()
	return readOnly(ctx, db, read)
}

func readOnly(ctx context.Context, db *sql.DB, read func(*sql.Tx) error) error {
	tx, err := db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return errors.New("could not open a read-only PostgreSQL transaction")
	}
	defer tx.Rollback()
	return read(tx)
}

func Check(ctx context.Context, cfg config.Config) (Report, error) {
	var report Report
	err := readOnlyPostgres(ctx, cfg.DBURL, func(tx *sql.Tx) error {
		// Check queryable columns, not just the presence of a table name.
		for _, query := range []string{
			"SELECT id, config, is_bot_global_admin FROM user_data LIMIT 0",
			"SELECT id, config FROM chat_data LIMIT 0",
			"SELECT chat_id, user_id, is_bot_admin FROM user_chat_association LIMIT 0",
			"SELECT link, chat_id, text FROM quotes LIMIT 0",
			"SELECT id, sender_id, text FROM bottles LIMIT 0",
			"SELECT id, bottle_id, replier_id FROM bottle_replies LIMIT 0",
			"SELECT id, owner_id, gift_id FROM gifts LIMIT 0",
			"SELECT bucket, cnt FROM affection_histogram LIMIT 0",
		} {
			rows, err := tx.QueryContext(ctx, query)
			if err != nil {
				return fmt.Errorf("legacy schema check failed: %s", query)
			}
			rows.Close()
			if err := rows.Err(); err != nil {
				return fmt.Errorf("could not finish legacy schema check: %s", query)
			}
		}
		rows, err := tx.QueryContext(ctx, "SELECT version_num FROM alembic_version LIMIT 2")
		if err != nil {
			return errors.New("could not read Alembic schema revision")
		}
		defer rows.Close()
		if !rows.Next() || rows.Scan(&report.SchemaRevision) != nil || rows.Next() || rows.Err() != nil {
			return errors.New("expected exactly one Alembic schema revision")
		}
		return nil
	})
	if err != nil {
		return Report{}, err
	}
	jobsDB := cfg.JobStoreDBURL
	if jobsDB == "" {
		jobsDB = cfg.DBURL
	}
	err = readOnlyPostgres(ctx, jobsDB, func(tx *sql.Tx) error {
		if err := tx.QueryRowContext(ctx, "SELECT count(*) FROM apscheduler_jobs").Scan(&report.ScheduledJobs); err != nil {
			return errors.New("could not count APScheduler jobs")
		}
		return nil
	})
	if err != nil {
		return Report{}, err
	}
	if cfg.StickerMemory {
		report.Stickers, err = readStickers(ctx, cfg.StickerDBPath)
		if err != nil {
			return Report{}, err
		}
	}
	return report, nil
}

func readStickers(ctx context.Context, path string) (*StickerReport, error) {
	if strings.TrimSpace(path) == "" {
		return nil, errors.New("sticker database path is empty")
	}
	absolute, err := filepath.Abs(path)
	if err != nil {
		return nil, errors.New("could not resolve sticker database path")
	}
	dsn := url.URL{Scheme: "file", Path: absolute, RawQuery: "mode=ro"}
	db, err := sql.Open("sqlite3", dsn.String())
	if err != nil {
		return nil, errors.New("could not configure read-only sticker database")
	}
	defer db.Close()
	var report StickerReport
	if err := db.QueryRowContext(ctx, "SELECT count(*) FROM stickers").Scan(&report.Count); err != nil {
		return nil, errors.New("could not read sticker metadata")
	}
	return &report, nil
}
