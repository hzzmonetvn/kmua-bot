package telegram

import (
	"context"
	"errors"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"waku-go/internal/provider"
)

func TestHandoffOptInGroupHistoryAndIdleSummary(t *testing.T) {
	ctx := context.Background()
	file := filepath.Join(t.TempDir(), "handoff.json")
	const source, target, unlisted = -300, -301, -302
	h, err := OpenHandoff(file, []int64{source, target})
	if err != nil {
		t.Fatal(err)
	}
	api := fixtureAPI(t, func(call apiCall) string {
		if call.method == "getBusinessConnection" {
			return `{"id":"test-business","user":{"id":9},"is_enabled":true,"rights":{"can_reply":true}}`
		}
		return `{"message_id":7}`
	})
	var latest []provider.Message
	compactions := 0
	model := modelFunc(func(_ context.Context, _ string, msgs []provider.Message) (string, error) {
		if strings.HasPrefix(msgs[0].Content, "Summarize topics") {
			compactions++
			data := msgs[1].Content
			if !strings.Contains(data, "source raw") || strings.Contains(data, "dm raw") || strings.Contains(data, "excluded raw") || strings.Contains(data, "business raw") {
				t.Error("compactor got wrong scope")
			}
			return "Đang thảo luận về kế hoạch phát hành.", nil
		}
		latest = msgs
		return "ok", nil
	})
	r := NewRuntime(api, model, Options{Handoff: h, BusinessEnabled: true})
	turn := func(chat int64, kind string, user int64, text string) {
		m := incoming(user, "/chat "+text)
		m.Chat = Chat{ID: chat, Type: kind}
		r.Handle(ctx, Update{Message: m})
		r.Wait()
	}
	turn(source, "group", 1, "source raw")
	turn(source, "group", 2, "second user")
	if !strings.Contains(latest[1].Content, "source raw") || latest[len(latest)-1].Content != "second user" {
		t.Fatal("current group history must cross user IDs")
	}
	turn(unlisted, "group", 3, "excluded raw")
	turn(44, "private", 3, "dm raw")
	business := incoming(3, "business raw")
	business.Chat = Chat{ID: 45, Type: "private"}
	business.BusinessID = "test-business"
	r.Handle(ctx, Update{BusinessMessage: business})
	r.Wait()
	if len(latest) != 1 || latest[0].Content != "business raw" {
		t.Fatal("Business got shared memory")
	}
	if err := r.compactIdle(ctx, time.Now()); err != nil || compactions != 0 {
		t.Fatalf("compacted before idle: %v", err)
	}
	if err := r.compactIdle(ctx, time.Now().Add(2*idleWindow)); err != nil || compactions != 1 {
		t.Fatalf("did not compact idle group: %v", err)
	}
	loaded, err := OpenHandoff(file, []int64{source, target})
	if err != nil {
		t.Fatal(err)
	}
	r = NewRuntime(api, model, Options{Handoff: loaded})
	turn(target, "group", 4, "tiếp tục")
	if len(latest) != 3 || !strings.Contains(latest[1].Content, "kế hoạch phát hành") || strings.Contains(latest[1].Content, "source raw") || latest[2].Content != "tiếp tục" {
		t.Fatalf("wrong cross-group reference: %v", latest)
	}
	turn(unlisted, "group", 4, "no shared")
	if len(latest) != 1 {
		t.Fatal("unlisted group got shared memory")
	}
	turn(44, "private", 4, "no shared")
	if len(latest) != 1 {
		t.Fatal("DM got shared memory")
	}
	removed, err := OpenHandoff(file, []int64{target})
	if err != nil {
		t.Fatal(err)
	}
	for _, ref := range removed.references(target) {
		if strings.Contains(ref.Content, "kế hoạch phát hành") {
			t.Fatal("removed group still shared its summary")
		}
	}
}

func TestNewTurnCancelsIdleCompaction(t *testing.T) {
	h, err := OpenHandoff(filepath.Join(t.TempDir(), "handoff.json"), []int64{-300})
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	if err := h.record(-300, "previous request", "previous answer", now.Add(-2*idleWindow)); err != nil {
		t.Fatal(err)
	}
	started := make(chan struct{})
	api := fixtureAPI(t, func(apiCall) string { return `{"message_id":7}` })
	r := NewRuntime(api, modelFunc(func(ctx context.Context, _ string, messages []provider.Message) (string, error) {
		if strings.HasPrefix(messages[0].Content, "Summarize topics") {
			close(started)
			<-ctx.Done()
			return "", ctx.Err()
		}
		return "new answer", nil
	}), Options{Handoff: h})
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	finished := make(chan error, 1)
	go func() { finished <- r.compactIdle(ctx, now) }()
	select {
	case <-started:
	case <-ctx.Done():
		t.Fatal("idle compaction did not start")
	}
	r.Handle(ctx, Update{Message: incoming(3, "/chat new request")})
	r.Wait()
	if err := <-finished; !errors.Is(err, context.Canceled) {
		t.Fatalf("compaction was not interrupted: %v", err)
	}
	if recent := h.references(-300); len(recent) != 4 || recent[0].Content != "previous request" || recent[3].Content != "new answer" {
		t.Fatalf("canceled compaction changed history: %v", recent)
	}
}

func TestFailedCompactionPreservesRecentTurns(t *testing.T) {
	h, err := OpenHandoff(filepath.Join(t.TempDir(), "handoff.json"), []int64{-11})
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	if err := h.record(-11, "question", "answer", now.Add(-2*idleWindow)); err != nil {
		t.Fatal(err)
	}
	r := NewRuntime(nil, modelFunc(func(context.Context, string, []provider.Message) (string, error) {
		return "", errors.New("provider unavailable")
	}), Options{Handoff: h})
	if err := r.compactIdle(context.Background(), now); err == nil || len(h.references(-11)) != 2 {
		t.Fatal("failed compaction lost history")
	}
}
