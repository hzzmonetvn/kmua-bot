package telegram

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"waku-go/internal/config"
	"waku-go/internal/provider"
)

type testStickerIndex struct {
	file  string
	saved int
}

func (s *testStickerIndex) Touch(_ context.Context, _ int64, _, file string) (bool, error) {
	if s.file == "" {
		return false, nil
	}
	s.file = file
	return true, nil
}
func (s *testStickerIndex) Save(_ context.Context, _ int64, _, file, description string, v []float32) error {
	if description != "a smile" || len(v) != 2 {
		return fmt.Errorf("unexpected description or vector")
	}
	s.saved++
	s.file = file
	return nil
}
func (s *testStickerIndex) Search(_ context.Context, _ int64, _ []float32) (string, error) {
	return s.file, nil
}

func TestStickerLearningAndSendingWithHTTPFixtures(t *testing.T) {
	downloads, descriptions, embeddings, sends := 0, 0, 0, 0
	fileServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		downloads++
		if r.URL.Path != "/stickers/test.webp" {
			t.Error("wrong download path")
		}
		fmt.Fprint(w, "RIFF0000WEBPfixture")
	}))
	defer fileServer.Close()
	gateway := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]json.RawMessage
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		switch r.URL.Path {
		case "/chat/completions":
			descriptions++
			if string(body["model"]) != `"vision"` || !strings.Contains(string(body["messages"]), "data:image/webp;base64,") {
				t.Error("missing visual request")
			}
			fmt.Fprint(w, `{"choices":[{"message":{"content":"a smile"}}]}`)
		case "/embeddings":
			embeddings++
			if string(body["model"]) != `"embed"` || string(body["dimensions"]) != "2" {
				t.Error("missing embedding settings")
			}
			fmt.Fprint(w, `{"data":[{"embedding":[0,1]}]}`)
		default:
			t.Errorf("unexpected gateway route %s", r.URL.Path)
		}
	}))
	defer gateway.Close()
	api := fixtureAPI(t, func(c apiCall) string {
		switch c.method {
		case "getFile":
			return `{"file_path":"stickers/test.webp"}`
		case "sendSticker":
			sends++
			if string(c.body["sticker"]) != `"refreshed"` || string(c.body["message_thread_id"]) != "5" {
				t.Error("incorrect sticker reply payload")
			}
			return `{"message_id":10}`
		default:
			t.Errorf("unexpected Telegram method %s", c.method)
			return `null`
		}
	})
	api.files = fileServer.URL + "/"
	index := &testStickerIndex{}
	model := provider.Client{Config: config.Config{Providers: map[string]config.Provider{"default": {URL: gateway.URL}}}}
	r := NewRuntime(api, model, Options{Username: "bot", Stickers: NewStickerMemory(index, model, api, StickerOptions{
		DescriptionModel: "vision", EmbeddingModel: "embed", Dimensions: 2, SampleRate: 1,
	}), ChatAllowed: func(_ context.Context, chat, _ int64, private bool) (bool, error) {
		return chat == -300 && !private, nil
	}})
	run := func(m *Message) { r.Handle(context.Background(), Update{Message: m}); r.Wait() }
	blocked := incoming(1, "")
	blocked.Chat.ID = -301
	blocked.Sticker = &Sticker{ID: "blocked", UniqueID: "blocked"}
	run(blocked)
	m := incoming(1, "")
	m.Sticker = &Sticker{ID: "original", UniqueID: "same"}
	run(m)
	m.Sticker.ID = "refreshed"
	run(m)
	query := incoming(1, "/sticker vui")
	query.IsTopic, query.ThreadID = true, 5
	run(query)
	if index.saved != 1 || downloads != 1 || descriptions != 1 || embeddings != 2 || sends != 1 {
		t.Fatalf("unexpected calls: stored %d download %d vision %d embedding %d send %d", index.saved, downloads, descriptions, embeddings, sends)
	}
}
