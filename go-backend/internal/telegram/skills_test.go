package telegram

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"waku-go/internal/provider"
	"waku-go/internal/skills"
)

func TestInstalledSkillIsAvailableAcrossChatsAndOnlyApprovedUsersCanManage(t *testing.T) {
	file := filepath.Join(t.TempDir(), "skills.json")
	seed := fmt.Sprintf(`{"example/reach":{"repository":"example/reach","commit":%q,"path":"SKILL.md","markdown":"reference fixture"}}`, strings.Repeat("a", 40))
	if err := os.WriteFile(file, []byte(seed), 0600); err != nil {
		t.Fatal(err)
	}
	registry, err := skills.Open(file)
	if err != nil {
		t.Fatal(err)
	}
	api := fixtureAPI(t, func(apiCall) string { return `{"message_id":7}` })
	var latest []provider.Message
	r := NewRuntime(api, modelFunc(func(_ context.Context, _ string, msgs []provider.Message) (string, error) {
		latest = msgs
		return "ok", nil
	}), Options{Skills: registry, SkillInstallers: []int64{2}})
	forward := func(chat, user int64, text string) {
		m := incoming(user, text)
		m.Chat.ID = chat
		r.Handle(context.Background(), Update{Message: m})
		r.Wait()
	}
	forward(-300, 1, "/skill remove example/reach")
	if len(registry.Documents()) != 1 {
		t.Fatal("unapproved user removed skill")
	}
	forward(-400, 1, "/chat question")
	if len(latest) != 3 || latest[1].Role != "user" || !strings.Contains(latest[1].Content, "reference fixture") || latest[2].Content != "question" {
		t.Fatal("skill not available as reference in another chat")
	}
	forward(-300, 2, "/skill remove example/reach")
	forward(-401, 1, "/chat next")
	if len(latest) != 1 || len(registry.Documents()) != 0 {
		t.Fatal("removed skill is still available")
	}
}

func TestTokenFooterDistinguishesReportedCountsFromEstimates(t *testing.T) {
	var input int64 = 28
	got := tokenFooter(provider.Reply{Text: "abcd", InputTokens: &input}, []provider.Message{{Role: "user", Content: "hello"}})
	if got != "Token: input 28 · output ~1" {
		t.Fatalf("unexpected footer %q", got)
	}
}
