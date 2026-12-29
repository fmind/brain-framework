// Package health implements read-only brain verification (check), health and
// loop status inspection (status), and unified diagnostics (doctor).
package health

import (
	"context"
	"fmt"
	"os"
	"slices"
	"strings"
	"syscall"

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/records"
	"github.com/fmind/brain-framework/v45/internal/state"
)

const (
	maxAuditDepth   = 64
	maxSectionLines = 100_000
)

var validCheckScopes = map[string]bool{
	"config":   true,
	"loops":    true,
	"notes":    true,
	"memories": true,
}

var managedBFSubdirs = []string{"cache", "state", "locks"}

// CheckIssue is one structured diagnostic emitted by bf check.
type CheckIssue struct {
	Kind    string `json:"kind"`
	Ref     string `json:"ref,omitempty"`
	Message string `json:"message"`
	Hint    string `json:"hint,omitempty"`
}

// CheckOptions configures bf check.
type CheckOptions struct {
	Only            []string
	Strict          bool
	Citations       bool
	MaxSectionLines int
	MaxSectionBytes int
}

// CheckResult is the top-level bf check JSON envelope.
type CheckResult struct {
	OK            bool           `json:"ok"`
	Brain         string         `json:"brain"`
	Root          string         `json:"root"`
	Strict        bool           `json:"strict,omitzero"`
	Scopes        []string       `json:"scopes"`
	Notes         int            `json:"notes"`
	Records       int            `json:"records"`
	ErrorCount    int            `json:"error_count"`
	WarningCount  int            `json:"warning_count"`
	AdvisoryCount int            `json:"advisory_count,omitzero"`
	ByKind        map[string]int `json:"by_kind,omitempty"`
	Errors        []CheckIssue   `json:"errors"`
	Warnings      []CheckIssue   `json:"warnings"`
	Advisories    []CheckIssue   `json:"advisories,omitempty"`
}

type issueCollector struct {
	errors     []CheckIssue
	warnings   []CheckIssue
	advisories []CheckIssue
	byKind     map[string]int
	seen       map[string]bool
}

func newIssueCollector() *issueCollector {
	return &issueCollector{
		byKind: map[string]int{},
		seen:   map[string]bool{},
	}
}

func (c *issueCollector) add(dst *[]CheckIssue, kind, ref, msg, hint string) {
	if msg == "" {
		return
	}
	key := kind + "\x00" + ref + "\x00" + msg
	if c.seen[key] {
		return
	}
	c.seen[key] = true
	*dst = append(*dst, CheckIssue{Kind: kind, Ref: ref, Message: msg, Hint: hint})
	c.byKind[kind]++
}

func (c *issueCollector) err(kind, ref, msg, hint string) {
	c.add(&c.errors, kind, ref, msg, hint)
}

func (c *issueCollector) warn(kind, ref, msg, hint string) {
	c.add(&c.warnings, kind, ref, msg, hint)
}

func (c *issueCollector) advisory(kind, ref, msg, hint string) {
	c.add(&c.advisories, kind, ref, msg, hint)
}

