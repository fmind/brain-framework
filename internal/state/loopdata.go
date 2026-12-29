package state

import (
	"cmp"
	"encoding/json/v2"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
)

const (
	// MaxSeenEntries caps persisted entries in .bf/state/<loop>/seen.json.
	MaxSeenEntries = 500
	// DefaultSeenTTL is the default retention window for seen references.
	DefaultSeenTTL = 30 * 24 * time.Hour
	// MaxDecisionEntries caps persisted entries in .bf/state/<loop>/decisions.json.
	MaxDecisionEntries = 200
	// MaxCooldownEntries caps persisted entries in .bf/state/<loop>/cooldown.json.
	MaxCooldownEntries = 500

	seenFileName     = "seen.json"
	decideFileName   = "decisions.json"
	cooldownFileName = "cooldown.json"
)

// SeenEntry describes one persisted seen-reference entry under .bf/state/<loop>/seen.json.
type SeenEntry struct {
	Hash   string `json:"hash"`
	SeenAt string `json:"seen_at"`
}

// SeenOptions configures bf track seen.
type SeenOptions struct {
	AddRefs  []string
	Hash     string
	CheckRef string
	TTL      time.Duration
	DryRun   bool
	Now      time.Time
}

// SeenResult is the structured envelope emitted by bf track seen.
type SeenResult struct {
	OK      bool                 `json:"ok"`
	Brain   string               `json:"brain"`
	Root    string               `json:"root"`
	Loop    string               `json:"loop"`
	Mode    string               `json:"mode"`
	DryRun  bool                 `json:"dry_run,omitzero"`
	Found   bool                 `json:"found,omitzero"`
	Count   int                  `json:"count"`
	Added   int                  `json:"added,omitzero"`
	Entries map[string]SeenEntry `json:"entries,omitempty"`
}

// DecisionEntry describes one persisted decision under .bf/state/<loop>/decisions.json.
type DecisionEntry struct {
	Action    string `json:"action"`
	Ref       string `json:"ref,omitempty"`
	Until     string `json:"until,omitempty"`
	Reason    string `json:"reason,omitempty"`
	UpdatedAt string `json:"updated_at"`
}

// DecideOptions configures bf track decide.
type DecideOptions struct {
	Action   string
	Key      string
	Ref      string
	Until    string
	Reason   string
	CheckKey string
	DryRun   bool
	Now      time.Time
}

// DecideResult is the structured envelope emitted by bf track decide.
type DecideResult struct {
	OK         bool                     `json:"ok"`
	Brain      string                   `json:"brain"`
	Root       string                   `json:"root"`
	Loop       string                   `json:"loop"`
	Mode       string                   `json:"mode"`
	DryRun     bool                     `json:"dry_run,omitzero"`
	Suppressed bool                     `json:"suppressed,omitzero"`
	Count      int                      `json:"count"`
	Entries    map[string]DecisionEntry `json:"entries,omitempty"`
}

// CooldownOptions configures bf track cooldown.
type CooldownOptions struct {
	SetKeys  []string
	CheckKey string
	Window   time.Duration
	DryRun   bool
	Now      time.Time
}

// CooldownResult is the structured envelope emitted by bf track cooldown.
type CooldownResult struct {
	OK      bool              `json:"ok"`
	Brain   string            `json:"brain"`
	Root    string            `json:"root"`
	Loop    string            `json:"loop"`
	Mode    string            `json:"mode"`
	DryRun  bool              `json:"dry_run,omitzero"`
	Active  bool              `json:"active,omitzero"`
	Count   int               `json:"count"`
	Entries map[string]string `json:"entries,omitempty"`
}

func loopDataRel(loop, file string) string {
	return LoopDirRel(loop) + "/" + file
}

func nowOrUTC(t time.Time) time.Time {
	if t.IsZero() {
		return time.Now().UTC()
	}
	return t.UTC()
}

func parseInstantUTC(raw string) (time.Time, bool) {
	return model.ParseISOUTC(strings.TrimSpace(raw))
}

func readLoopDataJSON[T any](store *fsx.Store, rel string) (map[string]T, error) {
	raw, err := fsx.ReadRegular(store.Root(), rel, MaxStateFileBytes, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return map[string]T{}, nil
		}
		return nil, err
	}
	var out map[string]T
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, fmt.Errorf("%s: %w", rel, err)
	}
	if out == nil {
		return map[string]T{}, nil
	}
	return out, nil
}

