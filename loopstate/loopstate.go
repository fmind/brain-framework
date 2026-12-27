// Package loopstate manages confined per-loop decisions, seen references,
// and thread origin indexes for autonomous brain loops.
//
// Deprecated: brain-framework is a language-agnostic CLI; this Go SDK package
// will move to internal/ in v44. Invoke the bf CLI instead.
package loopstate

import (
	"cmp"
	"encoding/json/v2"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/fmind/brain-framework/v43/safeio" //nolint:staticcheck // SA1019: deprecated SDK package shares helpers with safeio until both move to internal/ in v44
)

// Default caps and retention limits for loop state files.
const (
	SeenMaxEntries              = 500
	SeenTTLDays                 = 14
	DecisionsMaxEntries         = 500
	MaxDecisionBlocks           = 10
	MaxThreadOrigins            = 500
	MaxThreadOriginsBytes int64 = 1 << 20

	seenFile          = "seen-refs.json"
	seenLock          = ".seen-refs.lock"
	decisionsFile     = "decisions.json"
	decisionsLock     = ".decisions.lock"
	threadOriginsFile = "thread-origins.json"
	threadOriginsLock = ".thread-origins.lock"
	decisionFenceOpen = "```loop-decision"
	decisionFenceEnd  = "```"
)

var (
	// NameRE validates loop names used for confined state directories.
	NameRE = regexp.MustCompile(`^[a-z][a-z0-9-]{0,31}$`)

	multiNewlineRE = sync.OnceValue(func() *regexp.Regexp { return regexp.MustCompile(`\n{3,}`) })

	instantLayouts = []string{
		time.RFC3339Nano,
		time.RFC3339,
		"2006-01-02T15:04:05.999999999-07:00",
		"2006-01-02T15:04:05-07:00",
		"2006-01-02 15:04:05.999999999Z07:00",
		"2006-01-02 15:04:05Z07:00",
	}
)

// Instant parses an ISO-8601 timestamp string requiring an explicit timezone.
func Instant(value string) (time.Time, error) {
	text := strings.TrimSpace(value)
	for _, layout := range instantLayouts {
		if dt, err := time.Parse(layout, text); err == nil {
			return dt, nil
		}
	}
	return time.Time{}, errors.New("timestamp requires a timezone")
}

func isUnsafeLabelRune(r rune) bool {
	if r <= 0x1f || (r >= 0x7f && r <= 0x9f) {
		return true
	}
	switch r {
	case '\u2028', '\u2029', '[', ']', '<', '>':
		return true
	default:
		return false
	}
}

// SanitizeLabel strips control chars, newlines, and bracket delimiters from untrusted metadata and clamps length.
func SanitizeLabel(value any, limit int) string {
	s, ok := value.(string)
	if !ok {
		return ""
	}
	if limit <= 0 {
		limit = 80
	}
	replaced := strings.Map(func(r rune) rune {
		if isUnsafeLabelRune(r) {
			return ' '
		}
		return r
	}, s)
	cleaned := strings.Join(strings.Fields(replaced), " ")
	return strings.TrimSpace(safeio.TruncateRunes(cleaned, limit))
}

// StateDir returns confined $BF_STATE (or <brain>/.bf/state/<loopName>), else false.
func StateDir(brain, loopName string, env map[string]string) (string, bool) {
	return safeio.ResolveStateDir(brain, loopName, env)
}

func stateFile(brain, filename, loopName string, env map[string]string) (string, bool) {
	getEnv := func(k string) string {
		if env != nil {
			return env[k]
		}
		return os.Getenv(k)
	}
	resolvedLoop := strings.TrimSpace(loopName)
	if resolvedLoop == "" {
		resolvedLoop = strings.TrimSpace(getEnv("BF_LOOP"))
	}
	if strings.TrimSpace(getEnv("BF_STATE")) == "" && resolvedLoop == "" {
		return "", false
	}
	dir, ok := safeio.ResolveStateDir(brain, resolvedLoop, env)
	if !ok {
		return "", false
	}
	return filepath.Join(dir, filename), true
}

// SeenRefsPath returns confined $BF_STATE/seen-refs.json (or .bf/state/<loopName>/seen-refs.json).
func SeenRefsPath(brain, loopName string, env map[string]string) (string, bool) {
	return stateFile(brain, seenFile, loopName, env)
}

