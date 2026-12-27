package config

import (
	"encoding/json/jsontext"
	"encoding/json/v2"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v43/internal/cronexpr"
	"github.com/fmind/brain-framework/v43/internal/model"
)

const maxLoopArgv = 64

func convertLoops(in map[string]*wireLoop, groups map[string]GroupSpec) (map[string]LoopSpec, error) {
	out := make(map[string]LoopSpec, len(in))
	for name, wl := range in {
		ls, err := convertOneLoop(name, wl, groups)
		if err != nil {
			return nil, err
		}
		out[name] = ls
	}
	return out, nil
}

func convertOneLoop(name string, wl *wireLoop, groups map[string]GroupSpec) (LoopSpec, error) {
	label := "bf.yaml.loops." + name
	ls := LoopSpec{
		Name: name, Mode: "cycle", Enabled: true, Home: "inherit",
		Window: WindowSpec{Backfill: defaultBackfillSecs * time.Second}, Env: map[string]string{},
	}
	if wl == nil {
		wl = &wireLoop{}
	}
	if err := checkSafeString(wl.Description, label+".description"); err != nil {
		return LoopSpec{}, err
	}
	ls.Group, ls.Description = wl.Group, wl.Description
	if wl.Mode != "" {
		ls.Mode = wl.Mode
	}
	if wl.Enabled != nil {
		ls.Enabled = *wl.Enabled
	}
	grp, hasGrp := groups[ls.Group]
	if err := applyLoopCommon(&ls, wl, grp, hasGrp, label); err != nil {
		return LoopSpec{}, err
	}
	if ls.Mode == "daemon" {
		return ls, nil
	}
	if err := applyLoopCycle(&ls, wl, grp, hasGrp, label); err != nil {
		return LoopSpec{}, err
	}
	return ls, nil
}

func applyLoopCommon(ls *LoopSpec, wl *wireLoop, grp GroupSpec, hasGrp bool, label string) error {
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
	if wl.View != "" {
		ls.View = wl.View
	}
	if wl.Home != "" {
		ls.Home = wl.Home
	}
	if len(wl.Run) > 0 {
		if err := checkSafeSlice(wl.Run, label+".run"); err != nil {
			return err
		}
		ls.Run = slices.Clone(wl.Run)
	}
	if len(wl.Args) > 0 {
		if err := checkSafeSlice(wl.Args, label+".args"); err != nil {
			return err
		}
		ls.Run = append(ls.Run, wl.Args...)
	}
	if len(ls.Run) == 0 {
		return model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: run command is required (set run: on loop or group)", ls.Name), nil)
	}
	if len(ls.Run) > maxLoopArgv {
		return model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: combined run and args exceed %d items", ls.Name, maxLoopArgv), nil)
	}
	if strings.Contains(ls.Run[0], "{{") && strings.Contains(ls.Run[0], "}}") {
		return model.NewRuntimeError("config_error", fmt.Sprintf("loop %s: placeholders are forbidden in run[0]", ls.Name), nil)
	}
	ls.Emit = wl.Emit
	loopEnv, err := convertEnvMap(wl.Env, label+".env")
	if err != nil {
		return err
	}
	mergeEnv(ls.Env, loopEnv)
	loopFrom, err := convertEnvFrom(wl.EnvFrom, label+".env_from")
	if err != nil {
		return err
	}
	ls.EnvFrom = dedupeStrings(append(ls.EnvFrom, loopFrom...))
	return nil
}

func applyLoopCycle(ls *LoopSpec, wl *wireLoop, grp GroupSpec, hasGrp bool, label string) error {
	applyGroupCycleDefaults(ls, grp, hasGrp)
	if wl.Pool != "" {
		ls.Pool = wl.Pool
	}
	if wl.Timeout != "" {
		d, err := parseBoundedDuration(wl.Timeout, label+".timeout", maxTimeoutSecs*time.Second)
		if err != nil {
			return err
		}
		ls.Timeout = d
	}
	if wl.Network != nil {
		ls.Network = *wl.Network
	}
	if wl.ActiveHours != "" {
		ls.ActiveHours = wl.ActiveHours
	}
	if wl.Debounce != "" {
		d, err := parseBoundedDuration(wl.Debounce, label+".debounce", maxDebounceSecs*time.Second)
		if err != nil {
			return err
		}
		ls.Debounce = d
	}
	if wl.Window != nil {
		win, hasB, hasO, err := convertWindow(wl.Window, label+".window")
		if err != nil {
			return err
		}
		if hasB {
			ls.Window.Backfill = win.Backfill
		}
		if hasO {
			ls.Window.Overlap = win.Overlap
		}
	}
	if err := applyLoopIngest(ls, wl.Ingest, grp, hasGrp, label); err != nil {
		return err
	}
	if !isJSONEmpty(wl.When) {
		scheds, evs, err := convertWhen(wl.When, label+".when", ls.ActiveHours, ls.Debounce)
		if err != nil {
			return err
		}
		ls.Schedules, ls.Events = scheds, evs
	}
	return nil
}

