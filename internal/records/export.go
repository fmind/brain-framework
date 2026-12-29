package records

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	"go.yaml.in/yaml/v4"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/markdown"
	"github.com/fmind/brain-framework/v45/internal/model"
)

const (
	exportMarkerFile    = ".bf-view-export.json"
	exportMarkerVersion = 1
	maxMarkerBytes      = 65536
)

// ExportViewOptions configures bf export <VIEW> <DEST>.
type ExportViewOptions struct {
	ViewName string
	Dest     string
	Force    bool
	DryRun   bool
	SkipLock bool // internal: ephemeral exports into private temp dirs stay strictly read-only on source
}

// ExportViewResult is the top-level bf export JSON envelope.
type ExportViewResult struct {
	OK      bool   `json:"ok"`
	Brain   string `json:"brain"`
	Root    string `json:"root"`
	View    string `json:"view"`
	Dest    string `json:"dest"`
	Notes   int    `json:"notes"`
	Sources int    `json:"sources"`
	Reused  bool   `json:"reused,omitzero"`
	DryRun  bool   `json:"dry_run,omitzero"`
}

// ExportView materializes a declared view allowlist as a standalone, scrubbed,
// indexed brain (version 27, omitting search: exclude on view-allowlisted sources),
// locking .bf/locks/view-<viewName>.lock before validation or reuse checks.
func ExportView(ctx context.Context, store *fsx.Store, cfg *config.Config, version string, opts ExportViewOptions) (ExportViewResult, error) {
	viewName := strings.TrimSpace(opts.ViewName)
	view, ok := cfg.Views[viewName]
	if !ok {
		return ExportViewResult{}, model.NewUsageError(fmt.Sprintf("unknown view %q in bf.yaml", viewName))
	}
	destAbs, err := resolveExportDest(store, opts.Dest)
	if err != nil {
		return ExportViewResult{}, err
	}
	if !opts.DryRun && !opts.SkipLock {
		lockRel := ".bf/locks/view-" + view.Name + ".lock"
		lk, err := fsx.AcquireLock(store.Root(), lockRel, 30*time.Second)
		if err != nil {
			return ExportViewResult{}, err
		}
		defer func() { _ = lk.Release() }()
	}
	if err := validateExistingExportDir(destAbs); err != nil {
		return ExportViewResult{}, err
	}
	notePaths, err := collectViewNotes(store, view)
	if err != nil {
		return ExportViewResult{}, err
	}
	srcNames, err := collectViewSources(store, view)
	if err != nil {
		return ExportViewResult{}, err
	}
	fp, err := exportFingerprint(store, cfg, version, view, notePaths, srcNames)
	if err != nil {
		return ExportViewResult{}, err
	}
	reused := !opts.Force && isExportReusable(destAbs, fp)

	if opts.DryRun || reused {
		notesN, err := countExportableNotes(store, notePaths, view.ExcludeAttrs())
		if err != nil {
			return ExportViewResult{}, err
		}
		return ExportViewResult{
			OK:      true,
			Brain:   cfg.Name,
			Root:    store.RootPath(),
			View:    view.Name,
			Dest:    destAbs,
			Notes:   notesN,
			Sources: len(srcNames),
			Reused:  reused,
			DryRun:  opts.DryRun,
		}, nil
	}

	exportedNotes, err := buildAndSwapExport(ctx, store, cfg, version, view, destAbs, notePaths, srcNames, fp)
	if err != nil {
		return ExportViewResult{}, err
	}
	return ExportViewResult{
		OK:      true,
		Brain:   cfg.Name,
		Root:    store.RootPath(),
		View:    view.Name,
		Dest:    destAbs,
		Notes:   exportedNotes,
		Sources: len(srcNames),
		Reused:  false,
		DryRun:  false,
	}, nil
}

