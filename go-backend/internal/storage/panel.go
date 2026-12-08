package storage

import (
	"context"
	"database/sql"
	"math"
	"slices"
	"strings"

	"waku-go/internal/miniauth"
)

type PanelStore struct {
	db     *sql.DB
	owners []int64
}

func OpenPanelStore(dsn string, owners []int64) (*PanelStore, error) {
	db, err := openPostgres(dsn)
	if err != nil {
		return nil, err
	}
	return &PanelStore{db: db, owners: slices.Clone(owners)}, nil
}

func (s *PanelStore) Close() error { return s.db.Close() }

type SessionUser struct {
	ID          int64   `json:"id"`
	FullName    string  `json:"full_name"`
	Username    *string `json:"username"`
	GlobalAdmin bool    `json:"is_bot_global_admin"`
}

func (s *PanelStore) UpsertSessionUser(ctx context.Context, user miniauth.User) (SessionUser, []string, error) {
	fullName := strings.TrimSpace(user.FirstName + " " + user.LastName)
	var record SessionUser
	err := s.db.QueryRowContext(ctx, `
INSERT INTO user_data (id, username, full_name, config, is_married, waifu_mention, is_bot, is_real_user, is_bot_global_admin)
VALUES ($1, NULLIF($2, ''), $3, '{"lang":"vi-VN","coins":2304,"affection":0,"dm_ai_enabled":false}'::json, false, false, false, true, false)
ON CONFLICT (id) DO UPDATE SET username = EXCLUDED.username, full_name = EXCLUDED.full_name,
    is_bot = EXCLUDED.is_bot, is_real_user = EXCLUDED.is_real_user
RETURNING id, full_name, username, COALESCE(is_bot_global_admin, false)`, user.ID, user.Username, fullName).
		Scan(&record.ID, &record.FullName, &record.Username, &record.GlobalAdmin)
	if err != nil {
		return SessionUser{}, nil, err
	}
	return record, s.roles(record.ID, record.GlobalAdmin), nil
}

func (s *PanelStore) roles(id int64, admin bool) []string {
	roles := []string{"user"}
	if admin {
		roles = append(roles, "global_admin")
	}
	if slices.Contains(s.owners, id) {
		roles = append(roles, "owner")
	}
	return roles
}

func (s *PanelStore) UpdatePreferences(ctx context.Context, id int64, lang *string, mention *bool) (Profile, error) {
	if lang != nil || mention != nil {
		result, err := s.db.ExecContext(ctx, `
UPDATE user_data SET
    config = CASE WHEN $2::text IS NULL THEN config
        ELSE jsonb_set(COALESCE(NULLIF(config::jsonb, 'null'::jsonb), '{}'::jsonb), '{lang}', to_jsonb($2::text))::json END,
    waifu_mention = COALESCE($3::boolean, waifu_mention), updated_at = now()
WHERE id = $1`, id, lang, mention)
		if err != nil {
			return Profile{}, err
		}
		changed, err := result.RowsAffected()
		if err != nil {
			return Profile{}, err
		}
		if changed == 0 {
			return Profile{}, sql.ErrNoRows
		}
	}
	return s.Profile(ctx, id)
}

type Profile struct {
	ID                  int64    `json:"id"`
	FullName            string   `json:"full_name"`
	Username            *string  `json:"username"`
	Lang                string   `json:"lang"`
	Coins               int64    `json:"coins"`
	Affection           int64    `json:"affection"`
	AffectionPercentile *float64 `json:"affection_percentile"`
	WaifuMention        bool     `json:"waifu_mention"`
	IsMarried           bool     `json:"is_married"`
	MarriedWaifuID      *int64   `json:"married_waifu_id"`
	MarriedWaifuName    *string  `json:"married_waifu_name"`
	QuoteCount          int64    `json:"quote_count"`
	GiftCount           int64    `json:"gift_count"`
	ChatCount           int64    `json:"chat_count"`
	Roles               []string `json:"roles"`
}

