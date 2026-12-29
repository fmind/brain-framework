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

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/index"
	"github.com/fmind/brain-framework/v45/internal/markdown"
	"github.com/fmind/brain-framework/v45/internal/model"
)

// BuildResult summarizes a bf build execution.
type BuildResult struct {
	OK           bool     `json:"ok"`
	Brain        string   `json:"brain"`
	Root         string   `json:"root"`
	Built        int      `json:"built"`
	Reused       int      `json:"reused"`
	Removed      int      `json:"removed"`
	Total        int      `json:"total"`
	DryRun       bool     `json:"dry_run,omitzero"`
	IndexWarning string   `json:"index_warning,omitempty"`
	Problems     []string `json:"problems,omitempty"`
}

// BuildSignature hashes version, brain name, sibling brains, and note folder schemas
// so schema or config changes trigger a clean SQLite rebuild.
func BuildSignature(store *fsx.Store, cfg *config.Config, version string) string {
	var parts []string
	parts = append(parts, version, cfg.Name)
	parts = append(parts, model.DefaultNoteDirs...)
	aliases := make([]string, 0, len(cfg.Brains))
	for a := range cfg.Brains {
		aliases = append(aliases, a)
	}
	slices.Sort(aliases)
	for _, a := range aliases {
		parts = append(parts, a+"="+cfg.Brains[a])
	}
	for _, dir := range model.DefaultNoteDirs {
		if raw, err := fsx.ReadRegular(store.Root(), "schemas/"+dir+".json", model.MaxSchema, false); err == nil {
			parts = append(parts, dir+"="+model.DigestHex(raw))
		}
	}
	return model.DigestHex([]byte(strings.Join(parts, "\n")))
}

const notesStatCacheRel = ".bf/cache/notes.stat.json"

type noteStatEntry struct {
	MtimeNs   int64  `json:"mtime_ns"`
	SizeBytes int64  `json:"size_bytes"`
	Ino       uint64 `json:"ino"`
	SHA256    string `json:"sha256"`
}

type notesStatCache struct {
	Version      int                      `json:"version"`
	BuildStartNs int64                    `json:"build_start_ns"`
	NotesFile    noteStatEntry            `json:"notes_file"`
	Notes        map[string]noteStatEntry `json:"notes"`
}

type priorNoteIndex struct {
	sha    string
	offset int64
	length int64
}

// BuildNotes incrementally compiles concepts/, projects/, and actions/ Markdown
// notes into memories/_notes.jsonl and syncs the disposable SQLite FTS5 cache.
func BuildNotes(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	version string,
	dryRun bool,
	emitEvent func(kind, source string, data map[string]any) error, //allow:dynamic-map emits schema-less notes.built event payload
) (BuildResult, error) {
	if !dryRun {
		lk, err := fsx.AcquireLock(store.Root(), index.CorpusLockRel, 30*time.Second)
		if err != nil {
			return BuildResult{}, err
		}
		defer func() { _ = lk.Release() }()
	}
	coreSch, folderSchemas, err := loadNoteSchemas(store)
	if err != nil {
		return BuildResult{}, err
	}
	notes, err := markdown.AuthoredNotes(store)
	if err != nil {
		return BuildResult{}, err
	}
	prior, priorFile, sawCorrupt, err := loadPriorNoteIndex(store)
	if err != nil {
		return BuildResult{}, err
	}
	if priorFile != nil {
		defer func() { _ = priorFile.Close() }()
	}

	sig := BuildSignature(store, cfg, version)
	if prevSig, serr := fsx.ReadRegular(store.Root(), ".bf/cache/notes.sig", 256, true); serr != nil || strings.TrimSpace(string(prevSig)) != sig {
		prior = map[string]priorNoteIndex{}
	}
	buildStartNs := time.Now().UnixNano()
	builtEntries, precompiled, noteStats, res := compileNotesBatch(store, cfg, notes, prior, priorFile, coreSch, folderSchemas, dryRun)
	if dryRun {
		return res, nil
	}
	changed := res.Built > 0 || res.Removed > 0 || priorFile == nil || sawCorrupt
	if err := writeBuiltNotes(store, builtEntries, changed); err != nil {
		return res, err
	}
	if res.OK {
		_, _ = fsx.WriteAtomic(store.Root(), ".bf/cache/notes.sig", []byte(sig+"\n"), fsx.FileModePrivate, true)
		writeNotesStatCache(store, noteStats, buildStartNs)
	} else {
		_ = fsx.DeleteRegular(store.Root(), notesStatCacheRel)
	}
	if shouldSyncIndex(ctx, store, cfg, sig, changed) {
		if err := index.SyncAll(ctx, store, cfg.Name, sig, cfg.SearchExcl, precompiled, true); err != nil {
			res.IndexWarning = err.Error()
		}
	}
	if changed && emitEvent != nil {
		_ = emitEvent("notes.built", "bf", map[string]any{ //allow:dynamic-map emits schema-less notes.built event payload
			"built":   res.Built,
			"reused":  res.Reused,
			"removed": res.Removed,
			"total":   res.Total,
		})
	}
	return res, nil
}

