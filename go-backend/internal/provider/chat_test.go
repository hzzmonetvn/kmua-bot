package provider

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"waku-go/internal/config"
)

func TestChatWireFormat(t *testing.T) {
	for _, tc := range []struct {
		kind, route, field, response string
	}{
		{"chat_completions", "chat/completions", "messages", `{"choices":[{"message":{"role":"assistant","content":"Chào"}}],"usage":{"prompt_tokens":12,"completion_tokens":3}}`},
		{"responses", "responses", "input", `{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"Chào"}]}],"usage":{"input_tokens":12,"output_tokens":3}}`},
	} {
		t.Run(tc.kind, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]json.RawMessage
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				var messages []Message
				if err := json.Unmarshal(body[tc.field], &messages); err != nil || len(messages) != 1 || messages[0].Content != "Xin chào" {
					t.Errorf("invalid request messages: %v, %v", messages, err)
				}
				if r.Method != "POST" || r.URL.Path != "/v1/"+tc.route || r.Header.Get("Authorization") != "Bearer fixture" || string(body["model"]) != `"cx/example"` {
					t.Errorf("invalid request: %s %s model=%s", r.Method, r.URL.Path, body["model"])
				}
				fmt.Fprint(w, tc.response)
			}))
			defer server.Close()
			c := Client{Config: config.Config{AgentModel: "cx/example", Providers: map[string]config.Provider{
				"cx": {URL: server.URL + "/v1", Key: "fixture", Type: tc.kind, KeepSpecAsModel: true},
			}}}
			got, err := c.Chat(context.Background(), "reset", []Message{{Role: "user", Content: "Xin chào"}})
			if err != nil || got.Text != "Chào" || got.InputTokens == nil || *got.InputTokens != 12 || got.OutputTokens == nil || *got.OutputTokens != 3 {
				t.Fatalf("Chat: %+v, %v", got, err)
			}
		})
	}
}

func TestChatCancelsInflightRequest(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		r.Body.Close()
		close(started)
		<-release
	}))
	defer server.Close()
	defer close(release)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	c := Client{Config: config.Config{Providers: map[string]config.Provider{"default": {URL: server.URL}}}}
	result := make(chan error, 1)
	go func() {
		_, err := c.Chat(ctx, "example", []Message{{Role: "user", Content: "fixture"}})
		result <- err
	}()
	select {
	case <-started:
	case <-ctx.Done():
		t.Fatal("gateway was not called")
	}
	cancel()
	select {
	case err := <-result:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("Chat returned %v instead of cancellation", err)
		}
	case <-time.After(time.Second):
		t.Fatal("in-flight call did not stop")
	}
}
