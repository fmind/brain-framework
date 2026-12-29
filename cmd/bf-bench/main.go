// Command bf-bench benchmarks JSONL record ingestion, incremental note builds,
// validation, review, and FTS5 retrieval over synthetic disk-backed corpora.
package main

import (
	"context"
	"encoding/json/v2"
	"errors"
	"flag"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/health"
	"github.com/fmind/brain-framework/v45/internal/index"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/render"
	"github.com/fmind/brain-framework/v45/internal/retrieve"
	bfRuntime "github.com/fmind/brain-framework/v45/internal/runtime"
	"github.com/fmind/brain-framework/v45/internal/state"
)

const benchVersion = "bench"

type benchArgs struct {
	Records   int
	BodyChars int
	Notes     int
	Repeats   int
	Batch     int
	Dir       string
}

type timingStats struct {
	Min    float64 `json:"min"`
	Median float64 `json:"median"`
	Max    float64 `json:"max"`
}

type benchOp struct {
	name string
	prep func() error
	run  func() error
}

type benchOutput struct {
	Corpus             map[string]int         `json:"corpus"`
	Seconds            map[string]timingStats `json:"seconds"`
	PeakRSSKiB         int64                  `json:"peak_rss_kib"`
	NotesJSONLBytes    int64                  `json:"notes_jsonl_bytes"`
	MemoriesJSONLBytes int64                  `json:"memories_jsonl_bytes"`
	IndexSQLiteBytes   int64                  `json:"index_sqlite_bytes"`
}

func defaultBenchDir() string {
	if xdg := strings.TrimSpace(os.Getenv("XDG_CACHE_HOME")); filepath.IsAbs(xdg) {
		return filepath.Join(xdg, "bf-benchmark")
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return filepath.Join(".", ".cache", "bf-benchmark")
	}
	return filepath.Join(home, ".cache", "bf-benchmark")
}

func parseArgs(argv []string) (benchArgs, error) {
	a := benchArgs{}
	fs := flag.NewFlagSet("bf-bench", flag.ContinueOnError)
	fs.IntVar(&a.Records, "records", 2000, "number of synthetic records")
	fs.IntVar(&a.BodyChars, "body-chars", 1024, "body character length")
	fs.IntVar(&a.Notes, "notes", 100, "number of synthetic notes")
	fs.IntVar(&a.Repeats, "repeats", 3, "timed repeats per operation")
	fs.IntVar(&a.Batch, "batch", 100, "records added/updated/removed per write sample")
	fs.StringVar(&a.Dir, "dir", defaultBenchDir(), "parent directory for the temporary disk brain")
	if err := fs.Parse(argv); err != nil {
		return a, err
	}
	if a.Records < 1 || a.Records >= model.MaxFiles ||
		a.BodyChars < 64 || a.BodyChars > 4096 ||
		a.Notes < 1 || a.Notes > 1000 ||
		a.Repeats < 1 || a.Repeats > 20 ||
		a.Batch < 1 || a.Batch > 10000 {
		return a, fmt.Errorf("limits: records 1-%d, body-chars 64-4096, notes 1-1000, repeats 1-20, batch 1-10000", model.MaxFiles-1)
	}
	a.Batch = min(a.Batch, a.Records)
	return a, nil
}

type benchRecordItem struct {
	ID      string `json:"id"`
	Title   string `json:"title"`
	Text    string `json:"text"`
	Created string `json:"created"`
	Updated string `json:"updated"`
}

func makeRecordItem(n, total int, background string) benchRecordItem {
	text := background + "\nRetain evidence."
	if n == total-1 {
		text += "\nRare tail marker."
	}
	return benchRecordItem{
		ID:      strconv.Itoa(n),
		Title:   fmt.Sprintf("Decision %d", n),
		Text:    text,
		Created: fmt.Sprintf("2026-%02d-01T00:00:00Z", n%12+1),
		Updated: "2026-09-01T00:00:00Z",
	}
}

