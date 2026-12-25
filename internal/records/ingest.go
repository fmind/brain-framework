package records

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"fmt"
	"io"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/index"
	"github.com/fmind/brain-framework/v41/internal/model"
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
	EmitEvent    func(kind, source string, data map[string]any) error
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
	if useDelta {
		postInfo, err := store.Root().Lstat(rel)
		if err != nil {
			return err.Error()
		}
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
		if err := index.SyncAll(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, nil, false); err != nil {
			return err.Error()
		}
		return ""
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

type rewriteStats struct {
	added       int
	updated     int
	unchanged   int
	removed     int
	forgotten   int
	total       int
	existingUnf int
	addedRefs   []string
	updatedRefs []string
	deletedRefs []string
	upserted    []index.IndexedEntry
	shifted     []index.OffsetShift
	seenIDs     map[string]bool
	forgSeen    map[string]bool
	hasPreStat  bool
	preStat     index.SourceStat
}

func streamingRewrite(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	opts IngestOptions,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	batch ParsedBatch,
) (IngestResult, error) {
	rel := "memories/" + opts.Source + ".jsonl"
	snapComplete := opts.Mode == "snapshot" && !batch.Incomplete
	ftsIdx := !cfg.SearchExcl[opts.Source]

	st := &rewriteStats{
		seenIDs:  make(map[string]bool, len(incoming)),
		forgSeen: map[string]bool{},
	}
	if err := scanExistingPass(store, rel, ftsIdx, opts.Source, incoming, forgotten, snapComplete, st); err != nil {
		return IngestResult{}, err
	}
	if err := checkRemovalGuard(opts, snapComplete, st); err != nil {
		return IngestResult{}, err
	}
	newKeys := sortedNewKeys(incoming, forgotten, st.seenIDs)
	st.added = len(newKeys)
	st.total += len(newKeys)
	for _, k := range newKeys {
		pr := incoming[k]
		if len(st.addedRefs) < maxChangedRefsEmit {
			st.addedRefs = append(st.addedRefs, pr.ref)
		}
	}
	for k := range incoming {
		if forgotten[k] && !st.forgSeen[k] {
			st.forgSeen[k] = true
			st.forgotten++
		}
	}
	res := IngestResult{
		OK:          true,
		Brain:       cfg.Name,
		Root:        store.RootPath(),
		Source:      opts.Source,
		Mode:        opts.Mode,
		Added:       st.added,
		Updated:     st.updated,
		Unchanged:   st.unchanged,
		Removed:     st.removed,
		Forgotten:   st.forgotten,
		Total:       st.total,
		Incomplete:  batch.Incomplete,
		Missed:      batch.Missed,
		DryRun:      opts.DryRun,
		AddedRefs:   st.addedRefs,
		UpdatedRefs: st.updatedRefs,
	}
	if opts.DryRun || (st.added == 0 && st.updated == 0 && st.removed == 0 && st.forgotten == 0) {
		return res, nil
	}
	if st.total == 0 && snapComplete {
		if err := fsx.DeleteRegular(store.Root(), rel); err != nil && !fsx.IsNotExist(err) {
			return IngestResult{}, err
		}
		if err := index.SyncAll(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, nil, false); err != nil {
			res.IndexWarning = err.Error()
		}
		return res, nil
	}
	idxWarn, err := writeRewritePass(ctx, store, cfg, opts, rel, ftsIdx, incoming, forgotten, newKeys, snapComplete, st)
	if err != nil {
		return IngestResult{}, err
	}
	res.IndexWarning = idxWarn
	return res, nil
}

func scanExistingPass(
	store *fsx.Store,
	rel string,
	ftsIdx bool,
	source string,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	snapComplete bool,
	st *rewriteStats,
) error {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil
		}
		return err
	}
	defer func() { _ = f.Close() }()
	mt, sz, ino := fsx.FileStat(info)
	st.hasPreStat = true
	st.preStat = index.SourceStat{Source: source, Rel: rel, MtimeNs: mt, SizeBytes: sz, Ino: ino, FTSIndexed: ftsIdx}

	return fsx.ScanJSONLLines(f, model.MaxFile, func(_ int64, line []byte) error {
		return scanExistingLine(line, rel, incoming, forgotten, snapComplete, st)
	})
}

