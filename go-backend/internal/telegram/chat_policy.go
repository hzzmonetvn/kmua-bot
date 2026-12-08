package telegram

import (
	"context"
	"log/slog"
	"strings"
	"time"
)

func (r *Runtime) wakesOnText(m *Message, text string) bool {
	if r.options.ChatAllowed == nil || strings.HasPrefix(text, `\`) {
		return false
	}
	if m.Chat.Type == "private" {
		return true
	}
	if reply := m.ReplyTo; reply != nil && reply.From != nil && r.options.BotID > 0 && reply.From.ID == r.options.BotID && reply.Chat.ID == m.Chat.ID && !(m.IsTopic && reply.ID == m.ThreadID) {
		return true
	}
	text = strings.ToLower(text)
	if name := strings.ToLower(r.options.Username); name != "" && strings.Contains(text, name) {
		return true
	}
	for _, keyword := range r.options.WakeKeywords {
		if key := strings.ToLower(strings.TrimSpace(keyword)); key != "" && strings.Contains(text, key) {
			return true
		}
	}
	return false
}

func (r *Runtime) allowedChat(ctx context.Context, m Message) bool {
	if r.options.ChatAllowed == nil {
		return true
	}
	call, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	allowed, err := r.options.ChatAllowed(call, m.Chat.ID, m.From.ID, m.Chat.Type == "private")
	if err != nil && ctx.Err() == nil {
		// Do not log database connection details or Telegram content.
		slog.Warn("Telegram preview could not read chat policy")
	}
	return err == nil && allowed
}
