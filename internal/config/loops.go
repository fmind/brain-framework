package config

import (
	"bytes"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v41/internal/cronexpr"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
)

func parseGroups(raw any) (map[string]GroupSpec, error) {
	m, err := optMap(raw, "bf.yaml.groups")
	if err != nil || m == nil {
		return map[string]GroupSpec{}, err
	}
	if len(m) > maxGroups {
		return nil, model.NewRuntimeError("config_error", "bf.yaml.groups exceeds 64 groups", nil)
	}
	out := make(map[string]GroupSpec, len(m))
	for name, v := range m {
		if !model.NameRe.MatchString(name) {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("bf.yaml.groups: invalid group name %q", name), nil)
		}
		gs, err := parseOneGroup(name, v)
		if err != nil {
			return nil, err
		}
		out[name] = gs
	}
	return out, nil
}

func parseOneGroup(name string, raw any) (GroupSpec, error) {
	label := "bf.yaml.groups." + name
	m, ok := raw.(map[string]any)
	if !ok {
		return GroupSpec{}, model.NewRuntimeError("config_error", label+" must be a non-empty mapping", nil)
	}
	var gs GroupSpec
	if err := parseGroupCore(&gs, m, label); err != nil {
		return GroupSpec{}, err
	}
	if err := parseGroupTiming(&gs, m, label); err != nil {
		return GroupSpec{}, err
	}
	return gs, nil
}

func parseGroupCore(gs *GroupSpec, m map[string]any, label string) error {
	var err error
	if err := optStringInto(m, "description", label+".description", 512, &gs.Description); err != nil {
		return err
	}
	if err := optNameInto(m, "pool", label+".pool", &gs.Pool); err != nil {
		return err
	}
	if err := optNameInto(m, "view", label+".view", &gs.View); err != nil {
		return err
	}
	if run, ok := m["run"]; ok && run != nil {
		if gs.Run, err = parseArgv(run, label+".run"); err != nil {
			return err
		}
	}
	if err := optEnumInto(m, "home", label+".home", &gs.Home, "inherit", "isolated"); err != nil {
		return err
	}
	if n, ok := m["network"]; ok && n != nil {
		b, ok := n.(bool)
		if !ok {
			return model.NewRuntimeError("config_error", label+".network must be a boolean", nil)
		}
		gs.Network = &b
	}
	if gs.Env, err = parseEnvMap(m["env"], label+".env"); err != nil {
		return err
	}
	gs.EnvFrom, err = parseEnvFrom(m["env_from"], label+".env_from")
	return err
}

func parseGroupTiming(gs *GroupSpec, m map[string]any, label string) error {
	var err error
	if t, ok := m["timeout"]; ok && t != nil {
		if gs.Timeout, err = parseDurationField(t, label+".timeout", false); err != nil || gs.Timeout <= 0 || gs.Timeout > maxTimeoutSecs*time.Second {
			return model.NewRuntimeError("config_error", label+".timeout must be 1s..24h", err)
		}
	}
	if ah, ok := m["active_hours"]; ok && ah != nil {
		if gs.ActiveHours, err = parseActiveHours(ah, label+".active_hours"); err != nil {
			return err
		}
	}
	if deb, ok := m["debounce"]; ok && deb != nil {
		if gs.Debounce, err = parseDurationField(deb, label+".debounce", false); err != nil || gs.Debounce <= 0 || gs.Debounce > maxDebounceSecs*time.Second {
			return model.NewRuntimeError("config_error", label+".debounce must be 1s..1h", err)
		}
	}
	if ing, ok := m["ingest"]; ok && ing != nil {
		spec, optOut, err := parseIngest(ing, label+".ingest", false)
		if err != nil || optOut {
			return model.NewRuntimeError("config_error", label+".ingest must be upsert, snapshot, or object", err)
		}
		gs.Ingest = spec
	}
	if w, ok := m["window"]; ok && w != nil {
		win, hasB, hasO, err := parseWindow(w, label+".window")
		if err != nil {
			return err
		}
		gs.Window, gs.HasBackfill, gs.HasOverlap = win, hasB, hasO
	}
	return nil
}