func applyGroupCycleDefaults(ls *LoopSpec, grp GroupSpec, hasGrp bool) {
	ls.Pool, ls.Timeout = defaultPoolName, defaultTimeoutSecs*time.Second
	if !hasGrp {
		return
	}
	if grp.Pool != "" {
		ls.Pool = grp.Pool
	}
	if grp.Timeout > 0 {
		ls.Timeout = grp.Timeout
	}
	if grp.ActiveHours != "" {
		ls.ActiveHours = grp.ActiveHours
	}
	if grp.Debounce > 0 {
		ls.Debounce = grp.Debounce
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

func applyLoopIngest(ls *LoopSpec, raw jsontext.Value, grp GroupSpec, hasGrp bool, label string) error {
	var base *IngestSpec
	if hasGrp && grp.Ingest != nil {
		base = grp.Ingest
	}
	if isJSONEmpty(raw) {
		if ls.Emit != "" || base == nil {
			return nil
		}
		if err := validateSourceName(ls.Name, label+".ingest"); err != nil {
			return err
		}
		ls.Ingest = cloneIngestSpec(base)
		return nil
	}
	spec, optOut, err := decodeIngest(raw, label+".ingest", base)
	if err != nil || optOut {
		return err
	}
	if err := validateIngestSpec(spec, label+".ingest"); err != nil {
		return err
	}
	if err := validateSourceName(ls.Name, label+".ingest"); err != nil {
		return err
	}
	ls.Ingest = spec
	return nil
}

func cloneIngestSpec(src *IngestSpec) *IngestSpec {
	if src == nil {
		return nil
	}
	cp := *src
	if src.MaxDropRatio != nil {
		r := *src.MaxDropRatio
		cp.MaxDropRatio = &r
	}
	return &cp
}

func clearSnapshotGuards(spec *IngestSpec) {
	spec.AllowEmpty = false
	spec.Rolling = false
	spec.MaxDropRatio = nil
}

func validateIngestSpec(spec *IngestSpec, label string) error {
	if spec == nil {
		return nil
	}
	if spec.Mode != "snapshot" && (spec.AllowEmpty || spec.Rolling || spec.MaxDropRatio != nil) {
		return model.NewRuntimeError("config_error", label+": allow_empty, rolling, and max_drop_ratio are valid only when ingest.mode is snapshot", nil)
	}
	return nil
}

func decodeIngest(raw jsontext.Value, label string, base *IngestSpec) (*IngestSpec, bool, error) {
	switch raw[0] {
	case 'f':
		return nil, true, nil
	case '"':
		var mode string
		if err := json.Unmarshal(raw, &mode); err != nil {
			return nil, false, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
		}
		spec := &IngestSpec{Search: "include"}
		if base != nil {
			spec = cloneIngestSpec(base)
		}
		spec.Mode = mode
		if mode != "snapshot" {
			clearSnapshotGuards(spec)
		}
		return spec, false, nil
	default:
		var wi wireIngest
		if err := json.Unmarshal(raw, &wi); err != nil {
			return nil, false, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
		}
		spec := &IngestSpec{Mode: "upsert", Search: "include"}
		if base != nil {
			spec = cloneIngestSpec(base)
		}
		applyWireIngest(spec, wi)
		return spec, false, nil
	}
}

func applyWireIngest(spec *IngestSpec, wi wireIngest) {
	if wi.Mode != "" {
		spec.Mode = wi.Mode
		if wi.Mode != "snapshot" {
			clearSnapshotGuards(spec)
		}
	}
	if wi.Schema != "" {
		spec.Schema = wi.Schema
	}
	if wi.Search != "" {
		spec.Search = wi.Search
	}
	if wi.AllowEmpty != nil {
		spec.AllowEmpty = *wi.AllowEmpty
	}
	if wi.Rolling != nil {
		spec.Rolling = *wi.Rolling
	}
	if wi.MaxDropRatio != nil {
		r := *wi.MaxDropRatio
		spec.MaxDropRatio = &r
	}
}

func convertWindow(ww *wireWindow, label string) (win WindowSpec, hasB, hasO bool, err error) {
	if ww.Backfill != "" {
		if win.Backfill, err = model.ParseDuration(ww.Backfill, label+".backfill", false); err != nil || win.Backfill <= 0 {
			return win, false, false, model.NewRuntimeError("config_error", label+".backfill must be > 0", err)
		}
		hasB = true
	}
	if !isJSONEmpty(ww.Overlap) {
		if win.Overlap, err = decodeDurationValue(ww.Overlap, label+".overlap", true); err != nil || win.Overlap < 0 {
			return win, false, false, model.NewRuntimeError("config_error", label+".overlap must be >= 0", err)
		}
		hasO = true
	}
	return win, hasB, hasO, nil
}

func convertWhen(raw jsontext.Value, label, grpActiveHours string, grpDebounce time.Duration) ([]ScheduleTrigger, []EventTrigger, error) {
	items := []jsontext.Value{raw}
	if raw[0] == '[' {
		if err := json.Unmarshal(raw, &items); err != nil {
			return nil, nil, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
		}
	}
	var scheds []ScheduleTrigger
	var events []EventTrigger
	seenRaw, seenNames, seenEvery := map[string]bool{}, map[string]bool{}, map[time.Duration]bool{}
	for i, item := range items {
		st, et, isSched, err := convertOneTrigger(item, fmt.Sprintf("%s[%d]", label, i), grpActiveHours, grpDebounce)
		if err != nil {
			return nil, nil, err
		}
		if !isSched {
			events = append(events, et)
			continue
		}
		if err := recordUniqueSchedule(seenRaw, seenNames, seenEvery, st, label); err != nil {
			return nil, nil, err
		}
		scheds = append(scheds, st)
	}
	return scheds, events, nil
}

func recordUniqueSchedule(seenRaw, seenNames map[string]bool, seenEvery map[time.Duration]bool, st ScheduleTrigger, label string) error {
	if seenRaw[st.Raw] {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s: duplicate schedule %q", label, st.Raw), nil)
	}
	seenRaw[st.Raw] = true
	if st.Every > 0 {
		if seenEvery[st.Every] {
			return model.NewRuntimeError("config_error", fmt.Sprintf("%s: duplicate schedule interval %q", label, st.Raw), nil)
		}
		seenEvery[st.Every] = true
	}
	if st.Name == "" {
		return nil
	}
	if seenNames[st.Name] {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s: duplicate schedule name %q", label, st.Name), nil)
	}
	seenNames[st.Name] = true
	return nil
}

func convertOneTrigger(raw jsontext.Value, label, grpActiveHours string, grpDebounce time.Duration) (ScheduleTrigger, EventTrigger, bool, error) {
	if raw[0] == '"' {
		st, err := convertStringTrigger(raw, label, grpActiveHours)
		return st, EventTrigger{}, true, err
	}
	var obj map[string]jsontext.Value
	if err := json.Unmarshal(raw, &obj); err != nil {
		return ScheduleTrigger{}, EventTrigger{}, false, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
	}
	if _, isEvent := obj["event"]; isEvent {
		et, err := convertEventTrigger(raw, label, grpActiveHours, grpDebounce)
		return ScheduleTrigger{}, et, false, err
	}
	st, err := convertScheduleTrigger(raw, label, grpActiveHours)
	return st, EventTrigger{}, true, err
}

func convertStringTrigger(raw jsontext.Value, label, grpActiveHours string) (ScheduleTrigger, error) {
	var s string
	if err := json.Unmarshal(raw, &s); err != nil {
		return ScheduleTrigger{}, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
	}
	if model.DurationRe.MatchString(s) {
		d, err := model.ParseDuration(s, label, false)
		if err != nil || d <= 0 {
			return ScheduleTrigger{}, model.NewRuntimeError("config_error", label+" duration must be > 0", err)
		}
		return ScheduleTrigger{Raw: s, Every: d, ActiveHours: grpActiveHours}, nil
	}
	parsed, err := cronexpr.Parse(s)
	if err != nil {
		return ScheduleTrigger{}, model.NewRuntimeError("config_error", fmt.Sprintf("%s: %v", label, err), err)
	}
	return ScheduleTrigger{Raw: s, Cron: s, Parsed: parsed, ActiveHours: grpActiveHours}, nil
}

func convertScheduleTrigger(raw jsontext.Value, label, grpActiveHours string) (ScheduleTrigger, error) {
	var ws wireScheduleTrigger
	if err := json.Unmarshal(raw, &ws); err != nil {
		return ScheduleTrigger{}, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
	}
	st := ScheduleTrigger{Name: ws.Name, ActiveHours: grpActiveHours}
	if ws.ActiveHours != "" {
		st.ActiveHours = ws.ActiveHours
	}
	if (ws.Every != "") == (ws.Cron != "") {
		return st, model.NewRuntimeError("config_error", label+" must specify exactly one of every or cron", nil)
	}
	if ws.Every != "" && ws.MaxDelay != "" {
		return st, model.NewRuntimeError("config_error", label+".max_delay is valid only on cron triggers", nil)
	}
	if ws.Every != "" {
		d, err := model.ParseDuration(ws.Every, label+".every", false)
		if err != nil || d <= 0 {
			return st, model.NewRuntimeError("config_error", label+".every must be > 0", err)
		}
		st.Every, st.Raw = d, ws.Every
	} else {
		parsed, err := cronexpr.Parse(ws.Cron)
		if err != nil {
			return st, model.NewRuntimeError("config_error", fmt.Sprintf("%s.cron: %v", label, err), err)
		}
		st.Cron, st.Raw, st.Parsed = ws.Cron, ws.Cron, parsed
	}
	return applyScheduleOptions(st, ws, label)
}

func applyScheduleOptions(st ScheduleTrigger, ws wireScheduleTrigger, label string) (ScheduleTrigger, error) {
	var err error
	if ws.Backfill != "" {
		if st.Backfill, err = model.ParseDuration(ws.Backfill, label+".backfill", false); err != nil || st.Backfill <= 0 {
			return st, model.NewRuntimeError("config_error", label+".backfill must be > 0", err)
		}
		st.HasBackfill = true
	}
	if !isJSONEmpty(ws.Overlap) {
		if st.Overlap, err = decodeDurationValue(ws.Overlap, label+".overlap", true); err != nil || st.Overlap < 0 {
			return st, model.NewRuntimeError("config_error", label+".overlap must be >= 0", err)
		}
		st.HasOverlap = true
	}
	if ws.MaxDelay != "" {
		if st.MaxDelay, err = parseBoundedDuration(ws.MaxDelay, label+".max_delay", maxDelaySecs*time.Second); err != nil {
			return st, err
		}
	}
	return st, nil
}

func convertEventTrigger(raw jsontext.Value, label, grpActiveHours string, grpDebounce time.Duration) (EventTrigger, error) {
	var we wireEventTrigger
	if err := json.Unmarshal(raw, &we); err != nil {
		return EventTrigger{}, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
	}
	et := EventTrigger{ActiveHours: grpActiveHours, Debounce: grpDebounce}
	if we.ActiveHours != "" {
		et.ActiveHours = we.ActiveHours
	}
	if err := decodeEventMatch(&et, we.Event, label+".event"); err != nil {
		return et, err
	}
	var err error
	if we.Debounce != "" {
		if et.Debounce, err = parseBoundedDuration(we.Debounce, label+".debounce", maxDebounceSecs*time.Second); err != nil {
			return et, err
		}
	}
	if we.Cooldown != "" {
		if et.Cooldown, err = parseBoundedDuration(we.Cooldown, label+".cooldown", maxCooldownSecs*time.Second); err != nil {
			return et, err
		}
	}
	return et, nil
}

func decodeEventMatch(et *EventTrigger, raw jsontext.Value, label string) error {
	if len(raw) == 0 {
		return model.NewRuntimeError("config_error", label+" is required", nil)
	}
	if raw[0] == '"' {
		return json.Unmarshal(raw, &et.Kind)
	}
	var wm wireEventMatch
	if err := json.Unmarshal(raw, &wm); err != nil {
		return model.NewRuntimeError("config_error", label+": "+err.Error(), err)
	}
	et.Kind, et.Source = wm.Kind, wm.Source
	if len(wm.Where) == 0 {
		return nil
	}
	et.Where = make(map[string]EventPredicate, len(wm.Where))
	for path, pRaw := range wm.Where {
		pred, err := decodePredicate(pRaw, label+".where."+path)
		if err != nil {
			return err
		}
		et.Where[path] = pred
	}
	return nil
}

func decodePredicateScalar(raw jsontext.Value, label string) (any, error) {
	val, err := model.DecodeJSONStrict(raw, label, false)
	if err != nil {
		return nil, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
	}
	if s, ok := val.(string); ok {
		if err := checkSafeString(s, label); err != nil {
			return nil, err
		}
	}
	return val, nil
}

func decodePredicate(raw jsontext.Value, label string) (EventPredicate, error) {
	if len(raw) == 0 || raw[0] != '{' {
		val, err := decodePredicateScalar(raw, label)
		if err != nil {
			return EventPredicate{}, err
		}
		return EventPredicate{Kind: "eq", Value: val}, nil
	}
	var op map[string]jsontext.Value
	if err := json.Unmarshal(raw, &op); err != nil {
		return EventPredicate{}, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
	}
	if v, ok := op["in"]; ok {
		return decodePredicateIn(v, label+".in")
	}
	if v, ok := op["exists"]; ok {
		var b bool
		if err := json.Unmarshal(v, &b); err != nil {
			return EventPredicate{}, model.NewRuntimeError("config_error", label+".exists: "+err.Error(), err)
		}
		return EventPredicate{Kind: "exists", Exists: b}, nil
	}
	var s string
	if err := json.Unmarshal(op["prefix"], &s); err != nil {
		return EventPredicate{}, model.NewRuntimeError("config_error", label+".prefix: "+err.Error(), err)
	}
	if err := checkSafeString(s, label+".prefix"); err != nil {
		return EventPredicate{}, err
	}
	return EventPredicate{Kind: "prefix", Prefix: s}, nil
}

func decodePredicateIn(raw jsontext.Value, label string) (EventPredicate, error) {
	var rawArr []jsontext.Value
	if err := json.Unmarshal(raw, &rawArr); err != nil {
		return EventPredicate{}, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
	}
	arr := make([]any, len(rawArr))
	for i, elem := range rawArr {
		val, err := decodePredicateScalar(elem, fmt.Sprintf("%s[%d]", label, i))
		if err != nil {
			return EventPredicate{}, err
		}
		arr[i] = val
	}
	return EventPredicate{Kind: "in", InVals: arr}, nil
}

func convertEnvMap(in map[string]string, label string) (map[string]string, error) {
	out := make(map[string]string, len(in))
	for k, v := range in {
		if err := checkEnvKey(k, label+"."+k, false); err != nil {
			return nil, err
		}
		if err := checkSafeString(v, label+"."+k); err != nil {
			return nil, err
		}
		out[k] = v
	}
	return out, nil
}

func convertEnvFrom(in []string, label string) ([]string, error) {
	for _, k := range in {
		if err := checkEnvKey(k, label, true); err != nil {
			return nil, err
		}
	}
	return dedupeStrings(in), nil
}

func decodeDurationValue(raw jsontext.Value, label string, allowZero bool) (time.Duration, error) {
	if allowZero && string(raw) == "0" {
		return 0, nil
	}
	var s string
	if err := json.Unmarshal(raw, &s); err != nil {
		return 0, model.NewRuntimeError("config_error", label+": "+err.Error(), err)
	}
	return model.ParseDuration(s, label, allowZero)
}

func parseBoundedDuration(s, label string, maxDur time.Duration) (time.Duration, error) {
	d, err := model.ParseDuration(s, label, false)
	if err != nil || d <= 0 || d > maxDur {
		return 0, model.NewRuntimeError("config_error", fmt.Sprintf("%s must be 1s..%s", label, maxDur), err)
	}
	return d, nil
}

func checkSafeString(s, label string) error {
	if model.HasUnsafeTextControl(s) {
		return model.NewRuntimeError("config_error", label+" contains unsafe control characters", nil)
	}
	return nil
}

func checkSafeSlice(in []string, label string) error {
	for i, s := range in {
		if err := checkSafeString(s, fmt.Sprintf("%s[%d]", label, i)); err != nil {
			return err
		}
	}
	return nil
}

func validateSourceName(name, label string) error {
	if !model.NameRe.MatchString(name) || model.ReservedMemorySources[name] {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s: invalid or reserved source name %q", label, name), nil)
	}
	return nil
}

func isJSONEmpty(raw jsontext.Value) bool {
	return len(raw) == 0 || string(raw) == "null"
}

func dedupeStrings(in []string) []string {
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
