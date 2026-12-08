package telegram

import (
	"context"
	"errors"
	"fmt"
	"testing"

	"waku-go/internal/provider"
)

func TestWakeTriggersRespectChatPolicy(t *testing.T) {
	for _, tc := range []struct {
		name, text, kind     string
		replyUser            int64
		topicRoot            bool
		allowed              bool
		policyError          bool
		wantCheck, wantReply bool
	}{
		{name: "mention", text: "@test_bot xin chào", wantCheck: true, allowed: true, wantReply: true},
		{name: "keyword", text: "gọi SỮA ơi", wantCheck: true, allowed: true, wantReply: true},
		{name: "reply", text: "tiếp tục", replyUser: 42, wantCheck: true, allowed: true, wantReply: true},
		{name: "reply to someone else", text: "tiếp tục", replyUser: 43},
		{name: "automatic topic reply", text: "tiếp tục", replyUser: 42, topicRoot: true},
		{name: "explicit command", text: "/chat tiếp tục", wantCheck: true, allowed: true, wantReply: true},
		{name: "command to other bot", text: "/chat@another_bot test_bot"},
		{name: "unrelated command", text: "/other test_bot"},
		{name: "ambient group message", text: "chào mọi người"},
		{name: "disabled group", text: "@test_bot xin chào", wantCheck: true},
		{name: "storage unavailable", text: "/chat hello", wantCheck: true, allowed: true, policyError: true},
		{name: "private enabled", text: "hello", kind: "private", wantCheck: true, allowed: true, wantReply: true},
		{name: "private disabled", text: "hello", kind: "private", wantCheck: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m := incoming(7, tc.text)
			if tc.kind == "private" {
				m.Chat = Chat{ID: 7, Type: "private"}
			}
			if tc.replyUser != 0 {
				m.ReplyTo = &Message{ID: 5, Chat: m.Chat, From: &User{ID: tc.replyUser}}
			}
			if tc.topicRoot {
				m.IsTopic, m.ThreadID = true, 5
			}
			checks, modelCalls := 0, 0
			api := fixtureAPI(t, func(call apiCall) string {
				if !tc.wantReply {
					t.Errorf("unexpected Telegram API call %s", call.method)
				}
				return `{"message_id":77}`
			})
			runtime := NewRuntime(api, modelFunc(func(context.Context, string, []provider.Message) (string, error) {
				modelCalls++
				return "ok", nil
			}), Options{Username: "test_bot", BotID: 42, WakeKeywords: []string{"sữa"}, ChatAllowed: func(_ context.Context, chatID, userID int64, private bool) (bool, error) {
				checks++
				if chatID != m.Chat.ID || userID != 7 || private != (tc.kind == "private") {
					t.Error("policy query took the wrong identity")
				}
				if tc.policyError {
					return true, errors.New("storage unavailable")
				}
				return tc.allowed, nil
			}})
			runtime.Handle(context.Background(), Update{Message: m})
			runtime.Wait()
			if (checks == 1) != tc.wantCheck || (modelCalls == 1) != tc.wantReply {
				t.Fatalf("policy checks %d, model calls %d", checks, modelCalls)
			}
		})
	}
}

func TestTopicReplyKeepsThreadID(t *testing.T) {
	api := fixtureAPI(t, func(call apiCall) string {
		if call.method != "sendMessage" || string(call.body["message_thread_id"]) != "5" || string(call.body["reply_parameters"]) != `{"message_id":10}` {
			t.Errorf("wrong reply routing: %s %s", call.method, fmt.Sprint(call.body))
		}
		return `{"message_id":77}`
	})
	m := incoming(7, "test")
	m.IsTopic, m.ThreadID = true, 5
	if _, err := api.Send(context.Background(), *m, "ok", ""); err != nil {
		t.Fatal(err)
	}
}