// Check runs strictly read-only verification across config, loops, notes, and memories.
func Check(ctx context.Context, store *fsx.Store, cfg *config.Config, opts CheckOptions) (CheckResult, error) {
	scopes, scopeSet, err := resolveCheckScopes(opts.Only)
	if err != nil {
		return CheckResult{}, err
	}
	maxLines := opts.MaxSectionLines
	if maxLines == 0 {
		maxLines = cfg.Check.MaxSectionLines
	}
	maxBytes := opts.MaxSectionBytes
	if maxBytes == 0 {
		maxBytes = cfg.Check.MaxSectionBytes
	}
	if maxLines < 0 || maxLines > maxSectionLines {
		return CheckResult{}, model.NewUsageError("--max-section-lines must be 1..100000")
	}
	if maxBytes < 0 || maxBytes > model.MaxNote {
		return CheckResult{}, model.NewUsageError(fmt.Sprintf("--max-section-bytes must be 1..%d", model.MaxNote))
	}

	issues := newIssueCollector()
	validators := map[string]*jsonschema.Resolved{}
	loadAllSchemaValidators(store, validators, issues)

	if scopeSet["config"] {
		auditFSState(store, issues)
		checkDeclaredSources(cfg, validators, issues)
	}
	if scopeSet["loops"] {
		checkLoops(store, cfg, validators, issues)
	}
	if scopeSet["config"] || scopeSet["loops"] {
		tailKind := "config"
		if !scopeSet["config"] {
			tailKind = "loop"
		}
		auditLogsTail(store, tailKind, issues)
		auditEventsTail(store, tailKind, issues)
	}

	sourceRefs := map[string]map[string]bool{}
	forgottenMap := map[string]map[string]bool{}
	knownAliases := map[string]bool{}
	recCount := 0
	if scopeSet["memories"] {
		recCount = checkMemories(store, cfg, validators, sourceRefs, forgottenMap, knownAliases, scopeSet["notes"], issues)
		checkUnusedDeclarations(cfg, validators, sourceRefs, forgottenMap, issues)
	}

	notesCount := 0
	if scopeSet["notes"] {
		notesCount = checkNotes(ctx, store, cfg, validators, opts, maxLines, maxBytes, sourceRefs, forgottenMap, knownAliases, scopeSet["memories"], issues)
	}

	ok := len(issues.errors) == 0 && (!opts.Strict || len(issues.warnings) == 0)
	errs := issues.errors
	if errs == nil {
		errs = []CheckIssue{}
	}
	warns := issues.warnings
	if warns == nil {
		warns = []CheckIssue{}
	}
	return CheckResult{
		OK:            ok,
		Brain:         cfg.Name,
		Root:          store.RootPath(),
		Strict:        opts.Strict,
		Scopes:        scopes,
		Notes:         notesCount,
		Records:       recCount,
		ErrorCount:    len(errs),
		WarningCount:  len(warns),
		AdvisoryCount: len(issues.advisories),
		ByKind:        issues.byKind,
		Errors:        errs,
		Warnings:      warns,
		Advisories:    issues.advisories,
	}, nil
}

func resolveCheckScopes(only []string) ([]string, map[string]bool, error) {
	if len(only) == 0 {
		scopes := []string{"config", "loops", "notes", "memories"}
		return scopes, map[string]bool{"config": true, "loops": true, "notes": true, "memories": true}, nil
	}
	set := map[string]bool{}
	var out []string
	for _, s := range only {
		clean := strings.TrimSpace(strings.ToLower(s))
		if !validCheckScopes[clean] {
			return nil, nil, model.NewUsageError(fmt.Sprintf("invalid --only scope %q (expected config, loops, notes, or memories)", s))
		}
		if !set[clean] {
			set[clean] = true
			out = append(out, clean)
		}
	}
	slices.Sort(out)
	return out, set, nil
}

func loadAllSchemaValidators(store *fsx.Store, out map[string]*jsonschema.Resolved, issues *issueCollector) {
	entries, err := readDirSafe(store, "schemas")
	if err != nil {
		if !fsx.IsNotExist(err) {
			issues.err("schema", "schemas", "schemas: "+err.Error(), "")
		}
		return
	}
	for _, e := range entries {
		name := e.Name()
		rel := "schemas/" + name
		if e.IsDir() || !strings.HasSuffix(name, ".json") {
			issues.err("schema", rel, rel+": schemas/ holds only flat <source>.json files", "")
			continue
		}
		stem := strings.TrimSuffix(name, ".json")
		if !model.NameRe.MatchString(stem) || model.ReservedSources[stem] {
			issues.err("schema", rel, fmt.Sprintf("%s: invalid or reserved schema name %q", rel, stem), "")
			continue
		}
		sch, _, serr := records.LoadOptionalSourceSchema(store, stem)
		if serr != nil {
			issues.err("schema", rel, serr.Error(), "")
			continue
		}
		if sch != nil {
			out[stem] = sch
		}
	}
}

func checkDeclaredSources(cfg *config.Config, validators map[string]*jsonschema.Resolved, issues *issueCollector) {
	for src, spec := range cfg.Sources {
		if spec.Schema != "" {
			if _, ok := validators[spec.Schema]; !ok {
				issues.err("schema", "bf.yaml", fmt.Sprintf("sources.%s: explicit schema schemas/%s.json not found", src, spec.Schema), "")
			}
		}
	}
}