func seedBatches(ctx context.Context, store *fsx.Store, cfg *config.Config, sig, source string, items []benchRecordItem) error {
	var batch []benchRecordItem
	batchBytes := 2
	flush := func() error {
		if len(batch) == 0 {
			return nil
		}
		raw, err := json.Marshal(batch)
		if err != nil {
			return err
		}
		_, err = records.Ingest(ctx, store, cfg, raw, records.IngestOptions{Source: source, Mode: "upsert", BuildSig: sig})
		batch = batch[:0]
		batchBytes = 2
		return err
	}
	for _, item := range items {
		encoded, err := json.Marshal(item)
		if err != nil {
			return err
		}
		itemLen := len(encoded) + 2
		if len(batch) > 0 && batchBytes+itemLen > model.MaxBatch-65536 {
			if err := flush(); err != nil {
				return err
			}
		}
		batch = append(batch, item)
		batchBytes += itemLen
	}
	return flush()
}

func seedCorpus(ctx context.Context, store *fsx.Store, a benchArgs) (*config.Config, string, []benchRecordItem, string, error) {
	bfYAML := fmt.Sprintf("version: %d\nname: benchmark\ntimezone: UTC\n", model.FormatVersion)
	if _, err := fsx.WriteAtomic(store.Root(), "bf.yaml", []byte(bfYAML), fsx.FileModePrivate, true); err != nil {
		return nil, "", nil, "", err
	}
	cfg, err := config.Load(store)
	if err != nil {
		return nil, "", nil, "", err
	}
	sig := records.BuildSignature(store, cfg, benchVersion)
	bg := strings.Repeat("Routine project background. ", a.BodyChars)[:a.BodyChars]
	items := make([]benchRecordItem, a.Records)
	for n := range a.Records {
		items[n] = makeRecordItem(n, a.Records, bg)
	}
	if err := seedBatches(ctx, store, cfg, sig, "benchmark", items); err != nil {
		return nil, "", nil, "", err
	}
	for n := range a.Notes {
		note := fmt.Sprintf("---\ntype: concept\nstatus: stable\nupdated: 2026-09-10\ntags: [bench]\n---\n# Concept %d\n\n## Details {#details idx=%d}\n\n%s\n\nEvidence: [Decision](benchmark:%d).\n", n, n, bg, n%a.Records)
		if _, err := fsx.WriteAtomic(store.Root(), fmt.Sprintf("concepts/%d.md", n), []byte(note), fsx.FileModeDefault, false); err != nil {
			return nil, "", nil, "", err
		}
	}
	return cfg, sig, items, bg, nil
}

func cloneWithText(base []benchRecordItem, text string) ([]byte, error) {
	out := make([]benchRecordItem, len(base))
	for i, rec := range base {
		rec.Text = text
		out[i] = rec
	}
	return json.Marshal(out)
}

func checkOp(name string, ok bool, err error) error {
	if err != nil {
		return fmt.Errorf("%s: %w", name, err)
	}
	if !ok {
		return fmt.Errorf("%s: returned ok=false", name)
	}
	return nil
}

