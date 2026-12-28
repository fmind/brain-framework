package records

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"fmt"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v44/internal/config"
	"github.com/fmind/brain-framework/v44/internal/fsx"
	"github.com/fmind/brain-framework/v44/internal/index"
	"github.com/fmind/brain-framework/v44/internal/model"
)

const (
	maxChangedRefsEmit   = 512
	maxDeltaRecordsInMem = 512
)

// IngestOptions controls bf ingest execution.
type IngestOptions struct {
	Source       string
	Mode         string // "upsert" or "snapshot"
	SchemaName   string
	AllowRemoval bool
	DryRun       bool
	EmitEvent    func(kind, source string, data map[string]any) error //allow:dynamic-map emits schema-less ingest event payload
	BuildSig     string
}

// IngestResult summarizes a bf ingest run.
type IngestResult struct {
	OK           bool     `json:"ok"`
	Brain        string   `json:"brain"`
	Root         string   `json:"root"`
	Source       string   `json:"source"`
	Mode         string   `json:"mode"`
	Added        int      `json:"added"`
	Updated      int      `json:"updated"`
	Unchanged    int      `json:"unchanged"`
	Removed      int      `json:"removed"`
	Forgotten    int      `json:"forgotten"`
	Total        int      `json:"total"`
	Incomplete   bool     `json:"incomplete,omitzero"`
	Missed       int      `json:"missed,omitzero"`
	DryRun       bool     `json:"dry_run,omitzero"`
	IndexWarning string   `json:"index_warning,omitempty"`
	AddedRefs    []string `json:"added_refs,omitempty"`
	UpdatedRefs  []string `json:"updated_refs,omitempty"`
}

type recordHeader struct {
	ID  string `json:"id"`
	Ref string `json:"ref"`
}

// ForgottenIDs loads memories/<source>.forgotten (bare ID or source:id, ignoring # comments).
func ForgottenIDs(store *fsx.Store, source string) (map[string]bool, error) {
	rel := "memories/" + source + ".forgotten"
	raw, err := fsx.ReadRegular(store.Root(), rel, model.MaxNote, false)
	if err != nil {
		if fsx.IsNotExist(err) {
			return map[string]bool{}, nil
		}
		return nil, err
	}
	out := map[string]bool{}
	prefix := source + ":"
	for line := range strings.SplitSeq(string(raw), "\n") {
		s := strings.TrimSpace(line)
		if s == "" || strings.HasPrefix(s, "#") {
			continue
		}
		s = strings.TrimPrefix(s, prefix)
		if s != "" {
			out[s] = true
		}
	}
	return out, nil
}

// Ingest validates incoming records and updates memories/<source>.jsonl using
// either the pure-append fast path (gated on len(forgotten)==0) or a 2-pass
// streaming rewrite holding only the incoming batch (<= 16 MiB) in memory.
func Ingest(ctx context.Context, store *fsx.Store, cfg *config.Config, raw []byte, opts IngestOptions) (IngestResult, error) {
	if err := validateIngestOpts(opts); err != nil {
		return IngestResult{}, err
	}
	if int64(len(raw)) > model.MaxBatch {
		return IngestResult{}, model.NewRuntimeError("batch_too_large", "ingest payload exceeds 16 MiB limit", nil)
	}
	coreSch, err := CompileCoreSchema()
	if err != nil {
		return IngestResult{}, err
	}
	schemaName := opts.SchemaName
	if schemaName == "" {
		schemaName = cfg.EffectiveSourceSchema(opts.Source)
	}
	domainSch, _, err := LoadOptionalSourceSchema(store, schemaName)
	if err != nil {
		return IngestResult{}, err
	}
	siblingRoots := config.SiblingRelRoots(store.RootPath(), cfg)
	nowISO := model.NowUTC(time.Time{})
	incoming, batch, err := parseAndPrepareInput(raw, opts.Source, nowISO, siblingRoots, coreSch, domainSch)
	if err != nil {
		return IngestResult{}, err
	}
	if !opts.DryRun {
		lk, err := fsx.AcquireLock(store.Root(), ".bf/locks/source-"+opts.Source+".lock", 30*time.Second)
		if err != nil {
			return IngestResult{}, err
		}
		defer func() { _ = lk.Release() }()
	}
	forgotten, err := ForgottenIDs(store, opts.Source)
	if err != nil {
		return IngestResult{}, err
	}
	if opts.Mode == "upsert" && !opts.DryRun && len(forgotten) == 0 && len(incoming) > 0 {
		if res, ok, err := tryPureAppend(ctx, store, cfg, opts, incoming, batch); err != nil {
			return IngestResult{}, err
		} else if ok {
			emitIngested(opts, res)
			return res, nil
		}
	}
	res, err := streamingRewrite(ctx, store, cfg, opts, incoming, forgotten, batch)
	if err != nil {
		return IngestResult{}, err
	}
	if !opts.DryRun && (res.Added > 0 || res.Updated > 0 || res.Removed > 0) {
		emitIngested(opts, res)
	}
	return res, nil
}

