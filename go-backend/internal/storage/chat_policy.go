package storage

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"slices"

	"waku-go/internal/config"
)

// ChatPolicy reads the legacy on/off switches without changing any user or
// group record. Chats absent from the preview database are not enabled.
type ChatPolicy struct {
	db        *sql.DB
	enabled   bool
	restrict  bool
	whitelist []int64
}

func OpenChatPolicy(cfg config.Config) (*ChatPolicy, error) {
	db, err := openPostgres(cfg.DBURL)
	if err != nil {
		return nil, err
	}
	return &ChatPolicy{db: db, enabled: cfg.AgentEnabled, restrict: cfg.AgentWhitelistMode, whitelist: slices.Clone(cfg.AgentWhitelist)}, nil
}

func (p *ChatPolicy) Close() error { return p.db.Close() }

func (p *ChatPolicy) Allowed(ctx context.Context, chatID, userID int64, private bool) (bool, error) {
	if !p.enabled || (p.restrict && !slices.Contains(p.whitelist, chatID)) {
		return false, nil
	}
	query, id := `SELECT config FROM chat_data WHERE id = $1`, chatID
	if private {
		query, id = `SELECT config FROM user_data WHERE id = $1`, userID
	}
	allowed := false
	err := readOnly(ctx, p.db, func(tx *sql.Tx) error {
		var data []byte
		if err := tx.QueryRowContext(ctx, query, id).Scan(&data); errors.Is(err, sql.ErrNoRows) {
			return nil
		} else if err != nil {
			return err
		}
		if private {
			var flags struct {
				Enabled bool `json:"dm_ai_enabled"`
			}
			if len(data) != 0 {
				if err := json.Unmarshal(data, &flags); err != nil {
					return err
				}
			}
			allowed = flags.Enabled
			return nil
		}
		// An existing group without the field defaults to enabled, as before;
		// an explicit null or false does not enable replies.
		var flags struct {
			Enabled json.RawMessage `json:"ai_reply"`
		}
		if len(data) != 0 {
			if err := json.Unmarshal(data, &flags); err != nil {
				return err
			}
		}
		allowed = len(flags.Enabled) == 0 || string(flags.Enabled) == "true"
		return nil
	})
	return err == nil && allowed, err
}
