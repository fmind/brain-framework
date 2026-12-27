package safeio_test

import (
	"errors"
	"reflect"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v43/safeio"
)

func TestLoadStrictYAML_BooleansAndTypes(t *testing.T) {
	t.Parallel()

	raw := `
t1: true
t2: True
t3: TRUE
f1: false
f2: False
f3: FALSE
yes_str: yes
no_str: no
on_str: on
off_str: off
y_str: y
n_str: n
count: 42
ratio: 3.14
empty: null
day: 2026-12-26
items:
  - alpha
  - 7
`
	got, err := safeio.LoadStrictYAML(raw, "config.yaml")
	if err != nil {
		t.Fatalf("LoadStrictYAML unexpected error: %v", err)
	}
	want := map[string]any{
		"t1":      true,
		"t2":      true,
		"t3":      true,
		"f1":      false,
		"f2":      false,
		"f3":      false,
		"yes_str": "yes",
		"no_str":  "no",
		"on_str":  "on",
		"off_str": "off",
		"y_str":   "y",
		"n_str":   "n",
		"count":   42,
		"ratio":   3.14,
		"empty":   nil,
		"day":     "2026-12-26",
		"items":   []any{"alpha", 7},
	}
	if !reflect.DeepEqual(want, got) {
		t.Errorf("LoadStrictYAML = %#v, want %#v", got, want)
	}
}

func TestLoadStrictYAML_RejectsUnsafeConstructs(t *testing.T) {
	t.Parallel()

	cases := []struct {
		name      string
		raw       string
		wantMatch string
	}{
		{name: "anchor and alias", raw: "a: &x 1\nb: *x\n", wantMatch: "anchors and aliases"},
		{name: "unused anchor", raw: "a: &x 1\n", wantMatch: "anchors and aliases"},
		{name: "duplicate keys", raw: "a: 1\na: 2\n", wantMatch: "duplicate YAML key"},
		{name: "nested duplicate keys", raw: "outer:\n  k: 1\n  k: 2\n", wantMatch: "duplicate YAML key"},
		{name: "integer map key", raw: "1: one\n", wantMatch: "mapping keys must be strings"},
		{name: "boolean map key", raw: "true: yes\n", wantMatch: "mapping keys must be strings"},
		{name: "null map key", raw: "null: nope\n", wantMatch: "mapping keys must be strings"},
		{name: "multi document stream", raw: "a: 1\n---\nb: 2\n", wantMatch: "multiple YAML documents"},
		{name: "deep nesting", raw: strings.Repeat("[", 1200) + strings.Repeat("]", 1200), wantMatch: "nesting too deep"},
		{name: "explicit yaml 1.1 bool tag", raw: "flag: !!bool yes\n", wantMatch: "invalid YAML 1.2 boolean"},
		{name: "merge key", raw: "<<: {a: 1}\n", wantMatch: "merge keys"},
		{name: "non-finite nan", raw: "v: .nan\n", wantMatch: "non-finite float"},
		{name: "non-finite inf", raw: "v: .inf\n", wantMatch: "non-finite float"},
		{name: "non-finite neg inf", raw: "v: -.inf\n", wantMatch: "non-finite float"},
		{name: "custom tag", raw: "x: !custom foo\n", wantMatch: "unsupported YAML tag"},
		{name: "syntax error", raw: "a: [1, 2\n", wantMatch: "invalid YAML"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			_, err := safeio.LoadStrictYAML(tc.raw, "test.yaml")
			if err == nil {
				t.Fatalf("expected error matching %q, got nil", tc.wantMatch)
			}
			if _, ok := errors.AsType[*safeio.StrictYAMLError](err); !ok {
				t.Errorf("error chain missing *safeio.StrictYAMLError: %T", err)
			}
			if !strings.Contains(err.Error(), tc.wantMatch) {
				t.Errorf("error %q does not contain %q", err.Error(), tc.wantMatch)
			}
		})
	}
}

func TestLoadStrictYAMLWithOptionsAndInto(t *testing.T) {
	t.Parallel()

	if got, err := safeio.LoadStrictYAML("", ""); err != nil || got != nil {
		t.Fatalf("empty YAML = (%#v, %v)", got, err)
	}
	if _, err := safeio.LoadStrictYAMLWithOptions("a: [1, 2, 3, 4, 5]\n", safeio.YAMLOptions{
		Name:     "small.yaml",
		MaxNodes: 3,
	}); err == nil || !strings.Contains(err.Error(), "node count exceeds") {
		t.Fatalf("got err %v, want node count limit error", err)
	}

	type intCfg struct {
		Dec int `yaml:"dec"`
		Oct int `yaml:"oct"`
		Hex int `yaml:"hex"`
	}
	intYAML := "dec: 010\noct: 0o10\nhex: 0x10\n"
	strictMap, err := safeio.LoadStrictYAML(intYAML, "ints.yaml")
	if err != nil {
		t.Fatalf("LoadStrictYAML ints error: %v", err)
	}
	if !reflect.DeepEqual(map[string]any{"dec": 10, "oct": 8, "hex": 16}, strictMap) {
		t.Errorf("ints = %#v", strictMap)
	}
	var intoInts intCfg
	if err := safeio.LoadStrictYAMLInto(intYAML, "ints.yaml", &intoInts); err != nil {
		t.Fatalf("LoadStrictYAMLInto ints error: %v", err)
	}
	if intoInts != (intCfg{Dec: 10, Oct: 8, Hex: 16}) {
		t.Errorf("intoInts = %+v", intoInts)
	}
	if err := safeio.LoadStrictYAMLInto("", "empty.yaml", &intoInts); err != nil {
		t.Fatalf("LoadStrictYAMLInto empty error: %v", err)
	}
	if err := safeio.LoadStrictYAMLInto("dec: not-an-int\n", "badtype.yaml", &intoInts); err == nil {
		t.Fatal("LoadStrictYAMLInto should fail on type mismatch")
	}
	if _, err := safeio.LoadStrictYAML("a: 1\n---\n[bad\n", "multibad.yaml"); err == nil {
		t.Error("expected error on malformed second doc")
	}
	for _, raw := range []string{"name: !custom x\n", "!custom {name: x}\n", "!custom [1, 2]\n"} {
		if _, err := safeio.LoadStrictYAML(raw, "tag.yaml"); err == nil {
			t.Errorf("LoadStrictYAML(%q) should reject custom tag", raw)
		}
		var dst any
		if err := safeio.LoadStrictYAMLInto(raw, "tag.yaml", &dst); err == nil {
			t.Errorf("LoadStrictYAMLInto(%q) should reject custom tag", raw)
		}
	}
	for _, raw := range []string{`x: !!float "NaN"` + "\n", `x: !!float "Inf"` + "\n", `x: !!float "Infinity"` + "\n", `x: .nan` + "\n", `x: -.inf` + "\n"} {
		var dst struct {
			X float64 `yaml:"x"`
		}
		if err := safeio.LoadStrictYAMLInto(raw, "nf.yaml", &dst); err == nil {
			t.Errorf("LoadStrictYAMLInto(%q) should reject non-finite float", raw)
		}
	}
}
