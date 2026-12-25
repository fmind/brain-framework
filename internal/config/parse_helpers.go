package config

import (
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v41/internal/model"
)

func parseBrains(raw any) (map[string]string, error) {
	m, err := optMap(raw, "bf.yaml.brains")
	if err != nil || m == nil {
		return map[string]string{}, err
	}
	out := make(map[string]string, len(m))
	for k, v := range m {
		if !model.NameRe.MatchString(k) {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("bf.yaml.brains: invalid alias %q", k), nil)
		}
		s, err := optString(v, "bf.yaml.brains."+k, 4096)
		if err != nil || s == "" {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("bf.yaml.brains.%s must be a non-empty path", k), err)
		}
		out[k] = s
	}
	return out, nil
}

func parseSources(raw any) (map[string]SourceSpec, error) {
	m, err := optMap(raw, "bf.yaml.sources")
	if err != nil || m == nil {
		return map[string]SourceSpec{}, err
	}
	out := make(map[string]SourceSpec, len(m))
	for k, v := range m {
		spec, err := parseOneSource(k, v)
		if err != nil {
			return nil, err
		}
		out[k] = spec
	}
	return out, nil
}

func parseOneSource(name string, raw any) (SourceSpec, error) {
	if model.ReservedMemorySources[name] {
		return SourceSpec{}, model.NewRuntimeError("config_error", fmt.Sprintf("bf.yaml.sources: reserved source name %q", name), nil)
	}
	spec := SourceSpec{Search: "include"}
	if raw == nil {
		return spec, nil
	}
	label := "bf.yaml.sources." + name
	sm, ok := raw.(map[string]any)
	if !ok {
		return spec, nil
	}
	if err := optStringInto(sm, "description", label+".description", 512, &spec.Description); err != nil {
		return spec, err
	}
	if err := optStringInto(sm, "schema", label+".schema", 64, &spec.Schema); err != nil {
		return spec, err
	}
	if spec.Schema != "" && model.ReservedMemorySources[spec.Schema] {
		return spec, model.NewRuntimeError("config_error", fmt.Sprintf("%s.schema: reserved source name %q", label, spec.Schema), nil)
	}
	if s, ok := sm["search"].(string); ok {
		spec.Search = s
	}
	return spec, nil
}

func parseViews(raw any) (map[string]ViewSpec, error) {
	m, err := optMap(raw, "bf.yaml.views")
	if err != nil || m == nil {
		return map[string]ViewSpec{}, err
	}
	out := make(map[string]ViewSpec, len(m))
	for name, v := range m {
		spec, err := parseOneView(name, v)
		if err != nil {
			return nil, err
		}
		out[name] = spec
	}
	return out, nil
}

func parseOneView(name string, raw any) (ViewSpec, error) {
	label := "bf.yaml.views." + name
	vm, ok := raw.(map[string]any)
	if !ok {
		return ViewSpec{}, model.NewRuntimeError("config_error", label+" must be a mapping", nil)
	}
	spec := ViewSpec{Name: name, sourceSet: map[string]bool{}}
	if err := optStringInto(vm, "description", label+".description", 512, &spec.Description); err != nil {
		return ViewSpec{}, err
	}
	if err := parseViewNotes(&spec, vm["notes"], label+".notes"); err != nil {
		return ViewSpec{}, err
	}
	if err := parseViewSources(&spec, vm["sources"], label+".sources"); err != nil {
		return ViewSpec{}, err
	}
	if eaRaw, ok := vm["exclude_attrs"]; ok && eaRaw != nil {
		var err error
		if spec.ExcludeAttrs, err = parseExcludeAttrs(eaRaw, label+".exclude_attrs"); err != nil {
			return ViewSpec{}, err
		}
	}
	return spec, nil
}

func parseViewNotes(spec *ViewSpec, raw any, label string) error {
	if raw == nil {
		return nil
	}
	notes, err := parseStringSlice(raw, label, 256, 512)
	if err != nil {
		return err
	}
	for _, pat := range notes {
		if !model.IsCrossBrainNotePath(pat) {
			return model.NewRuntimeError("config_error", fmt.Sprintf("%s: invalid note path %q", label, pat), nil)
		}
	}
	spec.Notes = dedupeStrings(notes)
	return nil
}

