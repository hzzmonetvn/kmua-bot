// Package skills stores Markdown references, never executable plugins.
package skills

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

const documentLimit = 32 << 10
const libraryLimit = 64 << 10

var repoName = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,100}$`)
var gitSHA = regexp.MustCompile(`^[a-f0-9]{40}$`)

type Document struct {
	Repository string `json:"repository"`
	Commit     string `json:"commit"`
	Path       string `json:"path"`
	Markdown   string `json:"markdown"`
}

type Registry struct {
	file        string
	github, raw string
	client      *http.Client
	mu          sync.RWMutex
	docs        map[string]Document
}

func Open(file string) (*Registry, error) {
	r := &Registry{
		file: file, github: "https://api.github.com", raw: "https://raw.githubusercontent.com",
		client: &http.Client{Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
		docs:   map[string]Document{},
	}
	f, err := os.Open(file)
	if errors.Is(err, os.ErrNotExist) {
		return r, nil
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, 8*libraryLimit+1))
	if err != nil {
		return nil, err
	}
	if len(data) > 8*libraryLimit || json.Unmarshal(data, &r.docs) != nil || r.docs == nil || !validLibrary(r.docs) {
		return nil, errors.New("kho skill không hợp lệ hoặc vượt giới hạn")
	}
	return r, nil
}

func validLibrary(docs map[string]Document) bool {
	if len(docs) > 8 {
		return false
	}
	total := 0
	for key, d := range docs {
		if !validRepo(d.Repository) || key != strings.ToLower(d.Repository) || !gitSHA.MatchString(d.Commit) || !validPath(d.Path) || !validMarkdown(d.Markdown) {
			return false
		}
		total += len(d.Markdown)
	}
	return total <= libraryLimit
}

func validMarkdown(s string) bool {
	return len(s) <= documentLimit && strings.TrimSpace(s) != "" && utf8.ValidString(s) && !strings.ContainsRune(s, 0)
}

func validPath(p string) bool {
	return len(p) <= 1024 && p == path.Clean(p) && !strings.HasPrefix(p, "/") && !strings.HasPrefix(p, "../") && !strings.ContainsAny(p, "\\\x00\r\n") && path.Base(p) == "SKILL.md"
}

func validRepo(p string) bool {
	a, b, ok := strings.Cut(p, "/")
	return ok && repoName.MatchString(a) && repoName.MatchString(b) && a != "." && a != ".." && b != "." && b != ".."
}

func repository(source string) (string, error) {
	u, err := url.Parse(source)
	if err != nil || u.Scheme != "https" || !strings.EqualFold(u.Host, "github.com") || u.User != nil || u.RawPath != "" || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" {
		return "", errors.New("chỉ nhận URL repo công khai dạng https://github.com/owner/repo")
	}
	name := strings.TrimSuffix(strings.TrimSuffix(strings.TrimPrefix(u.Path, "/"), "/"), ".git")
	if !validRepo(name) {
		return "", errors.New("đường dẫn repo GitHub không hợp lệ")
	}
	return name, nil
}

func (r *Registry) get(ctx context.Context, endpoint string, limit int64) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, errors.New("không tạo được yêu cầu GitHub")
	}
	resp, err := r.client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("không tải được từ GitHub: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("GitHub trả HTTP %d", resp.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, errors.New("dữ liệu GitHub vượt giới hạn tải")
	}
	return data, nil
}

func (r *Registry) Install(ctx context.Context, source string) (Document, error) {
	name, err := repository(source)
	if err != nil {
		return Document{}, err
	}
	data, err := r.get(ctx, r.github+"/repos/"+name+"/commits?per_page=1", 1<<20)
	if err != nil {
		return Document{}, err
	}
	var commits []struct {
		SHA    string `json:"sha"`
		Commit struct {
			Tree struct {
				SHA string `json:"sha"`
			} `json:"tree"`
		} `json:"commit"`
	}
	if json.Unmarshal(data, &commits) != nil || len(commits) != 1 || !gitSHA.MatchString(commits[0].SHA) || !gitSHA.MatchString(commits[0].Commit.Tree.SHA) {
		return Document{}, errors.New("không xác định được commit mặc định của repo")
	}
	d := Document{Repository: name, Commit: commits[0].SHA}
	data, err = r.get(ctx, r.github+"/repos/"+name+"/git/trees/"+commits[0].Commit.Tree.SHA+"?recursive=1", 8<<20)
	if err != nil {
		return Document{}, err
	}
	var tree struct {
		Truncated bool `json:"truncated"`
		Entries   []struct {
			Path, Type, Mode string
			Size             int64
		} `json:"tree"`
	}
	if json.Unmarshal(data, &tree) != nil || tree.Truncated {
		return Document{}, errors.New("không đọc được đầy đủ cây tệp GitHub")
	}
	candidates := 0
	for _, entry := range tree.Entries {
		if entry.Type != "blob" || (entry.Mode != "100644" && entry.Mode != "100755") || !validPath(entry.Path) || entry.Size < 1 || entry.Size > documentLimit {
			continue
		}
		candidates++
		d.Path = entry.Path
		if entry.Path == "SKILL.md" {
			break
		}
	}
	if candidates > 1 && d.Path != "SKILL.md" {
		return Document{}, errors.New("repo có nhiều SKILL.md; cần một SKILL.md ở gốc để chọn rõ ràng")
	}
	if d.Path == "" {
		return Document{}, errors.New("không tìm thấy tệp SKILL.md hợp lệ, tối đa 32 KiB")
	}
	escaped := (&url.URL{Path: d.Path}).EscapedPath()
	data, err = r.get(ctx, r.raw+"/"+name+"/"+d.Commit+"/"+escaped, documentLimit)
	if err != nil {
		return Document{}, err
	}
	d.Markdown = string(bytes.TrimPrefix(data, []byte{0xef, 0xbb, 0xbf}))
	if !validMarkdown(d.Markdown) {
		return Document{}, errors.New("SKILL.md phải là văn bản UTF-8 không rỗng")
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return Document{}, err
	}
	next := make(map[string]Document, len(r.docs)+1)
	for k, v := range r.docs {
		next[k] = v
	}
	next[strings.ToLower(name)] = d
	if !validLibrary(next) {
		return Document{}, errors.New("kho skill đầy: tối đa 8 skill và 64 KiB tổng nội dung")
	}
	if err := r.save(next); err != nil {
		return Document{}, errors.New("không lưu được skill trên bot")
	}
	return d, nil
}

func (r *Registry) Remove(name string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	name = strings.ToLower(name)
	if _, ok := r.docs[name]; !ok {
		return errors.New("không tìm thấy skill đã lưu")
	}
	next := make(map[string]Document, len(r.docs)-1)
	for k, v := range r.docs {
		if k != name {
			next[k] = v
		}
	}
	if err := r.save(next); err != nil {
		return errors.New("không lưu được thay đổi kho skill")
	}
	return nil
}

func (r *Registry) save(next map[string]Document) error {
	dir := filepath.Dir(r.file)
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	f, err := os.CreateTemp(dir, ".skills-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	err = json.NewEncoder(f).Encode(next)
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	if err := os.Rename(f.Name(), r.file); err != nil {
		return err
	}
	r.docs = next
	return nil
}

func (r *Registry) Documents() []Document {
	r.mu.RLock()
	defer r.mu.RUnlock()
	docs := make([]Document, 0, len(r.docs))
	for _, d := range r.docs {
		docs = append(docs, d)
	}
	sort.Slice(docs, func(i, j int) bool { return docs[i].Repository < docs[j].Repository })
	return docs
}
