package panel

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"testing"
	"time"

	"waku-go/internal/miniauth"
	"waku-go/internal/storage"
)

type accountFixture struct {
	fixtureStore
	users       []miniauth.User
	writes      []int64
	lang        *string
	mention     *bool
	quoteList   [3]int64
	deletedFor  int64
	deletedLink string
	deleteErr   error
}

func (s *accountFixture) UpsertSessionUser(_ context.Context, user miniauth.User) (storage.SessionUser, []string, error) {
	s.users = append(s.users, user)
	return storage.SessionUser{ID: user.ID, FullName: user.FirstName}, []string{"user"}, nil
}

func (s *accountFixture) UpdatePreferences(_ context.Context, id int64, lang *string, mention *bool) (storage.Profile, error) {
	s.writes = append(s.writes, id)
	s.lang, s.mention = lang, mention
	return storage.Profile{ID: id}, nil
}

func (s *accountFixture) Quotes(_ context.Context, id, page, size int64) (storage.QuotePage, error) {
	s.quoteList = [3]int64{id, page, size}
	return storage.QuotePage{Items: []storage.Quote{}, Page: page, Size: size}, nil
}

func (s *accountFixture) DeleteQuote(_ context.Context, id int64, link string) error {
	s.deletedFor, s.deletedLink = id, link
	return s.deleteErr
}

func TestPersonalQuotesTakeIdentityFromSessionAndDecodeLink(t *testing.T) {
	store := &accountFixture{}
	key := []byte("fixture signing key")
	h := AccountHandler(store, key, "fixture:bot", time.Minute, time.Hour)
	token := fixtureToken(t, key, time.Now())
	w := call(h, "/api/me/quotes?id=999&page=2&size=4", token)
	if w.Code != 200 || store.quoteList != [3]int64{45, 2, 4} {
		t.Fatalf("unexpected quote list: %d %s", w.Code, w.Body)
	}
	if w := call(h, "/api/me/quotes?size=101", token); w.Code != 422 {
		t.Fatalf("oversized page got %d", w.Code)
	}
	link := "https://t.me/c/123/56"
	path := "/api/me/quotes/" + url.PathEscape(link) + "?id=999"
	store.deleteErr = storage.ErrQuoteNotFound
	w = accountRequest(h, http.MethodDelete, path, token, "")
	if w.Code != 404 || !strings.Contains(w.Body.String(), "QUOTE_NOT_FOUND") || store.deletedFor != 45 || store.deletedLink != link {
		t.Fatalf("unexpected delete result: %d %s, id %d, link %q", w.Code, w.Body, store.deletedFor, store.deletedLink)
	}
	store.deleteErr = nil
	if w = accountRequest(h, http.MethodDelete, path, token, ""); w.Code != 204 || w.Body.Len() != 0 {
		t.Fatalf("expected empty response to successful delete, got %d %s", w.Code, w.Body)
	}
}

func signedLaunch(now time.Time, bot bool) string {
	raw, _ := json.Marshal(miniauth.User{ID: 45, FirstName: "An", IsBot: bot})
	v := url.Values{
		"user": {string(raw)}, "start_param": {"c100000001"},
		"auth_date": {strconv.FormatInt(now.Unix(), 10)},
	}
	key := hmac.New(sha256.New, []byte("WebAppData"))
	key.Write([]byte("fixture:bot"))
	mac := hmac.New(sha256.New, key.Sum(nil))
	mac.Write([]byte("auth_date=" + v.Get("auth_date") + "\nstart_param=" + v.Get("start_param") + "\nuser=" + v.Get("user")))
	v.Set("hash", hex.EncodeToString(mac.Sum(nil)))
	return v.Encode()
}

func accountRequest(h http.Handler, method, path, token, body string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func TestTelegramLoginValidatesBeforeUpsertAndIssuesCompatibleSession(t *testing.T) {
	store := &accountFixture{}
	key := []byte("fixture signing key")
	h := AccountHandler(store, key, "fixture:bot", time.Minute, time.Hour)
	now := time.Now()
	login := func(launch string) *httptest.ResponseRecorder {
		body, _ := json.Marshal(map[string]string{"init_data_raw": launch})
		return accountRequest(h, http.MethodPost, "/api/auth/telegram", "", string(body))
	}
	for _, tc := range []struct{ input, code string }{
		{strings.Replace(signedLaunch(now, false), "c100000001", "c100000002", 1), "INIT_DATA_INVALID"},
		{signedLaunch(now.Add(-2*time.Minute), false), "INIT_DATA_EXPIRED"},
		{signedLaunch(now, true), "FORBIDDEN"},
	} {
		w := login(tc.input)
		if w.Code != 401 || !strings.Contains(w.Body.String(), tc.code) || len(store.users) != 0 {
			t.Fatalf("expected %s before upsert: %d %s", tc.code, w.Code, w.Body)
		}
	}
	w := login(signedLaunch(now, false))
	var body struct {
		Token       string
		User        storage.SessionUser
		StartChatID *int64 `json:"start_chat_id"`
	}
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &body) != nil || body.User.ID != 45 || body.StartChatID == nil || *body.StartChatID != -100000001 || len(store.users) != 1 {
		t.Fatalf("unexpected login response: %d %s", w.Code, w.Body)
	}
	if id, err := miniauth.DecodeSession(body.Token, key, time.Now()); err != nil || id != 45 {
		t.Fatalf("session subject %d, error %v", id, err)
	}
}

func TestPatchUsesSessionSubjectAndOnlyAllowsPreferenceFields(t *testing.T) {
	store := &accountFixture{}
	key := []byte("fixture signing key")
	h := AccountHandler(store, key, "fixture:bot", time.Minute, time.Hour)
	token := fixtureToken(t, key, time.Now())
	patch := func(token, body string) *httptest.ResponseRecorder {
		return accountRequest(h, http.MethodPatch, "/api/me/config?id=999", token, body)
	}
	if w := patch("", `{"lang":"en"}`); w.Code != 401 {
		t.Fatalf("anonymous patch got %d", w.Code)
	}
	for _, body := range []string{`{"id":999}`, `{"coins":99}`, `{"lang":"invalid"}`, `{"waifu_mention":1}`, `null`, `{} {}`} {
		if w := patch(token, body); w.Code != 422 || len(store.writes) != 0 {
			t.Fatalf("accepted %s: %d %s", body, w.Code, w.Body)
		}
	}
	w := patch(token, `{"waifu_mention":false}`)
	if w.Code != 200 || len(store.writes) != 1 || store.writes[0] != 45 || store.lang != nil || store.mention == nil || *store.mention {
		t.Fatalf("incorrect scoped patch: %d %s", w.Code, w.Body)
	}
}

func TestLoginRateLimitIgnoresUntrustedForwardingHeaders(t *testing.T) {
	store := &accountFixture{}
	h := AccountHandler(store, []byte("fixture"), "fixture:bot", time.Minute, time.Hour)
	for n := 0; n <= 20; n++ {
		r := httptest.NewRequest(http.MethodPost, "/api/auth/telegram", strings.NewReader(`{}`))
		r.Header.Set("X-Forwarded-For", "192.0.2."+strconv.Itoa(n+1))
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if (n < 20 && w.Code != 422) || (n == 20 && w.Code != 429) {
			t.Fatalf("request %d returned %d", n, w.Code)
		}
	}
}