func parseViewSources(spec *ViewSpec, raw any, label string) error {
	if raw == nil {
		return nil
	}
	srcs, err := parseStringSlice(raw, label, 128, 64)
	if err != nil {
		return err
	}
	for _, s := range srcs {
		if err := validateSourceName(s, label); err != nil {
			return err
		}
		spec.sourceSet[s] = true
	}
	spec.Sources = dedupeStrings(srcs)
	return nil
}

func parseExcludeAttrs(raw any, label string) (map[string][]string, error) {
	m, err := asMap(raw, label)
	if err != nil || len(m) == 0 {
		return nil, model.NewRuntimeError("config_error", label+" must be a non-empty map", err)
	}
	out := make(map[string][]string, len(m))
	for k, v := range m {
		vals, err := parseExcludeAttrValues(k, v, label)
		if err != nil {
			return nil, err
		}
		out[strings.ToLower(k)] = vals
	}
	return out, nil
}

func parseExcludeAttrValues(k string, v any, label string) ([]string, error) {
	if k == "" || len(k) > 64 || strings.ContainsAny(k, " \t\r\n") {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("%s: invalid attr key %q", label, k), nil)
	}
	switch tv := v.(type) {
	case string:
		if tv == "" || len(tv) > 128 {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("%s.%s must be non-empty", label, k), nil)
		}
		return []string{strings.ToLower(tv)}, nil
	case []any:
		vals, err := parseStringSlice(tv, label+"."+k, 64, 128)
		if err != nil || len(vals) == 0 {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("%s.%s must be a non-empty string list", label, k), err)
		}
		for i, s := range vals {
			vals[i] = strings.ToLower(s)
		}
		return dedupeStrings(vals), nil
	default:
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("%s.%s must be a string or string list", label, k), nil)
	}
}

func parseCheck(raw any) (CheckConfig, error) {
	var cc CheckConfig
	m, ok := raw.(map[string]any)
	if !ok {
		return cc, nil
	}
	if err := parseCheckCitations(&cc, m["citations"]); err != nil {
		return cc, err
	}
	if err := optIntRangeInto(m, "max_section_lines", "bf.yaml.check.max_section_lines", 1, 100_000, &cc.MaxSectionLines); err != nil {
		return cc, err
	}
	if err := optIntRangeInto(m, "max_section_bytes", "bf.yaml.check.max_section_bytes", 1, model.MaxNote, &cc.MaxSectionBytes); err != nil {
		return cc, err
	}
	return cc, nil
}

func parseCheckCitations(cc *CheckConfig, raw any) error {
	if raw == nil {
		return nil
	}
	switch cv := raw.(type) {
	case bool:
		cc.CitationsAll = cv
		return nil
	case []any:
		list, err := parseStringSlice(cv, "bf.yaml.check.citations", 128, 64)
		if err != nil || len(list) == 0 {
			return model.NewRuntimeError("config_error", "bf.yaml.check.citations must be a bool or non-empty source list", err)
		}
		for _, s := range list {
			if err := validateSourceName(s, "bf.yaml.check.citations"); err != nil {
				return err
			}
		}
		cc.CitationPrefixes = dedupeStrings(list)
		return nil
	default:
		return model.NewRuntimeError("config_error", "bf.yaml.check.citations must be a bool or source list", nil)
	}
}