func writeLoopDataJSON[T any](store *fsx.Store, loop, rel string, data map[string]T) error {
	if err := fsx.EnsureDir(store.Root(), LoopDirRel(loop), true); err != nil {
		return err
	}
	raw, err := model.EncodeJSON(data)
	if err != nil {
		return err
	}
	_, err = fsx.WriteAtomic(store.Root(), rel, append(raw, '\n'), fsx.FileModePrivate, true)
	return err
}

func pruneSeenMap(entries map[string]SeenEntry, now time.Time, ttl time.Duration) map[string]SeenEntry {
	cutoff := now.Add(-ttl)
	type item struct {
		key   string
		at    time.Time
		entry SeenEntry
	}
	var kept []item
	for k, v := range entries {
		key := strings.TrimSpace(k)
		if key == "" {
			continue
		}
		at, ok := parseInstantUTC(v.SeenAt)
		if !ok || at.Before(cutoff) {
			continue
		}
		kept = append(kept, item{key: key, at: at, entry: v})
	}
	slices.SortFunc(kept, func(a, b item) int {
		if c := b.at.Compare(a.at); c != 0 {
			return c
		}
		return cmp.Compare(a.key, b.key)
	})
	if len(kept) > MaxSeenEntries {
		kept = kept[:MaxSeenEntries]
	}
	out := make(map[string]SeenEntry, len(kept))
	for _, it := range kept {
		out[it.key] = it.entry
	}
	return out
}

func withLoopDataLock(store *fsx.Store, loop string, dryRun bool, fn func() error) error {
	if dryRun {
		return fn()
	}
	lk, err := fsx.AcquireLock(store.Root(), StateLockRel(loop), stateLockWait)
	if err != nil {
		return err
	}
	defer func() { _ = lk.Release() }()
	return fn()
}

func mutateLoopData[T any](store *fsx.Store, loop, rel string, dryRun bool, update func(map[string]T) map[string]T) (map[string]T, error) {
	var out map[string]T
	err := withLoopDataLock(store, loop, dryRun, func() error {
		entries, err := readLoopDataJSON[T](store, rel)
		if err != nil {
			return err
		}
		out = update(entries)
		if dryRun {
			return nil
		}
		return writeLoopDataJSON(store, loop, rel, out)
	})
	return out, err
}

// SeenOp inspects, checks, or records seen references under .bf/state/<loop>/seen.json.
func SeenOp(store *fsx.Store, brainName, loop string, opts SeenOptions) (SeenResult, error) {
	if !model.NameRe.MatchString(loop) {
		return SeenResult{}, model.NewUsageError("invalid loop name: " + loop)
	}
	if opts.CheckRef != "" && len(opts.AddRefs) > 0 {
		return SeenResult{}, model.NewUsageError("--check cannot be combined with --add")
	}
	ttl := opts.TTL
	if ttl <= 0 {
		ttl = DefaultSeenTTL
	}
	now := nowOrUTC(opts.Now)
	rel := loopDataRel(loop, seenFileName)
	res := SeenResult{Brain: brainName, Root: store.RootPath(), Loop: loop, DryRun: opts.DryRun}

	if len(opts.AddRefs) == 0 {
		entries, err := readLoopDataJSON[SeenEntry](store, rel)
		if err != nil {
			return SeenResult{}, err
		}
		pruned := pruneSeenMap(entries, now, ttl)
		res.Count = len(pruned)
		if opts.CheckRef != "" {
			res.Mode = "check"
			entry, exists := pruned[opts.CheckRef]
			res.Found = exists && (opts.Hash == "" || entry.Hash == opts.Hash)
			res.OK = res.Found
			return res, nil
		}
		res.Mode = "list"
		res.OK = true
		res.Entries = pruned
		return res, nil
	}

	res.Mode = "add"
	res.OK = true
	stamp := now.Truncate(time.Second).Format(time.RFC3339)
	pruned, err := mutateLoopData(store, loop, rel, opts.DryRun, func(entries map[string]SeenEntry) map[string]SeenEntry {
		cur := pruneSeenMap(entries, now, ttl)
		for _, rawRef := range opts.AddRefs {
			ref := strings.TrimSpace(rawRef)
			if ref == "" {
				continue
			}
			cur[ref] = SeenEntry{Hash: opts.Hash, SeenAt: stamp}
			res.Added++
		}
		return pruneSeenMap(cur, now, ttl)
	})
	if err != nil {
		return SeenResult{}, err
	}
	res.Count = len(pruned)
	res.Entries = pruned
	return res, nil
}