func parseLoops(raw any, groups map[string]GroupSpec) (map[string]LoopSpec, error) {
	m, err := optMap(raw, "bf.yaml.loops")
	if err != nil || m == nil {
		return map[string]LoopSpec{}, err
	}
	out := make(map[string]LoopSpec, len(m))
	for name, v := range m {
		if !model.NameRe.MatchString(name) {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("bf.yaml.loops: invalid loop name %q", name), nil)
		}
		ls, err := parseOneLoop(name, v, groups)
		if err != nil {
			return nil, err
		}
		out[name] = ls
	}
	return out, nil
}

func parseOneLoop(name string, raw any, groups map[string]GroupSpec) (LoopSpec, error) {
	label := "bf.yaml.loops." + name
	m, _ := raw.(map[string]any)
	if m == nil {
		m = map[string]any{}
	}
	ls := LoopSpec{
		Name:    name,
		Mode:    "cycle",
		Enabled: true,
		Home:    "inherit",
		Window:  WindowSpec{Backfill: defaultBackfillSecs * time.Second},
		Env:     map[string]string{},
	}
	if err := parseLoopMeta(&ls, m, label); err != nil {
		return LoopSpec{}, err
	}
	grp, hasGrp := groups[ls.Group]
	if err := applyLoopCommon(&ls, m, grp, hasGrp, label); err != nil {
		return LoopSpec{}, err
	}
	if ls.Mode == "daemon" {
		return ls, nil
	}
	if err := applyLoopCycle(&ls, m, grp, hasGrp, label); err != nil {
		return LoopSpec{}, err
	}
	return ls, nil
}

func parseLoopMeta(ls *LoopSpec, m map[string]any, label string) error {
	if err := optNameInto(m, "group", label+".group", &ls.Group); err != nil {
		return err
	}
	if err := optEnumInto(m, "mode", label+".mode", &ls.Mode, "cycle", "daemon"); err != nil {
		return err
	}
	if err := optBoolInto(m, "enabled", label+".enabled", &ls.Enabled); err != nil {
		return err
	}
	return optStringInto(m, "description", label+".description", 512, &ls.Description)
}

func applyLoopCommon(ls *LoopSpec, m map[string]any, grp GroupSpec, hasGrp bool, label string) error {
	if hasGrp {
		ls.View = grp.View
		if grp.Home != "" {
			ls.Home = grp.Home
		}
		if len(grp.Run) > 0 {
			ls.Run = slices.Clone(grp.Run)
		}
		mergeEnv(ls.Env, grp.Env)
		ls.EnvFrom = slices.Clone(grp.EnvFrom)
	}
	if err := optNameInto(m, "view", label+".view", &ls.View); err != nil {
		return err
	}
	if err := optEnumInto(m, "home", label+".home", &ls.Home, "inherit", "isolated"); err != nil {
		return err
	}
	if run, ok := m["run"]; ok && run != nil {
		var err error
		if ls.Run, err = parseArgv(run, label+".run"); err != nil {
			return err
		}
	}
	if err := optStringInto(m, "emit", label+".emit", 128, &ls.Emit); err != nil {
		return err
	}
	if ls.Emit != "" && !model.EventKindRe.MatchString(ls.Emit) {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s.emit: invalid event kind %q", label, ls.Emit), nil)
	}
	loopEnv, err := parseEnvMap(m["env"], label+".env")
	if err != nil {
		return err
	}
	mergeEnv(ls.Env, loopEnv)
	loopFrom, err := parseEnvFrom(m["env_from"], label+".env_from")
	if err != nil {
		return err
	}
	ls.EnvFrom = dedupeStrings(append(ls.EnvFrom, loopFrom...))
	return nil
}

