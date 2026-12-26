package config

import (
	"encoding/json/jsontext"
	"encoding/json/v2"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v42/internal/model"
)

type wireConfig struct {
	Version     int                    `json:"version"`
	Name        string                 `json:"name"`
	Description string                 `json:"description"`
	Timezone    string                 `json:"timezone"`
	Brains      map[string]string      `json:"brains"`
	Sources     map[string]*wireSource `json:"sources"`
	Views       map[string]wireView    `json:"views"`
	Check       *wireCheck             `json:"check"`
	Concurrency jsontext.Value         `json:"concurrency"`
	Watch       *wireWatch             `json:"watch"`
	Env         map[string]string      `json:"env"`
	Groups      map[string]wireGroup   `json:"groups"`
	Loops       map[string]*wireLoop   `json:"loops"`
}

type wireSource struct {
	Description string `json:"description"`
	Schema      string `json:"schema"`
	Search      string `json:"search"`
}

type wireView struct {
	Description  string                    `json:"description"`
	Notes        []string                  `json:"notes"`
	Sources      []string                  `json:"sources"`
	ExcludeAttrs map[string]jsontext.Value `json:"exclude_attrs"`
}

type wireCheck struct {
	Citations       jsontext.Value `json:"citations"`
	MaxSectionLines int            `json:"max_section_lines"`
	MaxSectionBytes int            `json:"max_section_bytes"`
}

type wireWatch struct {
	WakeSettle jsontext.Value `json:"wake_settle"`
}

type wireWindow struct {
	Backfill string         `json:"backfill"`
	Overlap  jsontext.Value `json:"overlap"`
}

type wireIngest struct {
	Mode   string `json:"mode"`
	Schema string `json:"schema"`
	Search string `json:"search"`
}

type wireGroup struct {
	Description string            `json:"description"`
	Pool        string            `json:"pool"`
	Timeout     string            `json:"timeout"`
	ActiveHours string            `json:"active_hours"`
	Debounce    string            `json:"debounce"`
	Run         []string          `json:"run"`
	Ingest      jsontext.Value    `json:"ingest"`
	Window      *wireWindow       `json:"window"`
	View        string            `json:"view"`
	Network     *bool             `json:"network"`
	Home        string            `json:"home"`
	Env         map[string]string `json:"env"`
	EnvFrom     []string          `json:"env_from"`
}

type wireLoop struct {
	Description string            `json:"description"`
	Group       string            `json:"group"`
	View        string            `json:"view"`
	Mode        string            `json:"mode"`
	Enabled     *bool             `json:"enabled"`
	Run         []string          `json:"run"`
	Args        []string          `json:"args"`
	Emit        string            `json:"emit"`
	Ingest      jsontext.Value    `json:"ingest"`
	Pool        string            `json:"pool"`
	Timeout     string            `json:"timeout"`
	Window      *wireWindow       `json:"window"`
	Network     *bool             `json:"network"`
	Home        string            `json:"home"`
	Env         map[string]string `json:"env"`
	EnvFrom     []string          `json:"env_from"`
	When        jsontext.Value    `json:"when"`
}

type wireScheduleTrigger struct {
	Name        string         `json:"name"`
	Every       string         `json:"every"`
	Cron        string         `json:"cron"`
	Backfill    string         `json:"backfill"`
	Overlap     jsontext.Value `json:"overlap"`
	MaxDelay    string         `json:"max_delay"`
	ActiveHours string         `json:"active_hours"`
}

type wireEventTrigger struct {
	Event       jsontext.Value `json:"event"`
	Debounce    string         `json:"debounce"`
	Cooldown    string         `json:"cooldown"`
	ActiveHours string         `json:"active_hours"`
}

type wireEventMatch struct {
	Kind   string                    `json:"kind"`
	Source string                    `json:"source"`
	Where  map[string]jsontext.Value `json:"where"`
}

func convertWireConfig(cfg *Config, doc wireConfig) error {
	if err := checkSafeString(doc.Description, "bf.yaml.description"); err != nil {
		return err
	}
	tz := doc.Timezone
	if tz == "" {
		tz = cfg.Timezone
	}
	if err := checkSafeString(tz, "bf.yaml.timezone"); err != nil {
		return err
	}
	loc, err := time.LoadLocation(tz)
	if err != nil {
		return model.NewRuntimeError("config_error", fmt.Sprintf("bf.yaml.timezone: unknown timezone %q", tz), err)
	}
	cfg.Description, cfg.Timezone, cfg.Location = doc.Description, tz, loc
	return convertWireSections(cfg, doc)
}