func resolveExportDest(store *fsx.Store, rawDest string) (string, error) {
	cleaned := strings.TrimSpace(rawDest)
	if cleaned == "" {
		return "", model.NewUsageError("DEST must be nonempty")
	}
	expanded, err := config.ExpandHome(cleaned)
	if err != nil {
		return "", err
	}
	for seg := range strings.SplitSeq(filepath.ToSlash(expanded), "/") {
		if seg == ".." {
			return "", model.NewUsageError("DEST must not contain '..' segments")
		}
	}
	abs, err := filepath.Abs(expanded)
	if err != nil {
		return "", err
	}
	abs = fsx.CanonicalizeOSPrefix(abs)
	if err := fsx.RejectSymlinkAncestors(abs); err != nil {
		return "", model.NewUsageError(abs + ": " + err.Error())
	}
	srcRoot, err := filepath.EvalSymlinks(store.RootPath())
	if err != nil {
		srcRoot = store.RootPath()
	}
	destClean := filepath.Clean(abs)
	if destClean == srcRoot || fsx.IsWithin(destClean, srcRoot) {
		return "", model.NewUsageError("DEST must not equal or enclose the source brain root")
	}
	if fsx.IsWithin(srcRoot, destClean) {
		cacheRoot := filepath.Join(srcRoot, ".bf", "cache")
		if destClean == cacheRoot || !fsx.IsWithin(cacheRoot, destClean) {
			return "", model.NewUsageError("DEST inside source brain must live under .bf/cache/")
		}
	}
	return destClean, nil
}

func validateExistingExportDir(destAbs string) error {
	info, err := os.Lstat(destAbs)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.IsDir() {
		return model.NewUsageError(destAbs + ": destination must be a real directory")
	}
	if err := fsx.CheckOwnerInfo(info, destAbs); err != nil {
		return model.NewUsageError(destAbs + ": destination directory is not owned by current user")
	}
	entries, err := os.ReadDir(destAbs)
	if err != nil {
		return err
	}
	if len(entries) == 0 {
		return nil
	}
	st, err := fsx.OpenStore(destAbs)
	if err != nil {
		return model.NewUsageError(destAbs + ": refusing to overwrite non-empty directory without valid " + exportMarkerFile)
	}
	defer func() { _ = st.Close() }()
	raw, err := fsx.ReadRegular(st.Root(), exportMarkerFile, maxMarkerBytes, true)
	if err != nil {
		return model.NewUsageError(destAbs + ": refusing to overwrite non-empty directory without valid " + exportMarkerFile)
	}
	meta, err := model.DecodeJSONObjectStrict(raw, exportMarkerFile, false)
	if err != nil {
		return model.NewUsageError(destAbs + ": invalid " + exportMarkerFile)
	}
	ver, ok := meta["bf_view_export"].(int64)
	if !ok || ver != exportMarkerVersion {
		return model.NewUsageError(destAbs + ": invalid " + exportMarkerFile)
	}
	return nil
}

func collectViewNotes(store *fsx.Store, view config.ViewSpec) ([]string, error) {
	if len(view.Notes) == 0 {
		return nil, nil
	}
	notes, err := markdown.AuthoredNotes(store)
	if err != nil {
		return nil, err
	}
	var out []string
	for _, ref := range notes {
		if view.AllowsNote(ref) {
			out = append(out, ref)
		}
	}
	slices.Sort(out)
	return out, nil
}

func collectViewSources(store *fsx.Store, view config.ViewSpec) ([]string, error) {
	var out []string
	for _, src := range view.Sources {
		ok, err := fsx.ExistsRegular(store.Root(), "memories/"+src+".jsonl")
		if err != nil {
			return nil, err
		}
		if ok {
			out = append(out, src)
		}
	}
	slices.Sort(out)
	return out, nil
}

