package skills

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
)

func TestInstallPinsAndPersistsMarkdownOnly(t *testing.T) {
	commit, tree := strings.Repeat("a", 40), strings.Repeat("b", 40)
	var rawPath string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			t.Error("skill fetch must not send credentials")
		}
		switch r.URL.Path {
		case "/repos/example/reach/commits":
			fmt.Fprintf(w, `[{"sha":%q,"commit":{"tree":{"sha":%q}}}]`, commit, tree)
		case "/repos/example/reach/git/trees/" + tree:
			fmt.Fprint(w, `{"tree":[{"path":"install.sh","type":"blob","mode":"100755","size":12},{"path":"nested/SKILL.md","type":"blob","mode":"100644","size":13}]}`)
		case "/example/reach/" + commit + "/nested/SKILL.md":
			rawPath = r.URL.Path
			fmt.Fprint(w, "# Reference\n")
		default:
			t.Errorf("unexpected path %s", r.URL.Path)
			w.WriteHeader(404)
		}
	}))
	defer srv.Close()
	file := filepath.Join(t.TempDir(), "skills.json")
	r, err := Open(file)
	if err != nil {
		t.Fatal(err)
	}
	r.github, r.raw = srv.URL, srv.URL
	if _, err := r.Install(context.Background(), "https://github.com/example/reach"); err != nil {
		t.Fatal(err)
	}
	loaded, err := Open(file)
	if err != nil {
		t.Fatal(err)
	}
	docs := loaded.Documents()
	if len(docs) != 1 || docs[0].Commit != commit || docs[0].Markdown != "# Reference\n" || !strings.Contains(rawPath, commit) {
		t.Fatalf("unexpected persisted documents: %+v", docs)
	}
	if err := loaded.Remove("Example/Reach"); err != nil {
		t.Fatal(err)
	}
	loaded, err = Open(file)
	if err != nil || len(loaded.Documents()) != 0 {
		t.Fatalf("remove did not persist: %v", err)
	}
}

func TestRepositoryRejectsNonRepositoryURLs(t *testing.T) {
	for _, input := range []string{"http://github.com/a/b", "https://github.com.example/a/b", "https://github.com:443/a/b", "https://user@github.com/a/b", "https://github.com/a/b?x=1", "https://github.com/a/b/blob/main/SKILL.md", "https://github.com/a/.."} {
		if _, err := repository(input); err == nil {
			t.Errorf("accepted %q", input)
		}
	}
}