func validateIngestOpts(opts IngestOptions) error {
	if !model.NameRe.MatchString(opts.Source) || model.ReservedMemorySources[opts.Source] {
		return model.NewUsageError(fmt.Sprintf("invalid or reserved memory source %q", opts.Source))
	}
	if opts.Mode != "upsert" && opts.Mode != "snapshot" {
		return model.NewUsageError(fmt.Sprintf("invalid --mode %q (expected upsert or snapshot)", opts.Mode))
	}
	if opts.AllowRemoval && opts.Mode != "snapshot" {
		return model.NewUsageError("--allow-removal requires --mode snapshot")
	}
	return nil
}

func tryPureAppend(ctx context.Context, store *fsx.Store, cfg *config.Config, opts IngestOptions, incoming map[string]preparedRecord, batch ParsedBatch) (IngestResult, bool, error) {
	rel := "memories/" + opts.Source + ".jsonl"
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return IngestResult{}, false, nil
		}
		return IngestResult{}, false, err
	}
	endsNL, nlErr := fsx.EndsWithNewline(f)
	_ = f.Close()
	if nlErr != nil || !endsNL {
		return IngestResult{}, false, nil
	}
	mt, sz, ino := fsx.FileStat(info)
	ftsIdx := !cfg.SearchExcl[opts.Source]

	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	if !rdr.Available() {
		return IngestResult{}, false, nil
	}
	stat, ok := rdr.LookupIndexedStat(opts.Source)
	if !ok || stat.MtimeNs != mt || stat.SizeBytes != sz || stat.Ino != ino || stat.FTSIndexed != ftsIdx {
		return IngestResult{}, false, nil
	}
	prevCount, found, err := rdr.SourceCount(ctx, opts.Source)
	if err != nil || !found {
		return IngestResult{}, false, nil
	}
	refs := make([]string, 0, len(incoming))
	for _, pr := range incoming {
		refs = append(refs, pr.ref)
	}
	exists, err := rdr.RefsExist(ctx, refs)
	if err != nil || len(exists) > 0 {
		return IngestResult{}, false, nil
	}
	keys := sortedKeys(incoming)
	payload, entries, addedRefs, useDelta := buildAppendPayload(incoming, keys, sz)
	if sz+int64(len(payload)) > model.MaxFile {
		return IngestResult{}, false, fmt.Errorf("%w: %s exceeds %d bytes", fsx.ErrTooLarge, rel, model.MaxFile)
	}
	if _, err := fsx.AppendRegular(store.Root(), rel, payload, true); err != nil {
		return IngestResult{}, false, err
	}
	idxWarn := syncAfterAppend(ctx, store, cfg, opts, rel, mt, sz, ino, ftsIdx, entries, useDelta)
	return IngestResult{
		OK:           true,
		Brain:        cfg.Name,
		Root:         store.RootPath(),
		Source:       opts.Source,
		Mode:         opts.Mode,
		Added:        len(keys),
		Total:        prevCount + len(keys),
		Incomplete:   batch.Incomplete,
		Missed:       batch.Missed,
		IndexWarning: idxWarn,
		AddedRefs:    addedRefs,
	}, true, nil
}