const profileQuery = `
SELECT u.id, u.full_name, u.username, COALESCE(u.config->>'lang', 'vi-VN'),
       COALESCE((u.config->>'coins')::bigint, 2304), COALESCE((u.config->>'affection')::bigint, 0),
       u.waifu_mention, u.is_married, u.married_waifu_id, p.full_name, u.is_bot_global_admin,
       (SELECT count(*) FROM quotes WHERE user_id = u.id),
       (SELECT count(*) FROM gifts WHERE owner_id = u.id AND NOT sent_to_bot),
       (SELECT count(*) FROM user_chat_association WHERE user_id = u.id)
FROM user_data u LEFT JOIN user_data p ON p.id = u.married_waifu_id WHERE u.id = $1`

func (s *PanelStore) Profile(ctx context.Context, id int64) (Profile, error) {
	var p Profile
	err := readOnly(ctx, s.db, func(tx *sql.Tx) error {
		var admin bool
		if err := tx.QueryRowContext(ctx, profileQuery, id).Scan(
			&p.ID, &p.FullName, &p.Username, &p.Lang, &p.Coins, &p.Affection, &p.WaifuMention,
			&p.IsMarried, &p.MarriedWaifuID, &p.MarriedWaifuName, &admin, &p.QuoteCount, &p.GiftCount, &p.ChatCount,
		); err != nil {
			return err
		}
		p.Roles = s.roles(id, admin)
		var before, inBucket float64
		var total int64
		if err := tx.QueryRowContext(ctx, `
SELECT COALESCE(sum(cnt) FILTER (WHERE bucket < $1), 0),
       COALESCE(sum(cnt) FILTER (WHERE bucket = $1), 0), (SELECT count(*) FROM user_data)
FROM affection_histogram`, affectionBucket(p.Affection)).Scan(&before, &inBucket, &total); err == nil {
			rank := 0.0
			if total > 0 {
				rank = math.Min(1, math.Max(0, (before+inBucket/2)/float64(total)))
			}
			p.AffectionPercentile = &rank
		}
		return nil
	})
	return p, err
}

// Match the PostgreSQL trigger's buckets, including floor division below zero.
func affectionBucket(x int64) int64 {
	floor := func(n, divisor int64) int64 {
		quotient := n / divisor
		if n%divisor < 0 {
			quotient--
		}
		return quotient
	}
	switch {
	case x < -200:
		return floor(x, 50)
	case x < 200:
		return floor(x, 2)
	case x < 500:
		return 100 + (x-200)/5
	case x < 1000:
		return 160 + (x-500)/10
	case x < 2000:
		return 210 + (x-1000)/20
	default:
		return 260 + (x-2000)/50
	}
}

type ChatBrief struct {
	ID        int64   `json:"id"`
	Title     string  `json:"title"`
	Username  *string `json:"username"`
	CanManage bool    `json:"can_manage"`
}

func (s *PanelStore) Chats(ctx context.Context, id int64) ([]ChatBrief, error) {
	chats := []ChatBrief{}
	err := readOnly(ctx, s.db, func(tx *sql.Tx) error {
		var admin bool
		if err := tx.QueryRowContext(ctx, "SELECT is_bot_global_admin FROM user_data WHERE id = $1", id).Scan(&admin); err != nil {
			return err
		}
		rows, err := tx.QueryContext(ctx, `
SELECT c.id, c.title, c.username, a.is_bot_admin
FROM chat_data c JOIN user_chat_association a ON a.chat_id = c.id
WHERE a.user_id = $1 ORDER BY c.updated_at DESC, c.id DESC`, id)
		if err != nil {
			return err
		}
		defer rows.Close()
		canManage := admin || slices.Contains(s.owners, id)
		for rows.Next() {
			var c ChatBrief
			if err := rows.Scan(&c.ID, &c.Title, &c.Username, &c.CanManage); err != nil {
				return err
			}
			c.CanManage = c.CanManage || canManage
			chats = append(chats, c)
		}
		return rows.Err()
	})
	return chats, err
}
