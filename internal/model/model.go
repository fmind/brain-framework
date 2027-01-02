// Package model defines Brain Framework's core constants, record types,
// structured errors, canonical JSON codec, time/duration helpers, secret
// redaction, ASCII diacritic folding, and terminal anti-spoofing sanitization.
package model

import (
	"errors"
	"maps"
	"regexp"
	"slices"
	"strings"
)

const (
	// FormatVersion is the current bf.yaml format version.
	FormatVersion = "0.45"
	// IndexSchemaVersion is the current disposable SQLite FTS5 cache version.
	IndexSchemaVersion = 8
	// NotesFile is the canonical compiled notes JSONL file relative to the brain root.
	NotesFile = "memories/_notes.jsonl"

	// MaxFile bounds single JSONL reads and writes.
	MaxFile = 256 << 20
	// MaxBatch bounds bf ingest input payloads and child stdout.
	MaxBatch = 16 << 20
	// MaxNote bounds single Markdown notes and forgotten files.
	MaxNote = 4 << 20
	// MaxSchema bounds bf.yaml and user schema JSON files.
	MaxSchema = 1 << 20
	// MaxFiles bounds entries scanned in a single directory.
	MaxFiles = 100_000
	// MaxTotalFiles bounds total records scanned across a brain.
	MaxTotalFiles = 1_000_000
	// ScaleWarnRecords triggers a non-fatal scale advisory in bf check.
	ScaleWarnRecords = 20_000
	// ScaleWarnBytes triggers a non-fatal scale advisory in bf check.
	ScaleWarnBytes = 64 << 20
	// MaxJSONDepth bounds nested JSON object/array depth.
	MaxJSONDepth = 64
	// MaxReadTargets bounds batch bf read target counts.
	MaxReadTargets = 100
	// MaxQueryScopes bounds repeatable bf query --scope values.
	MaxQueryScopes = 100
	// MaxQueryLimit bounds bf query --limit.
	MaxQueryLimit = 5000

	// ExitOK signals success.
	ExitOK = 0
	// ExitFail signals a runtime or validation failure.
	ExitFail = 1
	// ExitUsage signals invalid CLI usage or conflicting flags.
	ExitUsage = 2
	// ExitMiss signals a clean negative check (not seen, not suppressed, or cooldown inactive).
	ExitMiss = 3
	// ExitSkipped is the loop exit code indicating a clean skip.
	ExitSkipped = 10
	// ExitDeferred is the loop exit code (EX_TEMPFAIL) indicating transient deferral.
	ExitDeferred = 75
	// ExitSIGINT signals interruption by SIGINT.
	ExitSIGINT = 130
	// ExitSIGTERM signals termination by SIGTERM.
	ExitSIGTERM = 143
)

// DefaultNoteDirs lists the fixed top-level authored note folders.
var DefaultNoteDirs = []string{"concepts", "projects", "actions"}

// StructuralRels lists one-way structural link relations in bf review.
var StructuralRels = []string{"owner", "part-of", "depends-on", "resource", "superseded-by"}

// TerminalStatuses lists note lifecycle statuses excluded from staleness and due tasks.
var TerminalStatuses = []string{"deprecated", "done", "archived", "cancelled"}

// ReservedSources lists source names reserved by Brain Framework itself.
var ReservedSources = map[string]bool{
	"bf":       true,
	"memories": true,
	"notes":    true,
	"record":   true,
	"logs":     true,
	"schemas":  true,
	"evals":    true,
	"http":     true,
	"https":    true,
	"mailto":   true,
	"urn":      true,
}

// ReservedMemorySources extends ReservedSources with the fixed note folders.
var ReservedMemorySources = buildReservedMemorySources()

func buildReservedMemorySources() map[string]bool {
	out := make(map[string]bool, len(ReservedSources)+len(DefaultNoteDirs))
	maps.Copy(out, ReservedSources)
	for _, dir := range DefaultNoteDirs {
		out[dir] = true
	}
	return out
}