func scanExistingLine(
	line []byte,
	rel string,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	snapComplete bool,
	st *rewriteStats,
) error {
	trimmed := bytes.TrimSpace(line)
	if len(trimmed) == 0 {
		return nil
	}
	var hdr recordHeader
	if err := json.Unmarshal(trimmed, &hdr); err != nil {
		return model.NewRuntimeError("corrupt_jsonl", rel+": "+err.Error(), err)
	}
	if forgotten[hdr.ID] {
		if !st.forgSeen[hdr.ID] {
			st.forgSeen[hdr.ID] = true
			st.forgotten++
		}
		st.deletedRefs = append(st.deletedRefs, hdr.Ref)
		return nil
	}
	st.existingUnf++
	st.seenIDs[hdr.ID] = true
	if pr, inBatch := incoming[hdr.ID]; inBatch {
		return tallyIncomingMatch(trimmed, rel, pr, st)
	}
	if snapComplete {
		st.removed++
		st.deletedRefs = append(st.deletedRefs, hdr.Ref)
		return nil
	}
	st.unchanged++
	st.total++
	return nil
}

func tallyIncomingMatch(trimmed []byte, rel string, pr preparedRecord, st *rewriteStats) error {
	obj, err := model.DecodeJSONObjectStrict(trimmed, rel, false)
	if err != nil {
		return err
	}
	oldHash, _ := compareHash(obj)
	if oldHash == pr.compareHash {
		st.unchanged++
	} else {
		st.updated++
		if len(st.updatedRefs) < maxChangedRefsEmit {
			st.updatedRefs = append(st.updatedRefs, pr.ref)
		}
	}
	st.total++
	return nil
}

func checkRemovalGuard(opts IngestOptions, snapComplete bool, st *rewriteStats) error {
	if !snapComplete || opts.AllowRemoval || st.existingUnf == 0 || st.removed == 0 {
		return nil
	}
	surviving := st.existingUnf - st.removed
	if surviving == 0 || (st.existingUnf >= 10 && st.removed*2 > st.existingUnf) {
		return model.NewRuntimeError(
			"removal_guard",
			fmt.Sprintf("snapshot for %s would remove %d of %d existing records; pass --allow-removal to confirm", opts.Source, st.removed, st.existingUnf),
			nil,
		)
	}
	return nil
}

func writeRewritePass(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	opts IngestOptions,
	rel string,
	ftsIdx bool,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	newKeys []string,
	snapComplete bool,
	st *rewriteStats,
) (string, error) {
	var inFile *os.File
	if st.hasPreStat {
		var err error
		inFile, _, err = fsx.OpenRegularNoFollow(store.Root(), rel, true)
		if err != nil {
			return "", err
		}
		defer func() { _ = inFile.Close() }()
	}
	var outOff int64
	_, err := fsx.WriteAtomicStream(store.Root(), rel, fsx.FileModePrivate, true, true, func(w io.Writer) error {
		if inFile != nil {
			if err := streamUpdatedLines(inFile, rel, incoming, forgotten, snapComplete, w, &outOff, st); err != nil {
				return err
			}
		}
		for _, k := range newKeys {
			pr := incoming[k]
			if outOff+int64(len(pr.encoded)) > model.MaxFile {
				return fmt.Errorf("%w: %s exceeds %d bytes", fsx.ErrTooLarge, rel, model.MaxFile)
			}
			if _, err := w.Write(pr.encoded); err != nil {
				return err
			}
			recordDeltaUpsert(st, pr.encoded, outOff)
			outOff += int64(len(pr.encoded))
		}
		if outOff > model.MaxFile {
			return fmt.Errorf("%w: %s exceeds %d bytes", fsx.ErrTooLarge, rel, model.MaxFile)
		}
		return nil
	})
	if err != nil {
		return "", err
	}
	return syncAfterRewrite(ctx, store, cfg, opts, rel, ftsIdx, st), nil
}

func streamUpdatedLines(
	inFile *os.File,
	rel string,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	snapComplete bool,
	w io.Writer,
	outOff *int64,
	st *rewriteStats,
) error {
	return fsx.ScanJSONLLines(inFile, model.MaxFile, func(oldOff int64, line []byte) error {
		return streamOneUpdatedLine(oldOff, line, rel, incoming, forgotten, snapComplete, w, outOff, st)
	})
}