func countExportableNotes(store *fsx.Store, notePaths []string, excludeAttrs map[string][]string) (int, error) {
	if len(excludeAttrs) == 0 {
		return len(notePaths), nil
	}
	count := 0
	for _, ref := range notePaths {
		raw, err := fsx.ReadRegular(store.Root(), ref, model.MaxNote, false)
		if err != nil {
			return 0, err
		}
		fm, _, _, err := markdown.SplitFrontmatter(raw, ref, true)
		if err != nil {
			return 0, err
		}
		if !markdown.FrontmatterMatchesAttrs(fm, excludeAttrs) {
			count++
		}
	}
	return count, nil
}

func exportFingerprint(store *fsx.Store, cfg *config.Config, version string, view config.ViewSpec, notePaths, srcNames []string) (string, error) {
	h := sha256.New()
	write := func(parts ...string) {
		for _, p := range parts {
			_, _ = io.WriteString(h, p)
			_, _ = h.Write([]byte{0})
		}
		_, _ = h.Write([]byte{'\n'})
	}
	write("v", version, "fmt", "export-v3", "brain", cfg.Name, "tz", cfg.Timezone, "view", view.Name, "desc", view.Description)
	ea := view.ExcludeAttrs()
	eaKeys := make([]string, 0, len(ea))
	for k := range ea {
		eaKeys = append(eaKeys, k)
	}
	slices.Sort(eaKeys)
	for _, k := range eaKeys {
		vals := slices.Clone(ea[k])
		slices.Sort(vals)
		write(append([]string{"ea", k}, vals...)...)
	}
	writeSourceFiltersFingerprint(write, view.SourceFilters())
	brainKeys := make([]string, 0, len(cfg.Brains))
	for k := range cfg.Brains {
		brainKeys = append(brainKeys, k)
	}
	slices.Sort(brainKeys)
	for _, k := range brainKeys {
		write("br", k, cfg.Brains[k])
	}
	for _, dir := range model.DefaultNoteDirs {
		if raw, err := fsx.ReadRegular(store.Root(), "schemas/"+dir+".json", model.MaxSchema, false); err == nil {
			write("nsch", dir, model.DigestHex(raw))
		} else if !fsx.IsNotExist(err) {
			return "", err
		}
	}
	for _, ref := range notePaths {
		raw, err := fsx.ReadRegular(store.Root(), ref, model.MaxNote, false)
		if err != nil {
			return "", err
		}
		write("n", ref, model.DigestHex(raw))
	}
	for _, src := range srcNames {
		rel := "memories/" + src + ".jsonl"
		info, err := store.Root().Lstat(rel)
		if err != nil {
			return "", err
		}
		mt, sz, ino := fsx.FileStat(info)
		srcDesc := ""
		if spec, ok := cfg.Sources[src]; ok {
			srcDesc = spec.Description
		}
		write("s", src, srcDesc, strconv.FormatInt(mt, 10), strconv.FormatInt(sz, 10), strconv.FormatUint(ino, 10))
		effSch := cfg.EffectiveSourceSchema(src)
		if raw, err := fsx.ReadRegular(store.Root(), "schemas/"+effSch+".json", model.MaxSchema, false); err == nil {
			write("sch", effSch, model.DigestHex(raw))
		} else if !fsx.IsNotExist(err) {
			return "", err
		}
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func isExportReusable(destAbs, fingerprint string) bool {
	st, err := fsx.OpenStore(destAbs)
	if err != nil {
		return false
	}
	defer func() { _ = st.Close() }()
	raw, err := fsx.ReadRegular(st.Root(), exportMarkerFile, maxMarkerBytes, true)
	if err != nil {
		return false
	}
	meta, err := model.DecodeJSONObjectStrict(raw, exportMarkerFile, false)
	if err != nil {
		return false
	}
	ver, ok := meta["bf_view_export"].(int64)
	if !ok || ver != exportMarkerVersion {
		return false
	}
	return model.StringField(meta, "fingerprint") == fingerprint
}

func clampBrainName(raw string) string {
	const maxLen = 64
	if len(raw) <= maxLen {
		return raw
	}
	return strings.TrimRight(raw[:maxLen], "-")
}

func buildAndSwapExport(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	version string,
	view config.ViewSpec,
	destAbs string,
	notePaths, srcNames []string,
	fingerprint string,
) (int, error) {
	parentDir := filepath.Dir(destAbs)
	if err := fsx.OpenOrCreatePrivateDir(parentDir); err != nil {
		return 0, err
	}
	var rnd [8]byte
	_, _ = rand.Read(rnd[:])
	stageName := ".bf-export-" + hex.EncodeToString(rnd[:])
	stageAbs := filepath.Join(parentDir, stageName)
	if err := os.Mkdir(stageAbs, fsx.DirModePrivate); err != nil {
		return 0, err
	}
	swapped := false
	defer func() {
		if !swapped {
			_ = os.RemoveAll(stageAbs)
		}
	}()

	stageStore, err := fsx.OpenStore(stageAbs)
	if err != nil {
		return 0, err
	}
	exportedNotes, linkPolicy, err := writeStagedExport(store, stageStore, cfg, view, notePaths, srcNames)
	if err != nil {
		_ = stageStore.Close()
		return 0, err
	}
	stageCfg, err := config.Load(stageStore)
	if err != nil {
		_ = stageStore.Close()
		return 0, err
	}
	buildRes, err := BuildNotes(ctx, stageStore, stageCfg, version, false, nil)
	if err != nil {
		_ = stageStore.Close()
		return 0, err
	}
	if !buildRes.OK || buildRes.IndexWarning != "" {
		_ = stageStore.Close()
		detail := buildRes.IndexWarning
		if detail == "" {
			detail = strings.Join(buildRes.Problems, "; ")
		}
		return 0, model.NewRuntimeError("export_build_failed", "view export build failed: "+detail, nil)
	}
	if err := verifyExportedLinks(stageStore, notePaths, srcNames, linkPolicy); err != nil {
		_ = stageStore.Close()
		return 0, err
	}
	marker := struct {
		BFViewExport int    `json:"bf_view_export"`
		SourceBrain  string `json:"source_brain"`
		View         string `json:"view"`
		Fingerprint  string `json:"fingerprint"`
	}{
		BFViewExport: exportMarkerVersion,
		SourceBrain:  cfg.Name,
		View:         view.Name,
		Fingerprint:  fingerprint,
	}
	markerRaw, err := model.EncodeJSON(marker)
	if err != nil {
		_ = stageStore.Close()
		return 0, err
	}
	if _, err := fsx.WriteAtomic(stageStore.Root(), exportMarkerFile, append(markerRaw, '\n'), fsx.FileModePrivate, true); err != nil {
		_ = stageStore.Close()
		return 0, err
	}
	if err := stageStore.Close(); err != nil {
		return 0, err
	}

	if err := validateExistingExportDir(destAbs); err != nil {
		return 0, err
	}
	if err := fsx.SwapDirAtomic(parentDir, stageName, filepath.Base(destAbs)); err != nil {
		return 0, err
	}
	swapped = true
	return exportedNotes, nil
}

func writeStagedExport(store, stage *fsx.Store, cfg *config.Config, view config.ViewSpec, notePaths, srcNames []string) (int, markdown.ExportLinkPolicy, error) {
	type exportSourceDoc struct {
		Description string `yaml:"description,omitempty"`
		Schema      string `yaml:"schema,omitempty"`
	}
	type exportViewDoc struct {
		Description string   `yaml:"description,omitempty"`
		Notes       []string `yaml:"notes,omitempty"`
		Sources     []string `yaml:"sources,omitempty"`
	}
	type exportConfigDoc struct {
		Version     int                        `yaml:"version"`
		Name        string                     `yaml:"name"`
		Timezone    string                     `yaml:"timezone"`
		Description string                     `yaml:"description,omitempty"`
		Sources     map[string]exportSourceDoc `yaml:"sources,omitempty"`
		Views       map[string]exportViewDoc   `yaml:"views,omitempty"`
	}
	sourcesOut := make(map[string]exportSourceDoc, len(srcNames))
	for _, src := range srcNames {
		var entry exportSourceDoc
		if spec, ok := cfg.Sources[src]; ok && spec.Description != "" {
			entry.Description = spec.Description
		}
		if effSch := cfg.EffectiveSourceSchema(src); effSch != src {
			entry.Schema = effSch
		}
		sourcesOut[src] = entry
	}
	cfgDoc := exportConfigDoc{
		Version:     model.FormatVersion,
		Name:        clampBrainName(cfg.Name + "-" + view.Name),
		Timezone:    cfg.Timezone,
		Description: view.Description,
	}
	if len(sourcesOut) > 0 {
		cfgDoc.Sources = sourcesOut
	}
	if len(view.Notes) > 0 || len(srcNames) > 0 {
		cfgDoc.Views = map[string]exportViewDoc{
			view.Name: {
				Description: view.Description,
				Notes:       view.Notes,
				Sources:     srcNames,
			},
		}
	}
	cfgBytes, err := yaml.Marshal(cfgDoc)
	if err != nil {
		return 0, markdown.ExportLinkPolicy{}, err
	}
	if _, err := fsx.WriteAtomic(stage.Root(), "bf.yaml", cfgBytes, fsx.FileModePrivate, true); err != nil {
		return 0, markdown.ExportLinkPolicy{}, err
	}

	if err := copyExportSchemas(store, stage, cfg, srcNames); err != nil {
		return 0, markdown.ExportLinkPolicy{}, err
	}
	policy, err := copyAndScrubNotesAndMemories(store, stage, cfg, notePaths, srcNames, view.ExcludeAttrs(), view.SourceFilters())
	if err != nil {
		return 0, markdown.ExportLinkPolicy{}, err
	}
	return countSurvivingNotes(stage, notePaths), policy, nil
}

func copyExportSchemas(store, stage *fsx.Store, cfg *config.Config, srcNames []string) error {
	stems := map[string]bool{}
	for _, d := range model.DefaultNoteDirs {
		stems[d] = true
	}
	for _, src := range srcNames {
		stems[cfg.EffectiveSourceSchema(src)] = true
	}
	for stem := range stems {
		rel := "schemas/" + stem + ".json"
		raw, err := fsx.ReadRegular(store.Root(), rel, model.MaxSchema, false)
		if err != nil {
			if fsx.IsNotExist(err) {
				continue
			}
			return err
		}
		if _, err := fsx.WriteAtomic(stage.Root(), rel, raw, fsx.FileModePrivate, true); err != nil {
			return err
		}
	}
	return nil
}

func countSurvivingNotes(stage *fsx.Store, notePaths []string) int {
	n := 0
	for _, ref := range notePaths {
		if ok, _ := fsx.ExistsRegular(stage.Root(), ref); ok {
			n++
		}
	}
	return n
}

func copyAndScrubNotesAndMemories(
	store, stage *fsx.Store,
	cfg *config.Config,
	notePaths, srcNames []string,
	excludeAttrs map[string][]string,
	sourceFilters map[string]map[string]config.EventPredicate,
) (markdown.ExportLinkPolicy, error) {
	surviving, allowedNotes, allowedAnchors, order, err := scrubNotesByAttrsPhase(store, notePaths, excludeAttrs)
	if err != nil {
		return markdown.ExportLinkPolicy{}, err
	}
	allowedSources := make(map[string]bool, len(srcNames))
	for _, src := range srcNames {
		allowedSources[src] = true
	}
	allowedRecordRefs, err := collectAllowedRecordRefs(store, srcNames, excludeAttrs, sourceFilters)
	if err != nil {
		return markdown.ExportLinkPolicy{}, err
	}
	policy := markdown.ExportLinkPolicy{
		AllowedNotes:      allowedNotes,
		AllowedSources:    allowedSources,
		AllowedAnchors:    allowedAnchors,
		AllowedRecordRefs: allowedRecordRefs,
		SiblingRoots:      config.SiblingRelRoots(store.RootPath(), cfg),
	}
	for _, ref := range order {
		cleaned, err := markdown.ScrubOutOfViewLinks(surviving[ref], ref, policy)
		if err != nil {
			return markdown.ExportLinkPolicy{}, fmt.Errorf("%s: %w", ref, err)
		}
		if _, err := fsx.WriteAtomic(stage.Root(), ref, cleaned, fsx.FileModePrivate, true); err != nil {
			return markdown.ExportLinkPolicy{}, err
		}
	}
	if err := copyExportMemories(store, stage, srcNames, excludeAttrs, sourceFilters, policy); err != nil {
		return markdown.ExportLinkPolicy{}, err
	}
	return policy, nil
}

func collectAllowedRecordRefs(
	store *fsx.Store,
	srcNames []string,
	excludeAttrs map[string][]string,
	sourceFilters map[string]map[string]config.EventPredicate,
) (map[string]map[string]bool, error) {
	var out map[string]map[string]bool
	for _, src := range srcNames {
		srcFilter := sourceFilters[src]
		if len(excludeAttrs) == 0 && len(srcFilter) == 0 {
			continue
		}
		kept, exists, err := collectSourceAllowedRefs(store, src, excludeAttrs, srcFilter)
		if err != nil {
			return nil, err
		}
		if !exists {
			continue
		}
		if out == nil {
			out = map[string]map[string]bool{}
		}
		out[src] = kept
	}
	return out, nil
}

func collectSourceAllowedRefs(
	store *fsx.Store,
	src string,
	excludeAttrs map[string][]string,
	srcFilter map[string]config.EventPredicate,
) (map[string]bool, bool, error) {
	rel := "memories/" + src + ".jsonl"
	in, _, err := fsx.OpenRegularNoFollow(store.Root(), rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, false, nil
		}
		return nil, false, err
	}
	defer func() { _ = in.Close() }()
	kept := map[string]bool{}
	scanErr := fsx.ScanJSONLLines(in, model.MaxFile, func(_ int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		rec, err := model.DecodeJSONObjectStrict(trimmed, rel, false)
		if err != nil {
			return err
		}
		if memoryMatchesExcludeAttrs(rec, excludeAttrs) || (len(srcFilter) > 0 && !config.MatchesWhere(rec, srcFilter)) {
			return nil
		}
		if ref := model.StringField(rec, "ref"); ref != "" {
			kept[ref] = true
		} else if id := model.StringField(rec, "id"); id != "" {
			kept[src+":"+id] = true
		}
		return nil
	})
	if scanErr != nil {
		return nil, false, scanErr
	}
	return kept, true, nil
}

func verifyExportedLinks(stage *fsx.Store, notePaths, srcNames []string, policy markdown.ExportLinkPolicy) error {
	if err := verifyExportedCompiledNotes(stage, policy); err != nil {
		return err
	}
	for _, ref := range notePaths {
		raw, err := fsx.ReadRegular(stage.Root(), ref, model.MaxNote, true)
		if err != nil {
			if fsx.IsNotExist(err) {
				continue
			}
			return err
		}
		if err := markdown.VerifyExportedNoteRaw(raw, ref, policy); err != nil {
			return err
		}
	}
	for _, src := range srcNames {
		if err := verifyExportedMemoryLinks(stage, src, policy); err != nil {
			return err
		}
	}
	return nil
}

func verifyExportedCompiledNotes(stage *fsx.Store, policy markdown.ExportLinkPolicy) error {
	f, _, err := fsx.OpenRegularNoFollow(stage.Root(), model.NotesFile, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil
		}
		return err
	}
	defer func() { _ = f.Close() }()
	return fsx.ScanJSONLLines(f, model.MaxFile, func(_ int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		var rec model.Record
		if err := json.Unmarshal(trimmed, &rec); err != nil {
			return err
		}
		if rec.SupersededBy != "" && !policy.AllowedNotes[rec.SupersededBy] {
			return model.NewRuntimeError("export_link_leak", fmt.Sprintf("%s: out-of-view superseded_by %q survived export scrubbing", rec.Ref, rec.SupersededBy), nil)
		}
		for _, lk := range rec.Links {
			if !markdown.IsExportLinkAllowed(lk, policy) {
				return model.NewRuntimeError("export_link_leak", fmt.Sprintf("%s: out-of-view %s link %q survived export scrubbing", rec.Ref, lk.Kind, lk.To), nil)
			}
		}
		return nil
	})
}