func applyLoopCycle(ls *LoopSpec, m map[string]any, grp GroupSpec, hasGrp bool, label string) error {
	applyGroupCycleDefaults(ls, grp, hasGrp)
	if err := optNameInto(m, "pool", label+".pool", &ls.Pool); err != nil {
		return err
	}
	if t, ok := m["timeout"]; ok && t != nil {
		d, err := parseDurationField(t, label+".timeout", false)
		if err != nil || d <= 0 || d > maxTimeoutSecs*time.Second {
			return model.NewRuntimeError("config_error", label+".timeout must be 1s..24h", err)
		}
		ls.Timeout = d
	}
	if err := optBoolInto(m, "network", label+".network", &ls.Network); err != nil {
		return err
	}
	if err := applyLoopWindow(ls, m["window"], label+".window"); err != nil {
		return err
	}
	if err := applyLoopIngest(ls, m, grp, hasGrp, label); err != nil {
		return err
	}
	if whenRaw, ok := m["when"]; ok && whenRaw != nil {
		scheds, evs, err := parseWhen(whenRaw, label+".when", grp.ActiveHours, grp.Debounce)
		if err != nil {
			return err
		}
		ls.Schedules, ls.Events = scheds, evs
	}
	return nil
}

func applyGroupCycleDefaults(ls *LoopSpec, grp GroupSpec, hasGrp bool) {
	ls.Pool = defaultPoolName
	ls.Timeout = defaultTimeoutSecs * time.Second
	if !hasGrp {
		return
	}
	if grp.Pool != "" {
		ls.Pool = grp.Pool
	}
	if grp.Timeout > 0 {
		ls.Timeout = grp.Timeout
	}
	if grp.HasBackfill {
		ls.Window.Backfill = grp.Window.Backfill
	}
	if grp.HasOverlap {
		ls.Window.Overlap = grp.Window.Overlap
	}
	if grp.Network != nil {
		ls.Network = *grp.Network
	}
}

func applyLoopWindow(ls *LoopSpec, raw any, label string) error {
	if raw == nil {
		return nil
	}
	win, hasB, hasO, err := parseWindow(raw, label)
	if err != nil {
		return err
	}
	if hasB {
		ls.Window.Backfill = win.Backfill
	}
	if hasO {
		ls.Window.Overlap = win.Overlap
	}
	return nil
}

func applyLoopIngest(ls *LoopSpec, m map[string]any, grp GroupSpec, hasGrp bool, label string) error {
	ingRaw, hasIngest := m["ingest"]
	if !hasIngest {
		if ls.Emit != "" || !hasGrp || grp.Ingest == nil {
			return nil
		}
		if err := validateSourceName(ls.Name, label+".ingest"); err != nil {
			return err
		}
		cp := *grp.Ingest
		ls.Ingest = &cp
		return nil
	}
	spec, optOut, err := parseIngest(ingRaw, label+".ingest", true)
	if err != nil {
		return err
	}
	if optOut {
		// Permit ingest: false alongside emit: so loops can opt out of a group ingest default.
		return nil
	}
	if ls.Emit != "" {
		return model.NewRuntimeError("config_error", label+": emit and ingest are mutually exclusive", nil)
	}
	if err := validateSourceName(ls.Name, label+".ingest"); err != nil {
		return err
	}
	ls.Ingest = spec
	return nil
}

func parseIngest(raw any, label string, allowFalse bool) (*IngestSpec, bool, error) {
	switch v := raw.(type) {
	case bool:
		if !v && allowFalse {
			return nil, true, nil
		}
		return nil, false, model.NewRuntimeError("config_error", label+" must be upsert, snapshot, object, or false", nil)
	case string:
		if v != "upsert" && v != "snapshot" {
			return nil, false, model.NewRuntimeError("config_error", label+" must be upsert or snapshot", nil)
		}
		return &IngestSpec{Mode: v, Search: "include"}, false, nil
	case map[string]any:
		spec, err := parseIngestMap(v, label)
		return spec, false, err
	default:
		return nil, false, model.NewRuntimeError("config_error", label+" must be upsert, snapshot, or object", nil)
	}
}

