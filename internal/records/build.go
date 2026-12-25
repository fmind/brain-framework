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

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/index"
	"github.com/fmind/brain-framework/v41/internal/markdown"
	"github.com/fmind/brain-framework/v41/internal/model"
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
	emitEvent func(kind, source string, data map[string]any) error,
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
	prior, priorFile, err := loadPriorNoteIndex(store)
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
	builtEntries, precompiled, res, failedMtimes := compileNotesBatch(store, cfg, notes, prior, priorFile, coreSch, folderSchemas, dryRun)
	if dryRun {
		return res, nil
	}
	changed := res.Built > 0 || res.Removed > 0 || priorFile == nil
	if err := writeBuiltNotes(store, builtEntries, changed, failedMtimes); err != nil {
		return res, err
	}
	if res.OK {
		_, _ = fsx.WriteAtomic(store.Root(), ".bf/cache/notes.sig", []byte(sig+"\n"), fsx.FileModePrivate, true)
	}
	if shouldSyncIndex(ctx, store, cfg, sig, changed) {
		if err := index.SyncAll(ctx, store, cfg.Name, sig, cfg.SearchExcl, precompiled, true); err != nil {
			res.IndexWarning = err.Error()
		}
	}
	if changed && emitEvent != nil {
		_ = emitEvent("notes.built", "bf", map[string]any{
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
) (map[string][]byte, map[string]index.PrecompiledNote, BuildResult, []time.Time) {
	siblingRoots := config.SiblingRelRoots(store.RootPath(), cfg)
	builtEntries := make(map[string][]byte, len(notes))
	precompiled := make(map[string]index.PrecompiledNote)
	res := BuildResult{Brain: cfg.Name, Root: store.RootPath(), DryRun: dryRun}
	var problems []string
	var failedMtimes []time.Time
	recordFail := func(ref, msg string) {
		problems = append(problems, msg)
		if info, lerr := store.Root().Lstat(ref); lerr == nil {
			failedMtimes = append(failedMtimes, info.ModTime())
		}
	}

	for _, ref := range notes {
		raw, err := fsx.ReadRegular(store.Root(), ref, model.MaxNote, false)
		if err != nil {
			recordFail(ref, fmt.Sprintf("%s: %v", ref, err))
			continue
		}
		if p, ok := prior[ref]; ok && p.sha == model.DigestHex(raw) && priorFile != nil {
			if line, perr := fsx.PreadExact(priorFile, p.offset, p.length); perr == nil {
				builtEntries[ref] = line
				res.Reused++
				continue
			}
		}
		line, pre, err := compileOneNote(ref, raw, siblingRoots, coreSch, folderSchemas)
		if err != nil {
			recordFail(ref, err.Error())
			if p, ok := prior[ref]; ok && priorFile != nil {
				if prevLine, perr := fsx.PreadExact(priorFile, p.offset, p.length); perr == nil {
					builtEntries[ref] = prevLine
				}
			}
			continue
		}
		builtEntries[ref] = line
		precompiled[ref] = pre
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
	return builtEntries, precompiled, res, failedMtimes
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

func writeBuiltNotes(store *fsx.Store, builtEntries map[string][]byte, changed bool, failedMtimes []time.Time) error {
	if changed {
		keys := make([]string, 0, len(builtEntries))
		for ref := range builtEntries {
			keys = append(keys, ref)
		}
		slices.Sort(keys)
		if _, err := fsx.WriteAtomicStream(store.Root(), model.NotesFile, fsx.FileModePrivate, true, true, func(w io.Writer) error {
			for _, ref := range keys {
				if _, err := w.Write(builtEntries[ref]); err != nil {
					return err
				}
			}
			return nil
		}); err != nil {
			return err
		}
	}
	if len(failedMtimes) > 0 {
		earliest := failedMtimes[0]
		for _, mt := range failedMtimes[1:] {
			if mt.Before(earliest) {
				earliest = mt
			}
		}
		backdated := earliest.Add(-time.Second)
		_ = os.Chtimes(store.Abs(model.NotesFile), backdated, backdated)
	}
	return nil
}

func loadPriorNoteIndex(store *fsx.Store) (map[string]priorNoteIndex, *os.File, error) {
	f, _, err := fsx.OpenRegularNoFollow(store.Root(), model.NotesFile, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return map[string]priorNoteIndex{}, nil, nil
		}
		return nil, nil, err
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
			return nil //nolint:nilerr // corrupt prior line forces recompile rather than failing build
		}
		if row.Ref != "" && row.SHA256 != "" {
			out[row.Ref] = priorNoteIndex{sha: row.SHA256, offset: off, length: int64(len(line))}
		}
		return nil
	})
	if err != nil {
		_ = f.Close()
		return map[string]priorNoteIndex{}, nil, nil //nolint:nilerr // unreadable prior _notes.jsonl triggers clean full rebuild
	}
	return out, f, nil
}

// UnbuiltNoteRefs returns authored note paths that are missing or whose SHA-256
// differs from memories/_notes.jsonl (read-only check for bf status and bf query).
func UnbuiltNoteRefs(store *fsx.Store) ([]string, error) {
	notes, err := markdown.AuthoredNotes(store)
	if err != nil {
		return nil, err
	}
	prior, f, err := loadPriorNoteIndex(store)
	if err != nil {
		return nil, err
	}
	if f != nil {
		_ = f.Close()
	}
	var unbuilt []string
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
	return unbuilt, nil
}
