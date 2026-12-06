package storage

import (
	"context"
	"database/sql"
	"errors"
	"time"
)

var ErrQuoteNotFound = errors.New("quote not found")

type Quote struct {
	Link      string  `json:"link"`
	ChatID    int64   `json:"chat_id"`
	ChatTitle *string `json:"chat_title"`
	UserID    int64   `json:"user_id"`
	UserName  *string `json:"user_name"`
	MessageID int64   `json:"message_id"`
	Text      *string `json:"text"`
	HasImage  bool    `json:"has_image"`
	CreatedAt string  `json:"created_at"`
}

type QuotePage struct {
	Items []Quote `json:"items"`
	Total int64   `json:"total"`
	Page  int64   `json:"page"`
	Size  int64   `json:"size"`
}

func (s *PanelStore) Quotes(ctx context.Context, user, page, size int64) (QuotePage, error) {
	result := QuotePage{Items: []Quote{}, Page: page, Size: size}
	err := readOnly(ctx, s.db, func(tx *sql.Tx) error {
		if err := tx.QueryRowContext(ctx, `
SELECT (SELECT count(*) FROM quotes WHERE user_id = $1)
FROM user_data WHERE id = $1`, user).Scan(&result.Total); err != nil {
			return err
		}
		if page-1 > result.Total/size {
			return nil
		}
		rows, err := tx.QueryContext(ctx, `
SELECT q.link, q.chat_id, q.user_id, u.full_name, q.message_id, q.text,
       COALESCE(q.img <> '', false), q.created_at
FROM quotes q JOIN user_data u ON u.id = q.user_id
WHERE q.user_id = $1 ORDER BY q.created_at DESC, q.link DESC LIMIT $2 OFFSET $3`, user, size, (page-1)*size)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var quote Quote
			var created sql.NullTime
			if err := rows.Scan(&quote.Link, &quote.ChatID, &quote.UserID, &quote.UserName, &quote.MessageID, &quote.Text, &quote.HasImage, &created); err != nil {
				return err
			}
			if created.Valid {
				quote.CreatedAt = created.Time.Format(time.RFC3339Nano)
			}
			result.Items = append(result.Items, quote)
		}
		return rows.Err()
	})
	return result, err
}

func (s *PanelStore) DeleteQuote(ctx context.Context, user int64, link string) error {
	var exists, deleted bool
	err := s.db.QueryRowContext(ctx, `
WITH removed AS (DELETE FROM quotes WHERE user_id = $1 AND link = $2 RETURNING 1)
SELECT EXISTS (SELECT 1 FROM user_data WHERE id = $1), EXISTS (SELECT 1 FROM removed)`, user, link).Scan(&exists, &deleted)
	if err != nil {
		return err
	}
	if !exists {
		return sql.ErrNoRows
	}
	if !deleted {
		return ErrQuoteNotFound
	}
	return nil
}