func parseIngestMap(v map[string]any, label string) (*IngestSpec, error) {
	spec := &IngestSpec{Mode: "upsert", Search: "include"}
	if s, ok := v["mode"].(string); ok {
		spec.Mode = s
	}
	if err := optStringInto(v, "schema", label+".schema", 64, &spec.Schema); err != nil {
		return nil, err
	}
	if spec.Schema != "" && model.ReservedMemorySources[spec.Schema] {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("%s.schema: reserved source name %q", label, spec.Schema), nil)
	}
	if s, ok := v["search"].(string); ok {
		spec.Search = s
	}
	return spec, nil
}

func parseWindow(raw any, label string) (win WindowSpec, hasBackfill, hasOverlap bool, err error) {
	m, ok := raw.(map[string]any)
	if !ok {
		return win, false, false, model.NewRuntimeError("config_error", label+" must be a mapping", nil)
	}
	if b, ok := m["backfill"]; ok && b != nil {
		if win.Backfill, err = parseDurationField(b, label+".backfill", false); err != nil || win.Backfill <= 0 {
			return win, false, false, model.NewRuntimeError("config_error", label+".backfill must be > 0", err)
		}
		hasBackfill = true
	}
	if o, ok := m["overlap"]; ok && o != nil {
		if win.Overlap, err = parseDurationField(o, label+".overlap", true); err != nil || win.Overlap < 0 {
			return win, false, false, model.NewRuntimeError("config_error", label+".overlap must be >= 0", err)
		}
		hasOverlap = true
	}
	return win, hasBackfill, hasOverlap, nil
}

func parseWhen(raw any, label, grpActiveHours string, grpDebounce time.Duration) ([]ScheduleTrigger, []EventTrigger, error) {
	items := []any{raw}
	if slice, ok := raw.([]any); ok {
		items = slice
	}
	if len(items) == 0 || len(items) > maxTriggers {
		return nil, nil, model.NewRuntimeError("config_error", label+" must contain 1..32 triggers", nil)
	}
	var scheds []ScheduleTrigger
	var events []EventTrigger
	seenRaw := map[string]bool{}
	seenNames := map[string]bool{}
	for i, item := range items {
		st, et, isSched, err := parseOneTrigger(item, fmt.Sprintf("%s[%d]", label, i), grpActiveHours, grpDebounce)
		if err != nil {
			return nil, nil, err
		}
		if !isSched {
			events = append(events, et)
			continue
		}
		if err := recordUniqueSchedule(seenRaw, seenNames, st, label); err != nil {
			return nil, nil, err
		}
		scheds = append(scheds, st)
	}
	return scheds, events, nil
}

func recordUniqueSchedule(seenRaw, seenNames map[string]bool, st ScheduleTrigger, label string) error {
	if seenRaw[st.Raw] {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s: duplicate schedule %q", label, st.Raw), nil)
	}
	seenRaw[st.Raw] = true
	if st.Name == "" {
		return nil
	}
	if seenNames[st.Name] {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s: duplicate schedule name %q", label, st.Name), nil)
	}
	seenNames[st.Name] = true
	return nil
}