func validDecideAction(action string) bool {
	switch action {
	case "ignore", "snooze", "done", "unignore":
		return true
	default:
		return false
	}
}

func pruneDecisionsMap(entries map[string]DecisionEntry, now time.Time) map[string]DecisionEntry {
	type item struct {
		key   string
		at    time.Time
		entry DecisionEntry
	}
	var kept []item
	for k, v := range entries {
		key := strings.TrimSpace(k)
		if key == "" {
			continue
		}
		switch v.Action {
		case "ignore", "done":
			v.Until = ""
		case "snooze":
			untilAt, ok := parseInstantUTC(v.Until)
			if !ok || !untilAt.After(now) {
				continue
			}
		default:
			continue
		}
		updatedAt, ok := parseInstantUTC(v.UpdatedAt)
		if !ok {
			updatedAt = now
			v.UpdatedAt = now.Format(time.RFC3339)
		}
		kept = append(kept, item{key: key, at: updatedAt, entry: v})
	}
	slices.SortFunc(kept, func(a, b item) int {
		if c := b.at.Compare(a.at); c != 0 {
			return c
		}
		return cmp.Compare(a.key, b.key)
	})
	if len(kept) > MaxDecisionEntries {
		kept = kept[:MaxDecisionEntries]
	}
	out := make(map[string]DecisionEntry, len(kept))
	for _, it := range kept {
		out[it.key] = it.entry
	}
	return out
}

func validateDecideSetArgs(action string, opts DecideOptions, now time.Time) (key, until string, err error) {
	if !validDecideAction(action) {
		return "", "", model.NewUsageError("invalid --action (expected ignore, snooze, done, or unignore)")
	}
	key = strings.TrimSpace(opts.Key)
	if key == "" {
		return "", "", model.NewUsageError("--key is required with --action")
	}
	if action != "snooze" {
		return key, "", nil
	}
	rawUntil := strings.TrimSpace(opts.Until)
	if rawUntil == "" {
		return "", "", model.NewUsageError("--until duration (e.g. 24h, 7d) or RFC3339 timestamp is required for --action snooze")
	}
	if model.DurationRe.MatchString(rawUntil) {
		d, err := model.ParseDuration(rawUntil, "--until", false)
		if err != nil {
			return "", "", model.NewUsageError(err.Error())
		}
		return key, now.Add(d).Truncate(time.Second).Format(time.RFC3339), nil
	}
	untilAt, ok := parseInstantUTC(rawUntil)
	if !ok {
		return "", "", model.NewUsageError("--until requires a duration (e.g. 24h, 7d) or RFC3339 timestamp")
	}
	if !untilAt.After(now) {
		return "", "", model.NewUsageError("--until must be in the future")
	}
	return key, untilAt.Format(time.RFC3339), nil
}

// DecideOp inspects, checks, or records ignore/snooze/done/unignore decisions under .bf/state/<loop>/decisions.json.
func DecideOp(store *fsx.Store, brainName, loop string, opts DecideOptions) (DecideResult, error) {
	if !model.NameRe.MatchString(loop) {
		return DecideResult{}, model.NewUsageError("invalid loop name: " + loop)
	}
	action := strings.ToLower(strings.TrimSpace(opts.Action))
	if opts.CheckKey != "" && action != "" {
		return DecideResult{}, model.NewUsageError("--check cannot be combined with --action")
	}
	now := nowOrUTC(opts.Now)
	rel := loopDataRel(loop, decideFileName)
	res := DecideResult{Brain: brainName, Root: store.RootPath(), Loop: loop, DryRun: opts.DryRun}

	if action == "" {
		entries, err := readLoopDataJSON[DecisionEntry](store, rel)
		if err != nil {
			return DecideResult{}, err
		}
		pruned := pruneDecisionsMap(entries, now)
		res.Count = len(pruned)
		if opts.CheckKey != "" {
			res.Mode = "check"
			res.Suppressed = isSuppressedKey(opts.CheckKey, pruned)
			res.OK = res.Suppressed
			return res, nil
		}
		res.Mode = "list"
		res.OK = true
		res.Entries = pruned
		return res, nil
	}

	key, until, err := validateDecideSetArgs(action, opts, now)
	if err != nil {
		return DecideResult{}, err
	}
	res.Mode = "set"
	res.OK = true
	stamp := now.Truncate(time.Second).Format(time.RFC3339)
	pruned, err := mutateLoopData(store, loop, rel, opts.DryRun, func(entries map[string]DecisionEntry) map[string]DecisionEntry {
		cur := pruneDecisionsMap(entries, now)
		if action == "unignore" {
			delete(cur, key)
		} else {
			cur[key] = DecisionEntry{
				Action:    action,
				Ref:       strings.TrimSpace(opts.Ref),
				Until:     until,
				Reason:    strings.TrimSpace(opts.Reason),
				UpdatedAt: stamp,
			}
		}
		return pruneDecisionsMap(cur, now)
	})
	if err != nil {
		return DecideResult{}, err
	}
	res.Count = len(pruned)
	res.Entries = pruned
	return res, nil
}