func streamOneUpdatedLine(
	oldOff int64,
	line []byte,
	rel string,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	snapComplete bool,
	w io.Writer,
	outOff *int64,
	st *rewriteStats,
) error {
	trimmed := bytes.TrimSpace(line)
	if len(trimmed) == 0 {
		return nil
	}
	var hdr recordHeader
	if err := json.Unmarshal(trimmed, &hdr); err != nil {
		return model.NewRuntimeError("corrupt_jsonl", rel+": "+err.Error(), err)
	}
	if forgotten[hdr.ID] {
		return nil
	}
	if pr, inBatch := incoming[hdr.ID]; inBatch {
		return writeIncomingReplacement(oldOff, line, trimmed, rel, pr, w, outOff, st)
	}
	if snapComplete {
		return nil
	}
	outLine := ensureTrailingNewline(line)
	if *outOff != oldOff || len(outLine) != len(line) {
		st.shifted = append(st.shifted, index.OffsetShift{Ref: hdr.Ref, Offset: *outOff, Length: int64(len(outLine))})
	}
	if _, err := w.Write(outLine); err != nil {
		return err
	}
	*outOff += int64(len(outLine))
	return nil
}

func writeIncomingReplacement(
	oldOff int64,
	line, trimmed []byte,
	rel string,
	pr preparedRecord,
	w io.Writer,
	outOff *int64,
	st *rewriteStats,
) error {
	obj, err := model.DecodeJSONObjectStrict(trimmed, rel, false)
	if err != nil {
		return err
	}
	oldHash, _ := compareHash(obj)
	outLine := ensureTrailingNewline(line)
	if oldHash != pr.compareHash {
		outLine = pr.encoded
		recordDeltaUpsert(st, outLine, *outOff)
	} else if *outOff != oldOff || len(outLine) != len(line) {
		st.shifted = append(st.shifted, index.OffsetShift{Ref: pr.ref, Offset: *outOff, Length: int64(len(outLine))})
	}
	if _, err := w.Write(outLine); err != nil {
		return err
	}
	*outOff += int64(len(outLine))
	return nil
}

func ensureTrailingNewline(line []byte) []byte {
	if len(line) > 0 && line[len(line)-1] != '\n' {
		return append(slices.Clone(line), '\n')
	}
	return line
}

func recordDeltaUpsert(st *rewriteStats, encoded []byte, off int64) {
	if !st.hasPreStat {
		return
	}
	if len(st.upserted) >= maxDeltaRecordsInMem {
		st.hasPreStat = false
		st.upserted = nil
		st.shifted = nil
		st.deletedRefs = nil
		return
	}
	var rec model.Record
	if err := json.Unmarshal(bytes.TrimSpace(encoded), &rec); err != nil {
		st.hasPreStat = false
		st.upserted = nil
		return
	}
	st.upserted = append(st.upserted, index.IndexedEntry{Record: rec, Offset: off, Length: int64(len(encoded))})
}

func syncAfterRewrite(ctx context.Context, store *fsx.Store, cfg *config.Config, opts IngestOptions, rel string, ftsIdx bool, st *rewriteStats) string {
	if !st.hasPreStat {
		if err := index.SyncAll(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, nil, false); err != nil {
			return err.Error()
		}
		return ""
	}
	postInfo, err := store.Root().Lstat(rel)
	if err != nil {
		return err.Error()
	}
	pmt, psz, pino := fsx.FileStat(postInfo)
	applied, err := index.SyncSourceDelta(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, index.DeltaChange{
		Source:      opts.Source,
		Rel:         rel,
		PreStat:     st.preStat,
		PostStat:    index.SourceStat{Source: opts.Source, Rel: rel, MtimeNs: pmt, SizeBytes: psz, Ino: pino, FTSIndexed: ftsIdx},
		FTSIndexed:  ftsIdx,
		DeletedRefs: st.deletedRefs,
		Upserted:    st.upserted,
		ShiftedOffs: st.shifted,
	}, false)
	if err == nil && applied {
		return ""
	}
	if syncErr := index.SyncAll(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, nil, false); syncErr != nil {
		return syncErr.Error()
	}
	return ""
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
	data := map[string]any{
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