var (
	// NameRe matches valid brain, loop, group, view, pool, and source identifiers.
	NameRe = regexp.MustCompile(`^[a-z][a-z0-9-]{0,63}$`)
	// EventKindRe matches valid event kind names.
	EventKindRe = regexp.MustCompile(`^[a-z][a-z0-9._-]{0,127}$`)
	// EnvKeyRe matches POSIX environment variable names.
	EnvKeyRe = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)
)

// IsNoteDir reports whether dir is one of concepts, projects, or actions.
func IsNoteDir(dir string) bool {
	return slices.Contains(DefaultNoteDirs, dir)
}

// IsStructuralRel reports whether rel is a one-way structural edge.
func IsStructuralRel(rel string) bool {
	return slices.Contains(StructuralRels, rel)
}

// IsTerminalStatus reports whether status is in TerminalStatuses.
func IsTerminalStatus(status string) bool {
	return slices.Contains(TerminalStatuses, status)
}

// IsAllowedNotePath reports whether p is a confined note path inside
// concepts/, projects/, or actions/ outside actions/*/**/{inputs,outputs}.
func IsAllowedNotePath(p string) bool {
	if p == "" || strings.ContainsAny(p, ":?\\\x00") || strings.HasPrefix(p, "/") {
		return false
	}
	parts := strings.Split(p, "/")
	if len(parts) == 0 || !IsNoteDir(parts[0]) {
		return false
	}
	for i, seg := range parts {
		if seg == "" || seg == "." || seg == ".." || strings.HasPrefix(seg, ".") {
			return false
		}
		if parts[0] == "actions" && i >= 2 && (strings.EqualFold(seg, "inputs") || strings.EqualFold(seg, "outputs")) {
			return false
		}
	}
	return true
}

// DedupeStrings removes duplicate strings while preserving first-seen order.
func DedupeStrings(in []string) []string {
	if len(in) == 0 {
		return nil
	}
	seen := make(map[string]bool, len(in))
	out := make([]string, 0, len(in))
	for _, s := range in {
		if seen[s] {
			continue
		}
		seen[s] = true
		out = append(out, s)
	}
	return out
}

// AppError carries a stable machine error code, safe message, optional hint, and exit code.
type AppError struct {
	Code     string
	Message  string
	Hint     string
	ExitCode int
	Err      error
}

// NewUsageError constructs an exit-2 usage error.
func NewUsageError(msg string) *AppError {
	return &AppError{
		Code:     "usage_error",
		Message:  msg,
		Hint:     "Run with --help for usage.",
		ExitCode: ExitUsage,
	}
}

// NewRuntimeError constructs an exit-1 error with a machine code.
func NewRuntimeError(code, msg string, err error) *AppError {
	return &AppError{
		Code:     code,
		Message:  msg,
		ExitCode: ExitFail,
		Err:      err,
	}
}

// WithHint attaches an actionable hint and returns e.
func (e *AppError) WithHint(hint string) *AppError {
	if e != nil {
		e.Hint = hint
	}
	return e
}

// Error implements the error interface.
func (e *AppError) Error() string {
	return e.Message
}

// Unwrap returns the wrapped error if any.
func (e *AppError) Unwrap() error {
	return e.Err
}

// ExitCodeOf extracts the POSIX exit code from err, defaulting to ExitFail.
func ExitCodeOf(err error) int {
	if err == nil {
		return ExitOK
	}
	if appErr, ok := errors.AsType[*AppError](err); ok && appErr.ExitCode != 0 {
		return appErr.ExitCode
	}
	return ExitFail
}

// ErrorCodeOf extracts the machine error code and optional hint from err.
func ErrorCodeOf(err error) (code, hint string) {
	if appErr, ok := errors.AsType[*AppError](err); ok {
		if appErr.Code != "" {
			return appErr.Code, appErr.Hint
		}
		if appErr.ExitCode == ExitUsage {
			return "usage_error", "Run with --help for usage."
		}
	}
	return "runtime_error", ""
}

// Heading represents a compiled Markdown heading entry.
type Heading struct {
	ID    string            `json:"id"`
	Title string            `json:"title"`
	Level int               `json:"level"`
	Meta  map[string]string `json:"meta,omitempty"`
}