// PruneSeen drops malformed or expired entries from seen-refs.json and caps at SeenMaxEntries.
func PruneSeen(entries map[string]any, now time.Time) map[string]map[string]string { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	cutoff := now.UTC().AddDate(0, 0, -SeenTTLDays)
	type seenItem struct {
		stamp  string
		ref    string
		digest string
	}
	var kept []seenItem
	for ref, raw := range entries {
		m, ok := raw.(map[string]any) //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
		if !ok {
			continue
		}
		digest, _ := m["hash"].(string)
		seenRaw, _ := m["seen_at"].(string)
		if digest == "" || seenRaw == "" {
			continue
		}
		seenDT, err := Instant(seenRaw)
		if err != nil {
			continue
		}
		seenUTC := seenDT.UTC()
		if seenUTC.Before(cutoff) {
			continue
		}
		kept = append(kept, seenItem{
			stamp:  formatUTCISO(seenUTC),
			ref:    ref,
			digest: digest,
		})
	}
	slices.SortFunc(kept, func(a, b seenItem) int {
		if c := cmp.Compare(b.stamp, a.stamp); c != 0 {
			return c
		}
		return cmp.Compare(a.ref, b.ref)
	})
	if len(kept) > SeenMaxEntries {
		kept = kept[:SeenMaxEntries]
	}
	out := make(map[string]map[string]string, len(kept))
	for _, item := range kept {
		out[item.ref] = map[string]string{
			"hash":    item.digest,
			"seen_at": item.stamp,
		}
	}
	return out
}

// RecordSeenRefsFile merges {ref: fingerprint} entries into path under a private lock.
func RecordSeenRefsFile(path string, updates map[string]string, now time.Time) {
	if len(updates) == 0 {
		return
	}
	stamp := now.UTC().Truncate(time.Second).Format("2006-01-02T15:04:05Z")
	lockPath := filepath.Join(filepath.Dir(path), seenLock)
	_ = safeio.WithPrivateLock(lockPath, func() error {
		raw, _ := safeio.ReadPrivateJSON(path, safeio.DefaultMaxPrivateJSONBytes, false)
		current := PruneSeen(raw, now)
		for ref, digest := range updates {
			current[ref] = map[string]string{"hash": digest, "seen_at": stamp}
		}
		asAny := make(map[string]any, len(current)) //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
		for k, v := range current {
			asAny[k] = map[string]any{"hash": v["hash"], "seen_at": v["seen_at"]} //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
		}
		return safeio.WritePrivateJSON(path, PruneSeen(asAny, now), true)
	})
}

// RecordSeenRefs persists emitted {ref: fingerprint} entries to $BF_STATE/seen-refs.json.
func RecordSeenRefs(brain string, updates map[string]string, loopName string, env map[string]string, now time.Time) {
	if len(updates) == 0 {
		return
	}
	path, ok := SeenRefsPath(brain, loopName, env)
	if !ok {
		return
	}
	if now.IsZero() {
		now = time.Now().UTC()
	}
	RecordSeenRefsFile(path, updates, now.UTC())
}

// DecisionsPath returns confined $BF_STATE/decisions.json (or .bf/state/<loopName>/decisions.json).
func DecisionsPath(brain, loopName string, env map[string]string) (string, bool) {
	return stateFile(brain, decisionsFile, loopName, env)
}

func isValidDecisionAction(action string) bool {
	return action == "ignore" || action == "snooze" || action == "done"
}

func isValidRecordDecisionAction(action string) bool {
	return isValidDecisionAction(action) || action == "unignore"
}

// PruneDecisions drops invalid or expired entries from decisions.json and caps at DecisionsMaxEntries.
func PruneDecisions(entries map[string]any, now time.Time) map[string]map[string]string { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	nowUTC := now.UTC()
	type decItem struct {
		updated string
		key     string
		entry   map[string]string
	}
	var kept []decItem
	for key, raw := range entries {
		trimmedKey := safeio.TruncateRunes(strings.TrimSpace(key), 256)
		m, ok := raw.(map[string]any) //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
		if trimmedKey == "" || !ok {
			continue
		}
		action := strings.ToLower(strings.TrimSpace(stringField(m["action"])))
		if !isValidDecisionAction(action) {
			continue
		}
		untilRaw := strings.TrimSpace(stringField(m["until"]))
		if action == "snooze" {
			if untilRaw == "" {
				continue
			}
			untilDT, err := Instant(untilRaw)
			if err != nil || !untilDT.UTC().After(nowUTC) {
				continue
			}
		} else {
			untilRaw = ""
		}
		updated := stringField(m["updated"])
		if updated == "" {
			updated = formatUTCISO(nowUTC)
		}
		kept = append(kept, decItem{
			updated: updated,
			key:     trimmedKey,
			entry: map[string]string{
				"action":  action,
				"until":   untilRaw,
				"reason":  SanitizeLabel(m["reason"], 160),
				"updated": updated,
			},
		})
	}
	slices.SortFunc(kept, func(a, b decItem) int {
		if c := cmp.Compare(b.updated, a.updated); c != 0 {
			return c
		}
		return cmp.Compare(a.key, b.key)
	})
	if len(kept) > DecisionsMaxEntries {
		kept = kept[:DecisionsMaxEntries]
	}
	out := make(map[string]map[string]string, len(kept))
	for _, item := range kept {
		out[item.key] = item.entry
	}
	return out
}