func buildOperations(ctx context.Context, store *fsx.Store, cfg *config.Config, sig string, a benchArgs, items []benchRecordItem, bg string, loopStore *fsx.Store, loopCfg *config.Config, tickRunner *bfRuntime.WatchTickRunner, tickNow time.Time) ([]benchOp, error) {
	baseBatch := items[:a.Batch]
	basePayload, err := json.Marshal(baseBatch)
	if err != nil {
		return nil, err
	}
	editedPayload, err := cloneWithText(baseBatch, bg+"\nRevised decision.")
	if err != nil {
		return nil, err
	}
	firstPayload, err := json.Marshal([]benchRecordItem{items[0]})
	if err != nil {
		return nil, err
	}

	churn := map[string]int{"add": 0, "update": 0, "remove": 0}
	var activeSource string
	var corpusPayload []byte
	var toggle int

	prepWrite := func(kind string) func() error {
		return func() error {
			churn[kind]++
			activeSource = fmt.Sprintf("churn-%s-%d", kind, churn[kind])
			if kind == "add" {
				return nil
			}
			_, err := records.Ingest(ctx, store, cfg, basePayload, records.IngestOptions{Source: activeSource, Mode: "upsert", BuildSig: sig})
			return err
		}
	}
	runWrite := func(kind string) func() error {
		return func() error {
			switch kind {
			case "add":
				_, err := records.Ingest(ctx, store, cfg, basePayload, records.IngestOptions{Source: activeSource, Mode: "upsert", BuildSig: sig})
				return err
			case "update":
				_, err := records.Ingest(ctx, store, cfg, editedPayload, records.IngestOptions{Source: activeSource, Mode: "upsert", BuildSig: sig})
				return err
			default:
				_, err := records.Ingest(ctx, store, cfg, []byte("[]"), records.IngestOptions{Source: activeSource, Mode: "snapshot", AllowRemoval: true, BuildSig: sig})
				return err
			}
		}
	}
	lastRef := fmt.Sprintf("benchmark:%d", a.Records-1)

	return []benchOp{
		{
			name: "build_full",
			prep: func() error {
				err := fsx.DeleteRegular(store.Root(), model.NotesFile)
				if errors.Is(err, os.ErrNotExist) {
					return nil
				}
				return err
			},
			run: func() error {
				res, err := records.BuildNotes(ctx, store, cfg, benchVersion, false, nil)
				return checkOp("build_full", res.OK, err)
			},
		},
		{
			name: "build_incremental",
			run: func() error {
				res, err := records.BuildNotes(ctx, store, cfg, benchVersion, false, nil)
				return checkOp("build_incremental", res.OK, err)
			},
		},
		{
			name: "validate",
			run: func() error {
				res, err := health.Check(ctx, store, cfg, health.CheckOptions{})
				return checkOp("validate", res.OK, err)
			},
		},
		{
			name: "review",
			run: func() error {
				res, err := retrieve.Review(ctx, store, cfg, retrieve.ReviewOptions{})
				return checkOp("review", res.OK, err)
			},
		},
		{
			name: "query_fts_scoped",
			run: func() error {
				res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "Retain evidence", Scopes: []string{"benchmark"}, Limit: 20})
				return checkOp("query_fts_scoped", res.OK, err)
			},
		},
		{
			name: "query_fts_unscoped",
			run: func() error {
				res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Query: "Rare tail marker", Limit: 20})
				return checkOp("query_fts_unscoped", res.OK, err)
			},
		},
		{
			name: "query_structured",
			run: func() error {
				res, err := retrieve.Query(ctx, store, cfg, retrieve.QueryOptions{Kind: "memory", Scopes: []string{"benchmark"}, Limit: 20})
				return checkOp("query_structured", res.OK, err)
			},
		},
		{
			name: "read_indexed",
			run: func() error {
				res, err := retrieve.ReadOne(ctx, store, cfg, retrieve.ReadOptions{}, lastRef)
				return checkOp("read_indexed", res.OK, err)
			},
		},
		{
			name: "status_text",
			run: func() error {
				res, err := health.Status(ctx, store, cfg, health.StatusOptions{Loops: true})
				if err != nil {
					return err
				}
				_ = render.FormatStatus(res, render.ColorNone)
				return nil
			},
		},
		{
			name: "unchanged_record",
			run: func() error {
				res, err := records.Ingest(ctx, store, cfg, firstPayload, records.IngestOptions{Source: "benchmark", Mode: "upsert", BuildSig: sig})
				return checkOp("unchanged_record", res.OK, err)
			},
		},
		{
			name: "upsert_update_corpus",
			prep: func() error {
				toggle++
				var cerr error
				corpusPayload, cerr = cloneWithText(baseBatch, fmt.Sprintf("%s\nRevised pass %d.", bg, toggle))
				return cerr
			},
			run: func() error {
				res, err := records.Ingest(ctx, store, cfg, corpusPayload, records.IngestOptions{Source: "benchmark", Mode: "upsert", BuildSig: sig})
				return checkOp("upsert_update_corpus", res.OK, err)
			},
		},
		{name: "upsert_add", prep: prepWrite("add"), run: runWrite("add")},
		{name: "upsert_update", prep: prepWrite("update"), run: runWrite("update")},
		{name: "snapshot_remove", prep: prepWrite("remove"), run: runWrite("remove")},
		{
			name: "watch_tick_100_loops",
			run: func() error {
				tickRunner.Tick(ctx, tickNow)
				return nil
			},
		},
		{
			name: "logs_tail_100_loops",
			run: func() error {
				res, err := state.ReadLogs(loopStore, loopCfg.Name, state.LogsOptions{Limit: 20, Now: tickNow})
				return checkOp("logs_tail_100_loops", res.OK, err)
			},
		},
	}, nil
}

