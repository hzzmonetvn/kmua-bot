package panel

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"waku-go/internal/miniauth"
	"waku-go/internal/storage"
)

type AccountStore interface {
	Reader
	UpsertSessionUser(context.Context, miniauth.User) (storage.SessionUser, []string, error)
	UpdatePreferences(context.Context, int64, *string, *bool) (storage.Profile, error)
	Quotes(context.Context, int64, int64, int64) (storage.QuotePage, error)
	DeleteQuote(context.Context, int64, string) error
}

func AccountHandler(store AccountStore, key []byte, botToken string, launchTTL, sessionTTL time.Duration) http.Handler {
	key = append([]byte(nil), key...)
	mux := accountRoutes(store, key)
	loginLimit, writeLimit := newWindow(20), newWindow(60)
	mux.HandleFunc("POST /api/auth/telegram", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		peer, _, err := net.SplitHostPort(r.RemoteAddr)
		if err != nil {
			peer = r.RemoteAddr
		}
		if !allow(w, loginLimit, peer) {
			return
		}
		var body struct {
			InitData string `json:"init_data_raw"`
		}
		if !decodeBody(w, r, &body) || body.InitData == "" || utf8.RuneCountInString(body.InitData) > 8192 {
			writeError(w, http.StatusUnprocessableEntity, "VALIDATION_FAILED", "Invalid init_data_raw")
			return
		}
		now := time.Now()
		user, start, err := miniauth.VerifyLaunch(body.InitData, botToken, now, launchTTL)
		if err != nil {
			code := "INIT_DATA_INVALID"
			switch {
			case errors.Is(err, miniauth.ErrLaunchMissing):
				code = "INIT_DATA_MISSING"
			case errors.Is(err, miniauth.ErrLaunchMalformed):
				code = "INIT_DATA_MALFORMED"
			case errors.Is(err, miniauth.ErrLaunchExpired):
				code = "INIT_DATA_EXPIRED"
			case errors.Is(err, miniauth.ErrLaunchBot):
				code = "FORBIDDEN"
			}
			writeError(w, http.StatusUnauthorized, code, err.Error())
			return
		}
		token, expiry, err := miniauth.IssueSession(user.ID, key, now, sessionTTL)
		if err != nil {
			writeError(w, http.StatusInternalServerError, "INTERNAL_ERROR", "Could not create a session")
			return
		}
		record, roles, err := store.UpsertSessionUser(r.Context(), user)
		writeAccountResult(w, struct {
			Token       string              `json:"token"`
			ExpiresAt   int64               `json:"expires_at"`
			User        storage.SessionUser `json:"user"`
			Roles       []string            `json:"roles"`
			StartChatID *int64              `json:"start_chat_id"`
		}{token, expiry.Unix(), record, roles, startChatID(start)}, err)
	})
	mux.HandleFunc("PATCH /api/me/config", sessionRoute(key, func(w http.ResponseWriter, r *http.Request, id int64) {
		if !allow(w, writeLimit, strconv.FormatInt(id, 10)) {
			return
		}
		var body struct {
			Lang         *string `json:"lang"`
			WaifuMention *bool   `json:"waifu_mention"`
		}
		if !decodeBody(w, r, &body) || (body.Lang != nil && !validLocale(*body.Lang)) {
			writeError(w, http.StatusUnprocessableEntity, "VALIDATION_FAILED", "Invalid account preferences")
			return
		}
		profile, err := store.UpdatePreferences(r.Context(), id, body.Lang, body.WaifuMention)
		writeAccountResult(w, profile, err)
	}))
	mux.HandleFunc("GET /api/me/quotes", sessionRoute(key, func(w http.ResponseWriter, r *http.Request, id int64) {
		page, pageOK := positiveQuery(r.URL.Query(), "page", 1)
		size, sizeOK := positiveQuery(r.URL.Query(), "size", 20)
		if !pageOK || !sizeOK || size > 100 {
			writeError(w, http.StatusUnprocessableEntity, "VALIDATION_FAILED", "Invalid quote pagination")
			return
		}
		result, err := store.Quotes(r.Context(), id, page, size)
		writeAccountResult(w, result, err)
	}))
	mux.HandleFunc("DELETE /api/me/quotes/{link...}", sessionRoute(key, func(w http.ResponseWriter, r *http.Request, id int64) {
		if !allow(w, writeLimit, strconv.FormatInt(id, 10)) {
			return
		}
		err := store.DeleteQuote(r.Context(), id, r.PathValue("link"))
		if errors.Is(err, storage.ErrQuoteNotFound) {
			writeError(w, http.StatusNotFound, "QUOTE_NOT_FOUND", "Quote not found")
			return
		}
		if err != nil {
			writeAccountResult(w, nil, err)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	return mux
}

func positiveQuery(values url.Values, key string, fallback int64) (int64, bool) {
	if !values.Has(key) {
		return fallback, true
	}
	n, err := strconv.ParseInt(values.Get(key), 10, 64)
	return n, err == nil && n > 0
}

func decodeBody(w http.ResponseWriter, r *http.Request, target any) bool {
	body := http.MaxBytesReader(w, r.Body, 64<<10)
	defer body.Close()
	raw, err := io.ReadAll(body)
	raw = bytes.TrimSpace(raw)
	if err != nil || len(raw) == 0 || raw[0] != '{' {
		return false
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	return decoder.Decode(target) == nil && decoder.Decode(new(json.RawMessage)) == io.EOF
}

func validLocale(s string) bool {
	switch s {
	case "vi-VN", "en", "ja-JP", "ko-KR", "zh-CN", "zh-Hant", "Martian", "🤪":
		return true
	default:
		return false
	}
}

func startChatID(s string) *int64 {
	raw, ok := strings.CutPrefix(s, "c")
	if !ok || raw == "" || strings.Trim(raw, "0123456789") != "" {
		return nil
	}
	id, err := strconv.ParseInt("-"+raw, 10, 64)
	if err != nil {
		return nil
	}
	return &id
}

// A bounded one-minute sliding window. Ignore forwarding headers in this
// loopback preview because it does not have a trusted proxy configuration.
type window struct {
	mu    sync.Mutex
	limit int
	hits  map[string][]time.Time
}

func newWindow(limit int) *window { return &window{limit: limit, hits: make(map[string][]time.Time)} }

func (l *window) take(key string, now time.Time) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	cutoff := now.Add(-time.Minute)
	hits, exists := l.hits[key]
	if !exists && len(l.hits) >= 8192 {
		for other, recent := range l.hits {
			if !recent[len(recent)-1].After(cutoff) {
				delete(l.hits, other)
			}
		}
		if len(l.hits) >= 8192 {
			return false
		}
	}
	for len(hits) > 0 && !hits[0].After(cutoff) {
		hits = hits[1:]
	}
	if len(hits) >= l.limit {
		return false
	}
	l.hits[key] = append(hits, now)
	return true
}

func allow(w http.ResponseWriter, limit *window, key string) bool {
	if limit.take(key, time.Now()) {
		return true
	}
	writeError(w, http.StatusTooManyRequests, "RATE_LIMITED", "Too many requests, slow down")
	return false
}