func verifyExportedMemoryLinks(stage *fsx.Store, src string, policy markdown.ExportLinkPolicy) error {
	rel := "memories/" + src + ".jsonl"
	f, _, err := fsx.OpenRegularNoFollow(stage.Root(), rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil
		}
		return err
	}
	defer func() { _ = f.Close() }()
	return fsx.ScanJSONLLines(f, model.MaxFile, func(_ int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		rec, err := model.DecodeJSONObjectStrict(trimmed, rel, false)
		if err != nil {
			return err
		}
		return markdown.VerifyExportedRecordLinks(rec, rel, policy)
	})
}

func scrubNotesByAttrsPhase(store *fsx.Store, notePaths []string, excludeAttrs map[string][]string) (surviving map[string][]byte, allowedNotes map[string]bool, allowedAnchors map[string]map[string]bool, order []string, err error) {
	surviving = make(map[string][]byte, len(notePaths))
	allowedNotes = make(map[string]bool, len(notePaths))
	allowedAnchors = make(map[string]map[string]bool, len(notePaths))
	for _, ref := range notePaths {
		raw, rerr := fsx.ReadRegular(store.Root(), ref, model.MaxNote, false)
		if rerr != nil {
			return nil, nil, nil, nil, rerr
		}
		out := raw
		if len(excludeAttrs) > 0 {
			scrubbed, dropNote, serr := markdown.ScrubMarkdownByAttrs(raw, excludeAttrs)
			if serr != nil {
				return nil, nil, nil, nil, fmt.Errorf("%s: %w", ref, serr)
			}
			if dropNote {
				continue
			}
			out = scrubbed
		}
		surviving[ref] = out
		allowedNotes[ref] = true
		order = append(order, ref)
		allowedAnchors[ref] = collectSurvivingAnchors(ref, out)
	}
	return surviving, allowedNotes, allowedAnchors, order, nil
}