func parseConcurrency(raw any) (map[string]int, error) {
	if raw == nil {
		return map[string]int{defaultPoolName: defaultPoolWorkers}, nil
	}
	if n, ok := raw.(int64); ok {
		if n < 1 || n > maxPoolWorkers {
			return nil, model.NewRuntimeError("config_error", "bf.yaml.concurrency must be 1..32", nil)
		}
		return map[string]int{defaultPoolName: int(n)}, nil
	}
	m, ok := raw.(map[string]any)
	if !ok || len(m) == 0 || len(m) > maxPools {
		return nil, model.NewRuntimeError("config_error", "bf.yaml.concurrency must be 1..32 or a map of 1..32 pools", nil)
	}
	out := make(map[string]int, len(m)+1)
	for pool, val := range m {
		if !model.NameRe.MatchString(pool) {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("bf.yaml.concurrency: invalid pool name %q", pool), nil)
		}
		n, err := asInt(val, "bf.yaml.concurrency."+pool)
		if err != nil || n < 1 || n > maxPoolWorkers {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("bf.yaml.concurrency.%s must be an integer 1..32", pool), err)
		}
		out[pool] = n
	}
	if _, hasDefault := out[defaultPoolName]; !hasDefault {
		out[defaultPoolName] = defaultPoolWorkers
	}
	return out, nil
}

func parseWatch(raw any) (WatchConfig, error) {
	wc := WatchConfig{WakeSettle: defaultWakeSettle}
	m, ok := raw.(map[string]any)
	if !ok {
		return wc, nil
	}
	if ws, ok := m["wake_settle"]; ok && ws != nil {
		d, err := parseDurationField(ws, "bf.yaml.watch.wake_settle", true)
		if err != nil || d < 0 || d > maxWakeSettleSecs*time.Second {
			return wc, model.NewRuntimeError("config_error", "bf.yaml.watch.wake_settle must be 0s..10m", err)
		}
		wc.WakeSettle = d
	}
	return wc, nil
}

func asMap(v any, label string) (map[string]any, error) {
	m, ok := v.(map[string]any)
	if !ok {
		return nil, model.NewRuntimeError("config_error", label+" must be a mapping", nil)
	}
	return m, nil
}

func optMap(v any, label string) (map[string]any, error) {
	if v == nil {
		return nil, nil //nolint:nilnil // optional absent mapping returns nil map
	}
	return asMap(v, label)
}

func asInt(v any, label string) (int, error) {
	switch n := v.(type) {
	case int64:
		return int(n), nil
	case int:
		return n, nil
	default:
		return 0, model.NewRuntimeError("config_error", label+" must be an integer", nil)
	}
}

func requireInt(m map[string]any, key, label string) (int, error) {
	v, ok := m[key]
	if !ok || v == nil {
		return 0, model.NewRuntimeError("config_error", fmt.Sprintf("%s.%s is required", label, key), nil)
	}
	return asInt(v, label+"."+key)
}

func optIntRangeInto(m map[string]any, key, label string, lo, hi int, dst *int) error {
	raw, ok := m[key]
	if !ok || raw == nil {
		return nil
	}
	n, err := asInt(raw, label)
	if err != nil || n < lo || n > hi {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s must be %d..%d", label, lo, hi), err)
	}
	*dst = n
	return nil
}

func optString(v any, label string, maxLen int) (string, error) {
	s, ok := v.(string)
	if !ok {
		return "", model.NewRuntimeError("config_error", label+" must be a string", nil)
	}
	if len(s) > maxLen {
		return "", model.NewRuntimeError("config_error", fmt.Sprintf("%s exceeds max length %d", label, maxLen), nil)
	}
	if model.HasUnsafeTextControl(s) {
		return "", model.NewRuntimeError("config_error", label+" contains unsafe control characters", nil)
	}
	return s, nil
}

func optStringInto(m map[string]any, key, label string, maxLen int, dst *string) error {
	raw, ok := m[key]
	if !ok || raw == nil {
		return nil
	}
	s, err := optString(raw, label, maxLen)
	if err != nil {
		return err
	}
	*dst = s
	return nil
}

func optEnumInto(m map[string]any, key, label string, dst *string, allowed ...string) error {
	raw, ok := m[key]
	if !ok || raw == nil {
		return nil
	}
	s, err := optString(raw, label, 32)
	if err != nil || !slices.Contains(allowed, s) {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s must be one of %v", label, allowed), err)
	}
	*dst = s
	return nil
}