// LoadActiveDecisionsFromDir loads active decisions directly from a private state directory.
func LoadActiveDecisionsFromDir(stateDir string, now time.Time) map[string]map[string]string {
	if strings.TrimSpace(stateDir) == "" {
		return map[string]map[string]string{}
	}
	if now.IsZero() {
		now = time.Now().UTC()
	}
	raw, err := safeio.ReadPrivateJSON(filepath.Join(stateDir, decisionsFile), safeio.DefaultMaxPrivateJSONBytes, false)
	if err != nil {
		return map[string]map[string]string{}
	}
	return PruneDecisions(raw, now.UTC())
}

// LoadActiveDecisions returns active per-loop ignore/snooze/done decisions from $BF_STATE/decisions.json.
func LoadActiveDecisions(brain, loopName string, env map[string]string, now time.Time) map[string]map[string]string {
	path, ok := DecisionsPath(brain, loopName, env)
	if !ok {
		return map[string]map[string]string{}
	}
	return LoadActiveDecisionsFromDir(filepath.Dir(path), now)
}

// RecordDecisions validates and persists ignore/snooze/done/unignore decisions, returning saved entries.
func RecordDecisions(brain string, updates []map[string]any, loopName string, env map[string]string, now time.Time) []map[string]string { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	path, ok := DecisionsPath(brain, loopName, env)
	if !ok {
		return nil
	}
	if now.IsZero() {
		now = time.Now().UTC()
	}
	cur := now.UTC()
	stamp := cur.Truncate(time.Second).Format("2006-01-02T15:04:05Z")

	type stagedItem struct {
		key   string
		entry map[string]string
	}
	var staged []stagedItem
	for _, raw := range updates {
		key := SanitizeLabel(raw["key"], 256)
		action := strings.ToLower(strings.TrimSpace(stringField(raw["action"])))
		if key == "" || !isValidRecordDecisionAction(action) {
			continue
		}
		until := ""
		if action == "snooze" {
			days := parseSnoozeDays(raw["days"])
			until = cur.AddDate(0, 0, days).Truncate(time.Second).Format("2006-01-02T15:04:05Z")
		}
		staged = append(staged, stagedItem{
			key: key,
			entry: map[string]string{
				"action":  action,
				"until":   until,
				"reason":  SanitizeLabel(raw["reason"], 160),
				"updated": stamp,
			},
		})
	}
	if len(staged) == 0 {
		return nil
	}

	var saved []map[string]string
	lockPath := filepath.Join(filepath.Dir(path), decisionsLock)
	_ = safeio.WithPrivateLock(lockPath, func() error {
		raw, _ := safeio.ReadPrivateJSON(path, safeio.DefaultMaxPrivateJSONBytes, false)
		current := PruneDecisions(raw, cur)
		pending := make([]map[string]string, 0, len(staged))
		for _, item := range staged {
			if item.entry["action"] == "unignore" {
				delete(current, item.key)
			} else {
				current[item.key] = item.entry
			}
			pending = append(pending, map[string]string{
				"key":     item.key,
				"action":  item.entry["action"],
				"until":   item.entry["until"],
				"reason":  item.entry["reason"],
				"updated": item.entry["updated"],
			})
		}
		asAny := make(map[string]any, len(current)) //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
		for k, v := range current {
			asAny[k] = map[string]any{ //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
				"action":  v["action"],
				"until":   v["until"],
				"reason":  v["reason"],
				"updated": v["updated"],
			}
		}
		if err := safeio.WritePrivateJSON(path, PruneDecisions(asAny, cur), true); err != nil {
			return err
		}
		saved = pending
		return nil
	})
	return saved
}

