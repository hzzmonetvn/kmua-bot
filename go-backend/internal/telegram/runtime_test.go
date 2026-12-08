package telegram

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
	"unicode/utf16"

	"waku-go/internal/config"
	"waku-go/internal/provider"
)

type modelFunc func(context.Context, string, []provider.Message) (string, error)

func (m modelFunc) Chat(ctx context.Context, spec string, messages []provider.Message) (provider.Reply, error) {
	text, err := m(ctx, spec, messages)
	return provider.Reply{Text: text}, err
}

type apiCall struct {
	method string
	body   map[string]json.RawMessage
}

func fixtureAPI(t *testing.T, reply func(apiCall) string) *API {
	t.Helper()
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		call := apiCall{method: strings.TrimPrefix(r.URL.Path, "/")}
		if err := json.NewDecoder(r.Body).Decode(&call.body); err != nil {
			t.Error(err)
		}
		fmt.Fprintf(w, `{"ok":true,"result":%s}`, reply(call))
	}))
	t.Cleanup(s.Close)
	return &API{base: s.URL + "/", client: s.Client()}
}

func incoming(user int64, text string) *Message {
	return &Message{ID: 10, Chat: Chat{ID: -300, Type: "supergroup"}, From: &User{ID: user}, Text: text}
}

func TestTextFlowWithHTTPGateways(t *testing.T) {
	var requests [][]provider.Message
	gateway := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload struct {
			Model    string
			Messages []provider.Message
		}
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil || payload.Model != "cx/fixture" {
			t.Errorf("bad model request: %v", err)
		}
		requests = append(requests, payload.Messages)
		fmt.Fprint(w, `{"choices":[{"message":{"content":"Trả lời"}}],"usage":{"prompt_tokens":77,"completion_tokens":5}}`)
	}))
	defer gateway.Close()
	var calls []apiCall
	api := fixtureAPI(t, func(c apiCall) string {
		calls = append(calls, c)
		return `{"message_id":77}`
	})
	model := provider.Client{Config: config.Config{AgentModel: "cx/fixture", Providers: map[string]config.Provider{
		"cx": {URL: gateway.URL, KeepSpecAsModel: true},
	}}}
	r := NewRuntime(api, model, Options{Prompt: "Trả lời tiếng Việt.", Username: "test_bot"})
	for _, m := range []*Message{
		incoming(1, "hi"), incoming(1, "/chat@other_bot ignore"),
		incoming(1, "/chat@test_bot  một"), incoming(1, "/chat hai"),
		incoming(2, "/chat khác"), incoming(1, "/forget"), incoming(1, "/chat mới"),
	} {
		r.Handle(context.Background(), Update{Message: m})
		r.Wait()
	}
	if len(requests) != 4 || len(requests[0]) != 2 || requests[0][1].Content != "một" || len(requests[1]) != 4 || requests[1][2].Content != "Trả lời" || len(requests[2]) != 2 || len(requests[3]) != 2 {
		t.Fatalf("incorrect conversation history: %+v", requests)
	}
	if len(calls) != 13 || calls[0].method != "sendMessage" || !strings.Contains(string(calls[0].body["reply_markup"]), stopPrefix) || calls[2].method != "deleteMessage" {
		t.Fatalf("incorrect status lifecycle: %+v", calls)
	}
	var text string
	if err := json.Unmarshal(calls[1].body["text"], &text); err != nil || text != "Trả lời\n\nToken: input 77 · output 5" {
		t.Fatalf("incorrect token footer: %q, %v", text, err)
	}
}

func TestBusinessPermissionsAndHistoryIsolation(t *testing.T) {
	var replies []string
	api := fixtureAPI(t, func(c apiCall) string {
		switch c.method {
		case "getBusinessConnection":
			var id string
			_ = json.Unmarshal(c.body["business_connection_id"], &id)
			return fmt.Sprintf(`{"id":%q,"user":{"id":9},"is_enabled":true,"rights":{"can_reply":%t}}`, id, id != "denied")
		case "sendMessage":
			replies = append(replies, string(c.body["business_connection_id"]))
			return `{"message_id":5}`
		default:
			t.Errorf("unexpected API call: %s", c.method)
			return `null`
		}
	})
	var lengths []int
	r := NewRuntime(api, modelFunc(func(_ context.Context, _ string, msgs []provider.Message) (string, error) {
		lengths = append(lengths, len(msgs))
		return "ok", nil
	}), Options{BusinessEnabled: true})
	for _, tc := range []struct {
		id   string
		user int64
	}{
		{"denied", 1}, {"first", 9}, {"first", 1}, {"second", 1}, {"first", 1},
	} {
		m := incoming(tc.user, "hello")
		m.Chat = Chat{ID: 1, Type: "private"}
		m.BusinessID = tc.id
		r.Handle(context.Background(), Update{BusinessMessage: m})
		r.Wait()
	}
	if fmt.Sprint(lengths) != "[1 1 3]" || strings.Join(replies, ",") != `"first","second","first"` {
		t.Fatalf("bad business routing: %v %v", lengths, replies)
	}
}