func checkLoops(store *fsx.Store, cfg *config.Config, validators map[string]*jsonschema.Resolved, issues *issueCollector) {
	for name, lp := range cfg.Loops {
		if lp.Ingest != nil && lp.Ingest.Schema != "" {
			if _, ok := validators[lp.Ingest.Schema]; !ok {
				issues.err("schema", "bf.yaml", fmt.Sprintf("loops.%s: explicit schema schemas/%s.json not found", name, lp.Ingest.Schema), "")
			}
		}
		if !lp.Enabled {
			continue
		}
		argv, err := config.ResolveLoopArgv(lp)
		if err != nil {
			issues.err("loop", "loops."+name, err.Error(), "Set run: on the loop or its group.")
			continue
		}
		if err := config.ValidateLoopExecutable(store, argv[0]); err != nil {
			issues.err("loop", "loops."+name, err.Error(), "Ensure run[0] exists, is owned by you, is executable, and is not group/world-writable.")
		}
	}
}

func auditFSState(store *fsx.Store, issues *issueCollector) {
	auditPrivateDir(store, ".bf", issues)
	for _, sub := range managedBFSubdirs {
		auditPrivateDir(store, ".bf/"+sub, issues)
	}
	auditPrivateDir(store, ".bf/state/loops", issues)
	auditPrivateDir(store, "memories", issues)
	auditPrivateDir(store, "logs", issues)
	auditActionIO(store, "actions", 0, issues)
}

func auditPrivateDir(store *fsx.Store, rel string, issues *issueCollector) {
	f, err := store.Root().OpenFile(rel, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_DIRECTORY, 0)
	if err != nil {
		if fsx.IsNotExist(err) {
			return
		}
		if isSymlinkOpenErr(err) {
			issues.err("config", rel, rel+": symlinks are not allowed in private state", "")
		} else {
			issues.err("config", rel, rel+": unreadable or non-directory private state", "")
		}
		return
	}
	defer func() { _ = f.Close() }()
	info, err := f.Stat()
	if err != nil {
		issues.err("config", rel, rel+": unreadable directory", "")
		return
	}
	warnModeInfo(info, rel, "0700", "config", issues)
}

func auditLogsTail(store *fsx.Store, issueKind string, issues *issueCollector) {
	entries, err := readDirSafe(store, "logs")
	if err != nil {
		if !fsx.IsNotExist(err) {
			issues.err(issueKind, "logs", "logs: "+err.Error(), "")
		}
		return
	}
	for _, e := range entries {
		name := e.Name()
		if !strings.HasSuffix(name, ".jsonl") {
			continue
		}
		rel := "logs/" + name
		f, info, err := fsx.OpenRegularNoFollow(store.Root(), rel, false)
		if err != nil {
			issues.err(issueKind, rel, rel+": "+err.Error(), "")
			continue
		}
		_ = f.Close()
		warnModeInfo(info, rel, "0600", "config", issues)
		stem := strings.TrimSuffix(name, ".jsonl")
		issue, ierr := state.LoopLogConfig(stem).InspectTail(store.Root())
		if ierr != nil {
			if !fsx.IsNotExist(ierr) {
				issues.err(issueKind, rel, rel+": "+ierr.Error(), "")
			}
			continue
		}
		if issue.HasCorruption {
			issues.warn(issueKind, rel, fmt.Sprintf("%s: %s (will self-heal on next append)", rel, describeTailIssue(issue)), "")
		}
	}
}

func auditEventsTail(store *fsx.Store, issueKind string, issues *issueCollector) {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), state.EventsRel, false)
	if err != nil {
		if !fsx.IsNotExist(err) {
			issues.err(issueKind, state.EventsRel, state.EventsRel+": "+err.Error(), "")
		}
		return
	}
	_ = f.Close()
	warnModeInfo(info, state.EventsRel, "0600", "config", issues)
	issue, err := (fsx.JSONLLog{Rel: state.EventsRel}).InspectTail(store.Root())
	if err != nil {
		if !fsx.IsNotExist(err) {
			issues.err(issueKind, state.EventsRel, state.EventsRel+": "+err.Error(), "")
		}
		return
	}
	if issue.HasCorruption {
		issues.warn(issueKind, state.EventsRel, fmt.Sprintf("%s: %s (will self-heal on next append)", state.EventsRel, describeTailIssue(issue)), "")
	}
}

