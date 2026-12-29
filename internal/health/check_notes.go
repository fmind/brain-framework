package health

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"fmt"
	"strings"

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/index"
	"github.com/fmind/brain-framework/v45/internal/markdown"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/records"
)

type siblingCacheEntry struct {
	store   *fsx.Store
	cfg     *config.Config
	anchors map[string]map[string]bool
	err     error
}

func checkNotes(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	validators map[string]*jsonschema.Resolved,
	opts CheckOptions,
	maxLines, maxBytes int,
	sourceRefs, forgottenMap map[string]map[string]bool,
	knownAliases map[string]bool,
	memoriesChecked bool,
	issues *issueCollector,
) int {
	coreSch, err := records.CompileCoreSchema()
	if err != nil {
		issues.err("schema", "record.schema.json", err.Error(), "")
		return 0
	}
	authored, err := markdown.AuthoredNotes(store)
	if err != nil {
		issues.err("note", "", err.Error(), "")
		return 0
	}
	authoredSet := make(map[string]bool, len(authored))
	for _, ref := range authored {
		authoredSet[ref] = true
	}
	builtSHAs := loadBuiltNoteSHAs(store, authoredSet, issues)
	sibRoots := config.SiblingRelRoots(store.RootPath(), cfg)
	collectCit := opts.Citations || cfg.Check.CitationsAll || len(cfg.Check.CitationPrefixes) > 0
	anchorsByNote := map[string]map[string]bool{}
	var compiled []*markdown.CompiledNote

	for _, ref := range authored {
		cn := compileAndCheckNote(store, coreSch, validators, builtSHAs, sibRoots, collectCit, maxLines, maxBytes, ref, issues)
		if cn == nil {
			continue
		}
		anchorsByNote[ref] = cn.AnchorIDs
		for _, a := range cn.Record.CombinedAliases() {
			knownAliases[a] = true
		}
		compiled = append(compiled, cn)
	}

	rdr := index.OpenReader(ctx, store)
	defer func() { _ = rdr.Close() }()
	sibCache := map[string]*siblingCacheEntry{}
	defer func() {
		for _, ent := range sibCache {
			if ent.store != nil {
				_ = ent.store.Close()
			}
		}
	}()
	var citPrefixes map[string]bool
	if collectCit {
		citPrefixes = activeCitationPrefixes(store, cfg, opts, knownAliases)
	}
	for _, cn := range compiled {
		checkCompiledNoteLinks(ctx, store, cfg, rdr, sibCache, cn, authoredSet, anchorsByNote, sourceRefs, forgottenMap, knownAliases, memoriesChecked, issues)
		if collectCit {
			checkCompiledCitations(ctx, cfg, citPrefixes, cn, sourceRefs, forgottenMap, knownAliases, rdr, memoriesChecked, issues)
		}
	}
	return len(authored)
}

func activeCitationPrefixes(store *fsx.Store, cfg *config.Config, opts CheckOptions, knownAliases map[string]bool) map[string]bool {
	out := make(map[string]bool, len(cfg.Check.CitationPrefixes))
	for _, p := range cfg.Check.CitationPrefixes {
		out[p] = true
	}
	if !opts.Citations && !cfg.Check.CitationsAll {
		return out
	}
	knownMem, _ := records.KnownMemorySources(store, cfg, nil)
	for src := range knownMem {
		out[src] = true
	}
	for a := range knownAliases {
		if src, _, ok := markdown.ParseRecordRef(a); ok && src != "person" && src != "actor" {
			out[src] = true
		}
	}
	return out
}