func TestBusinessRevocationWhileModelIsRunningSuppressesReply(t *testing.T) {
	checks := 0
	api := fixtureAPI(t, func(c apiCall) string {
		if c.method != "getBusinessConnection" {
			t.Errorf("unexpected call after permissions changed: %s", c.method)
			return `null`
		}
		checks++
		return fmt.Sprintf(`{"id":"fixture","user":{"id":9},"is_enabled":%t,"rights":{"can_reply":true}}`, checks == 1)
	})
	r := NewRuntime(api, modelFunc(func(_ context.Context, _ string, _ []provider.Message) (string, error) {
		return "must not be sent", nil
	}), Options{BusinessEnabled: true})
	m := incoming(1, "hello")
	m.Chat = Chat{ID: 1, Type: "private"}
	m.BusinessID = "fixture"
	r.Handle(context.Background(), Update{BusinessMessage: m})
	r.Wait()
	if checks != 2 || len(r.history) != 0 {
		t.Fatal("business turn did not recheck permissions or retained a reply it did not send")
	}
}

func TestStopRequiresRequesterAndChat(t *testing.T) {
	button := make(chan string, 1)
	cancelled := make(chan struct{})
	var callbacks []string
	api := fixtureAPI(t, func(c apiCall) string {
		if c.method == "sendMessage" && len(c.body["reply_markup"]) != 0 {
			var kb struct {
				Keyboard [][]struct {
					Data string `json:"callback_data"`
				} `json:"inline_keyboard"`
			}
			if err := json.Unmarshal(c.body["reply_markup"], &kb); err != nil {
				t.Error(err)
			}
			button <- kb.Keyboard[0][0].Data
		}
		if c.method == "answerCallbackQuery" {
			callbacks = append(callbacks, string(c.body["text"]))
		}
		return `{"message_id":77}`
	})
	started := make(chan struct{})
	r := NewRuntime(api, modelFunc(func(ctx context.Context, _ string, _ []provider.Message) (string, error) {
		close(started)
		<-ctx.Done()
		close(cancelled)
		return "must not be sent", ctx.Err()
	}), Options{})
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	r.Handle(ctx, Update{Message: incoming(1, "/chat wait")})
	var token string
	select {
	case token = <-button:
	case <-ctx.Done():
		t.Fatal("no progress message")
	}
	select {
	case <-started:
	case <-ctx.Done():
		t.Fatal("model not called")
	}
	q := &Callback{ID: "q", Data: token, From: User{ID: 2}, Message: incoming(1, "")}
	r.Handle(ctx, Update{Callback: q})
	q.From.ID = 1
	q.Message.Chat.ID--
	r.Handle(ctx, Update{Callback: q})
	select {
	case <-cancelled:
		t.Fatal("unauthorized cancellation")
	default:
	}
	q.Message.Chat.ID++
	r.Handle(ctx, Update{Callback: q})
	select {
	case <-cancelled:
	case <-ctx.Done():
		t.Fatal("model not cancelled")
	}
	r.Wait()
	r.Handle(ctx, Update{Callback: q})
	if len(callbacks) != 4 || !strings.Contains(callbacks[0], "Chỉ người") || !strings.Contains(callbacks[1], "Chỉ người") || !strings.Contains(callbacks[2], "Đã gửi") || !strings.Contains(callbacks[3], "không còn chạy") {
		t.Fatalf("wrong callback results: %v", callbacks)
	}
	if len(r.history) != 0 || len(r.buttons) != 0 || len(r.active) != 0 {
		t.Fatal("cancelled turn retained state")
	}
}

func TestSplitReply(t *testing.T) {
	text := strings.Repeat("đ😄", 3000)
	parts := splitReply(text)
	if strings.Join(parts, "") != text || len(parts) < 2 {
		t.Fatal("lost reply content")
	}
	for _, part := range parts {
		if len(utf16.Encode([]rune(part))) > 4096 {
			t.Fatal("chunk exceeds the Telegram limit")
		}
	}
}