// Link represents a normalized outgoing link from a note or record.
type Link struct {
	To      string            `json:"to"`
	Kind    string            `json:"kind"`
	Anchor  string            `json:"anchor,omitempty"`
	Section string            `json:"section,omitempty"`
	Meta    map[string]string `json:"meta,omitempty"`
}

// Rel returns meta["rel"] when present.
func (l Link) Rel() string {
	if l.Meta == nil {
		return ""
	}
	return l.Meta["rel"]
}

// Task represents a compiled Markdown checklist item.
type Task struct {
	Text    string            `json:"text"`
	Done    bool              `json:"done"`
	Section string            `json:"section,omitempty"`
	Meta    map[string]string `json:"meta,omitempty"`
}

// Due returns meta["due"] when it looks like YYYY-MM-DD.
func (t Task) Due() string {
	if t.Meta == nil {
		return ""
	}
	if d := t.Meta["due"]; len(d) == 10 {
		return d
	}
	return ""
}

// Record is the canonical typed representation of compiled notes and memory records,
// preserving unknown and domain-specific fields via encoding/json/v2 ",embed".
type Record struct {
	ID            string         `json:"id,omitempty"`
	Ref           string         `json:"ref,omitempty"`
	Source        string         `json:"source,omitempty"`
	Kind          string         `json:"kind,omitempty"`
	Title         string         `json:"title,omitempty"`
	Description   string         `json:"description,omitempty"`
	Type          string         `json:"type,omitempty"`
	Status        string         `json:"status,omitempty"`
	Created       string         `json:"created,omitempty"`
	Updated       string         `json:"updated,omitempty"`
	IngestedAt    string         `json:"ingested_at,omitempty"`
	StaleAfter    string         `json:"stale_after,omitempty"`
	SupersededBy  string         `json:"superseded_by,omitempty"`
	URL           string         `json:"url,omitempty"`
	Entity        string         `json:"entity,omitempty"`
	Aliases       []string       `json:"aliases,omitempty"`
	Tags          []string       `json:"tags,omitempty"`
	ReviewAliases bool           `json:"review_aliases,omitzero"`
	SHA256        string         `json:"sha256,omitempty"`
	Text          string         `json:"text,omitempty"`
	Headings      []Heading      `json:"headings,omitempty"`
	Links         []Link         `json:"links,omitempty"`
	Tasks         []Task         `json:"tasks,omitempty"`
	Attributes    map[string]any `json:"attributes,omitempty"` //allow:dynamic-map Record holds extensible attributes and embedded extra fields
	Extra         map[string]any `json:",embed"`               //allow:dynamic-map Record holds extensible attributes and embedded extra fields
}

// EffectiveTS returns Updated when present, otherwise Created.
func (r Record) EffectiveTS() string {
	if r.Updated != "" {
		return r.Updated
	}
	return r.Created
}

// CombinedAliases returns Entity followed by unique non-empty Aliases in order.
func (r Record) CombinedAliases() []string {
	var out []string
	if r.Entity != "" {
		out = append(out, r.Entity)
	}
	for _, a := range r.Aliases {
		if a != "" && !slices.Contains(out, a) {
			out = append(out, a)
		}
	}
	return out
}

// StringField extracts a string value from m, returning "" if absent or wrong type.
func StringField(m map[string]any, key string) string { //allow:dynamic-map Record holds extensible attributes and embedded extra fields
	if m == nil {
		return ""
	}
	if s, ok := m[key].(string); ok {
		return s
	}
	return ""
}

// StringSlice extracts string elements from a []any or []string field.
func StringSlice(m map[string]any, key string) []string { //allow:dynamic-map Record holds extensible attributes and embedded extra fields
	if m == nil {
		return nil
	}
	switch v := m[key].(type) {
	case []string:
		return v
	case []any:
		out := make([]string, 0, len(v))
		for _, item := range v {
			if s, ok := item.(string); ok {
				out = append(out, s)
			}
		}
		return out
	default:
		return nil
	}
}