func compileAndCheckNote(
	store *fsx.Store,
	coreSch *jsonschema.Resolved,
	validators map[string]*jsonschema.Resolved,
	builtSHAs map[string]string,
	sibRoots map[string]string,
	collectCit bool,
	maxLines, maxBytes int,
	ref string,
	issues *issueCollector,
) *markdown.CompiledNote {
	raw, err := fsx.ReadRegular(store.Root(), ref, model.MaxNote, false)
	if err != nil {
		issues.err("note", ref, fmt.Sprintf("%s: %v", ref, err), "")
		return nil
	}
	cn, err := markdown.CompileNote(ref, raw, sibRoots, collectCit)
	if err != nil {
		issues.err("note", ref, err.Error(), "")
		return nil
	}
	src, _, _ := strings.Cut(ref, "/")
	validateCompiledNote(coreSch, validators[src], cn, ref, issues)
	if builtSHA, exists := builtSHAs[ref]; !exists {
		issues.err("note", ref, ref+": unbuilt note", "Run bf build.")
	} else if builtSHA != cn.SHA256 {
		issues.err("note", ref, ref+": note changed since last bf build", "Run bf build.")
	}
	checkSectionLimits(ref, cn.RawBody, cn.Sections, maxLines, maxBytes, issues)
	return cn
}

func validateCompiledNote(coreSch, srcSch *jsonschema.Resolved, cn *markdown.CompiledNote, ref string, issues *issueCollector) {
	enc, err := model.EncodeJSON(cn.Record)
	if err != nil {
		issues.err("note", ref, err.Error(), "")
		return
	}
	var inst any
	if err := json.Unmarshal(enc, &inst); err != nil {
		issues.err("note", ref, err.Error(), "")
		return
	}
	if err := records.ValidatePrepared(coreSch, srcSch, inst, ref); err != nil {
		issues.err("note", ref, err.Error(), "")
	}
}

func loadBuiltNoteSHAs(store *fsx.Store, authoredSet map[string]bool, issues *issueCollector) map[string]string {
	out := map[string]string{}
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), model.NotesFile, false)
	if err != nil {
		if !fsx.IsNotExist(err) {
			issues.err("note", model.NotesFile, model.NotesFile+": "+err.Error(), "")
		}
		return out
	}
	defer func() { _ = f.Close() }()
	warnModeInfo(info, model.NotesFile, "0600", "note", issues)
	if err := fsx.ScanJSONLLines(f, model.MaxFile, func(_ int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		var hdr struct {
			Ref    string `json:"ref"`
			SHA256 string `json:"sha256"`
		}
		if err := json.Unmarshal(trimmed, &hdr); err != nil {
			issues.err("note", model.NotesFile, err.Error(), "Run bf build.")
			return nil
		}
		if hdr.Ref == "" || !authoredSet[hdr.Ref] {
			issues.err("note", hdr.Ref, fmt.Sprintf("%s: orphaned compiled note %q", model.NotesFile, hdr.Ref), "Run bf build.")
			return nil
		}
		if _, dup := out[hdr.Ref]; dup {
			issues.err("note", hdr.Ref, fmt.Sprintf("%s: duplicate compiled note %q", model.NotesFile, hdr.Ref), "Run bf build.")
			return nil
		}
		out[hdr.Ref] = hdr.SHA256
		return nil
	}); err != nil {
		issues.err("note", model.NotesFile, model.NotesFile+": "+err.Error(), "Run bf build.")
	}
	return out
}

func checkSectionLimits(ref, rawBody string, sections []markdown.SectionSpan, maxLines, maxBytes int, issues *issueCollector) {
	if maxLines <= 0 && maxBytes <= 0 {
		return
	}
	for _, s := range sections {
		leafBytes := max(0, s.LeafEnd-s.StartByte)
		leafLines := 0
		if s.StartByte >= 0 && s.LeafEnd <= len(rawBody) && s.LeafEnd >= s.StartByte {
			chunk := rawBody[s.StartByte:s.LeafEnd]
			leafLines = strings.Count(chunk, "\n")
			if chunk != "" && chunk[len(chunk)-1] != '\n' {
				leafLines++
			}
		}
		secRef := ref + "#" + s.ID
		if maxLines > 0 && leafLines > maxLines {
			issues.warn("note", secRef, fmt.Sprintf("%s: section has %d lines (limit %d)", secRef, leafLines, maxLines), "Split or tighten this section.")
		}
		if maxBytes > 0 && leafBytes > maxBytes {
			issues.warn("note", secRef, fmt.Sprintf("%s: section has %d bytes (limit %d)", secRef, leafBytes, maxBytes), "Split or tighten this section.")
		}
	}
}