func seedLoopBench(ctx context.Context, root string, now time.Time) (*fsx.Store, *config.Config, *bfRuntime.WatchTickRunner, error) {
	if _, err := records.InitBrain(ctx, root, "loopbench", "Synthetic 100-loop benchmark brain.", benchVersion); err != nil {
		return nil, nil, nil, err
	}
	var yamlBuf strings.Builder
	fmt.Fprintf(&yamlBuf, "version: %d\nname: loopbench\ntimezone: UTC\nloops:\n", model.FormatVersion)
	for i := range 100 {
		name := fmt.Sprintf("loop-%03d", i)
		fmt.Fprintf(&yamlBuf, "  %s:\n    enabled: true\n    run: [\"/bin/sh\", \"-c\", \"exit 0\"]\n", name)
		if i%2 == 0 {
			yamlBuf.WriteString("    when: 24h\n")
		} else {
			yamlBuf.WriteString("    when:\n      event: bench.never\n")
		}
	}
	store, err := fsx.OpenStore(root)
	if err != nil {
		return nil, nil, nil, err
	}
	if _, err := fsx.WriteAtomic(store.Root(), "bf.yaml", []byte(yamlBuf.String()), fsx.FileModePrivate, true); err != nil {
		_ = store.Close()
		return nil, nil, nil, err
	}
	cfg, err := config.Load(store)
	if err != nil {
		_ = store.Close()
		return nil, nil, nil, err
	}
	nowISO := now.UTC().Format(time.RFC3339)
	for i := range 100 {
		name := fmt.Sprintf("loop-%03d", i)
		st := state.DefaultLoopState(name, 0)
		st.Status = "ok"
		st.LastEnd = nowISO
		st.LastScheduleEnd = nowISO
		st.LastSuccess = nowISO
		st.ScheduleLast = map[string]string{"24h": nowISO}
		if err := state.SaveLoopState(store, st, nil, false); err != nil {
			_ = store.Close()
			return nil, nil, nil, err
		}
		var logBuf strings.Builder
		for j := range 50 {
			ts := now.Add(-time.Duration(50-j) * time.Second).UTC().Format(time.RFC3339)
			fmt.Fprintf(&logBuf, `{"time":%q,"loop":%q,"run":"r-%d","severity":"INFO","exit_code":0,"duration_ms":5,"message":"tick"}`+"\n", ts, name, j)
		}
		if _, err := fsx.WriteAtomic(store.Root(), state.LogRel(name), []byte(logBuf.String()), fsx.FileModePrivate, true); err != nil {
			_ = store.Close()
			return nil, nil, nil, err
		}
	}
	return store, cfg, bfRuntime.NewWatchTickRunner(store, cfg, benchVersion), nil
}

func round4(v float64) float64 {
	return math.Round(v*10000) / 10000
}