func parseOneTrigger(item any, label, grpActiveHours string, grpDebounce time.Duration) (ScheduleTrigger, EventTrigger, bool, error) {
	switch tv := item.(type) {
	case string:
		if model.DurationRe.MatchString(tv) {
			d, err := model.ParseDuration(tv, label, false)
			if err != nil || d <= 0 {
				return ScheduleTrigger{}, EventTrigger{}, false, model.NewRuntimeError("config_error", label+" duration must be > 0", err)
			}
			return ScheduleTrigger{Raw: tv, Every: d, ActiveHours: grpActiveHours}, EventTrigger{}, true, nil
		}
		parsed, err := cronexpr.Parse(tv)
		if err != nil {
			return ScheduleTrigger{}, EventTrigger{}, false, model.NewRuntimeError("config_error", fmt.Sprintf("%s: %v", label, err), err)
		}
		return ScheduleTrigger{Raw: tv, Cron: tv, Parsed: parsed, ActiveHours: grpActiveHours}, EventTrigger{}, true, nil
	case map[string]any:
		if _, hasEvent := tv["event"]; hasEvent {
			et, err := parseEventTrigger(tv, label, grpActiveHours, grpDebounce)
			return ScheduleTrigger{}, et, false, err
		}
		st, err := parseScheduleTrigger(tv, label, grpActiveHours)
		return st, EventTrigger{}, true, err
	default:
		return ScheduleTrigger{}, EventTrigger{}, false, model.NewRuntimeError("config_error", label+" must be a duration, cron, or trigger object", nil)
	}
}

func parseScheduleTrigger(m map[string]any, label, grpActiveHours string) (ScheduleTrigger, error) {
	st := ScheduleTrigger{ActiveHours: grpActiveHours}
	everyRaw, hasEvery := m["every"]
	cronRaw, hasCron := m["cron"]
	if hasEvery == hasCron {
		return st, model.NewRuntimeError("config_error", label+" must specify exactly one of every or cron", nil)
	}
	if hasEvery {
		if err := parseEverySchedule(&st, everyRaw, label); err != nil {
			return st, err
		}
	} else {
		if err := parseCronSchedule(&st, cronRaw, label); err != nil {
			return st, err
		}
	}
	if err := parseScheduleOptions(&st, m, label, hasCron); err != nil {
		return st, err
	}
	return st, nil
}

func parseEverySchedule(st *ScheduleTrigger, raw any, label string) error {
	s, err := optString(raw, label+".every", 32)
	if err != nil {
		return err
	}
	d, err := model.ParseDuration(s, label+".every", false)
	if err != nil || d <= 0 {
		return model.NewRuntimeError("config_error", label+".every must be > 0", err)
	}
	st.Every, st.Raw = d, s
	return nil
}

func parseCronSchedule(st *ScheduleTrigger, raw any, label string) error {
	s, err := optString(raw, label+".cron", 128)
	if err != nil {
		return err
	}
	parsed, err := cronexpr.Parse(s)
	if err != nil {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s.cron: %v", label, err), err)
	}
	st.Cron, st.Raw, st.Parsed = s, s, parsed
	return nil
}

func parseScheduleOptions(st *ScheduleTrigger, m map[string]any, label string, hasCron bool) error {
	var err error
	if err := optNameInto(m, "name", label+".name", &st.Name); err != nil {
		return err
	}
	if b, ok := m["backfill"]; ok && b != nil {
		if st.Backfill, err = parseDurationField(b, label+".backfill", false); err != nil || st.Backfill <= 0 {
			return model.NewRuntimeError("config_error", label+".backfill must be > 0", err)
		}
		st.HasBackfill = true
	}
	if o, ok := m["overlap"]; ok && o != nil {
		if st.Overlap, err = parseDurationField(o, label+".overlap", true); err != nil || st.Overlap < 0 {
			return model.NewRuntimeError("config_error", label+".overlap must be >= 0", err)
		}
		st.HasOverlap = true
	}
	if md, ok := m["max_delay"]; ok && md != nil {
		if !hasCron {
			return model.NewRuntimeError("config_error", label+".max_delay is valid only on cron triggers", nil)
		}
		d, err := parseDurationField(md, label+".max_delay", false)
		if err != nil || d <= 0 || d > maxDelaySecs*time.Second {
			return model.NewRuntimeError("config_error", label+".max_delay must be 1s..7d", err)
		}
		st.MaxDelay = d
	}
	if ah, ok := m["active_hours"]; ok && ah != nil {
		if st.ActiveHours, err = parseActiveHours(ah, label+".active_hours"); err != nil {
			return err
		}
	}
	return nil
}