func parseSnoozeDays(raw any) int {
	days := 14
	switch v := raw.(type) {
	case int:
		days = v
	case int64:
		days = int(v)
	case float64:
		if v == float64(int(v)) {
			days = int(v)
		}
	}
	return max(1, min(365, days))
}

// IsSuppressedByDecision returns true when key or ref matches an active decision.
func IsSuppressedByDecision(key, ref string, decisions map[string]map[string]string) bool {
	if len(decisions) == 0 {
		return false
	}
	if key != "" {
		if _, ok := decisions[key]; ok {
			return true
		}
	}
	if ref != "" {
		if _, ok := decisions[ref]; ok {
			return true
		}
	}
	return false
}

// ExtractDecisionBlocks strips fenced ```loop-decision JSON object blocks in O(n) time.
func ExtractDecisionBlocks(reply string) (cleaned string, items []map[string]any, malformed int) { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	if !strings.Contains(reply, decisionFenceOpen) {
		return reply, nil, 0
	}
	lines := strings.Split(reply, "\n")
	var kept []string
	inBlock := false
	var buf []string
	for _, line := range lines {
		trimmed := strings.TrimSpace(line)
		if !inBlock {
			if rest, ok := strings.CutPrefix(trimmed, decisionFenceOpen); ok && strings.TrimSpace(rest) == "" {
				inBlock = true
				buf = buf[:0]
				continue
			}
			kept = append(kept, line)
			continue
		}
		if trimmed != decisionFenceEnd {
			buf = append(buf, line)
			continue
		}
		inBlock = false
		if obj, ok, bad := parseDecisionObject(strings.Join(buf, "\n")); bad {
			malformed++
		} else if ok && len(items) < MaxDecisionBlocks {
			items = append(items, obj)
		}
		buf = buf[:0]
	}
	if inBlock {
		malformed++
	}
	cleaned = strings.TrimSpace(multiNewlineRE().ReplaceAllString(strings.Join(kept, "\n"), "\n\n"))
	return cleaned, items, malformed
}

func parseDecisionObject(raw string) (obj map[string]any, ok, bad bool) { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, false, false
	}
	var parsed any
	if err := json.Unmarshal([]byte(trimmed), &parsed); err != nil {
		return nil, false, true
	}
	m, isObj := parsed.(map[string]any) //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	if !isObj || m == nil {
		return nil, false, true
	}
	return m, true, false
}

// FormatDecisionConfirmation returns a concise summary line for saved decisions.
func FormatDecisionConfirmation(saved []map[string]string) string {
	if len(saved) == 0 {
		return ""
	}
	limit := min(len(saved), 5)
	parts := make([]string, 0, limit)
	for _, item := range saved[:limit] {
		action := item["action"]
		key := item["key"]
		if until := item["until"]; action == "snooze" && until != "" {
			parts = append(parts, fmt.Sprintf("snooze %s until %s", key, safeio.TruncateRunes(until, 10)))
		} else {
			parts = append(parts, fmt.Sprintf("%s %s", action, key))
		}
	}
	suffix := ""
	if len(saved) > 5 {
		suffix = fmt.Sprintf(" (+%d more)", len(saved)-5)
	}
	label := "Saved decision"
	if len(saved) > 1 {
		label = "Saved decisions"
	}
	return fmt.Sprintf("%s: %s%s.", label, strings.Join(parts, ", "), suffix)
}

// ThreadOriginsPath returns confined <brain>/.bf/state/<messageSource>/thread-origins.json.
func ThreadOriginsPath(brain, messageSource string) (string, bool) {
	if strings.TrimSpace(brain) == "" || strings.TrimSpace(messageSource) == "" {
		return "", false
	}
	dir, ok := safeio.ResolveStateDir(brain, messageSource, map[string]string{})
	if !ok {
		return "", false
	}
	return filepath.Join(dir, threadOriginsFile), true
}

// ThreadOriginInput specifies metadata recorded for a thread origin.
type ThreadOriginInput struct {
	Source    string
	Ref       string
	Title     string
	GatedRefs []string
	Now       time.Time
}