func isSuppressedKey(key string, entries map[string]DecisionEntry) bool {
	if _, ok := entries[key]; ok {
		return true
	}
	for _, entry := range entries {
		if entry.Ref != "" && entry.Ref == key {
			return true
		}
	}
	return false
}

func trimCooldownMap(entries map[string]string) map[string]string {
	type item struct {
		key string
		at  time.Time
		raw string
	}
	var kept []item
	for k, raw := range entries {
		key := strings.TrimSpace(k)
		if key == "" {
			continue
		}
		at, ok := parseInstantUTC(raw)
		if !ok {
			continue
		}
		kept = append(kept, item{key: key, at: at, raw: at.Format(time.RFC3339)})
	}
	slices.SortFunc(kept, func(a, b item) int {
		if c := b.at.Compare(a.at); c != 0 {
			return c
		}
		return cmp.Compare(a.key, b.key)
	})
	if len(kept) > MaxCooldownEntries {
		kept = kept[:MaxCooldownEntries]
	}
	out := make(map[string]string, len(kept))
	for _, it := range kept {
		out[it.key] = it.raw
	}
	return out
}

func isCooldownActive(entries map[string]string, key string, now time.Time, window time.Duration) bool {
	raw, ok := entries[key]
	if !ok {
		return false
	}
	prev, ok := parseInstantUTC(raw)
	return ok && now.Sub(prev) < window
}

func readCooldownOp(store *fsx.Store, res CooldownResult, rel string, opts CooldownOptions, now time.Time) (CooldownResult, error) {
	entries, err := readLoopDataJSON[string](store, rel)
	if err != nil {
		return CooldownResult{}, err
	}
	trimmed := trimCooldownMap(entries)
	res.Count = len(trimmed)
	if opts.CheckKey == "" {
		res.Mode = "list"
		res.OK = true
		res.Entries = trimmed
		return res, nil
	}
	if opts.Window <= 0 {
		return CooldownResult{}, model.NewUsageError("--window is required with --check")
	}
	res.Mode = "check"
	res.Active = isCooldownActive(trimmed, opts.CheckKey, now, opts.Window)
	res.OK = res.Active
	return res, nil
}

// CooldownOp inspects, checks, or stamps cooldown keys under .bf/state/<loop>/cooldown.json.
func CooldownOp(store *fsx.Store, brainName, loop string, opts CooldownOptions) (CooldownResult, error) {
	if !model.NameRe.MatchString(loop) {
		return CooldownResult{}, model.NewUsageError("invalid loop name: " + loop)
	}
	if opts.CheckKey != "" && len(opts.SetKeys) > 0 {
		return CooldownResult{}, model.NewUsageError("--check cannot be combined with --set")
	}
	now := nowOrUTC(opts.Now)
	rel := loopDataRel(loop, cooldownFileName)
	res := CooldownResult{Brain: brainName, Root: store.RootPath(), Loop: loop, DryRun: opts.DryRun}

	if len(opts.SetKeys) == 0 {
		return readCooldownOp(store, res, rel, opts, now)
	}

	res.Mode = "set"
	res.OK = true
	stamp := now.Truncate(time.Second).Format(time.RFC3339)
	trimmed, err := mutateLoopData(store, loop, rel, opts.DryRun, func(entries map[string]string) map[string]string {
		cur := trimCooldownMap(entries)
		for _, rawKey := range opts.SetKeys {
			if k := strings.TrimSpace(rawKey); k != "" {
				cur[k] = stamp
			}
		}
		return trimCooldownMap(cur)
	})
	if err != nil {
		return CooldownResult{}, err
	}
	res.Count = len(trimmed)
	res.Entries = trimmed
	return res, nil
}