func shouldSyncIndex(ctx context.Context, store *fsx.Store, cfg *config.Config, sig string, changed bool) bool {
	if changed {
		return true
	}
	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	if !rdr.Available() || rdr.BuildSig() != sig {
		return true
	}
	fresh, err := rdr.IsFresh(cfg.SearchExcl, nil)
	return err != nil || !fresh
}

func loadNoteSchemas(store *fsx.Store) (*jsonschema.Resolved, map[string]*jsonschema.Resolved, error) {
	coreSch, err := CompileCoreSchema()
	if err != nil {
		return nil, nil, err
	}
	folderSchemas := map[string]*jsonschema.Resolved{}
	for _, dir := range model.DefaultNoteDirs {
		sch, _, err := LoadOptionalSourceSchema(store, dir)
		if err != nil {
			return nil, nil, err
		}
		folderSchemas[dir] = sch
	}
	return coreSch, folderSchemas, nil
}

func compileNotesBatch(
	store *fsx.Store,
	cfg *config.Config,
	notes []string,
	prior map[string]priorNoteIndex,
	priorFile *os.File,
	coreSch *jsonschema.Resolved,
	folderSchemas map[string]*jsonschema.Resolved,
	dryRun bool,
) (map[string][]byte, map[string]index.PrecompiledNote, map[string]noteStatEntry, BuildResult) {
	siblingRoots := config.SiblingRelRoots(store.RootPath(), cfg)
	builtEntries := make(map[string][]byte, len(notes))
	precompiled := make(map[string]index.PrecompiledNote)
	noteStats := make(map[string]noteStatEntry, len(notes))
	res := BuildResult{Brain: cfg.Name, Root: store.RootPath(), DryRun: dryRun}
	var problems []string
	recordFail := func(msg string) {
		problems = append(problems, msg)
	}

	for _, ref := range notes {
		raw, mt, sz, ino, err := readRegularWithStat(store.Root(), ref, model.MaxNote)
		if err != nil {
			recordFail(fmt.Sprintf("%s: %v", ref, err))
			continue
		}
		sha := model.DigestHex(raw)
		if p, ok := prior[ref]; ok && p.sha == sha && priorFile != nil {
			if line, perr := fsx.PreadExact(priorFile, p.offset, p.length); perr == nil {
				builtEntries[ref] = line
				noteStats[ref] = noteStatEntry{MtimeNs: mt, SizeBytes: sz, Ino: ino, SHA256: sha}
				res.Reused++
				continue
			}
		}
		line, pre, err := compileOneNote(ref, raw, siblingRoots, coreSch, folderSchemas)
		if err != nil {
			recordFail(err.Error())
			if p, ok := prior[ref]; ok && priorFile != nil {
				if prevLine, perr := fsx.PreadExact(priorFile, p.offset, p.length); perr == nil {
					builtEntries[ref] = prevLine
				}
			}
			continue
		}
		builtEntries[ref] = line
		precompiled[ref] = pre
		noteStats[ref] = noteStatEntry{MtimeNs: mt, SizeBytes: sz, Ino: ino, SHA256: sha}
		res.Built++
	}

	onDisk := make(map[string]bool, len(notes))
	for _, ref := range notes {
		onDisk[ref] = true
	}
	for ref := range prior {
		if !onDisk[ref] {
			res.Removed++
		}
	}
	res.Total = len(builtEntries)
	res.Problems = problems
	res.OK = len(problems) == 0
	return builtEntries, precompiled, noteStats, res
}

func readRegularWithStat(root *os.Root, rel string, maxBytes int64) (data []byte, mtimeNs, sizeBytes int64, ino uint64, err error) {
	f, info, err := fsx.OpenRegularNoFollow(root, rel, false)
	if err != nil {
		return nil, 0, 0, 0, err
	}
	defer func() { _ = f.Close() }()
	if maxBytes > 0 && info.Size() > maxBytes {
		return nil, 0, 0, 0, fmt.Errorf("%w: %s", fsx.ErrTooLarge, rel)
	}
	mtimeNs, sizeBytes, ino = fsx.FileStat(info)
	r := io.Reader(f)
	if maxBytes > 0 {
		r = io.LimitReader(f, maxBytes+1)
	}
	data, err = io.ReadAll(r)
	if err != nil {
		return nil, 0, 0, 0, err
	}
	if maxBytes > 0 && int64(len(data)) > maxBytes {
		return nil, 0, 0, 0, fmt.Errorf("%w: %s", fsx.ErrTooLarge, rel)
	}
	return data, mtimeNs, sizeBytes, ino, nil
}

