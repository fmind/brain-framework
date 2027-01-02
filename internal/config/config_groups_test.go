package config_test

import (
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/internal/config"
)

func TestConfigV26GroupExtendsPartialIngestAndLoopTiming(t *testing.T) {
	t.Parallel()
	yamlDoc := `version: "0.45"
name: v26demo
timezone: Europe/Paris
concurrency:
  default: 4
  sensors: 2
env:
  BASE_ENV: "1"
groups:
  base-sensor:
    pool: sensors
    active_hours: "07:00-22:00"
    debounce: 10s
    run: [/bin/echo]
    ingest:
      mode: snapshot
      rolling: true
      max_drop_ratio: 0.25
    window:
      backfill: 7d
    env:
      LEVEL: base
      DROP_ME: yes
    env_from: [TOKEN_A]
  quiet-sensor:
    extends: base-sensor
    debounce: 30s
    ingest:
      search: exclude
    window:
      overlap: 1h
    env:
      LEVEL: child
      DROP_ME: ""
    env_from: [TOKEN_B]
  no-ingest-sensor:
    extends: quiet-sensor
    ingest: false
loops:
  inherited:
    group: quiet-sensor
    args: [hello]
    when:
      - every: 1h
      - event:
          kind: item.updated
  overridden:
    group: quiet-sensor
    active_hours: "08:00-18:00"
    debounce: 45s
    args: [world]
    ingest:
      allow_empty: true
    when:
      - every: 2h
      - every: 3h
        active_hours: "09:00-12:00"
      - event:
          kind: item.added
      - event:
          kind: item.urgent
        debounce: 5s
  shorthand-snapshot-ok:
    group: base-sensor
    args: [up]
    ingest: snapshot
  opted-out:
    group: no-ingest-sensor
    args: [noop]
`
	cfg, err := config.ParseBytes([]byte(yamlDoc))
	if err != nil {
		t.Fatalf("ParseBytes v26 error: %v", err)
	}

	inh := cfg.Loops["inherited"]
	if inh.Pool != "sensors" || inh.ActiveHours != "07:00-22:00" || inh.Debounce != 30*time.Second {
		t.Fatalf("inherited timing mismatch: %+v", inh)
	}
	if inh.Ingest == nil || inh.Ingest.Mode != "snapshot" || inh.Ingest.Search != "exclude" || !inh.Ingest.Rolling || inh.Ingest.MaxDropRatio == nil || *inh.Ingest.MaxDropRatio != 0.25 {
		t.Fatalf("inherited partial ingest mismatch: %+v", inh.Ingest)
	}
	if inh.Window.Backfill != 7*24*time.Hour || inh.Window.Overlap != time.Hour {
		t.Fatalf("inherited window mismatch: %+v", inh.Window)
	}
	if inh.Env["LEVEL"] != "child" || inh.Env["DROP_ME"] != "" || len(inh.EnvFrom) != 2 {
		t.Fatalf("inherited env mismatch: env=%v env_from=%v", inh.Env, inh.EnvFrom)
	}
	if inh.Schedules[0].ActiveHours != "07:00-22:00" || inh.Events[0].Debounce != 30*time.Second {
		t.Fatalf("inherited trigger timing mismatch: sched=%+v ev=%+v", inh.Schedules, inh.Events)
	}

	ovr := cfg.Loops["overridden"]
	if ovr.ActiveHours != "08:00-18:00" || ovr.Debounce != 45*time.Second {
		t.Fatalf("overridden loop timing mismatch: %+v", ovr)
	}
	if ovr.Ingest == nil || ovr.Ingest.Mode != "snapshot" || !ovr.Ingest.AllowEmpty || !ovr.Ingest.Rolling || ovr.Ingest.Search != "exclude" {
		t.Fatalf("overridden partial ingest mismatch: %+v", ovr.Ingest)
	}
	if ovr.Schedules[0].ActiveHours != "08:00-18:00" || ovr.Schedules[1].ActiveHours != "09:00-12:00" {
		t.Fatalf("schedule active_hours precedence mismatch: %+v", ovr.Schedules)
	}
	if ovr.Events[0].Debounce != 45*time.Second || ovr.Events[1].Debounce != 5*time.Second {
		t.Fatalf("event debounce precedence mismatch: %+v", ovr.Events)
	}

	if sh := cfg.Loops["shorthand-snapshot-ok"]; sh.Ingest == nil || sh.Ingest.Mode != "snapshot" || !sh.Ingest.Rolling || sh.Ingest.MaxDropRatio == nil || *sh.Ingest.MaxDropRatio != 0.25 {
		t.Fatalf("expected shorthand snapshot to preserve inherited guards, got %+v", sh.Ingest)
	}
	if op := cfg.Loops["opted-out"]; op.Ingest != nil {
		t.Fatalf("expected opted-out loop to inherit cleared nil ingest, got %+v", op.Ingest)
	}
}

