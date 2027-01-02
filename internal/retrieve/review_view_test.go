package retrieve

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/fmind/brain-framework/internal/config"
	"github.com/fmind/brain-framework/internal/fsx"
)

func TestReviewEdgeAllowed(t *testing.T) {
	t.Parallel()
	cfg, err := config.ParseBytes([]byte(`
version: "0.45"
name: edgeview
views:
  pub:
    notes: [concepts/pub.md]
    sources: [public]
`))
	if err != nil {
		t.Fatal(err)
	}
	view := cfg.Views["pub"]
	cases := []struct {
		name string
		view *config.ViewSpec
		kind string
		to   string
		want bool
	}{
		{"nil view allows record", nil, "record", "secret:1", true},
		{"allowed note", &view, "note", "concepts/pub.md", true},
		{"hidden note", &view, "note", "concepts/secret.md", false},
		{"allowed record", &view, "record", "public:1", true},
		{"out-of-view record", &view, "record", "secret:1", false},
		{"record without colon", &view, "record", "public", false},
		{"allowed memory", &view, "memory", "public:1", true},
		{"out-of-view memory", &view, "memory", "secret:1", false},
		{"memory without colon", &view, "memory", "secret", false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			if got := reviewEdgeAllowed(tc.view, tc.kind, tc.to); got != tc.want {
				t.Fatalf("reviewEdgeAllowed(%v, %q, %q) = %v, want %v", tc.view != nil, tc.kind, tc.to, got, tc.want)
			}
		})
	}
}

func TestReviewJSONLIgnoresForgedOutOfViewMemoryRow(t *testing.T) {
	t.Parallel()
	dir := filepath.Join(t.TempDir(), "brain")
	for _, sub := range []string{"memories", ".bf/cache"} {
		if err := os.MkdirAll(filepath.Join(dir, sub), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	bfYAML := `version: "0.45"
name: forged
timezone: UTC
sources:
  public:
    description: Allowed source
  secret:
    description: Hidden source
views:
  pub:
    notes: [concepts/pub.md]
    sources: [public]
loops: {}
`
	if err := os.WriteFile(filepath.Join(dir, "bf.yaml"), []byte(bfYAML), 0o600); err != nil {
		t.Fatal(err)
	}
	notesJSONL := `{"id":"pub","ref":"concepts/pub.md","source":"concepts","kind":"note","title":"Pub","status":"stable","updated":"2026-01-01","links":[{"to":"secret:1","kind":"record","meta":{"rel":"cites"}},{"to":"public:2","kind":"record","meta":{"rel":"cites"}}]}` + "\n"
	if err := os.WriteFile(filepath.Join(dir, "memories/_notes.jsonl"), []byte(notesJSONL), 0o600); err != nil {
		t.Fatal(err)
	}
	// Plant a forged secret:1 row inside allowed memories/public.jsonl plus a valid public:2 row.
	publicJSONL := `{"id":"1","ref":"secret:1","source":"secret","kind":"memory","title":"Forged","created":"2026-06-05T00:00:00Z","links":[{"to":"concepts/pub.md","kind":"note","meta":{"rel":"cites"}}]}` + "\n" +
		`{"id":"2","ref":"public:2","source":"public","kind":"memory","title":"Legit","created":"2026-06-04T00:00:00Z"}` + "\n" +
		`{"id":"3","ref":"secret:3","source":"public","kind":"memory","title":"BadPrefix","created":"2026-06-06T00:00:00Z","links":[{"to":"concepts/pub.md","kind":"note","meta":{"rel":"cites"}}]}` + "\n"
	if err := os.WriteFile(filepath.Join(dir, "memories/public.jsonl"), []byte(publicJSONL), 0o600); err != nil {
		t.Fatal(err)
	}
	store, err := fsx.OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = store.Close() }()
	cfg, err := config.Load(store)
	if err != nil {
		t.Fatal(err)
	}
	view := cfg.Views["pub"]
	res, err := Review(t.Context(), store, cfg, ReviewOptions{
		View: &view,
		Now:  time.Date(2026, 6, 10, 0, 0, 0, 0, time.UTC),
	})
	if err != nil {
		t.Fatalf("Review: %v", err)
	}
	if len(res.Stale) != 1 || res.Stale[0].Ref != "concepts/pub.md" {
		t.Fatalf("expected concepts/pub.md stale via public:2 only, got %+v", res.Stale)
	}
	for _, ref := range res.Stale[0].Newer {
		if ref == "secret:1" || ref == "secret:3" {
			t.Fatalf("forged out-of-view record leaked in stale[].newer: %+v", res.Stale[0].Newer)
		}
	}
	if len(res.Stale[0].Newer) != 1 || res.Stale[0].Newer[0] != "public:2" {
		t.Fatalf("stale[].newer = %v, want [public:2]", res.Stale[0].Newer)
	}
}