func parseEventTrigger(m map[string]any, label, grpActiveHours string, grpDebounce time.Duration) (EventTrigger, error) {
	et := EventTrigger{ActiveHours: grpActiveHours, Debounce: grpDebounce}
	switch ev := m["event"].(type) {
	case string:
		if !model.EventKindRe.MatchString(ev) {
			return et, model.NewRuntimeError("config_error", fmt.Sprintf("%s.event: invalid kind %q", label, ev), nil)
		}
		et.Kind = ev
	case map[string]any:
		if err := parseEventMatch(&et, ev, label+".event"); err != nil {
			return et, err
		}
	default:
		return et, model.NewRuntimeError("config_error", label+".event must be a kind string or matcher object", nil)
	}
	var err error
	if deb, ok := m["debounce"]; ok && deb != nil {
		d, err := parseDurationField(deb, label+".debounce", false)
		if err != nil || d <= 0 || d > maxDebounceSecs*time.Second {
			return et, model.NewRuntimeError("config_error", label+".debounce must be 1s..1h", err)
		}
		et.Debounce = d
	}
	if cd, ok := m["cooldown"]; ok && cd != nil {
		d, err := parseDurationField(cd, label+".cooldown", false)
		if err != nil || d <= 0 || d > maxCooldownSecs*time.Second {
			return et, model.NewRuntimeError("config_error", label+".cooldown must be 1s..7d", err)
		}
		et.Cooldown = d
	}
	if ah, ok := m["active_hours"]; ok && ah != nil {
		if et.ActiveHours, err = parseActiveHours(ah, label+".active_hours"); err != nil {
			return et, err
		}
	}
	return et, nil
}

func parseEventMatch(et *EventTrigger, em map[string]any, label string) error {
	if err := optStringInto(em, "kind", label+".kind", 128, &et.Kind); err != nil {
		return err
	}
	if err := optNameInto(em, "source", label+".source", &et.Source); err != nil {
		return err
	}
	if w, ok := em["where"]; ok && w != nil {
		preds, err := parseWhere(w, label+".where")
		if err != nil {
			return err
		}
		et.Where = preds
	}
	return nil
}

func parseWhere(raw any, label string) (map[string]EventPredicate, error) {
	wm, err := asMap(raw, label)
	if err != nil || len(wm) == 0 {
		return nil, model.NewRuntimeError("config_error", label+" must be a non-empty map", err)
	}
	out := make(map[string]EventPredicate, len(wm))
	for path, val := range wm {
		if path == "" || len(path) > 128 {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("%s: invalid field path %q", label, path), nil)
		}
		pred, err := parseOnePredicate(val, label+"."+path)
		if err != nil {
			return nil, err
		}
		out[path] = pred
	}
	return out, nil
}

func parseOnePredicate(val any, label string) (EventPredicate, error) {
	opMap, isMap := val.(map[string]any)
	if !isMap {
		return EventPredicate{Kind: "eq", Value: val}, nil
	}
	if len(opMap) != 1 {
		return EventPredicate{}, model.NewRuntimeError("config_error", label+" predicate object must have exactly one operator (in, exists, prefix)", nil)
	}
	if inRaw, ok := opMap["in"]; ok {
		arr, ok := inRaw.([]any)
		if !ok || len(arr) == 0 || len(arr) > 64 {
			return EventPredicate{}, model.NewRuntimeError("config_error", label+".in must be a list of 1..64 scalars", nil)
		}
		return EventPredicate{Kind: "in", InVals: arr}, nil
	}
	if exRaw, ok := opMap["exists"]; ok {
		b, ok := exRaw.(bool)
		if !ok {
			return EventPredicate{}, model.NewRuntimeError("config_error", label+".exists must be a boolean", nil)
		}
		return EventPredicate{Kind: "exists", Exists: b}, nil
	}
	if pfRaw, ok := opMap["prefix"]; ok {
		s, ok := pfRaw.(string)
		if !ok || s == "" || len(s) > 512 {
			return EventPredicate{}, model.NewRuntimeError("config_error", label+".prefix must be a non-empty string", nil)
		}
		return EventPredicate{Kind: "prefix", Prefix: s}, nil
	}
	return EventPredicate{}, model.NewRuntimeError("config_error", label+" unknown predicate operator", nil)
}

