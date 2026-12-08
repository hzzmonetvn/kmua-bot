// Package provider adapts the configured model gateway for text conversations.
package provider

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"

	"waku-go/internal/config"
)

const maxResponseBytes = 8 << 20

type Message struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

type Reply struct {
	Text         string
	InputTokens  *int64
	OutputTokens *int64
}

type Client struct {
	Config config.Config
	HTTP   *http.Client
}

func (c Client) resolve(spec string) (config.Provider, string, error) {
	spec = strings.TrimSpace(spec)
	switch strings.ToLower(spec) {
	case "", "default", "reset", "clear", "none":
		spec = strings.TrimSpace(c.Config.AgentModel)
	}
	name, model, found := strings.Cut(spec, "/")
	if !found {
		name, model = "default", spec
	}
	name, model = strings.TrimSpace(name), strings.TrimSpace(model)
	cfg, ok := c.Config.Providers[name]
	if !ok || model == "" {
		return config.Provider{}, "", errors.New("model spec or provider is not configured")
	}
	if cfg.KeepSpecAsModel {
		model = spec
	}
	if cfg.URL == "" {
		cfg.URL = "https://api.openai.com/v1"
	}
	return cfg, model, nil
}

// Chat is a non-streaming, text-only call. The request inherits the turn's
// context, so canceling a turn also cancels gateway I/O.
func (c Client) Chat(ctx context.Context, spec string, messages []Message) (Reply, error) {
	cfg, model, err := c.resolve(spec)
	if err != nil {
		return Reply{}, err
	}
	inputField, route := "messages", "chat/completions"
	switch cfg.Type {
	case "", "chat_completions":
	case "responses":
		inputField, route = "input", "responses"
	default:
		return Reply{}, errors.New("unsupported model gateway API type")
	}
	return c.complete(ctx, cfg, route, map[string]any{"model": model, inputField: messages})
}

func (c Client) complete(ctx context.Context, cfg config.Provider, route string, payload any) (Reply, error) {
	data, err := c.request(ctx, cfg, route, payload)
	if err != nil {
		return Reply{}, err
	}
	return decodeReply(data, route)
}

func (c Client) request(ctx context.Context, cfg config.Provider, route string, payload any) ([]byte, error) {
	endpoint, err := url.Parse(cfg.URL)
	if err != nil || endpoint.Hostname() == "" || endpoint.User != nil || endpoint.RawQuery != "" || endpoint.Fragment != "" || (endpoint.Scheme != "http" && endpoint.Scheme != "https") {
		return nil, errors.New("invalid model gateway base URL")
	}
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint.JoinPath(route).String(), bytes.NewReader(body))
	if err != nil {
		return nil, errors.New("could not prepare model gateway request")
	}
	req.Header.Set("Content-Type", "application/json")
	if cfg.Key != "" {
		req.Header.Set("Authorization", "Bearer "+cfg.Key)
	}
	client := http.DefaultClient
	if c.HTTP != nil {
		client = c.HTTP
	}
	// Do not carry credentials or conversation text through provider redirects.
	noRedirect := *client
	noRedirect.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	resp, err := noRedirect.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, errors.New("model gateway request failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("model gateway returned HTTP %d", resp.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, maxResponseBytes+1))
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, errors.New("could not read model gateway response")
	}
	if len(data) > maxResponseBytes {
		return nil, errors.New("model gateway response too large")
	}
	return data, nil
}

func decodeReply(data []byte, route string) (Reply, error) {
	var result struct {
		Status string `json:"status"`
		Usage  struct {
			Prompt     *int64 `json:"prompt_tokens"`
			Completion *int64 `json:"completion_tokens"`
			Input      *int64 `json:"input_tokens"`
			Output     *int64 `json:"output_tokens"`
		} `json:"usage"`
		Choices []struct {
			Message Message `json:"message"`
		} `json:"choices"`
		Output []struct {
			Type    string `json:"type"`
			Content []struct {
				Type string `json:"type"`
				Text string `json:"text"`
			} `json:"content"`
		} `json:"output"`
	}
	if err := json.Unmarshal(data, &result); err != nil {
		return Reply{}, errors.New("invalid model gateway response")
	}
	var text strings.Builder
	if route == "responses" {
		if result.Status != "" && result.Status != "completed" {
			return Reply{}, errors.New("model gateway response did not complete")
		}
		for _, item := range result.Output {
			if item.Type == "message" {
				for _, part := range item.Content {
					if part.Type == "output_text" {
						text.WriteString(part.Text)
					}
				}
			}
		}
	} else if len(result.Choices) > 0 {
		text.WriteString(result.Choices[0].Message.Content)
	}
	if text.Len() == 0 {
		return Reply{}, errors.New("model gateway returned no text")
	}
	usage := result.Usage
	input, output := usage.Prompt, usage.Completion
	if route == "responses" {
		input, output = usage.Input, usage.Output
	}
	return Reply{Text: text.String(), InputTokens: input, OutputTokens: output}, nil
}
