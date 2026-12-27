// Package config parses strict YAML 1.2 bf.yaml (version 26) configurations,
// manages blocked environment keys, discovers brain roots and views,
// and serves embedded JSON Schemas.
package config

import (
	"encoding/json/v2"
	"fmt"
	"maps"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v43/internal/cronexpr"
	"github.com/fmind/brain-framework/v43/internal/fsx"
	"github.com/fmind/brain-framework/v43/internal/model"
)

const (
	defaultBackfillSecs = 86400
	defaultTimeoutSecs  = 300
	defaultPoolName     = "default"
	defaultPoolWorkers  = 4
	defaultWakeSettle   = 15 * time.Second
	maxWakeSettleSecs   = 600
	maxTimeoutSecs      = 86400
	maxDebounceSecs     = 3600
	maxCooldownSecs     = 7 * 86400
	maxDelaySecs        = 7 * 86400
)

// Config represents a validated bf.yaml (version 25).
type Config struct {
	Version     int                   `json:"version"`
	Name        string                `json:"name"`
	Description string                `json:"description,omitempty"`
	Timezone    string                `json:"timezone"`
	Location    *time.Location        `json:"-"`
	Brains      map[string]string     `json:"brains,omitempty"`
	Sources     map[string]SourceSpec `json:"sources,omitempty"`
	Views       map[string]ViewSpec   `json:"views,omitempty"`
	Check       CheckConfig           `json:"check,omitzero"`
	Pools       map[string]int        `json:"concurrency"`
	Watch       WatchConfig           `json:"watch,omitzero"`
	Groups      map[string]GroupSpec  `json:"groups,omitempty"`
	Env         map[string]string     `json:"env,omitempty"`
	Loops       map[string]LoopSpec   `json:"loops,omitempty"`
	SearchExcl  map[string]bool       `json:"-"`
	SrcSchemas  map[string]string     `json:"-"`
}

// EffectiveSourceSchema returns the schema name for source (default: source name).
func (c *Config) EffectiveSourceSchema(source string) string {
	if s, ok := c.SrcSchemas[source]; ok && s != "" {
		return s
	}
	return source
}

// SourceSpec declares an external bf ingest memory source.
type SourceSpec struct {
	Description string `json:"description,omitempty"`
	Schema      string `json:"schema,omitempty"`
	Search      string `json:"search"`
}

// ViewSpec declares a read-only allowlist view (and optional export scrubbing rules).
type ViewSpec struct {
	Name          string                               `json:"name"`
	Description   string                               `json:"description,omitempty"`
	Notes         []string                             `json:"notes,omitempty"`
	Sources       []string                             `json:"sources,omitempty"`
	ExcludeAttrs  map[string][]string                  `json:"exclude_attrs,omitempty"`
	SourceFilters map[string]map[string]EventPredicate `json:"source_filters,omitempty"`
	sourceSet     map[string]bool
}

// RequiresExport reports whether view filtering must be materialized via bf view export.
func (v ViewSpec) RequiresExport() bool {
	return len(v.ExcludeAttrs) > 0 || len(v.SourceFilters) > 0
}

// AllowsNote reports whether ref (relative note path) is permitted by the view.
func (v ViewSpec) AllowsNote(ref string) bool {
	if !model.IsCrossBrainNotePath(ref) {
		return false
	}
	for _, pat := range v.Notes {
		if ref == pat || ref == pat+".md" || strings.HasPrefix(ref, pat+"/") {
			return true
		}
	}
	return false
}

// AllowsSource reports whether memory source name is permitted by the view.
func (v ViewSpec) AllowsSource(source string) bool {
	if v.sourceSet != nil {
		return v.sourceSet[source]
	}
	return slices.Contains(v.Sources, source)
}

// AllowsRecord reports whether a compiled note or memory record is inside the view.
func (v ViewSpec) AllowsRecord(rec model.Record) bool {
	if rec.Kind == "note" {
		return v.AllowsNote(rec.Ref)
	}
	if rec.Kind == "memory" {
		return v.AllowsSource(rec.Source)
	}
	return false
}

// CheckConfig holds optional note hygiene defaults from bf.yaml check:.
type CheckConfig struct {
	CitationsAll     bool     `json:"citations_all,omitzero"`
	CitationPrefixes []string `json:"citation_prefixes,omitempty"`
	MaxSectionLines  int      `json:"max_section_lines,omitzero"`
	MaxSectionBytes  int      `json:"max_section_bytes,omitzero"`
}

// WatchConfig holds bf watch wake settings.
type WatchConfig struct {
	WakeSettle time.Duration `json:"wake_settle,omitzero"`
}

// WindowSpec defines BF_START/BF_END lookback and rewind durations.
type WindowSpec struct {
	Backfill time.Duration `json:"backfill,omitzero"`
	Overlap  time.Duration `json:"overlap,omitzero"`
}