func syncAfterAppend(ctx context.Context, store *fsx.Store, cfg *config.Config, opts IngestOptions, rel string, mt, sz int64, ino uint64, ftsIdx bool, entries []index.IndexedEntry, useDelta bool) string {
	if !useDelta {
		if err := index.SyncAll(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, nil, false); err != nil {
			return err.Error()
		}
		return ""
	}
	postInfo, err := store.Root().Lstat(rel)
	if err != nil {
		return err.Error()
	}
	if postInfo.Mode()&os.ModeSymlink == 0 && postInfo.Mode().IsRegular() {
		pmt, psz, pino := fsx.FileStat(postInfo)
		applied, derr := index.SyncSourceDelta(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, index.DeltaChange{
			Source:     opts.Source,
			Rel:        rel,
			PreStat:    index.SourceStat{Source: opts.Source, Rel: rel, MtimeNs: mt, SizeBytes: sz, Ino: ino, FTSIndexed: ftsIdx},
			PostStat:   index.SourceStat{Source: opts.Source, Rel: rel, MtimeNs: pmt, SizeBytes: psz, Ino: pino, FTSIndexed: ftsIdx},
			FTSIndexed: ftsIdx,
			AppendOnly: true,
			Upserted:   entries,
		}, false)
		if derr == nil && applied {
			return ""
		}
	}
	if err := index.SyncAll(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, nil, false); err != nil {
		return err.Error()
	}
	return ""
}

func buildAppendPayload(incoming map[string]preparedRecord, keys []string, baseOff int64) (payload []byte, entries []index.IndexedEntry, addedRefs []string, useDelta bool) {
	totalBytes := 0
	for _, k := range keys {
		totalBytes += len(incoming[k].encoded)
	}
	var appendBuf bytes.Buffer
	appendBuf.Grow(totalBytes)
	useDelta = len(keys) <= maxDeltaRecordsInMem
	if useDelta {
		entries = make([]index.IndexedEntry, 0, len(keys))
	}
	addedRefs = make([]string, 0, min(len(keys), maxChangedRefsEmit))
	curOff := baseOff
	for _, k := range keys {
		pr := incoming[k]
		appendBuf.Write(pr.encoded)
		if useDelta {
			var rec model.Record
			if derr := json.Unmarshal(bytes.TrimSpace(pr.encoded), &rec); derr != nil {
				useDelta = false
				entries = nil
			} else {
				entries = append(entries, index.IndexedEntry{
					Record: rec,
					Offset: curOff,
					Length: int64(len(pr.encoded)),
				})
			}
		}
		curOff += int64(len(pr.encoded))
		if len(addedRefs) < maxChangedRefsEmit {
			addedRefs = append(addedRefs, pr.ref)
		}
	}
	return appendBuf.Bytes(), entries, addedRefs, useDelta
}

func sortedKeys(m map[string]preparedRecord) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	return keys
}

func sortedNewKeys(incoming map[string]preparedRecord, forgotten, seen map[string]bool) []string {
	var out []string
	for k := range incoming {
		if !forgotten[k] && !seen[k] {
			out = append(out, k)
		}
	}
	slices.Sort(out)
	return out
}

func emitIngested(opts IngestOptions, res IngestResult) {
	if opts.EmitEvent == nil {
		return
	}
	data := map[string]any{ //allow:dynamic-map emits schema-less ingest event payload
		"source":  res.Source,
		"mode":    res.Mode,
		"added":   res.Added,
		"updated": res.Updated,
		"removed": res.Removed,
	}
	if len(res.AddedRefs) > 0 {
		data["added_refs"] = res.AddedRefs
	}
	if len(res.UpdatedRefs) > 0 {
		data["updated_refs"] = res.UpdatedRefs
	}
	if res.Incomplete {
		data["incomplete"] = true
	}
	_ = opts.EmitEvent("records.ingested", "bf", data)
}
