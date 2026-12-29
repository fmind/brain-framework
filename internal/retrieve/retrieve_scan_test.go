package retrieve_test

import (
	"os"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
	"github.com/fmind/brain-framework/v45/internal/state"
)

func TestRetrieveScanFallbackSectionsLinksFromAndCheckAudit(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	store, cfg := setupTestBrain(t)

	// Add a long note with headings, tasks, citations, and links.
	longText := strings.Repeat("Shared context sentence with architectural decision words. ", 10)
	note := "---\ntype: concept\nstatus: stable\nupdated: 2020-01-01\nstale_after: 30d\n---\n\n# Long\n\n## Alpha {#sec-alpha}\n\n" + longText + "\n\nRefers to [ticket](issues:1) and cites issues:1.\n\n- [ ] Check alpha\n\n## Beta {#sec-beta}\n\nSecond section.\n"
	if err := os.WriteFile(store.Abs("concepts/long.md"), []byte(note), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := records.BuildNotes(ctx, store, cfg, "41.0.0", false, nil); err != nil {
		t.Fatal(err)
	}
	// Remove SQLite cache so query, read, and status exercise pure streaming scan fallback!
	_ = os.Remove(store.Abs(".bf/cache/index.sqlite3"))

	res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{
		Query:     "architectural decision",
		Scopes:    []string{"concepts/long.md"},
		LinksFrom: "",
		Limit:     10,
	})
	if err != nil || res.Engine != "scan" || res.Total != 1 || res.Items[0].Anchor != "sec-alpha" {
		t.Fatalf("scan note section attribution: %+v err=%v", res, err)
	}

	// Scan fallback with --links-from and --links-to.
	lf, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{LinksFrom: "concepts/long.md"})
	if err != nil || lf.Engine != "scan" || lf.Total != 1 || lf.Items[0].Ref != "issues:1" {
		t.Fatalf("scan links-from: %+v err=%v", lf, err)
	}
	lt, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{LinksTo: "issues:1"})
	if err != nil || lt.Engine != "scan" || lt.Total < 1 {
		t.Fatalf("scan links-to: %+v err=%v", lt, err)
	}

	// View-restricted status and review without index.
	pubView := cfg.Views["public"]
	stView, err := health.Status(ctx, store, cfg, health.StatusOptions{View: &pubView})
	if err != nil || stView.View != "public" {
		t.Fatalf("status view scan: %+v err=%v", stView, err)
	}
	// Seed actions/io dir and corrupt log tail for check audit paths.
	_ = os.MkdirAll(store.Abs("actions/job/inputs"), 0o700)
	_ = os.MkdirAll(store.Abs("logs"), 0o700)
	_ = os.WriteFile(store.Abs("logs/sync.jsonl"), []byte("{corrupt"), 0o600)
	chk, err := health.Check(ctx, store, cfg, health.CheckOptions{Citations: true})
	if err != nil || chk.WarningCount == 0 {
		t.Fatalf("check audit tail warning: %+v err=%v", chk, err)
	}

	// Read memory record meta/outline/default with missing SQLite index.
	if env, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{Projection: retrieve.ProjMeta}, "issues:1"); err != nil || env.TargetKind != "memory" {
		t.Fatalf("read memory meta scan: %+v err=%v", env, err)
	}
	if env, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{Projection: retrieve.ProjOutline}, "issues:1"); err != nil || env.Kind != "outline" {
		t.Fatalf("read memory outline scan: %+v err=%v", env, err)
	}
	if env, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{}, "issues:1"); err != nil || env.Kind != "memory" {
		t.Fatalf("read memory default scan: %+v err=%v", env, err)
	}

	// Log error fallback + deferred overdue status.
	_, _ = state.UpdateLoopState(store, "sync", nil, func(st *state.LoopState) {
		st.Status = "failed"
		st.Error = ""
	})
	_ = state.AppendLoopRecord(store, "sync", state.LogEntry{Message: "bad", ExitCode: new(2), Stderr: "fatal crash"}, nil)
	if st, err := health.Status(ctx, store, cfg, health.StatusOptions{Loops: true, Now: time.Now().UTC()}); err != nil || len(st.Attention) == 0 {
		t.Fatalf("status attention log fallback: %+v err=%v", st, err)
	}
	// ReadLogs merged with --since ISO timestamp and --errors.
	if lg, err := state.ReadLogs(store, cfg.Name, state.LogsOptions{Since: "2020-01-01", ErrorsOnly: true}); err != nil || lg.Total == nil || *lg.Total == 0 {
		t.Fatalf("logs iso since errors: %+v err=%v", lg, err)
	}
}
