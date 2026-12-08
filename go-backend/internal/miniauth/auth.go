// Package miniauth implements the Mini App's existing authentication wire format.
package miniauth

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

const issuer = "waku"

var (
	ErrSessionExpired  = errors.New("Mini App session expired")
	ErrLaunchMissing   = errors.New("initData is empty")
	ErrLaunchMalformed = errors.New("malformed initData")
	ErrLaunchInvalid   = errors.New("invalid initData signature")
	ErrLaunchExpired   = errors.New("initData has expired")
	ErrLaunchBot       = errors.New("bots cannot use the panel")
)

func digest(key, message []byte) []byte {
	h := hmac.New(sha256.New, key)
	_, _ = h.Write(message)
	return h.Sum(nil)
}

type User struct {
	ID        int64  `json:"id"`
	FirstName string `json:"first_name"`
	LastName  string `json:"last_name"`
	Username  string `json:"username"`
	IsBot     bool   `json:"is_bot"`
}

// VerifyLaunch checks Telegram initData with the bot token (not the third-party
// Ed25519 flow). StartParam is just a navigation hint, never authorization.
func VerifyLaunch(encoded, botToken string, now time.Time, ttl time.Duration) (user User, startParam string, err error) {
	if strings.TrimSpace(encoded) == "" {
		return User{}, "", ErrLaunchMissing
	}
	values, err := url.ParseQuery(encoded)
	if err != nil || values.Get("hash") == "" {
		return User{}, "", ErrLaunchMalformed
	}
	if botToken == "" {
		return User{}, "", ErrLaunchInvalid
	}
	keys := make([]string, 0, len(values))
	for key, items := range values {
		if len(items) != 1 || key == "" || strings.ContainsAny(key, "=\r\n") || strings.ContainsAny(items[0], "\r\n") {
			return User{}, "", ErrLaunchMalformed
		}
		if key != "hash" {
			keys = append(keys, key)
		}
	}
	sort.Strings(keys)
	check := make([]string, 0, len(keys))
	for _, key := range keys {
		check = append(check, key+"="+values.Get(key))
	}
	got, err := hex.DecodeString(values.Get("hash"))
	expected := digest(digest([]byte("WebAppData"), []byte(botToken)), []byte(strings.Join(check, "\n")))
	if err != nil || !hmac.Equal(got, expected) {
		return User{}, "", ErrLaunchInvalid
	}
	dated, err := strconv.ParseInt(values.Get("auth_date"), 10, 64)
	if err != nil || dated <= 0 {
		return User{}, "", ErrLaunchMalformed
	}
	if age := now.Sub(time.Unix(dated, 0)); age < -time.Minute {
		return User{}, "", ErrLaunchInvalid
	} else if ttl > 0 && age > ttl {
		return User{}, "", ErrLaunchExpired
	}
	if err := json.Unmarshal([]byte(values.Get("user")), &user); err != nil || user.ID <= 0 || user.FirstName == "" {
		return User{}, "", ErrLaunchMalformed
	}
	if user.IsBot {
		return User{}, "", ErrLaunchBot
	}
	return user, values.Get("start_param"), nil
}

// SigningKey retains Python's derivation; it never uses the bot token itself as
// the JWT key. Only user identity, not authorization roles, is stored in tokens.
func SigningKey(secret, botToken string) ([]byte, error) {
	if secret != "" {
		return []byte(secret), nil
	}
	if botToken == "" {
		return nil, errors.New("no Mini App signing key configured")
	}
	return []byte(hex.EncodeToString(digest([]byte(botToken), []byte("waku-webapp-jwt")))), nil
}

func IssueSession(userID int64, key []byte, now time.Time, ttl time.Duration) (string, time.Time, error) {
	if userID <= 0 || len(key) == 0 || ttl < time.Second {
		return "", time.Time{}, errors.New("invalid session parameters")
	}
	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return "", time.Time{}, err
	}
	issued := jwt.NewNumericDate(now)
	expires := jwt.NewNumericDate(now.Add(ttl))
	claims := jwt.RegisteredClaims{
		Issuer: issuer, Subject: strconv.FormatInt(userID, 10), ID: hex.EncodeToString(nonce[:]),
		IssuedAt: issued, ExpiresAt: expires,
	}
	token, err := jwt.NewWithClaims(jwt.SigningMethodHS256, claims).SignedString(key)
	return token, expires.Time, err
}

func DecodeSession(encoded string, key []byte, now time.Time) (int64, error) {
	if len(key) == 0 {
		return 0, errors.New("no Mini App signing key configured")
	}
	claims := jwt.RegisteredClaims{}
	_, err := jwt.ParseWithClaims(encoded, &claims, func(_ *jwt.Token) (any, error) {
		return key, nil
	}, jwt.WithValidMethods([]string{"HS256"}), jwt.WithIssuer(issuer), jwt.WithExpirationRequired(), jwt.WithIssuedAt(), jwt.WithTimeFunc(func() time.Time { return now }))
	if errors.Is(err, jwt.ErrTokenExpired) {
		return 0, ErrSessionExpired
	}
	if err != nil || claims.IssuedAt == nil {
		return 0, errors.New("invalid or expired Mini App session")
	}
	userID, err := strconv.ParseInt(claims.Subject, 10, 64)
	if err != nil || userID <= 0 {
		return 0, errors.New("invalid Mini App session subject")
	}
	return userID, nil
}