// IngestSpec defines explicit stdout JSONL ingestion settings for a cycle loop.
type IngestSpec struct {
	Mode         string   `json:"mode"`
	Schema       string   `json:"schema,omitempty"`
	Search       string   `json:"search"`
	AllowEmpty   bool     `json:"allow_empty,omitzero"`
	Rolling      bool     `json:"rolling,omitzero"`
	MaxDropRatio *float64 `json:"max_drop_ratio,omitempty"`
}

// GroupSpec defines reusable loop defaults inherited by loops declaring group:.
type GroupSpec struct {
	Extends     string            `json:"extends,omitempty"`
	Description string            `json:"description,omitempty"`
	Pool        string            `json:"pool,omitempty"`
	Timeout     time.Duration     `json:"timeout,omitzero"`
	ActiveHours string            `json:"active_hours,omitempty"`
	Debounce    time.Duration     `json:"debounce,omitzero"`
	Run         []string          `json:"run,omitempty"`
	Ingest      *IngestSpec       `json:"ingest,omitempty"`
	Window      WindowSpec        `json:"window,omitzero"`
	HasBackfill bool              `json:"-"`
	HasOverlap  bool              `json:"-"`
	View        string            `json:"view,omitempty"`
	Network     *bool             `json:"network,omitempty"`
	Home        string            `json:"home,omitempty"`
	Env         map[string]string `json:"env,omitempty"`
	EnvFrom     []string          `json:"env_from,omitempty"`
}

// ScheduleTrigger defines an interval or cron trigger.
type ScheduleTrigger struct {
	Name        string         `json:"name,omitempty"`
	Raw         string         `json:"raw"`
	Every       time.Duration  `json:"every,omitzero"`
	Cron        string         `json:"cron,omitempty"`
	Parsed      *cronexpr.Expr `json:"-"`
	Backfill    time.Duration  `json:"backfill,omitzero"`
	HasBackfill bool           `json:"-"`
	Overlap     time.Duration  `json:"overlap,omitzero"`
	HasOverlap  bool           `json:"-"`
	MaxDelay    time.Duration  `json:"max_delay,omitzero"`
	ActiveHours string         `json:"active_hours,omitempty"`
}

// EventPredicate represents one dot-path predicate inside EventTrigger.Where.
type EventPredicate struct {
	Kind   string `json:"kind"` // "eq", "in", "exists", "prefix"
	Value  any    `json:"value"`
	InVals []any  `json:"in,omitempty"`
	Exists bool   `json:"exists,omitzero"`
	Prefix string `json:"prefix,omitempty"`
}

// EventTrigger defines an event bus subscription trigger.
type EventTrigger struct {
	Kind        string                    `json:"kind,omitempty"`
	Source      string                    `json:"source,omitempty"`
	Where       map[string]EventPredicate `json:"where,omitempty"`
	Debounce    time.Duration             `json:"debounce,omitzero"`
	Cooldown    time.Duration             `json:"cooldown,omitzero"`
	ActiveHours string                    `json:"active_hours,omitempty"`
}

// LoopSpec represents one resolved loop entry with group defaults applied.
type LoopSpec struct {
	Name        string            `json:"name"`
	Description string            `json:"description,omitempty"`
	Group       string            `json:"group,omitempty"`
	View        string            `json:"view,omitempty"`
	Mode        string            `json:"mode"`
	Enabled     bool              `json:"enabled"`
	Run         []string          `json:"run,omitempty"`
	Emit        string            `json:"emit,omitempty"`
	Ingest      *IngestSpec       `json:"ingest,omitempty"`
	Pool        string            `json:"pool,omitempty"`
	Timeout     time.Duration     `json:"timeout,omitzero"`
	ActiveHours string            `json:"active_hours,omitempty"`
	Debounce    time.Duration     `json:"debounce,omitzero"`
	Window      WindowSpec        `json:"window,omitzero"`
	Network     bool              `json:"network,omitzero"`
	Home        string            `json:"home"`
	Env         map[string]string `json:"env,omitempty"`
	EnvFrom     []string          `json:"env_from,omitempty"`
	Schedules   []ScheduleTrigger `json:"schedules,omitempty"`
	Events      []EventTrigger    `json:"events,omitempty"`
}

// HasSchedule reports whether loop has at least one interval or cron trigger.
func (l LoopSpec) HasSchedule() bool { return len(l.Schedules) > 0 }

// HasEvents reports whether loop has at least one event trigger.
func (l LoopSpec) HasEvents() bool { return len(l.Events) > 0 }

// Load reads, strictly parses (YAML 1.2), and validates bf.yaml (version 25) inside store.
func Load(store *fsx.Store) (*Config, error) {
	raw, err := fsx.ReadRegular(store.Root(), "bf.yaml", model.MaxSchema, false)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, model.NewRuntimeError("missing_config", "bf.yaml not found in "+store.RootPath(), err).
				WithHint("Run `bf init <dir>` or pass `--brain PATH`.")
		}
		return nil, model.NewRuntimeError("config_error", "bf.yaml: "+err.Error(), err)
	}
	return ParseBytes(raw)
}

