package telegram

import (
	"context"
	"log/slog"
	"math/rand/v2"
	"strings"
	"time"
)

type StickerIndex interface {
	Touch(context.Context, int64, string, string) (bool, error)
	Save(context.Context, int64, string, string, string, []float32) error
	Search(context.Context, int64, []float32) (string, error)
}

type StickerModel interface {
	DescribeSticker(context.Context, string, string, []byte) (string, error)
	StickerEmbedding(context.Context, string, string, int) ([]float32, error)
}

type StickerTransport interface {
	DownloadSticker(context.Context, string) ([]byte, error)
	SendSticker(context.Context, Message, string) error
}

type StickerMemory struct {
	index    StickerIndex
	model    StickerModel
	api      StickerTransport
	options  StickerOptions
	learning chan struct{}
}

type StickerOptions struct {
	DescriptionModel  string
	DescriptionPrompt string
	EmbeddingModel    string
	Dimensions        int
	SampleRate        float64
}

func NewStickerMemory(index StickerIndex, model StickerModel, api StickerTransport, opts StickerOptions) *StickerMemory {
	return &StickerMemory{index: index, model: model, api: api, options: opts, learning: make(chan struct{}, 2)}
}

func isGroup(m Message) bool {
	return m.BusinessID == "" && (m.Chat.Type == "group" || m.Chat.Type == "supergroup")
}

func (r *Runtime) learnSticker(ctx context.Context, m Message) {
	s := r.options.Stickers
	st := m.Sticker
	if s == nil || !isGroup(m) || st.ID == "" || st.UniqueID == "" || rand.Float64() >= s.options.SampleRate {
		return
	}
	select {
	case s.learning <- struct{}{}:
	default:
		return
	}
	r.workers.Add(1)
	go func() {
		defer r.workers.Done()
		defer func() { <-s.learning }()
		call, cancel := context.WithTimeout(ctx, 40*time.Second)
		defer cancel()
		if !r.allowedChat(call, m) {
			return
		}
		if err := s.learn(call, m.Chat.ID, *st); err != nil && call.Err() == nil {
			slog.Warn("sticker learning failed", "error", err)
		}
	}()
}

func (s *StickerMemory) learn(ctx context.Context, chat int64, st Sticker) error {
	found, err := s.index.Touch(ctx, chat, st.UniqueID, st.ID)
	if err != nil || found || st.Animated || st.Video {
		return err
	}
	image, err := s.api.DownloadSticker(ctx, st.ID)
	if err != nil {
		return err
	}
	description, err := s.model.DescribeSticker(ctx, s.options.DescriptionModel, s.options.DescriptionPrompt, image)
	description = strings.TrimSpace(description)
	if err != nil || description == "" {
		return err
	}
	description = clip(description, 4096)
	vector, err := s.model.StickerEmbedding(ctx, s.options.EmbeddingModel, description, s.options.Dimensions)
	if err != nil {
		return err
	}
	return s.index.Save(ctx, chat, st.UniqueID, st.ID, description, vector)
}

func (r *Runtime) sendMatchingSticker(ctx context.Context, m Message, query string) {
	s := r.options.Stickers
	if s == nil || !isGroup(m) {
		return
	}
	if query == "" {
		r.notice(ctx, m, "Dùng /sticker <mô tả cảm xúc>.")
		return
	}
	r.workers.Add(1)
	go func() {
		defer r.workers.Done()
		call, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		if !r.allowedChat(call, m) {
			return
		}
		vector, err := s.model.StickerEmbedding(call, s.options.EmbeddingModel, query, s.options.Dimensions)
		if err != nil {
			r.notice(call, m, "Không tạo được vector tìm sticker.")
			return
		}
		file, err := s.index.Search(call, m.Chat.ID, vector)
		if err != nil {
			r.notice(call, m, "Không đọc được kho sticker.")
			return
		}
		if file == "" {
			r.notice(call, m, "Nhóm này chưa có sticker phù hợp trong bộ nhớ.")
			return
		}
		if err := s.api.SendSticker(call, m, file); err != nil {
			r.notice(call, m, "Telegram từ chối sticker. Nếu dùng bot test, hãy gửi lại sticker cho bot đó học.")
		}
	}()
}
