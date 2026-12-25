// Package markdown parses Markdown notes using a unified goldmark AST,
// normalizes universal links and frontmatter, extracts section byte
// spans, and handles read-time transformations and export attribute scrubbing.
package markdown

import (
	"fmt"
	"net/url"
	"path"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
)

var (
	// MetaKeyRe matches valid attr_list metadata keys.
	MetaKeyRe = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_.-]*$`)
	schemeRe  = regexp.MustCompile(`^([A-Za-z][A-Za-z0-9+.-]*):(.*)$`)

	urlSchemes         = map[string]bool{"https": true, "http": true, "mailto": true, "urn": true}
	forbiddenSchemes   = map[string]bool{"javascript": true, "data": true, "file": true, "vbscript": true, "tel": true, "bf": true}
	privateLinkRoots   = map[string]bool{"logs": true, "memories": true}
	safeDotenvTemplate = map[string]bool{".env.example": true, ".env.sample": true, ".env.template": true}
	privateDotSuffixes = []string{".local", ".key", ".pem", ".p12", ".pfx", ".jks", ".secret", ".secrets"}

	privateDotSegments = map[string]bool{
		".aws":             true,
		".bf":              true,
		".docker":          true,
		".ds_store":        true,
		".env":             true,
		".envrc":           true,
		".git":             true,
		".git-credentials": true,
		".gnupg":           true,
		".hg":              true,
		".kube":            true,
		".mise.local.toml": true,
		".netrc":           true,
		".npmrc":           true,
		".pgpass":          true,
		".private":         true,
		".pypirc":          true,
		".ssh":             true,
		".svn":             true,
		".vault-token":     true,
		".venv":            true,
	}
)

// ParsedLink holds a normalized universal reference.
type ParsedLink struct {
	To     string
	Kind   string // "note", "record", "brain", "url"
	Anchor string
	Host   string // sibling brain alias when Kind == "brain"
}

// ParseLinkOptions controls how relative and root-prefixed links resolve.
type ParseLinkOptions struct {
	BasePath               string // relative path of containing note (e.g. "projects/x.md")
	RelativeBase           bool   // true for prose links; false for CLI targets / frontmatter
	AllowRootSlash         bool   // true for frontmatter/CLI OKF leading "/" paths
	AllowBrainRootUnprefix bool   // true for frontmatter/CLI unprefixed "concepts/..."
	SiblingRoots           map[string]string
}

func hasSpaceOrControl(s string) bool {
	for _, r := range s {
		if unicode.IsSpace(r) || r < 0x20 || (r >= 0x7F && r <= 0x9F) {
			return true
		}
	}
	return false
}

// IsPrivateDotSegment reports whether segment represents a sensitive dotfile or secret file.
func IsPrivateDotSegment(segment string) bool {
	low := strings.ToLower(segment)
	if !strings.HasPrefix(low, ".") {
		return false
	}
	if privateDotSegments[low] {
		return true
	}
	if strings.HasPrefix(low, ".env.") && !safeDotenvTemplate[low] {
		return true
	}
	if strings.HasPrefix(low, ".private.") {
		return true
	}
	if strings.Contains(low, ".local.") {
		return true
	}
	for _, sfx := range privateDotSuffixes {
		if strings.HasSuffix(low, sfx) {
			return true
		}
	}
	return false
}

// IsActionIOPath reports whether p lies inside actions/*/**/{inputs,outputs}.
func IsActionIOPath(p string) bool {
	parts := strings.Split(p, "/")
	if len(parts) < 3 || !strings.EqualFold(parts[0], "actions") {
		return false
	}
	for _, seg := range parts[2:] {
		if strings.EqualFold(seg, "inputs") || strings.EqualFold(seg, "outputs") {
			return true
		}
	}
	return false
}

// IsAllowedNotePath reports whether p is a confined path inside concepts/, projects/, or actions/.
func IsAllowedNotePath(p string) bool {
	if fsx.ValidateRel(p) != nil || strings.ContainsAny(p, ":?") {
		return false
	}
	parts := strings.Split(p, "/")
	if !model.IsNoteDir(parts[0]) {
		return false
	}
	for _, seg := range parts {
		if strings.HasPrefix(seg, ".") {
			return false
		}
	}
	return !IsActionIOPath(p)
}

// IsCrossBrainNotePath reports whether p is allowed for cross-brain reads/links or views.
func IsCrossBrainNotePath(p string) bool {
	return IsAllowedNotePath(p)
}

// IsAllowedLinkPath reports whether p is a non-private tracked same-brain file path.
func IsAllowedLinkPath(p string) bool {
	if fsx.ValidateRel(p) != nil {
		return false
	}
	parts := strings.Split(p, "/")
	if privateLinkRoots[strings.ToLower(parts[0])] {
		return false
	}
	return !slices.ContainsFunc(parts, IsPrivateDotSegment) && !IsActionIOPath(p)
}

// ValidateURL validates https://, http://, mailto:, or urn: URLs.
func ValidateURL(raw, label string) (string, error) {
	cleaned, err := model.CleanInlineText(raw, label)
	if err != nil {
		return "", err
	}
	if model.HasInvisible(cleaned) || hasSpaceOrControl(cleaned) {
		return "", model.NewRuntimeError("invalid_url", label+" must not contain whitespace, control, or invisible characters", nil)
	}
	m := schemeRe.FindStringSubmatch(cleaned)
	if len(m) == 0 || !urlSchemes[m[1]] {
		return "", model.NewRuntimeError("invalid_url", label+" must use https://, http://, mailto:, or urn:", nil)
	}
	if m[1] == "https" || m[1] == "http" {
		u, err := url.Parse(cleaned)
		if err != nil || !strings.HasPrefix(m[2], "//") || u.Host == "" {
			return "", model.NewRuntimeError("invalid_url", label+" must use https:// or http:// with a host", err)
		}
	} else if m[2] == "" {
		return "", model.NewRuntimeError("invalid_url", fmt.Sprintf("%s must be nonempty after %s:", label, m[1]), nil)
	}
	return cleaned, nil
}

// IsValidRecordID checks whether recID is safe as the right side of <source>:<id>.
func IsValidRecordID(recID string) bool {
	if recID == "" || strings.HasPrefix(recID, "//") || strings.Contains(recID, "#") {
		return false
	}
	if strings.Contains(recID, "?") && !strings.HasPrefix(strings.ToLower(recID), "https://") && !strings.HasPrefix(strings.ToLower(recID), "http://") {
		return false
	}
	return !hasSpaceOrControl(recID) && !model.HasInvisible(recID)
}

// ParseRecordRef splits "<source>:<id>" when valid and non-reserved.
func ParseRecordRef(ref string) (source, id string, ok bool) {
	src, rest, found := strings.Cut(ref, ":")
	if !found || !IsValidRecordID(rest) || !model.NameRe.MatchString(src) || model.ReservedMemorySources[src] {
		return "", "", false
	}
	return src, rest, true
}

// ParseLink normalizes a link or CLI target into ParsedLink across note, record, brain, or url.
func ParseLink(raw string, opts ParseLinkOptions) (ParsedLink, error) {
	target, err := model.CleanInlineText(raw, "link")
	if err != nil || target == "" {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", "link target must be non-empty", err)
	}
	if model.HasInvisible(target) {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", "link target contains invisible characters", nil)
	}
	if strings.Contains(target, "?rel=") || strings.Contains(target, "&rel=") {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", "legacy ?rel= query strings are forbidden; use frontmatter links: {to, rel}", nil)
	}
	if strings.HasPrefix(target, "bf://") {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", "legacy bf:// URIs are forbidden; use relative paths or source:id", nil)
	}

	// Check URL / record scheme before splitting #anchor.
	if pl, matched, err := parseSchemeLink(target); matched {
		return pl, err
	}

	basePart, anchor, hasAnchor := strings.Cut(target, "#")
	if hasAnchor && model.HasInvisible(anchor) {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", "link anchor contains invisible characters", nil)
	}
	if basePart == "" {
		if !hasAnchor || anchor == "" {
			return ParsedLink{}, model.NewRuntimeError("invalid_link", "empty link target", nil)
		}
		if opts.BasePath == "" {
			return ParsedLink{}, model.NewUsageError("bare #anchor requires a note path")
		}
		return ParsedLink{To: opts.BasePath, Kind: "note", Anchor: anchor}, nil
	}
	if decoded, err := url.PathUnescape(basePart); err == nil {
		basePart = decoded
	}
	if strings.Contains(basePart, "\\") || strings.ContainsRune(basePart, 0) {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", fmt.Sprintf("invalid link path %q", raw), nil)
	}
	return resolvePathLink(basePart, anchor, opts)
}

func parseSchemeLink(target string) (ParsedLink, bool, error) {
	m := schemeRe.FindStringSubmatch(target)
	if m == nil {
		return ParsedLink{}, false, nil
	}
	scheme := strings.ToLower(m[1])
	if forbiddenSchemes[scheme] {
		return ParsedLink{}, true, model.NewRuntimeError("invalid_link", fmt.Sprintf("forbidden link scheme %q", scheme), nil)
	}
	if urlSchemes[scheme] {
		if m[1] != scheme {
			return ParsedLink{}, true, model.NewRuntimeError("invalid_link", fmt.Sprintf("URL scheme %q must be lowercase", m[1]), nil)
		}
		cleaned, err := ValidateURL(target, "url")
		if err != nil {
			return ParsedLink{}, true, err
		}
		return ParsedLink{To: cleaned, Kind: "url"}, true, nil
	}
	// Reject other scheme:// forms.
	if strings.HasPrefix(m[2], "//") {
		return ParsedLink{}, true, model.NewRuntimeError("invalid_link", fmt.Sprintf("unsupported link scheme %q", m[1]), nil)
	}
	if src, id, ok := ParseRecordRef(target); ok {
		return ParsedLink{To: src + ":" + id, Kind: "record"}, true, nil
	}
	if strings.Contains(target, "://") {
		return ParsedLink{}, true, model.NewRuntimeError("invalid_link", fmt.Sprintf("invalid scheme in link %q", target), nil)
	}
	return ParsedLink{}, false, nil
}

func resolvePathLink(basePart, anchor string, opts ParseLinkOptions) (ParsedLink, error) {
	if strings.HasPrefix(basePart, "/") {
		if !opts.AllowRootSlash {
			return ParsedLink{}, model.NewRuntimeError("invalid_link", fmt.Sprintf("leading slash link %q is forbidden in Markdown prose; use relative paths", basePart), nil)
		}
		trimmed := strings.TrimPrefix(path.Clean(basePart), "/")
		if !IsAllowedLinkPath(trimmed) {
			return ParsedLink{}, model.NewRuntimeError("invalid_link", fmt.Sprintf("disallowed link target %q", basePart), nil)
		}
		return ParsedLink{To: trimmed, Kind: "note", Anchor: anchor}, nil
	}
	// Relative prose link from a note directory.
	if opts.RelativeBase && opts.BasePath != "" {
		return resolveRelativeFromNote(basePart, anchor, opts)
	}
	// Explicit sibling brain alias syntax (<alias>/<note>) at CLI/frontmatter level.
	if !opts.RelativeBase {
		if pl, ok, err := tryAliasSiblingPath(basePart, anchor, opts.SiblingRoots); ok {
			return pl, err
		}
	}
	if strings.HasPrefix(basePart, "../") {
		return matchSiblingEscape(basePart, anchor, opts.SiblingRoots)
	}
	norm := path.Clean(basePart)
	if !opts.AllowBrainRootUnprefix && isUnprefixedBrainShortcut(norm) && opts.BasePath != "" {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", fmt.Sprintf("unprefixed brain-root path %q is forbidden in prose", basePart), nil)
	}
	if !IsAllowedLinkPath(norm) {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", fmt.Sprintf("disallowed link target %q", basePart), nil)
	}
	return ParsedLink{To: norm, Kind: "note", Anchor: anchor}, nil
}

func tryAliasSiblingPath(basePart, anchor string, siblingRoots map[string]string) (ParsedLink, bool, error) {
	if siblingRoots == nil {
		return ParsedLink{}, false, nil
	}
	alias, rest, ok := strings.Cut(basePart, "/")
	if !ok || model.IsNoteDir(alias) {
		return ParsedLink{}, false, nil
	}
	if _, declared := siblingRoots[alias]; !declared {
		return ParsedLink{}, false, nil
	}
	normRest := path.Clean(rest)
	if !IsCrossBrainNotePath(normRest) {
		return ParsedLink{}, true, model.NewUsageError(fmt.Sprintf("disallowed cross-brain path %q", basePart))
	}
	return ParsedLink{To: normRest, Kind: "brain", Host: alias, Anchor: anchor}, true, nil
}

func resolveRelativeFromNote(basePart, anchor string, opts ParseLinkOptions) (ParsedLink, error) {
	baseDir := path.Dir(opts.BasePath)
	if baseDir == "." {
		baseDir = ""
	}
	joined := path.Clean(path.Join(baseDir, basePart))
	if joined == ".." || strings.HasPrefix(joined, "../") {
		return matchSiblingEscape(joined, anchor, opts.SiblingRoots)
	}
	// Catch accidental unprefixed brain-root shortcuts in prose (e.g. "concepts/foo.md" from "projects/bar.md").
	if !strings.HasPrefix(basePart, "./") && !strings.HasPrefix(basePart, "../") && isUnprefixedBrainShortcut(basePart) && baseDir != "" {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", fmt.Sprintf("prose link %q must be file-relative (use ../%s)", basePart, basePart), nil)
	}
	if !IsAllowedLinkPath(joined) {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", fmt.Sprintf("disallowed link target %q", basePart), nil)
	}
	return ParsedLink{To: joined, Kind: "note", Anchor: anchor}, nil
}

func matchSiblingEscape(joined, anchor string, siblingRoots map[string]string) (ParsedLink, error) {
	bestAlias := ""
	bestPrefix := ""
	for alias, relRoot := range siblingRoots {
		if relRoot == "" || relRoot == "." {
			continue
		}
		pfx := strings.TrimSuffix(relRoot, "/") + "/"
		if strings.HasPrefix(joined, pfx) && len(pfx) > len(bestPrefix) {
			bestAlias = alias
			bestPrefix = pfx
		}
	}
	if bestAlias == "" {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", fmt.Sprintf("link %q escapes brain root", joined), nil)
	}
	sibRel := strings.TrimPrefix(joined, bestPrefix)
	if !IsCrossBrainNotePath(sibRel) {
		return ParsedLink{}, model.NewRuntimeError("invalid_link", fmt.Sprintf("cross-brain link %q must target concepts/, projects/, or actions/ outside inputs/outputs", joined), nil)
	}
	return ParsedLink{To: sibRel, Kind: "brain", Host: bestAlias, Anchor: anchor}, nil
}

func isUnprefixedBrainShortcut(p string) bool {
	head, _, _ := strings.Cut(p, "/")
	return model.IsNoteDir(head)
}

// NormalizeTags validates, deduplicates, and trims tag values.
func NormalizeTags(raw any) ([]string, error) {
	if raw == nil {
		return nil, nil
	}
	arr, ok := raw.([]any)
	if !ok {
		return nil, model.NewRuntimeError("invalid_tags", "tags must be a list", nil)
	}
	if len(arr) > 200 {
		return nil, model.NewRuntimeError("invalid_tags", "tags exceeds 200 items", nil)
	}
	out := make([]string, 0, len(arr))
	seen := make(map[string]bool, len(arr))
	for _, item := range arr {
		var s string
		switch tv := item.(type) {
		case string:
			s = strings.TrimSpace(tv)
		case int64:
			s = strconv.FormatInt(tv, 10)
		case float64:
			s = fmt.Sprintf("%g", tv)
		default:
			return nil, model.NewRuntimeError("invalid_tags", "tag values must be strings or numbers", nil)
		}
		if s == "" || len(s) > 128 || hasSpaceOrControl(s) || model.HasInvisible(s) || strings.ContainsAny(s, `/\`) {
			return nil, model.NewRuntimeError("invalid_tags", fmt.Sprintf("invalid tag %q", s), nil)
		}
		if !seen[s] {
			seen[s] = true
			out = append(out, s)
		}
	}
	return out, nil
}

// AliasVariants returns the exact non-empty alias (no urn: doubling).
func AliasVariants(alias string) []string {
	if alias == "" {
		return nil
	}
	return []string{alias}
}

// RecordLinkProblem validates a single link emitted on a sensor memory record.
func RecordLinkProblem(link model.Link) string {
	if link.To == "" {
		return "link missing 'to'"
	}
	if link.Kind != "note" && link.Kind != "record" && link.Kind != "brain" && link.Kind != "url" {
		return fmt.Sprintf("invalid link kind %q", link.Kind)
	}
	return ""
}