func median(vals []float64) float64 {
	cp := slices.Clone(vals)
	slices.Sort(cp)
	mid := len(cp) / 2
	if len(cp)%2 == 1 {
		return cp[mid]
	}
	return (cp[mid-1] + cp[mid]) / 2
}

func measureOps(ops []benchOp, repeats int) (map[string]timingStats, error) {
	out := make(map[string]timingStats, len(ops))
	for _, op := range ops {
		if op.prep != nil {
			if err := op.prep(); err != nil {
				return nil, fmt.Errorf("%s warmup prep: %w", op.name, err)
			}
		}
		if err := op.run(); err != nil {
			return nil, fmt.Errorf("%s warmup: %w", op.name, err)
		}
		timings := make([]float64, 0, repeats)
		for range repeats {
			if op.prep != nil {
				if err := op.prep(); err != nil {
					return nil, fmt.Errorf("%s prep: %w", op.name, err)
				}
			}
			start := time.Now()
			if err := op.run(); err != nil {
				return nil, fmt.Errorf("%s run: %w", op.name, err)
			}
			timings = append(timings, time.Since(start).Seconds())
		}
		out[op.name] = timingStats{
			Min:    round4(slices.Min(timings)),
			Median: round4(median(timings)),
			Max:    round4(slices.Max(timings)),
		}
	}
	return out, nil
}

func peakRSSKiB() int64 {
	var ru syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &ru); err != nil {
		return 0
	}
	raw := ru.Maxrss
	if runtime.GOOS == "darwin" {
		return raw / 1024
	}
	return raw
}

func fileSize(path string) int64 {
	info, err := os.Stat(path)
	if err != nil {
		return 0
	}
	return info.Size()
}

func run(argv []string) error {
	args, err := parseArgs(argv)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(args.Dir, 0o700); err != nil {
		return err
	}
	tmp, err := os.MkdirTemp(args.Dir, "bf-benchmark-*")
	if err != nil {
		return err
	}
	defer func() { _ = os.RemoveAll(tmp) }()

	ctx := context.Background()
	root := filepath.Join(tmp, "brain")
	if _, err := records.InitBrain(ctx, root, "benchmark", "Synthetic benchmark brain.", benchVersion); err != nil {
		return err
	}
	store, err := fsx.OpenStore(root)
	if err != nil {
		return err
	}
	defer func() { _ = store.Close() }()

	cfg, sig, items, bg, err := seedCorpus(ctx, store, args)
	if err != nil {
		return err
	}
	tickNow := time.Now().UTC()
	loopStore, loopCfg, tickRunner, err := seedLoopBench(ctx, filepath.Join(tmp, "loops"), tickNow)
	if err != nil {
		return err
	}
	defer func() { _ = loopStore.Close() }()
	ops, err := buildOperations(ctx, store, cfg, sig, args, items, bg, loopStore, loopCfg, tickRunner, tickNow)
	if err != nil {
		return err
	}
	timings, err := measureOps(ops, args.Repeats)
	if err != nil {
		return err
	}
	res := benchOutput{
		Corpus: map[string]int{
			"records":    args.Records,
			"body_chars": args.BodyChars,
			"notes":      args.Notes,
			"repeats":    args.Repeats,
			"batch":      args.Batch,
		},
		Seconds:            timings,
		PeakRSSKiB:         peakRSSKiB(),
		NotesJSONLBytes:    fileSize(store.Abs(model.NotesFile)),
		MemoriesJSONLBytes: fileSize(store.Abs("memories/benchmark.jsonl")),
		IndexSQLiteBytes:   fileSize(store.Abs(index.CacheRel)),
	}
	enc, err := json.Marshal(res)
	if err != nil {
		return err
	}
	_, err = fmt.Println(string(enc))
	return err
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		_, _ = fmt.Fprintf(os.Stderr, "bf-bench: %v\n", err)
		os.Exit(1)
	}
}