func TestConfigV26ValidationErrors(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name string
		yaml string
		want string
	}{
		{
			name: "rejects legacy integer version",
			yaml: "version: 27\nname: old\n",
			want: "quoted string",
		},
		{
			name: "rejects unquoted float version",
			yaml: "version: 0.45\nname: old\n",
			want: "quoted string",
		},
		{
			name: "rejects wrong string version",
			yaml: "version: \"0.44\"\nname: old\n",
			want: "expected \"0.45\"",
		},
		{
			name: "rejects unknown parent group",
			yaml: "version: \"0.45\"\nname: bad\ngroups:\n  a:\n    extends: missing\n",
			want: "unknown group",
		},
		{
			name: "rejects self cycle",
			yaml: "version: \"0.45\"\nname: bad\ngroups:\n  a:\n    extends: a\n",
			want: "inheritance cycle",
		},
		{
			name: "rejects two-node cycle",
			yaml: "version: \"0.45\"\nname: bad\ngroups:\n  a:\n    extends: b\n  b:\n    extends: a\n",
			want: "inheritance cycle",
		},
		{
			name: "rejects depth exceeding 8",
			yaml: `version: "0.45"
name: deep
groups:
  g0: { pool: default }
  g1: { extends: g0 }
  g2: { extends: g1 }
  g3: { extends: g2 }
  g4: { extends: g3 }
  g5: { extends: g4 }
  g6: { extends: g5 }
  g7: { extends: g6 }
  g8: { extends: g7 }
  g9: { extends: g8 }
`,
			want: "inheritance depth",
		},
		{
			name: "rejects snapshot-only guards on upsert",
			yaml: "version: \"0.45\"\nname: bad\nloops:\n  a:\n    run: [/bin/true]\n    ingest:\n      mode: upsert\n      allow_empty: true\n",
			want: "only when ingest.mode is snapshot",
		},
		{
			name: "rejects daemon active_hours",
			yaml: "version: \"0.45\"\nname: bad\nloops:\n  d:\n    mode: daemon\n    run: [/bin/true]\n    active_hours: \"08:00-18:00\"\n",
			want: "active_hours",
		},
		{
			name: "rejects daemon debounce",
			yaml: "version: \"0.45\"\nname: bad\nloops:\n  d:\n    mode: daemon\n    run: [/bin/true]\n    debounce: 10s\n",
			want: "debounce",
		},
		{
			name: "rejects source_filters for unlisted source",
			yaml: "version: \"0.45\"\nname: bad\nviews:\n  v:\n    sources: [cal]\n    export:\n      source_filters:\n        other:\n          attributes.public: true\n",
			want: "must also be listed",
		},
		{
			name: "rejects loop view with export rules",
			yaml: "version: \"0.45\"\nname: bad\nviews:\n  v:\n    sources: [cal]\n    export:\n      source_filters:\n        cal:\n          attributes.public: true\nloops:\n  a:\n    run: [/bin/true]\n    view: v\n",
			want: "bf export",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			_, err := config.ParseBytes([]byte(tc.yaml))
			if err == nil {
				t.Fatalf("expected error containing %q, got nil", tc.want)
			}
			if !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("error %q does not contain %q", err.Error(), tc.want)
			}
		})
	}
}

