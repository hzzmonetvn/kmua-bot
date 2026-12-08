package storage

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"os"
	"testing"
	"time"

	"waku-go/internal/config"
	"waku-go/internal/miniauth"
)

// Run only with a disposable, empty PostgreSQL database named waku_fixture.
func TestPanelAccountWritesAgainstLegacyPostgres(t *testing.T) {
	dsn := os.Getenv("WAKU_TEST_POSTGRES_DSN")
	if dsn == "" {
		t.Skip("set WAKU_TEST_POSTGRES_DSN to an isolated waku_fixture database")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	s, err := OpenPanelStore(dsn, []int64{1})
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	var database string
	if err := s.db.QueryRowContext(ctx, `SELECT current_database()`).Scan(&database); err != nil || database != "waku_fixture" {
		t.Fatal("integration test requires the isolated waku_fixture database")
	}
	// Only the legacy columns used by the account routes are needed here.
	_, err = s.db.ExecContext(ctx, `
CREATE TABLE user_data (
    id bigint PRIMARY KEY, username varchar(64), full_name varchar(256) NOT NULL, config json,
    is_married boolean NOT NULL, waifu_mention boolean NOT NULL, married_waifu_id bigint,
    is_bot boolean NOT NULL, is_real_user boolean NOT NULL, is_bot_global_admin boolean NOT NULL,
    created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now()
);
CREATE TABLE chat_data (id bigint PRIMARY KEY, config json);
INSERT INTO chat_data VALUES (-10, '{"ai_reply": true}'), (-11, '{"ai_reply": false}'), (-12, '{}'), (-13, '{"ai_reply": null}');
CREATE TABLE quotes (
    link varchar(256) PRIMARY KEY, user_id bigint NOT NULL, chat_id bigint NOT NULL,
    message_id bigint NOT NULL, text varchar(4096), img varchar(256), created_at timestamptz DEFAULT now()
);
INSERT INTO quotes (link, user_id, chat_id, message_id, text, img) VALUES
    ('https://t.me/c/123/55', 1, -100123, 55, 'first', NULL),
    ('https://t.me/c/123/56', 1, -100123, 56, 'second', 'fixture'),
    ('https://t.me/c/123/57', 2, -100123, 57, 'other account', NULL);
CREATE TABLE gifts (owner_id bigint, sent_to_bot boolean);
CREATE TABLE user_chat_association (user_id bigint);
CREATE TABLE affection_histogram (bucket integer, cnt bigint);
INSERT INTO user_data(id,full_name,config,is_married,waifu_mention,is_bot,is_real_user,is_bot_global_admin)
VALUES (1,'Old','{"lang":"vi-VN","coins":900,"affection":22,"extra":{"keep":true}}',false,true,false,true,true),
       (2,'Other','{"lang":"ko-KR","dm_ai_enabled":true}',false,true,false,true,false);
`)
	if err != nil {
		t.Fatal(err)
	}
	record, roles, err := s.UpsertSessionUser(ctx, miniauth.User{ID: 1, FirstName: "An", LastName: "Bình"})
	if err != nil || record.FullName != "An Bình" || !record.GlobalAdmin || len(roles) != 3 || roles[2] != "owner" {
		t.Fatalf("existing account was not preserved: %+v roles=%v err=%v", record, roles, err)
	}
	_, roles, err = s.UpsertSessionUser(ctx, miniauth.User{ID: 3, FirstName: "New"})
	if err != nil || len(roles) != 1 || roles[0] != "user" {
		t.Fatalf("new account: roles=%v err=%v", roles, err)
	}
	profile, err := s.Profile(ctx, 3)
	if err != nil || profile.Coins != 2304 || profile.Lang != "vi-VN" || profile.WaifuMention {
		t.Fatalf("new account defaults: %+v err=%v", profile, err)
	}
	lang, mention := "en", false
	profile, err = s.UpdatePreferences(ctx, 1, &lang, &mention)
	if err != nil || profile.Lang != "en" || profile.WaifuMention || profile.Coins != 900 || profile.Affection != 22 || len(profile.Roles) != 3 {
		t.Fatalf("scoped preferences: %+v err=%v", profile, err)
	}
	var raw []byte
	var preserved struct{ Extra map[string]bool }
	if err := s.db.QueryRowContext(ctx, `SELECT config FROM user_data WHERE id=1`).Scan(&raw); err != nil || json.Unmarshal(raw, &preserved) != nil || !preserved.Extra["keep"] {
		t.Fatal("patch overwrote an unrelated config field")
	}
	other, err := s.Profile(ctx, 2)
	if err != nil || other.Lang != "ko-KR" || !other.WaifuMention {
		t.Fatalf("other account was affected: %+v err=%v", other, err)
	}
	if _, err := s.UpdatePreferences(ctx, 99, &lang, nil); !errors.Is(err, sql.ErrNoRows) {
		t.Fatalf("missing account: %v", err)
	}
	page, err := s.Quotes(ctx, 1, 1, 1)
	if err != nil || page.Total != 2 || len(page.Items) != 1 || page.Items[0].MessageID != 56 || !page.Items[0].HasImage {
		t.Fatalf("first quote page: %+v err=%v", page, err)
	}
	page, err = s.Quotes(ctx, 1, 2, 1)
	if err != nil || len(page.Items) != 1 || page.Items[0].MessageID != 55 {
		t.Fatalf("second quote page: %+v err=%v", page, err)
	}
	if err := s.DeleteQuote(ctx, 1, "https://t.me/c/123/57"); !errors.Is(err, ErrQuoteNotFound) {
		t.Fatalf("deleting another user's quote returned %v", err)
	}
	if err := s.DeleteQuote(ctx, 1, "https://t.me/c/123/56"); err != nil {
		t.Fatal(err)
	}
	page, err = s.Quotes(ctx, 2, 1, 10)
	if err != nil || page.Total != 1 || len(page.Items) != 1 || page.Items[0].MessageID != 57 {
		t.Fatalf("other account's quote was affected: %+v err=%v", page, err)
	}
	page, err = s.Quotes(ctx, 1, 1, 10)
	if err != nil || page.Total != 1 || len(page.Items) != 1 || page.Items[0].MessageID != 55 {
		t.Fatalf("owner's quote was not deleted: %+v err=%v", page, err)
	}

	policy, err := OpenChatPolicy(config.Config{DBURL: dsn, AgentEnabled: true, AgentWhitelistMode: true, AgentWhitelist: []int64{-10, -11, -12, -13, -14, 1, 2, 99}})
	if err != nil {
		t.Fatal(err)
	}
	defer policy.Close()
	for _, tc := range []struct {
		chat, user       int64
		private, allowed bool
	}{
		{-10, 1, false, true}, {-11, 1, false, false}, {-12, 1, false, true}, {-13, 1, false, false},
		{-14, 1, false, false}, {-15, 1, false, false}, {1, 1, true, false}, {2, 2, true, true}, {99, 99, true, false},
		{100, 2, true, false}, // User enabled, but chat is outside the whitelist.
	} {
		if allowed, err := policy.Allowed(ctx, tc.chat, tc.user, tc.private); err != nil || allowed != tc.allowed {
			t.Errorf("chat policy %d: allowed=%v err=%v want=%v", tc.chat, allowed, err, tc.allowed)
		}
	}
	policy.enabled = false
	if allowed, err := policy.Allowed(ctx, -10, 1, false); err != nil || allowed {
		t.Error("globally disabled agent accepted a group turn")
	}
}