func writeNotesStatCache(store *fsx.Store, noteStats map[string]noteStatEntry, buildStartNs int64) {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), model.NotesFile, true)
	if err != nil {
		return
	}
	data, rerr := io.ReadAll(io.LimitReader(f, model.MaxFile+1))
	_ = f.Close()
	if rerr != nil || int64(len(data)) > model.MaxFile {
		return
	}
	mt, sz, ino := fsx.FileStat(info)
	raw, err := model.EncodeJSON(notesStatCache{
		Version:      1,
		BuildStartNs: buildStartNs,
		NotesFile:    noteStatEntry{MtimeNs: mt, SizeBytes: sz, Ino: ino, SHA256: model.DigestHex(data)},
		Notes:        noteStats,
	})
	if err != nil {
		return
	}
	_, _ = fsx.WriteAtomic(store.Root(), notesStatCacheRel, raw, fsx.FileModePrivate, true)
}

func isNotesStatCacheClean(store *fsx.Store, notes []string) bool {
	f, cacheInfo, err := fsx.OpenRegularNoFollow(store.Root(), notesStatCacheRel, true)
	if err != nil {
		return false
	}
	cacheMtimeNs, _, _ := fsx.FileStat(cacheInfo)
	raw, rerr := io.ReadAll(io.LimitReader(f, model.MaxFile+1))
	_ = f.Close()
	if rerr != nil || int64(len(raw)) > model.MaxFile {
		return false
	}
	var cache notesStatCache
	if err := json.Unmarshal(raw, &cache); err != nil || cache.Version != 1 || cache.NotesFile.SHA256 == "" || len(cache.Notes) != len(notes) {
		return false
	}
	nfInfo, err := store.Root().Lstat(model.NotesFile)
	if err != nil || nfInfo.Mode()&os.ModeSymlink != 0 || !nfInfo.Mode().IsRegular() {
		return false
	}
	nmt, nsz, nino := fsx.FileStat(nfInfo)
	if nmt != cache.NotesFile.MtimeNs || nsz != cache.NotesFile.SizeBytes || nino != cache.NotesFile.Ino {
		return false
	}
	if nmt >= cacheMtimeNs {
		nfRaw, err := fsx.ReadRegular(store.Root(), model.NotesFile, model.MaxFile, true)
		if err != nil || model.DigestHex(nfRaw) != cache.NotesFile.SHA256 {
			return false
		}
	}
	racyCutoff := cacheMtimeNs
	if cache.BuildStartNs > 0 && cache.BuildStartNs < racyCutoff {
		racyCutoff = cache.BuildStartNs
	}
	for _, ref := range notes {
		if !noteMatchesCache(store, ref, cache.Notes[ref], racyCutoff) {
			return false
		}
	}
	return true
}

func noteMatchesCache(store *fsx.Store, ref string, want noteStatEntry, racyCutoff int64) bool {
	if want.SHA256 == "" {
		return false
	}
	info, err := store.Root().Lstat(ref)
	if err != nil || info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		return false
	}
	mt, sz, ino := fsx.FileStat(info)
	if mt != want.MtimeNs || sz != want.SizeBytes || ino != want.Ino {
		return false
	}
	if mt >= racyCutoff {
		raw, err := fsx.ReadRegular(store.Root(), ref, model.MaxNote, false)
		if err != nil || model.DigestHex(raw) != want.SHA256 {
			return false
		}
	}
	return true
}

func compileOneNote(
	ref string,
	raw []byte,
	siblingRoots map[string]string,
	coreSch *jsonschema.Resolved,
	folderSchemas map[string]*jsonschema.Resolved,
) ([]byte, index.PrecompiledNote, error) {
	cn, err := markdown.CompileNote(ref, raw, siblingRoots, false)
	if err != nil {
		return nil, index.PrecompiledNote{}, err
	}
	src, _, _ := strings.Cut(ref, "/")
	line, err := model.EncodeJSONLine(cn.Record)
	if err != nil {
		return nil, index.PrecompiledNote{}, fmt.Errorf("%s: %w", ref, err)
	}
	var inst any
	if err := json.Unmarshal(bytes.TrimSpace(line), &inst); err != nil {
		return nil, index.PrecompiledNote{}, model.NewRuntimeError("schema_error", ref+": "+err.Error(), err)
	}
	if err := ValidatePrepared(coreSch, folderSchemas[src], inst, ref); err != nil {
		return nil, index.PrecompiledNote{}, err
	}
	return line, index.PrecompiledNote{Body: cn.RawBody, Sections: cn.Sections}, nil
}

