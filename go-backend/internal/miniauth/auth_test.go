package miniauth

import (
	"strings"
	"testing"
	"time"
)

// Fixtures produced using the Python launch HMAC and PyJWT wire formats.
const (
	botToken  = "test:bot-token"
	launch    = "auth_date=1796256000&user=%7B%22id%22%3A9007199254740993%2C%22first_name%22%3A%22An+%26+B%C3%ACnh%22%2C%22username%22%3A%22an_binh%22%7D&start_param=c100123&signature=signed-field&hash=ff7cf1b6554f9ee4c1b7fba104d6b82ca6439f0c786b5cff1e7ad8a2fd6607eb"
	legacyJWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiI5MDA3MTk5MjU0NzQwOTkzIiwiaWF0IjoxNzk2MjU2MDAwLCJleHAiOjE3OTYyNTYzMDAsImlzcyI6Indha3UiLCJqdGkiOiJmaXh0dXJlIn0.Jo2LRzD8rcdjuiLgcHuZHj-gYMKKPd46WAkwVLR96dA"
	userID    = 9007199254740993
)

var issuedAt = time.Unix(1796256000, 0)

func TestVerifyLaunch(t *testing.T) {
	u, start, err := VerifyLaunch(launch, botToken, issuedAt.Add(time.Second), time.Minute)
	if err != nil || u.ID != userID || u.FirstName != "An & Bình" || start != "c100123" {
		t.Fatalf("launch: user=%+v start=%q err=%v", u, start, err)
	}
	for name, raw := range map[string]string{
		"changed":      strings.Replace(launch, "c100123", "c100124", 1),
		"duplicate":    launch + "&start_param=c100123",
		"missing hash": strings.Split(launch, "&hash=")[0],
	} {
		t.Run(name, func(t *testing.T) {
			if _, _, err := VerifyLaunch(raw, botToken, issuedAt, time.Minute); err == nil {
				t.Fatal("accepted invalid launch data")
			}
		})
	}
	if _, _, err := VerifyLaunch(launch, botToken, issuedAt.Add(2*time.Minute), time.Minute); err == nil {
		t.Fatal("accepted expired launch data")
	}
}

func TestSessionCompatibility(t *testing.T) {
	key, err := SigningKey("", botToken)
	if err != nil {
		t.Fatal(err)
	}
	got, err := DecodeSession(legacyJWT, key, issuedAt)
	if err != nil || got != userID {
		t.Fatalf("legacy session: got %d, %v", got, err)
	}
	encoded, expires, err := IssueSession(userID, key, issuedAt, time.Minute)
	if err != nil || !expires.Equal(issuedAt.Add(time.Minute)) {
		t.Fatalf("issue session: expires=%v err=%v", expires, err)
	}
	if got, err := DecodeSession(encoded, key, issuedAt); err != nil || got != userID {
		t.Fatalf("round trip: got %d, %v", got, err)
	}
	if _, err := DecodeSession(encoded, key, expires); err == nil {
		t.Fatal("accepted expired session")
	}
	if _, err := DecodeSession(encoded, []byte("wrong key"), issuedAt); err == nil {
		t.Fatal("accepted session signed with another key")
	}
}