func convertWireSections(cfg *Config, doc wireConfig) error {
	var err error
	if cfg.Brains, err = convertBrains(doc.Brains); err != nil {
		return err
	}
	if cfg.Sources, err = convertSources(doc.Sources); err != nil {
		return err
	}
	if cfg.Views, err = convertViews(doc.Views); err != nil {
		return err
	}
	if cfg.Check, err = convertCheck(doc.Check); err != nil {
		return err
	}
	if cfg.Pools, err = convertConcurrency(doc.Concurrency); err != nil {
		return err
	}
	if cfg.Watch, err = convertWatch(doc.Watch); err != nil {
		return err
	}
	if cfg.Env, err = convertEnvMap(doc.Env, "bf.yaml.env"); err != nil {
		return err
	}
	if cfg.Groups, err = convertGroups(doc.Groups); err != nil {
		return err
	}
	cfg.Loops, err = convertLoops(doc.Loops, cfg.Groups)
	return err
}

func convertBrains(in map[string]string) (map[string]string, error) {
	out := make(map[string]string, len(in))
	for k, v := range in {
		if err := checkSafeString(v, "bf.yaml.brains."+k); err != nil {
			return nil, err
		}
		out[k] = v
	}
	return out, nil
}

func convertSources(in map[string]*wireSource) (map[string]SourceSpec, error) {
	out := make(map[string]SourceSpec, len(in))
	for name, ws := range in {
		spec := SourceSpec{Search: "include"}
		if ws != nil {
			if err := checkSafeString(ws.Description, "bf.yaml.sources."+name+".description"); err != nil {
				return nil, err
			}
			spec.Description, spec.Schema = ws.Description, ws.Schema
			if ws.Search != "" {
				spec.Search = ws.Search
			}
		}
		out[name] = spec
	}
	return out, nil
}

func convertViews(in map[string]wireView) (map[string]ViewSpec, error) {
	out := make(map[string]ViewSpec, len(in))
	for name, wv := range in {
		label := "bf.yaml.views." + name
		if err := checkSafeString(wv.Description, label+".description"); err != nil {
			return nil, err
		}
		spec := ViewSpec{Name: name, Description: wv.Description, sourceSet: make(map[string]bool, len(wv.Sources))}
		for _, pat := range wv.Notes {
			if err := checkSafeString(pat, label+".notes"); err != nil {
				return nil, err
			}
			if !model.IsCrossBrainNotePath(pat) {
				return nil, model.NewRuntimeError("config_error", fmt.Sprintf("%s.notes: invalid note path %q", label, pat), nil)
			}
		}
		spec.Notes = dedupeStrings(wv.Notes)
		for _, s := range wv.Sources {
			spec.sourceSet[s] = true
		}
		spec.Sources = dedupeStrings(wv.Sources)
		if len(wv.ExcludeAttrs) > 0 {
			ea, err := convertExcludeAttrs(wv.ExcludeAttrs, label+".exclude_attrs")
			if err != nil {
				return nil, err
			}
			spec.ExcludeAttrs = ea
		}
		out[name] = spec
	}
	return out, nil
}