func checkCompiledNoteLinks(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	rdr *index.Reader,
	sibCache map[string]*siblingCacheEntry,
	cn *markdown.CompiledNote,
	authoredSet map[string]bool,
	anchorsByNote map[string]map[string]bool,
	sourceRefs, forgottenMap map[string]map[string]bool,
	knownAliases map[string]bool,
	memoriesChecked bool,
	issues *issueCollector,
) {
	ref := cn.Record.Ref
	for _, lm := range cn.Record.Links {
		switch lm.Kind {
		case "note":
			checkNoteLinkTarget(store, ref, lm.To, lm.Anchor, authoredSet, anchorsByNote, issues)
		case "record":
			if lm.Anchor != "" {
				issues.err("link", ref, fmt.Sprintf("%s: record links do not support #anchor fragments (%s#%s)", ref, lm.To, lm.Anchor), "")
			}
			checkRecordTarget(ctx, store, cfg, rdr, ref, lm.To, sourceRefs, forgottenMap, knownAliases, memoriesChecked, issues)
		case "brain":
			checkBrainLinkTarget(store, cfg, sibCache, ref, lm.To, lm.Anchor, issues)
		}
	}
}

func checkNoteLinkTarget(store *fsx.Store, ref, to, anchor string, authoredSet map[string]bool, anchorsByNote map[string]map[string]bool, issues *issueCollector) {
	if !authoredSet[to] {
		if ok, _ := fsx.ExistsRegular(store.Root(), to); !ok {
			issues.err("link", ref, fmt.Sprintf("%s: broken note link %q", ref, to), "")
			return
		}
	}
	if anchor != "" {
		if ancs, ok := anchorsByNote[to]; ok && !ancs[anchor] {
			issues.err("link", ref, fmt.Sprintf("%s: broken anchor %s#%s", ref, to, anchor), "")
		}
	}
}

func checkBrainLinkTarget(store *fsx.Store, cfg *config.Config, sibCache map[string]*siblingCacheEntry, ref, to, anchor string, issues *issueCollector) {
	alias, sibRel, ok := strings.Cut(to, "/")
	if !ok {
		return
	}
	ent, cached := sibCache[alias]
	if !cached {
		sibStore, sibCfg, err := config.ResolveSibling(store, cfg, alias)
		ent = &siblingCacheEntry{store: sibStore, cfg: sibCfg, anchors: map[string]map[string]bool{}, err: err}
		sibCache[alias] = ent
	}
	if ent.err != nil {
		issues.err("link", ref, fmt.Sprintf("%s: %v", ref, ent.err), "")
		return
	}
	exists, _ := fsx.ExistsRegular(ent.store.Root(), sibRel)
	if !exists {
		issues.err("link", ref, fmt.Sprintf("%s: broken cross-brain link %q", ref, to), "")
		return
	}
	if anchor == "" {
		return
	}
	ancs, ok := ent.anchors[sibRel]
	if !ok {
		raw, err := fsx.ReadRegular(ent.store.Root(), sibRel, model.MaxNote, false)
		if err != nil {
			issues.err("link", ref, fmt.Sprintf("%s: unreadable cross-brain note %q", ref, to), "")
			return
		}
		cn, err := markdown.CompileNote(sibRel, raw, config.SiblingRelRoots(ent.store.RootPath(), ent.cfg), false)
		if err != nil {
			issues.err("link", ref, fmt.Sprintf("%s: invalid cross-brain note %q: %v", ref, to, err), "")
			return
		}
		ancs = cn.AnchorIDs
		ent.anchors[sibRel] = ancs
	}
	if !ancs[anchor] {
		issues.err("link", ref, fmt.Sprintf("%s: broken cross-brain anchor %s#%s", ref, to, anchor), "")
	}
}