func optBoolInto(m map[string]any, key, label string, dst *bool) error {
	raw, ok := m[key]
	if !ok || raw == nil {
		return nil
	}
	b, ok := raw.(bool)
	if !ok {
		return model.NewRuntimeError("config_error", label+" must be a boolean", nil)
	}
	*dst = b
	return nil
}

func optNameInto(m map[string]any, key, label string, dst *string) error {
	raw, ok := m[key]
	if !ok || raw == nil {
		return nil
	}
	s, err := requireNameValue(raw, label)
	if err != nil {
		return err
	}
	*dst = s
	return nil
}

func requireNameValue(v any, label string) (string, error) {
	s, err := optString(v, label, 64)
	if err != nil {
		return "", err
	}
	if !model.NameRe.MatchString(s) {
		return "", model.NewRuntimeError("config_error", fmt.Sprintf("%s: invalid name %q", label, s), nil)
	}
	return s, nil
}

func validateSourceName(name, label string) error {
	if !model.NameRe.MatchString(name) || model.ReservedMemorySources[name] {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s: invalid or reserved source name %q", label, name), nil)
	}
	return nil
}

func parseStringSlice(raw any, label string, maxItems, maxLen int) ([]string, error) {
	arr, ok := raw.([]any)
	if !ok {
		return nil, model.NewRuntimeError("config_error", label+" must be a list", nil)
	}
	if len(arr) > maxItems {
		return nil, model.NewRuntimeError("config_error", fmt.Sprintf("%s exceeds %d items", label, maxItems), nil)
	}
	out := make([]string, 0, len(arr))
	for i, item := range arr {
		s, err := optString(item, fmt.Sprintf("%s[%d]", label, i), maxLen)
		if err != nil || s == "" {
			return nil, model.NewRuntimeError("config_error", fmt.Sprintf("%s[%d] must be a non-empty string", label, i), err)
		}
		out = append(out, s)
	}
	return out, nil
}

func parseArgv(raw any, label string) ([]string, error) {
	argv, err := parseStringSlice(raw, label, maxArgvItems, maxArgvLen)
	if err != nil || len(argv) == 0 {
		return nil, model.NewRuntimeError("config_error", label+" must be a non-empty argv list", err)
	}
	return argv, nil
}

func parseEnvMap(raw any, label string) (map[string]string, error) {
	m, err := optMap(raw, label)
	if err != nil || m == nil {
		return map[string]string{}, err
	}
	out := make(map[string]string, len(m))
	for k, v := range m {
		if err := checkEnvKey(k, label+"."+k, false); err != nil {
			return nil, err
		}
		s, ok := v.(string)
		if !ok || len(s) > 4096 || model.HasUnsafeTextControl(s) {
			return nil, model.NewRuntimeError("config_error", label+"."+k+" must be a safe string (<= 4096 bytes)", nil)
		}
		out[k] = s
	}
	return out, nil
}

func parseEnvFrom(raw any, label string) ([]string, error) {
	if raw == nil {
		return nil, nil
	}
	list, err := parseStringSlice(raw, label, maxEnvFrom, 128)
	if err != nil {
		return nil, err
	}
	for _, k := range list {
		if err := checkEnvKey(k, label, true); err != nil {
			return nil, err
		}
	}
	return dedupeStrings(list), nil
}

func parseDurationField(raw any, label string, allowZero bool) (time.Duration, error) {
	if allowZero {
		if n, ok := raw.(int64); ok && n == 0 {
			return 0, nil
		}
	}
	s, err := optString(raw, label, 32)
	if err != nil {
		return 0, err
	}
	return model.ParseDuration(s, label, allowZero)
}

func parseActiveHours(raw any, label string) (string, error) {
	s, err := optString(raw, label, 11)
	if err != nil || !activeHoursRe.MatchString(s) {
		return "", model.NewRuntimeError("config_error", label+" must match HH:MM-HH:MM (24h)", err)
	}
	return s, nil
}

func dedupeStrings(in []string) []string {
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
