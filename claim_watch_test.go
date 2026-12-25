package bf_test

import (
	"bytes"
	"context"
	"os"
	"os/exec"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/fmind/go-claims"
)

var modWatch = claims.Module{
	Slug:        "watch",
	Title:       "Watch & Events",
	Description: "Event bus emission, dedupe, default hiding of notes.built, and clean SIGTERM shutdown of headless bf watch.",
}

func TestClaimWatchEventsAndCleanShutdown(t *testing.T) {
	t.Parallel()
	modWatch.Test(t, claims.Spec{
		ID:          "WATCH-EVENTS-SIGTERM",
		Title:       "bf emit deduplicates events, hides notes.built by default, and bf watch exits 143 on SIGTERM",
		Description: "bf emit persists monotonic deduplicated events, bf events hides notes.built unless requested, and headless bf watch emits JSONL telemetry and exits cleanly on SIGTERM.",
		Tags:        []string{"watch", "events"},
	}, func(c *claims.C) {
		dir := newClaimBrain(c)

		c.Step("Emit duplicate event and confirm dedupe plus internal event hiding", func() {
			e1 := mustJSON(c, runBF(c, "", "", nil, "emit", "item.added", "--brain", dir, "--source", "feed", "--data", `{"id":"x1"}`, "--json").stdout)
			e2 := mustJSON(c, runBF(c, "", "", nil, "emit", "item.added", "--brain", dir, "--source", "feed", "--data", `{"id":"x1"}`, "--json").stdout)
			d1, _ := e1["deduped"].(bool)
			d2, _ := e2["deduped"].(bool)
			if d1 || !d2 {
				c.Fatalf("dedupe mismatch: e1=%+v e2=%+v", e1, e2)
			}
			evDefault := mustJSON(c, runBF(c, "", "", nil, "events", "--brain", dir, "--json").stdout)
			if evDefault["total"] != float64(1) {
				c.Fatalf("expected 1 visible event, got %+v", evDefault)
			}
		})

		c.Step("Start headless bf watch --jsonl and stop via SIGTERM", func() {
			bin := bfBinary(c)
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, bin, "watch", "--brain", dir, "--jsonl")
			cmd.Env = []string{"TZ=UTC", "PATH=" + os.Getenv("PATH"), "HOME=" + c.TempDir()}
			var out syncBuffer
			cmd.Stdout = &out
			if err := cmd.Start(); err != nil {
				c.Fatalf("start watch: %v", err)
			}
			deadline := time.Now().Add(4 * time.Second)
			for time.Now().Before(deadline) && !strings.Contains(out.String(), `"brain":"specbrain"`) {
				time.Sleep(50 * time.Millisecond)
			}
			if !strings.Contains(out.String(), `"brain":"specbrain"`) {
				_ = cmd.Process.Kill()
				_ = cmd.Wait()
				c.Fatalf("watch emitted no snapshot: %q", out.String())
			}
			_ = cmd.Process.Signal(syscall.SIGTERM)
			_ = cmd.Wait()
			if cmd.ProcessState.ExitCode() != 143 {
				c.Fatalf("watch SIGTERM exit = %d, want 143", cmd.ProcessState.ExitCode())
			}
		})
	})
}

type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}