func collectSurvivingAnchors(ref string, raw []byte) map[string]bool {
	_, _, body, err := markdown.SplitFrontmatter(raw, ref, false)
	if err != nil {
		return nil
	}
	secs := markdown.ParseMarkdownSections(body)
	ancs := make(map[string]bool, len(secs))
	for _, s := range secs {
		if s.ID != "" {
			ancs[s.ID] = true
		}
	}
	return ancs
}

func copyExportMemories(
	store, stage *fsx.Store,
	srcNames []string,
	excludeAttrs map[string][]string,
	sourceFilters map[string]map[string]config.EventPredicate,
	policy markdown.ExportLinkPolicy,
) error {
	for _, src := range srcNames {
		if err := copyOneExportMemory(store, stage, src, excludeAttrs, sourceFilters[src], policy); err != nil {
			return err
		}
	}
	return nil
}

func copyOneExportMemory(
	store, stage *fsx.Store,
	src string,
	excludeAttrs map[string][]string,
	srcFilter map[string]config.EventPredicate,
	policy markdown.ExportLinkPolicy,
) error {
	rel := "memories/" + src + ".jsonl"
	in, _, err := fsx.OpenRegularNoFollow(store.Root(), rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil
		}
		return err
	}
	defer func() { _ = in.Close() }()

	_, err = fsx.WriteAtomicStream(stage.Root(), rel, fsx.FileModePrivate, true, true, func(w io.Writer) error {
		return fsx.ScanJSONLLines(in, model.MaxFile, func(_ int64, line []byte) error {
			return writeFilteredExportLine(w, rel, line, excludeAttrs, srcFilter, policy)
		})
	})
	return err
}