func convertExcludeAttrs(in map[string]jsontext.Value, label string) (map[string][]string, error) {
	keys := make([]string, 0, len(in))
	for k := range in {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	out := make(map[string][]string, len(in))
	for _, k := range keys {
		raw := in[k]
		var vals []string
		if len(raw) > 0 && raw[0] == '[' {
			if err := json.Unmarshal(raw, &vals); err != nil {
				return nil, model.NewRuntimeError("config_error", label+"."+k+": "+err.Error(), err)
			}
		} else {
			var s string
			if err := json.Unmarshal(raw, &s); err != nil {
				return nil, model.NewRuntimeError("config_error", label+"."+k+": "+err.Error(), err)
			}
			vals = []string{s}
		}
		for i, s := range vals {
			if err := checkSafeString(s, label+"."+k); err != nil {
				return nil, err
			}
			vals[i] = strings.ToLower(s)
		}
		lk := strings.ToLower(k)
		merged := dedupeStrings(append(out[lk], vals...))
		slices.Sort(merged)
		out[lk] = merged
	}
	return out, nil
}

func convertCheck(wc *wireCheck) (CheckConfig, error) {
	var cc CheckConfig
	if wc == nil {
		return cc, nil
	}
	cc.MaxSectionLines, cc.MaxSectionBytes = wc.MaxSectionLines, wc.MaxSectionBytes
	if isJSONEmpty(wc.Citations) {
		return cc, nil
	}
	if wc.Citations[0] == '[' {
		var list []string
		if err := json.Unmarshal(wc.Citations, &list); err != nil {
			return cc, model.NewRuntimeError("config_error", "bf.yaml.check.citations: "+err.Error(), err)
		}
		cc.CitationPrefixes = dedupeStrings(list)
		return cc, nil
	}
	if err := json.Unmarshal(wc.Citations, &cc.CitationsAll); err != nil {
		return cc, model.NewRuntimeError("config_error", "bf.yaml.check.citations: "+err.Error(), err)
	}
	return cc, nil
}

func convertConcurrency(raw jsontext.Value) (map[string]int, error) {
	if isJSONEmpty(raw) {
		return map[string]int{defaultPoolName: defaultPoolWorkers}, nil
	}
	if raw[0] == '{' {
		var out map[string]int
		if err := json.Unmarshal(raw, &out); err != nil {
			return nil, model.NewRuntimeError("config_error", "bf.yaml.concurrency: "+err.Error(), err)
		}
		if _, ok := out[defaultPoolName]; !ok {
			out[defaultPoolName] = defaultPoolWorkers
		}
		return out, nil
	}
	var n int
	if err := json.Unmarshal(raw, &n); err != nil {
		return nil, model.NewRuntimeError("config_error", "bf.yaml.concurrency: "+err.Error(), err)
	}
	return map[string]int{defaultPoolName: n}, nil
}

func convertWatch(ww *wireWatch) (WatchConfig, error) {
	wc := WatchConfig{WakeSettle: defaultWakeSettle}
	if ww == nil || isJSONEmpty(ww.WakeSettle) {
		return wc, nil
	}
	d, err := decodeDurationValue(ww.WakeSettle, "bf.yaml.watch.wake_settle", true)
	if err != nil || d < 0 || d > maxWakeSettleSecs*time.Second {
		return wc, model.NewRuntimeError("config_error", "bf.yaml.watch.wake_settle must be 0s..10m", err)
	}
	wc.WakeSettle = d
	return wc, nil
}

func convertGroups(in map[string]wireGroup) (map[string]GroupSpec, error) {
	out := make(map[string]GroupSpec, len(in))
	for name, wg := range in {
		gs, err := convertOneGroup("bf.yaml.groups."+name, wg)
		if err != nil {
			return nil, err
		}
		out[name] = gs
	}
	return out, nil
}

func convertOneGroup(label string, wg wireGroup) (GroupSpec, error) {
	if err := checkSafeString(wg.Description, label+".description"); err != nil {
		return GroupSpec{}, err
	}
	if err := checkSafeSlice(wg.Run, label+".run"); err != nil {
		return GroupSpec{}, err
	}
	env, err := convertEnvMap(wg.Env, label+".env")
	if err != nil {
		return GroupSpec{}, err
	}
	envFrom, err := convertEnvFrom(wg.EnvFrom, label+".env_from")
	if err != nil {
		return GroupSpec{}, err
	}
	gs := GroupSpec{
		Description: wg.Description, Pool: wg.Pool, View: wg.View,
		ActiveHours: wg.ActiveHours, Run: wg.Run, Network: wg.Network,
		Home: wg.Home, Env: env, EnvFrom: envFrom,
	}
	if err := applyGroupTiming(&gs, wg, label); err != nil {
		return GroupSpec{}, err
	}
	return gs, nil
}

func applyGroupTiming(gs *GroupSpec, wg wireGroup, label string) error {
	var err error
	if wg.Timeout != "" {
		if gs.Timeout, err = parseBoundedDuration(wg.Timeout, label+".timeout", maxTimeoutSecs*time.Second); err != nil {
			return err
		}
	}
	if wg.Debounce != "" {
		if gs.Debounce, err = parseBoundedDuration(wg.Debounce, label+".debounce", maxDebounceSecs*time.Second); err != nil {
			return err
		}
	}
	if !isJSONEmpty(wg.Ingest) {
		spec, optOut, err := decodeIngest(wg.Ingest, label+".ingest")
		if err != nil || optOut {
			return model.NewRuntimeError("config_error", label+".ingest must be upsert, snapshot, or object", err)
		}
		gs.Ingest = spec
	}
	if wg.Window != nil {
		gs.Window, gs.HasBackfill, gs.HasOverlap, err = convertWindow(wg.Window, label+".window")
	}
	return err
}