// ParseBytes parses and validates raw bf.yaml bytes (version 25).
func ParseBytes(raw []byte) (*Config, error) {
	obj, err := ParseYAML12ObjectStrict(raw, "bf.yaml")
	if err != nil {
		return nil, err
	}
	return parseConfigMap(obj)
}

func parseConfigMap(obj map[string]any) (*Config, error) { //allow:dynamic-map decodes dynamic bf.yaml configuration tree
	ver, err := requireInt(obj, "version", "bf.yaml")
	if err != nil {
		return nil, err
	}
	if ver != model.FormatVersion {
		return nil, model.NewRuntimeError(
			"unsupported_version",
			fmt.Sprintf("bf.yaml version %d is not supported (expected %d)", ver, model.FormatVersion),
			nil,
		).WithHint(fmt.Sprintf("Update bf.yaml version to %d and review breaking changes.", model.FormatVersion))
	}
	raw, err := validateConfigDocBytes(obj)
	if err != nil {
		return nil, err
	}
	var doc wireConfig
	if err := json.Unmarshal(raw, &doc); err != nil {
		return nil, model.NewRuntimeError("config_error", "bf.yaml: "+err.Error(), err)
	}
	cfg := newDefaultConfig(doc.Version, doc.Name)
	if err := convertWireConfig(cfg, doc); err != nil {
		return nil, err
	}
	if err := checkCrossRefs(cfg); err != nil {
		return nil, err
	}
	return cfg, nil
}

func requireInt(m map[string]any, key, label string) (int, error) { //allow:dynamic-map decodes dynamic bf.yaml configuration tree
	v, ok := m[key]
	if !ok || v == nil {
		return 0, model.NewRuntimeError("config_error", fmt.Sprintf("%s.%s is required", label, key), nil)
	}
	switch n := v.(type) {
	case int64:
		return int(n), nil
	case int:
		return n, nil
	default:
		return 0, model.NewRuntimeError("config_error", label+"."+key+" must be an integer", nil)
	}
}

func newDefaultConfig(ver int, name string) *Config {
	return &Config{
		Version:    ver,
		Name:       name,
		Timezone:   "UTC",
		Pools:      map[string]int{defaultPoolName: defaultPoolWorkers},
		Watch:      WatchConfig{WakeSettle: defaultWakeSettle},
		Brains:     map[string]string{},
		Sources:    map[string]SourceSpec{},
		Views:      map[string]ViewSpec{},
		Groups:     map[string]GroupSpec{},
		Env:        map[string]string{},
		Loops:      map[string]LoopSpec{},
		SearchExcl: map[string]bool{},
		SrcSchemas: map[string]string{},
	}
}

func checkCrossRefs(cfg *Config) error {
	for name, g := range cfg.Groups {
		if err := checkPoolAndView(cfg, "bf.yaml.groups."+name, g.Pool, g.View); err != nil {
			return err
		}
	}
	for name, src := range cfg.Sources {
		if src.Search == "exclude" {
			cfg.SearchExcl[name] = true
		}
		if src.Schema != "" {
			cfg.SrcSchemas[name] = src.Schema
		}
	}
	for name, l := range cfg.Loops {
		pool := ""
		if l.Mode == "cycle" {
			pool = l.Pool
		}
		if err := checkPoolAndView(cfg, "bf.yaml.loops."+name, pool, l.View); err != nil {
			return err
		}
		if err := registerLoopSource(cfg, name, l); err != nil {
			return err
		}
	}
	return nil
}

func checkPoolAndView(cfg *Config, label, pool, view string) error {
	if pool != "" {
		if _, ok := cfg.Pools[pool]; !ok {
			return model.NewRuntimeError("config_error", fmt.Sprintf("%s.pool: unknown pool %q", label, pool), nil)
		}
	}
	if view == "" {
		return nil
	}
	v, ok := cfg.Views[view]
	if !ok {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s.view: unknown view %q", label, view), nil)
	}
	if v.RequiresExport() {
		return model.NewRuntimeError("config_error", fmt.Sprintf("%s.view: view %q declares exclude_attrs or source_filters and must use bf view export", label, view), nil)
	}
	return nil
}

func registerLoopSource(cfg *Config, name string, l LoopSpec) error {
	if l.Ingest == nil {
		return nil
	}
	if _, dup := cfg.Sources[name]; dup {
		return model.NewRuntimeError(
			"config_error",
			fmt.Sprintf("source %q cannot be declared in both sources: and loops.%s.ingest:", name, name),
			nil,
		).WithHint("Keep inline ingest settings on the loop or remove the duplicate sources: entry.")
	}
	if l.Ingest.Search == "exclude" {
		cfg.SearchExcl[name] = true
	}
	if l.Ingest.Schema != "" {
		cfg.SrcSchemas[name] = l.Ingest.Schema
	}
	return nil
}

func mergeEnv(dst, src map[string]string) { maps.Copy(dst, src) }
