package provider

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strings"
)

func (c Client) DescribeSticker(ctx context.Context, spec, prompt string, image []byte) (string, error) {
	cfg, model, err := c.resolve(spec)
	if err != nil {
		return "", err
	}
	dataURL := "data:image/webp;base64," + base64.StdEncoding.EncodeToString(image)
	var route, field string
	var parts []map[string]any
	switch cfg.Type {
	case "", "chat_completions":
		route, field = "chat/completions", "messages"
		parts = []map[string]any{{"type": "text", "text": prompt}, {"type": "image_url", "image_url": map[string]string{"url": dataURL}}}
	case "responses":
		route, field = "responses", "input"
		parts = []map[string]any{{"type": "input_text", "text": prompt}, {"type": "input_image", "image_url": dataURL}}
	default:
		return "", errors.New("unsupported model gateway API type")
	}
	reply, err := c.complete(ctx, cfg, route, map[string]any{"model": model, field: []map[string]any{{"role": "user", "content": parts}}})
	return strings.TrimSpace(reply.Text), err
}

func (c Client) StickerEmbedding(ctx context.Context, spec, text string, dimensions int) ([]float32, error) {
	var vector []float32
	if spec == "" || strings.HasPrefix(spec, "chat/") {
		reply, err := c.Chat(ctx, strings.TrimPrefix(spec, "chat/"), []Message{
			{Role: "system", Content: fmt.Sprintf("Represent the meaning of a sticker search text as exactly %d numbers between -1 and 1. Similar moods, emotions or meanings should have similar vectors. Return only the JSON array.", dimensions)},
			{Role: "user", Content: text},
		})
		if err != nil {
			return nil, err
		}
		start, end := strings.IndexByte(reply.Text, '['), strings.LastIndexByte(reply.Text, ']')
		if start < 0 || end <= start || json.Unmarshal([]byte(reply.Text[start:end+1]), &vector) != nil {
			return nil, errors.New("model returned invalid sticker embedding JSON")
		}
	} else {
		cfg, model, err := c.resolve(spec)
		if err != nil {
			return nil, err
		}
		data, err := c.request(ctx, cfg, "embeddings", map[string]any{"model": model, "input": text, "dimensions": dimensions})
		if err != nil {
			return nil, err
		}
		var reply struct {
			Data []struct{ Embedding []float32 }
		}
		if json.Unmarshal(data, &reply) != nil || len(reply.Data) != 1 {
			return nil, errors.New("invalid embeddings response")
		}
		vector = reply.Data[0].Embedding
	}
	if len(vector) != dimensions {
		return nil, fmt.Errorf("sticker embedding has %d dimensions, expected %d", len(vector), dimensions)
	}
	for _, n := range vector {
		if math.IsNaN(float64(n)) || math.IsInf(float64(n), 0) {
			return nil, errors.New("sticker embedding is not finite")
		}
	}
	return vector, nil
}