func checkRecordTarget(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	rdr *index.Reader,
	origin, to string,
	sourceRefs, forgottenMap map[string]map[string]bool,
	knownAliases map[string]bool,
	memoriesChecked bool,
	issues *issueCollector,
) {
	if knownAliases[to] {
		return
	}
	src, _, ok := markdown.ParseRecordRef(to)
	if !ok {
		issues.err("link", origin, fmt.Sprintf("%s: invalid record link %q", origin, to), "")
		return
	}
	if fg := forgottenMap[src]; fg != nil && fg[to] {
		issues.warn("link", origin, fmt.Sprintf("%s: record link %q refers to forgotten record", origin, to), "")
		return
	}
	if refs, loaded := sourceRefs[src]; loaded {
		if !refs[to] {
			issues.err("link", origin, fmt.Sprintf("%s: broken record link %q", origin, to), "")
		}
		return
	}
	if !memoriesChecked && rdr.Available() {
		if fresh, ferr := rdr.IsFresh(cfg.SearchExcl, []string{src}); ferr == nil && fresh {
			if _, _, found, err := rdr.LookupRef(ctx, to); err == nil && found {
				return
			}
		}
	}
	if ok, _ := fsx.ExistsRegular(store.Root(), "memories/"+src+".jsonl"); !ok {
		issues.warn("link", origin, fmt.Sprintf("%s: record link %q source not found", origin, to), "")
		return
	}
	if !memoriesChecked {
		issues.warn("link", origin, fmt.Sprintf("%s: skipped full check for %q (--only notes)", origin, to), "Run bf check without --only notes.")
	}
}

func checkCompiledCitations(
	ctx context.Context,
	cfg *config.Config,
	citPrefixes map[string]bool,
	cn *markdown.CompiledNote,
	sourceRefs, forgottenMap map[string]map[string]bool,
	knownAliases map[string]bool,
	rdr *index.Reader,
	memoriesChecked bool,
	issues *issueCollector,
) {
	if len(citPrefixes) == 0 || len(cn.Citations) == 0 {
		return
	}
	linkedRecords := make(map[string]bool)
	for _, lk := range cn.Record.Links {
		if lk.Kind == "record" {
			linkedRecords[lk.To] = true
		}
	}
	ref := cn.Record.Ref
	for _, cit := range cn.Citations {
		src, id := cit[0], cit[1]
		if !citPrefixes[src] {
			continue
		}
		target := src + ":" + id
		if linkedRecords[target] || knownAliases[target] {
			continue
		}
		if fg := forgottenMap[src]; fg != nil && fg[target] {
			issues.warn("citation", ref, fmt.Sprintf("%s: citation %q refers to forgotten record", ref, target), "")
			continue
		}
		if citationExists(ctx, cfg, rdr, src, target, sourceRefs, memoriesChecked) {
			continue
		}
		issues.warn("citation", ref, fmt.Sprintf("%s: unresolved citation %q", ref, target), "")
	}
}

func citationExists(
	ctx context.Context,
	cfg *config.Config,
	rdr *index.Reader,
	src, target string,
	sourceRefs map[string]map[string]bool,
	memoriesChecked bool,
) bool {
	if refs, loaded := sourceRefs[src]; loaded && refs[target] {
		return true
	}
	if memoriesChecked || !rdr.Available() {
		return false
	}
	if fresh, ferr := rdr.IsFresh(cfg.SearchExcl, []string{src}); ferr == nil && fresh {
		if _, _, found, err := rdr.LookupRef(ctx, target); err == nil && found {
			return true
		}
	}
	if freshAll, ferr := rdr.IsFresh(cfg.SearchExcl, nil); ferr == nil && freshAll {
		if _, _, found, err := rdr.FindByAlias(ctx, []string{target}); err == nil && found {
			return true
		}
	}
	return false
}