func writeBuiltNotes(store *fsx.Store, builtEntries map[string][]byte, changed bool) error {
	if changed {
		keys := make([]string, 0, len(builtEntries))
		for ref := range builtEntries {
			keys = append(keys, ref)
		}
		slices.Sort(keys)
		if _, err := fsx.WriteAtomicStream(store.Root(), model.NotesFile, fsx.FileModePrivate, true, true, func(w io.Writer) error {
			for _, ref := range keys {
				if _, err := w.Write(ensureTrailingNewline(builtEntries[ref])); err != nil {
					return err
				}
			}
			return nil
		}); err != nil {
			return err
		}
	}
	return nil
}

func loadPriorNoteIndex(store *fsx.Store) (prior map[string]priorNoteIndex, f *os.File, sawCorrupt bool, err error) {
	f, _, err = fsx.OpenRegularNoFollow(store.Root(), model.NotesFile, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return map[string]priorNoteIndex{}, nil, false, nil
		}
		return nil, nil, false, err
	}
	out := map[string]priorNoteIndex{}
	err = fsx.ScanJSONLLines(f, model.MaxFile, func(off int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		var row struct {
			Ref    string `json:"ref"`
			SHA256 string `json:"sha256"`
		}
		if err := json.Unmarshal(trimmed, &row); err != nil {
			sawCorrupt = true
			return nil //nolint:nilerr // corrupt prior line forces recompile rather than failing build
		}
		if row.Ref == "" || row.SHA256 == "" {
			sawCorrupt = true
			return nil
		}
		out[row.Ref] = priorNoteIndex{sha: row.SHA256, offset: off, length: int64(len(line))}
		return nil
	})
	if err != nil {
		_ = f.Close()
		return map[string]priorNoteIndex{}, nil, true, nil //nolint:nilerr // unreadable prior _notes.jsonl triggers clean full rebuild
	}
	return out, f, sawCorrupt, nil
}

// NotesNeedBuild returns authored note paths that are missing or whose SHA-256
// differs from memories/_notes.jsonl, plus corrupt=true when _notes.jsonl contains
// malformed JSONL lines (read-only check for bf watch auto-repair).
func NotesNeedBuild(store *fsx.Store) (unbuilt []string, corrupt bool, err error) {
	notes, err := markdown.AuthoredNotes(store)
	if err != nil {
		return nil, false, err
	}
	if isNotesStatCacheClean(store, notes) {
		return nil, false, nil
	}
	prior, f, sawCorrupt, err := loadPriorNoteIndex(store)
	if err != nil {
		return nil, false, err
	}
	if f != nil {
		_ = f.Close()
	}
	onDisk := make(map[string]bool, len(notes))
	for _, ref := range notes {
		onDisk[ref] = true
		raw, err := fsx.ReadRegular(store.Root(), ref, model.MaxNote, false)
		if err != nil {
			unbuilt = append(unbuilt, ref)
			continue
		}
		if p, ok := prior[ref]; !ok || p.sha != model.DigestHex(raw) {
			unbuilt = append(unbuilt, ref)
		}
	}
	for ref := range prior {
		if !onDisk[ref] {
			unbuilt = append(unbuilt, ref)
		}
	}
	slices.Sort(unbuilt)
	return unbuilt, sawCorrupt, nil
}

// UnbuiltNoteRefs returns authored note paths that are missing or whose SHA-256
// differs from memories/_notes.jsonl (read-only check for bf status and bf query).
func UnbuiltNoteRefs(store *fsx.Store) ([]string, error) {
	unbuilt, _, err := NotesNeedBuild(store)
	return unbuilt, err
}

// KnownMemorySources returns the set of declared and on-disk memory source names
// (or solely view.Sources when a view restriction is active).
func KnownMemorySources(store *fsx.Store, cfg *config.Config, view *config.ViewSpec) (map[string]bool, error) {
	out := map[string]bool{}
	if view != nil {
		for _, s := range view.Sources {
			out[s] = true
		}
		return out, nil
	}
	for s := range cfg.Sources {
		out[s] = true
	}
	for name, lp := range cfg.Loops {
		if lp.Ingest != nil {
			out[name] = true
		}
	}
	buckets, err := index.DiscoverBuckets(store, cfg.SearchExcl)
	if err != nil {
		return out, err
	}
	for _, b := range buckets {
		if b.Source != "_notes" {
			out[b.Source] = true
		}
	}
	return out, nil
}