// RecordThreadOrigin persists an O(1) thread -> assistant origin mapping under a private lock.
func RecordThreadOrigin(brain, messageSource, conversation string, input ThreadOriginInput) error {
	path, ok := ThreadOriginsPath(brain, messageSource)
	if !ok || conversation == "" || input.Source == "" {
		return nil
	}
	cur := input.Now
	if cur.IsZero() {
		cur = time.Now().UTC()
	} else {
		cur = cur.UTC()
	}

	cleanRefs := filterGatedRefs(input.GatedRefs)
	lockPath := filepath.Join(filepath.Dir(path), threadOriginsLock)
	return safeio.WithPrivateLock(lockPath, func() error {
		origins, err := loadThreadOriginsMap(path)
		if err != nil {
			return err
		}
		if len(cleanRefs) == 0 {
			cleanRefs = preservedGatedRefs(origins[conversation])
		}
		entry := map[string]any{ //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
			"source":  input.Source,
			"ref":     input.Ref,
			"title":   safeio.TruncateRunes(input.Title, 120),
			"updated": formatUTCISO(cur),
		}
		if len(cleanRefs) > 0 {
			entry["gated_refs"] = cleanRefs
		}
		origins[conversation] = entry

		if len(origins) > MaxThreadOrigins {
			origins = trimOrigins(origins, MaxThreadOrigins)
		}
		return safeio.WritePrivateJSON(path, origins, true)
	})
}

func loadThreadOriginsMap(path string) (map[string]map[string]any, error) { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	loaded, err := safeio.ReadPrivateJSON(path, MaxThreadOriginsBytes, true)
	if err != nil {
		ioErr, ok := errors.AsType[*safeio.Error](err)
		if !ok || (!strings.Contains(ioErr.Error(), "invalid JSON") && !strings.Contains(ioErr.Error(), "expected a JSON object")) {
			return nil, err
		}
		loaded = map[string]any{} //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	}
	origins := make(map[string]map[string]any, len(loaded)+1) //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	for k, v := range loaded {
		if m, ok := v.(map[string]any); ok { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
			origins[k] = m
		}
	}
	return origins, nil
}

func preservedGatedRefs(prev map[string]any) []string { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	if prev == nil {
		return nil
	}
	return filterGatedRefs(nonEmptyStrings(prev["gated_refs"]))
}

func filterGatedRefs(refs []string) []string {
	var out []string
	for _, r := range refs {
		if strings.Contains(r, ":") {
			out = append(out, r)
			if len(out) >= 32 {
				break
			}
		}
	}
	return out
}

func trimOrigins(origins map[string]map[string]any, limit int) map[string]map[string]any { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	type kv struct {
		key     string
		updated string
		val     map[string]any //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	}
	items := make([]kv, 0, len(origins))
	for k, v := range origins {
		items = append(items, kv{
			key:     k,
			updated: stringField(v["updated"]),
			val:     v,
		})
	}
	slices.SortFunc(items, func(a, b kv) int {
		if c := cmp.Compare(b.updated, a.updated); c != 0 {
			return c
		}
		return cmp.Compare(a.key, b.key)
	})
	trimmed := make(map[string]map[string]any, limit) //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	for _, item := range items[:min(len(items), limit)] {
		trimmed[item.key] = item.val
	}
	return trimmed
}

// LookupReplyOrigin finds the recorded assistant origin for conversation in the O(1) thread-origins.json index.
func LookupReplyOrigin(brain, messageSource, conversation string) (map[string]any, bool) { //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	if brain == "" || messageSource == "" || conversation == "" {
		return nil, false
	}
	originsPath, ok := ThreadOriginsPath(brain, messageSource)
	if !ok {
		return nil, false
	}
	loaded, err := safeio.ReadPrivateJSON(originsPath, MaxThreadOriginsBytes, false)
	if err != nil {
		return nil, false
	}
	entry, ok := loaded[conversation].(map[string]any) //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
	if !ok {
		return nil, false
	}
	src, ok := entry["source"].(string)
	if !ok || src == "" {
		return nil, false
	}
	info := map[string]any{ //allow:dynamic-map deprecated v43 public SDK preserves exported signatures until v44
		"source": src,
		"ref":    stringField(entry["ref"]),
		"title":  safeio.TruncateRunes(stringField(entry["title"]), 120),
	}
	if gRefs := nonEmptyStrings(entry["gated_refs"]); len(gRefs) > 0 {
		info["gated_refs"] = gRefs
	}
	return info, true
}

func stringField(v any) string {
	s, _ := v.(string)
	return s
}

func nonEmptyStrings(v any) []string {
	switch items := v.(type) {
	case []any:
		var out []string
		for _, item := range items {
			if s, ok := item.(string); ok && s != "" {
				out = append(out, s)
			}
		}
		return out
	case []string:
		var out []string
		for _, s := range items {
			if s != "" {
				out = append(out, s)
			}
		}
		return out
	default:
		return nil
	}
}

func formatUTCISO(t time.Time) string {
	return t.UTC().Format(time.RFC3339Nano)
}