// ResolveLoopArgv returns the loop's explicit argv or resolves an executable
// (+x, #! shebang, non-symlink dir/file, owned by euid, not group/world-writable)
// convention script under sensors/, routines/, or agents/.
func ResolveLoopArgv(store *fsx.Store, loop LoopSpec) ([]string, error) {
	if len(loop.Run) > 0 {
		if strings.Contains(loop.Run[0], "{{") && strings.Contains(loop.Run[0], "}}") {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: placeholders are forbidden in run[0]", loop.Name), nil)
		}
		return slices.Clone(loop.Run), nil
	}
	matches, err := findConventionScripts(store, loop.Name)
	if err != nil {
		return nil, err
	}
	if len(matches) != 1 {
		if len(matches) == 0 {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: no run command or executable script found under sensors/, routines/, or agents/", loop.Name), nil)
		}
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: ambiguous convention scripts %v; set run: explicitly", loop.Name, matches), nil)
	}
	rel := matches[0]
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), rel, false)
	if err != nil {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s: %v", loop.Name, rel, err), err)
	}
	defer func() { _ = f.Close() }()
	if err := fsx.CheckOwnerInfo(info, rel); err != nil {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s is not owned by current user", loop.Name, rel), err)
	}
	perm := info.Mode().Perm()
	if perm&0o022 != 0 {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s must not be group/world-writable (mode %04o)", loop.Name, rel, perm), nil)
	}
	if perm&0o111 == 0 {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s must be executable (+x) with a shebang (or set run: explicitly)", loop.Name, rel), nil)
	}
	if err := verifyShebang(f, loop.Name, rel); err != nil {
		return nil, err
	}
	return []string{filepath.FromSlash(store.Abs(rel))}, nil
}

func verifyShebang(f *os.File, loopName, rel string) error {
	var head [256]byte
	n, err := f.ReadAt(head[:], 0)
	if err != nil && err != io.EOF {
		return model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: read %s: %v", loopName, rel, err), err)
	}
	data := head[:n]
	if len(data) < 3 || data[0] != '#' || data[1] != '!' {
		return model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s must start with a #! shebang (or set run: explicitly)", loopName, rel), nil)
	}
	line, _, _ := bytes.Cut(data[2:], []byte{'\n'})
	if len(bytes.TrimSpace(line)) == 0 {
		return model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: %s has an empty #! shebang", loopName, rel), nil)
	}
	return nil
}

func findConventionScripts(store *fsx.Store, name string) ([]string, error) {
	var matches []string
	for _, dir := range loopDirs {
		dinfo, derr := store.Root().Lstat(dir)
		if derr != nil {
			if fsx.IsNotExist(derr) {
				continue
			}
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: inspect %s: %v", name, dir, derr), derr)
		}
		if dinfo.Mode()&os.ModeSymlink != 0 {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: refusing symlink directory %s", name, dir), fsx.ErrSymlink)
		}
		if !dinfo.IsDir() {
			continue
		}
		for _, ext := range []string{"", ".sh", ".py"} {
			rel := dir + "/" + name + ext
			info, err := store.Root().Lstat(rel)
			if err != nil {
				if fsx.IsNotExist(err) {
					continue
				}
				return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: inspect %s: %v", name, rel, err), err)
			}
			if info.Mode()&os.ModeSymlink != 0 {
				return nil, model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: refusing symlink %s", name, rel), fsx.ErrSymlink)
			}
			if info.Mode().IsRegular() {
				matches = append(matches, rel)
			}
		}
	}
	return matches, nil
}
