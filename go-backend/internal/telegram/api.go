package telegram

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"path"
	"strings"
	"time"
)

type User struct {
	ID       int64  `json:"id"`
	Username string `json:"username"`
	IsBot    bool   `json:"is_bot"`
}

type Chat struct {
	ID   int64  `json:"id"`
	Type string `json:"type"`
}

type Message struct {
	ID         int64    `json:"message_id"`
	Chat       Chat     `json:"chat"`
	From       *User    `json:"from"`
	SenderChat *Chat    `json:"sender_chat"`
	Text       string   `json:"text"`
	BusinessID string   `json:"business_connection_id"`
	ReplyTo    *Message `json:"reply_to_message"`
	ThreadID   int64    `json:"message_thread_id"`
	IsTopic    bool     `json:"is_topic_message"`
	Sticker    *Sticker `json:"sticker"`
}

type Sticker struct {
	ID       string `json:"file_id"`
	UniqueID string `json:"file_unique_id"`
	Animated bool   `json:"is_animated"`
	Video    bool   `json:"is_video"`
}

type Callback struct {
	ID      string   `json:"id"`
	From    User     `json:"from"`
	Message *Message `json:"message"`
	Data    string   `json:"data"`
}

type Update struct {
	ID              int64     `json:"update_id"`
	Message         *Message  `json:"message"`
	BusinessMessage *Message  `json:"business_message"`
	Callback        *Callback `json:"callback_query"`
}

type Connection struct {
	ID      string `json:"id"`
	User    User   `json:"user"`
	Enabled bool   `json:"is_enabled"`
	Rights  struct {
		CanReply bool `json:"can_reply"`
	} `json:"rights"`
}

type API struct {
	base   string
	files  string
	client *http.Client
}

func NewAPI(testToken string) *API {
	return &API{
		base:   "https://api.telegram.org/bot" + testToken + "/",
		files:  "https://api.telegram.org/file/bot" + testToken + "/",
		client: &http.Client{Timeout: 40 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
	}
}

func (a *API) call(ctx context.Context, method string, payload any, result any) error {
	body, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, a.base+method, bytes.NewReader(body))
	if err != nil {
		return fmt.Errorf("Telegram %s: invalid request", method)
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := a.client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return fmt.Errorf("Telegram %s: request failed", method)
	}
	defer resp.Body.Close()
	var envelope struct {
		OK        bool            `json:"ok"`
		Result    json.RawMessage `json:"result"`
		ErrorCode int             `json:"error_code"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 4<<20)).Decode(&envelope); err != nil {
		return fmt.Errorf("Telegram %s: invalid response (HTTP %d)", method, resp.StatusCode)
	}
	if !envelope.OK || resp.StatusCode != 200 {
		return fmt.Errorf("Telegram %s: HTTP %d, API code %d", method, resp.StatusCode, envelope.ErrorCode)
	}
	if result != nil && json.Unmarshal(envelope.Result, result) != nil {
		return fmt.Errorf("Telegram %s: invalid result", method)
	}
	return nil
}

func (a *API) Me(ctx context.Context) (User, error) {
	var user User
	err := a.call(ctx, "getMe", struct{}{}, &user)
	return user, err
}

func (a *API) updates(ctx context.Context, offset int64) ([]Update, error) {
	var updates []Update
	err := a.call(ctx, "getUpdates", map[string]any{
		"timeout": 25, "offset": offset,
		"allowed_updates": []string{"message", "callback_query", "business_message"},
	}, &updates)
	return updates, err
}

func (a *API) Connection(ctx context.Context, id string) (Connection, error) {
	var result Connection
	err := a.call(ctx, "getBusinessConnection", map[string]string{"business_connection_id": id}, &result)
	return result, err
}

func replyAddress(dest Message) map[string]any {
	params := map[string]any{"chat_id": dest.Chat.ID}
	if dest.BusinessID != "" {
		params["business_connection_id"] = dest.BusinessID
	}
	if dest.BusinessID == "" && dest.IsTopic && dest.ThreadID > 0 {
		params["message_thread_id"] = dest.ThreadID
	}
	if dest.ID != 0 {
		params["reply_parameters"] = map[string]any{"message_id": dest.ID}
	}
	return params
}

func (a *API) Send(ctx context.Context, dest Message, text, stop string) (int64, error) {
	params := replyAddress(dest)
	params["text"] = text
	if stop != "" {
		params["reply_markup"] = map[string]any{"inline_keyboard": [][]map[string]string{{{"text": "⏹ Dừng tác vụ", "callback_data": stop}}}}
	}
	var result struct {
		ID int64 `json:"message_id"`
	}
	err := a.call(ctx, "sendMessage", params, &result)
	return result.ID, err
}

func (a *API) SendSticker(ctx context.Context, dest Message, file string) error {
	params := replyAddress(dest)
	params["sticker"] = file
	return a.call(ctx, "sendSticker", params, nil)
}

func (a *API) DownloadSticker(ctx context.Context, file string) ([]byte, error) {
	const maxBytes = 1 << 20
	var info struct {
		Path string `json:"file_path"`
		Size int64  `json:"file_size"`
	}
	if err := a.call(ctx, "getFile", map[string]string{"file_id": file}, &info); err != nil {
		return nil, err
	}
	if !strings.HasPrefix(info.Path, "stickers/") || info.Path != path.Clean(info.Path) || strings.ContainsAny(info.Path, "\\?#%\r\n") || info.Size > maxBytes {
		return nil, fmt.Errorf("Telegram returned an invalid sticker file")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, a.files+(&url.URL{Path: info.Path}).EscapedPath(), nil)
	if err != nil {
		return nil, fmt.Errorf("Telegram could not prepare sticker download")
	}
	resp, err := a.client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("Telegram sticker download failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("Telegram sticker download returned HTTP %d", resp.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, maxBytes+1))
	if err != nil || len(data) > maxBytes || len(data) < 12 || string(data[:4]) != "RIFF" || string(data[8:12]) != "WEBP" {
		return nil, fmt.Errorf("Telegram response is not a bounded WebP sticker")
	}
	return data, nil
}

func (a *API) Delete(ctx context.Context, chat, id int64) error {
	return a.call(ctx, "deleteMessage", map[string]int64{"chat_id": chat, "message_id": id}, nil)
}

func (a *API) Answer(ctx context.Context, id, text string) error {
	return a.call(ctx, "answerCallbackQuery", map[string]string{"callback_query_id": id, "text": text}, nil)
}

// Poll owns the update offset only for this preview process. It never changes
// webhook settings and never logs response bodies or token-bearing URLs.
func (a *API) Poll(ctx context.Context, runtime *Runtime) error {
	var offset int64
	for ctx.Err() == nil {
		updates, err := a.updates(ctx, offset)
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			return err
		}
		for _, update := range updates {
			if update.ID <= 0 {
				return fmt.Errorf("Telegram returned invalid update ID %d", update.ID)
			}
			if update.ID < offset {
				continue
			}
			runtime.Handle(ctx, update)
			offset = update.ID + 1
		}
	}
	return ctx.Err()
}
