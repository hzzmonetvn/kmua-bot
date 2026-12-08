package telegram

import (
	"context"
	"slices"
	"strings"
	"time"
)

// runSandbox keeps remote execution limited to configured owners. It does not
// expose the configured host, token, or key, and accepts only update text.
func (r *Runtime) runSandbox(ctx context.Context, m Message, command string) {
	if r.options.Run == nil || m.BusinessID != "" || !slices.Contains(r.options.Owners, m.From.ID) {
		if m.BusinessID == "" {
			r.notice(ctx, m, "Chỉ owner của bot mới được chạy lệnh trên sandbox.")
		}
		return
	}
	if command == "" {
		r.notice(ctx, m, "Dùng /run <lệnh shell>.")
		return
	}
	if strings.HasPrefix(command, "/") {
		r.notice(ctx, m, "Lệnh không hợp lệ.")
		return
	}
	r.workers.Add(1)
	go func() {
		defer r.workers.Done()
		call, cancel := context.WithTimeout(ctx, 3*time.Minute)
		defer cancel()
		out, err := r.options.Run(call, command)
		if call.Err() != nil {
			r.notice(ctx, m, "Lệnh bị dừng hoặc vượt thời gian.")
			return
		}
		if err != nil {
			r.notice(ctx, m, "Lỗi sandbox.\n"+err.Error()+"\n"+out)
			return
		}
		if strings.TrimSpace(out) == "" {
			out = "(không có output)"
		}
		for _, chunk := range splitReply("$ " + command + "\n\n" + out) {
			if _, err := r.api.Send(call, m, chunk, ""); err != nil {
				break
			}
		}
	}()
}