func TestConfigV26SourceFiltersAndEvalSchema(t *testing.T) {
	t.Parallel()
	yamlDoc := `version: "0.45"
name: vf
views:
  shared:
    sources: [cal]
    export:
      source_filters:
        cal:
          attributes.calendar:
            in: [family, kids]
loops: {}
`
	cfg, err := config.ParseBytes([]byte(yamlDoc))
	if err != nil {
		t.Fatalf("ParseBytes: %v", err)
	}
	v := cfg.Views["shared"]
	if !v.RequiresExport() {
		t.Fatal("expected RequiresExport() true for export view")
	}
	if _, err := config.ResolveView(cfg, "shared", ""); err == nil || !strings.Contains(err.Error(), "views.shared.export") {
		t.Fatalf("ResolveView(export) = %v, want error mentioning views.shared.export", err)
	}
	if !config.MatchesWhere(map[string]any{"attributes": map[string]any{"calendar": "family"}}, v.SourceFilters()["cal"]) {
		t.Fatal("expected matching record")
	}
	if config.MatchesWhere(map[string]any{"attributes": map[string]any{"calendar": "private"}}, v.SourceFilters()["cal"]) {
		t.Fatal("expected non-matching record")
	}
	if _, err := config.BuiltinSchemaBytes("eval"); err != nil {
		t.Fatalf("BuiltinSchemaBytes(eval): %v", err)
	}
	if _, err := config.ValidateEvalDocBytes(map[string]any{"cases": []any{map[string]any{"name": "ok", "engine": "query", "extra": 1}}}, "evals/cases.yaml"); err == nil {
		t.Fatal("expected unknown eval key rejection")
	}
}

func TestConfigV26SnapshotToUpsertOverrideAndExactPredicateScalars(t *testing.T) {
	t.Parallel()
	yamlDoc := `version: "0.45"
name: ovr
groups:
  snap:
    run: [/bin/true]
    ingest:
      mode: snapshot
      allow_empty: true
      rolling: true
      max_drop_ratio: 0.2
  up-child:
    extends: snap
    ingest: upsert
loops:
  via-group:
    group: up-child
    args: [a]
  via-shorthand:
    group: snap
    args: [b]
    ingest: upsert
  via-object:
    group: snap
    args: [c]
    ingest:
      mode: upsert
      search: exclude
views:
  tenant:
    sources: [msgs]
    export:
      source_filters:
        msgs:
          attributes.tenant_id: 9007199254740992
`
	cfg, err := config.ParseBytes([]byte(yamlDoc))
	if err != nil {
		t.Fatalf("ParseBytes override error: %v", err)
	}
	for _, name := range []string{"via-group", "via-shorthand", "via-object"} {
		ing := cfg.Loops[name].Ingest
		if ing == nil || ing.Mode != "upsert" || ing.AllowEmpty || ing.Rolling || ing.MaxDropRatio != nil {
			t.Fatalf("%s expected clean upsert ingest, got %+v", name, ing)
		}
	}
	// Exact 64-bit integer comparison must distinguish adjacent Snowflake IDs above 2^53.
	pred := cfg.Views["tenant"].SourceFilters()["msgs"]
	if !config.MatchesWhere(map[string]any{"attributes": map[string]any{"tenant_id": int64(9007199254740992)}}, pred) {
		t.Fatal("expected exact int64 match for 9007199254740992")
	}
	if config.MatchesWhere(map[string]any{"attributes": map[string]any{"tenant_id": int64(9007199254740993)}}, pred) {
		t.Fatal("adjacent int64 9007199254740993 must NOT match 9007199254740992")
	}
	// Composite JSON values must never match string scalar predicates.
	if config.ScalarsEqual([]any{"public"}, "[public]") {
		t.Fatal("slice must not match string scalar predicate")
	}
	if config.ScalarsEqual(map[string]any{}, "map[]") {
		t.Fatal("map must not match string scalar predicate")
	}
}