func writeFilteredExportLine(
	w io.Writer,
	rel string,
	line []byte,
	excludeAttrs map[string][]string,
	srcFilter map[string]config.EventPredicate,
	policy markdown.ExportLinkPolicy,
) error {
	trimmed := bytes.TrimSpace(line)
	if len(trimmed) == 0 {
		return nil
	}
	rec, err := model.DecodeJSONObjectStrict(trimmed, rel, false)
	if err != nil {
		return err
	}
	if memoryMatchesExcludeAttrs(rec, excludeAttrs) {
		return nil
	}
	if len(srcFilter) > 0 && !config.MatchesWhere(rec, srcFilter) {
		return nil
	}
	outBytes := trimmed
	if markdown.ScrubRecordOutOfViewLinks(rec, policy) {
		encoded, err := model.EncodeJSON(rec)
		if err != nil {
			return err
		}
		outBytes = encoded
	}
	if _, err := w.Write(outBytes); err != nil {
		return err
	}
	_, err = w.Write([]byte{'\n'})
	return err
}

func writeSourceFiltersFingerprint(write func(parts ...string), filters map[string]map[string]config.EventPredicate) {
	if len(filters) == 0 {
		return
	}
	srcKeys := make([]string, 0, len(filters))
	for src := range filters {
		srcKeys = append(srcKeys, src)
	}
	slices.Sort(srcKeys)
	for _, src := range srcKeys {
		where := filters[src]
		fieldKeys := make([]string, 0, len(where))
		for field := range where {
			fieldKeys = append(fieldKeys, field)
		}
		slices.Sort(fieldKeys)
		for _, field := range fieldKeys {
			pred := where[field]
			switch pred.Kind {
			case "eq":
				write("sf", src, field, "eq", typedScalarToken(pred.Value))
			case "in":
				parts := make([]string, 0, 4+len(pred.InVals))
				parts = append(parts, "sf", src, field, "in")
				for _, v := range pred.InVals {
					parts = append(parts, typedScalarToken(v))
				}
				write(parts...)
			case "prefix":
				write("sf", src, field, "prefix", pred.Prefix)
			case "exists":
				write("sf", src, field, "exists", strconv.FormatBool(pred.Exists))
			default:
				write("sf", src, field, pred.Kind)
			}
		}
	}
}

func typedScalarToken(v any) string {
	switch x := v.(type) {
	case nil:
		return "null"
	case bool:
		return "bool:" + strconv.FormatBool(x)
	case int:
		return "int64:" + strconv.FormatInt(int64(x), 10)
	case int64:
		return "int64:" + strconv.FormatInt(x, 10)
	case float64:
		return "float64:" + strconv.FormatFloat(x, 'g', -1, 64)
	case string:
		return "str:" + x
	default:
		return fmt.Sprintf("other:%T:%v", v, v)
	}
}

func memoryMatchesExcludeAttrs(rec map[string]any, excludeAttrs map[string][]string) bool { //allow:dynamic-map matches arbitrary record frontmatter attributes
	if len(excludeAttrs) == 0 {
		return false
	}
	if attrsMap, ok := rec["attributes"].(map[string]any); ok && markdown.AnyAttrsMatch(attrsMap, excludeAttrs) { //allow:dynamic-map matches arbitrary record frontmatter attributes
		return true
	}
	return markdown.AnyAttrsMatch(rec, excludeAttrs)
}