func describeTailIssue(issue fsx.TailIssue) string {
	var parts []string
	if issue.HasNUL {
		parts = append(parts, "NUL bytes")
	}
	if issue.CorruptLines > 0 {
		parts = append(parts, fmt.Sprintf("%d malformed JSONL line(s)", issue.CorruptLines))
	}
	if issue.MissingLF {
		parts = append(parts, "missing trailing newline")
	}
	if len(parts) == 0 {
		return "tail corruption detected"
	}
	return "tail corruption detected: " + strings.Join(parts, ", ")
}

func auditActionIO(store *fsx.Store, rel string, depth int, issues *issueCollector) {
	if depth > maxAuditDepth {
		issues.err("config", rel, rel+": directory depth exceeds limit", "")
		return
	}
	entries, err := readDirSafe(store, rel)
	if err != nil {
		if !fsx.IsNotExist(err) {
			issues.err("config", rel, rel+": "+err.Error(), "")
		}
		return
	}
	for _, e := range entries {
		name := e.Name()
		child := rel + "/" + name
		info, err := store.Root().Lstat(child)
		if err != nil {
			if !fsx.IsNotExist(err) {
				issues.err("config", child, child+": "+err.Error(), "")
			}
			continue
		}
		if info.Mode()&os.ModeSymlink != 0 {
			issues.err("config", child, child+": symlinks are not allowed", "")
			continue
		}
		if !info.IsDir() {
			continue
		}
		lower := strings.ToLower(name)
		if depth >= 1 && (lower == "inputs" || lower == "outputs") {
			auditPrivateDirRecursive(store, child, depth+1, issues)
			continue
		}
		auditActionIO(store, child, depth+1, issues)
	}
}

func auditPrivateDirRecursive(store *fsx.Store, rel string, depth int, issues *issueCollector) {
	if depth > maxAuditDepth {
		issues.err("config", rel, rel+": directory depth exceeds limit", "")
		return
	}
	auditPrivateDir(store, rel, issues)
	entries, err := readDirSafe(store, rel)
	if err != nil {
		if !fsx.IsNotExist(err) {
			issues.err("config", rel, rel+": "+err.Error(), "")
		}
		return
	}
	for _, e := range entries {
		name := e.Name()
		child := rel + "/" + name
		info, err := store.Root().Lstat(child)
		if err != nil {
			if !fsx.IsNotExist(err) {
				issues.err("config", child, child+": "+err.Error(), "")
			}
			continue
		}
		if info.Mode()&os.ModeSymlink != 0 {
			issues.err("config", child, child+": symlinks are not allowed", "")
			continue
		}
		if info.IsDir() {
			auditPrivateDirRecursive(store, child, depth+1, issues)
			continue
		}
		if info.Mode().IsRegular() {
			warnModeInfo(info, child, "0600", "config", issues)
		}
	}
}

func warnModeInfo(info os.FileInfo, rel, modeStr, kind string, issues *issueCollector) {
	if err := fsx.CheckOwnerInfo(info, rel); err != nil {
		issues.err(kind, rel, rel+": must be owned by you", "")
		return
	}
	if info.Mode().Perm()&0o077 != 0 {
		issues.warn(kind, rel, fmt.Sprintf("%s: permissions should be %s", rel, modeStr), "Run chmod "+strings.TrimPrefix(modeStr, "0")+" "+rel)
	}
}

func readDirSafe(store *fsx.Store, rel string) ([]os.DirEntry, error) {
	return fsx.ReadDirNoFollow(store.Root(), rel, false)
}

func isSymlinkOpenErr(err error) bool {
	return strings.Contains(strings.ToLower(err.Error()), "too many levels of symbolic links") ||
		strings.Contains(strings.ToLower(err.Error()), "symlink")
}
