// Package panel serves the Mini App account API.
package panel

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"

	"waku-go/internal/miniauth"
	"waku-go/internal/storage"
)

type Reader interface {
	Profile(context.Context, int64) (storage.Profile, error)
	Chats(context.Context, int64) ([]storage.ChatBrief, error)
}

func Handler(store Reader, key []byte) http.Handler {
	return accountRoutes(store, key)
}

func accountRoutes(store Reader, key []byte) *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/me", profileRoute(store.Profile, key))
	mux.HandleFunc("GET /api/me/chats", profileRoute(store.Chats, key))
	return mux
}

func profileRoute[T any](read func(context.Context, int64) (T, error), key []byte) http.HandlerFunc {
	return sessionRoute(key, func(w http.ResponseWriter, r *http.Request, id int64) {
		result, err := read(r.Context(), id)
		writeAccountResult(w, result, err)
	})
}

func sessionRoute(key []byte, handle func(http.ResponseWriter, *http.Request, int64)) http.HandlerFunc {
	key = append([]byte(nil), key...)
	return func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Type", "application/json")
		parts := strings.Fields(r.Header.Get("Authorization"))
		if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") {
			writeError(w, http.StatusUnauthorized, "TOKEN_MISSING", "Authorization header is missing")
			return
		}
		id, err := miniauth.DecodeSession(parts[1], key, time.Now())
		if errors.Is(err, miniauth.ErrSessionExpired) {
			writeError(w, http.StatusUnauthorized, "TOKEN_EXPIRED", "Session has expired")
			return
		}
		if err != nil {
			writeError(w, http.StatusUnauthorized, "TOKEN_INVALID", "Session is invalid")
			return
		}
		handle(w, r, id)
	}
}

func writeAccountResult(w http.ResponseWriter, result any, err error) {
	if errors.Is(err, sql.ErrNoRows) {
		writeError(w, http.StatusUnauthorized, "USER_NOT_FOUND", "Session user no longer exists")
		return
	}
	if err != nil {
		writeError(w, http.StatusInternalServerError, "INTERNAL_ERROR", "Could not access account data")
		return
	}
	_ = json.NewEncoder(w).Encode(result)
}

func writeError(w http.ResponseWriter, status int, code, message string) {
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"code": code, "message": message})
}
