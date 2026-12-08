package panel

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"waku-go/internal/miniauth"
	"waku-go/internal/storage"
)

type fixtureStore struct {
	ids   []int64
	roles []string
	err   error
}

func (s *fixtureStore) Profile(_ context.Context, id int64) (storage.Profile, error) {
	s.ids = append(s.ids, id)
	return storage.Profile{ID: id, FullName: "An", Roles: s.roles}, s.err
}

func (s *fixtureStore) Chats(_ context.Context, id int64) ([]storage.ChatBrief, error) {
	s.ids = append(s.ids, id)
	return []storage.ChatBrief{{ID: -100123, Title: "Fixture"}}, s.err
}

func call(handler http.Handler, path, token string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodGet, path, nil)
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	return w
}

func fixtureToken(t *testing.T, key []byte, issued time.Time) string {
	t.Helper()
	token, _, err := miniauth.IssueSession(45, key, issued, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	return token
}

func TestAccountIdentityComesFromTheSessionAndRolesAreReadAgain(t *testing.T) {
	key := []byte("fixture key")
	store := &fixtureStore{roles: []string{"user", "owner"}}
	h := Handler(store, key)
	token := fixtureToken(t, key, time.Now())
	w := call(h, "/api/me?id=999", token)
	if w.Code != 200 || w.Header().Get("Cache-Control") != "no-store" || !strings.Contains(w.Body.String(), `"roles":["user","owner"]`) {
		t.Fatalf("unexpected profile response: %d %s", w.Code, w.Body)
	}
	store.roles = []string{"user"}
	w = call(h, "/api/me", token)
	if w.Code != 200 || strings.Contains(w.Body.String(), "owner") {
		t.Fatalf("role change not reflected: %d %s", w.Code, w.Body)
	}
	w = call(h, "/api/me/chats?user_id=999", token)
	var chats []storage.ChatBrief
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &chats) != nil || len(chats) != 1 || chats[0].ID != -100123 {
		t.Fatalf("unexpected chat response: %d %s", w.Code, w.Body)
	}
	if !reflect.DeepEqual(store.ids, []int64{45, 45, 45}) {
		t.Fatalf("unexpected user IDs: %v", store.ids)
	}
}

func TestAccountErrorsDoNotExposeStorageDetails(t *testing.T) {
	key := []byte("fixture key")
	now := time.Now()
	validToken := fixtureToken(t, key, now)
	expiredToken := fixtureToken(t, key, now.Add(-2*time.Minute))
	for _, tc := range []struct {
		code, token string
		status      int
		storageErr  error
		reads       int
	}{
		{"TOKEN_MISSING", "", 401, nil, 0},
		{"TOKEN_INVALID", "invalid", 401, nil, 0},
		{"TOKEN_EXPIRED", expiredToken, 401, nil, 0},
		{"USER_NOT_FOUND", validToken, 401, sql.ErrNoRows, 1},
		{"INTERNAL_ERROR", validToken, 500, errors.New("private storage detail"), 1},
	} {
		t.Run(tc.code, func(t *testing.T) {
			store := &fixtureStore{err: tc.storageErr}
			w := call(Handler(store, key), "/api/me/chats", tc.token)
			if w.Code != tc.status || len(store.ids) != tc.reads || !strings.Contains(w.Body.String(), tc.code) || strings.Contains(w.Body.String(), "private storage detail") {
				t.Fatalf("unexpected error result: %d %s; store calls %v", w.Code, w.Body, store.ids)
			}
		})
	}
}
