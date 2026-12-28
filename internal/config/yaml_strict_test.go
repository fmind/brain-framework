package config_test

import (
	"reflect"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v44/internal/config"
)

func TestParseYAML12Strict_BooleansAndTypes(t *testing.T) {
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
dec: 010
oct: 0o10
hex: 0x10
ratio: 3.14
empty: null
day: 2026-12-26
items:
  - alpha
  - 7
`
	got, err := config.ParseYAML12ObjectStrict([]byte(raw), "config.yaml")
	if err != nil {
		t.Fatalf("ParseYAML12ObjectStrict unexpected error: %v", err)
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
		"count":   int64(42),
		"dec":     int64(10),
		"oct":     int64(8),
		"hex":     int64(16),
		"ratio":   3.14,
		"empty":   nil,
		"day":     "2026-12-26",
		"items":   []any{"alpha", int64(7)},
	}
	if !reflect.DeepEqual(want, got) {
		t.Errorf("ParseYAML12ObjectStrict = %#v, want %#v", got, want)
	}
}

func TestParseYAML12Strict_RejectsUnsafeConstructs(t *testing.T) {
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
		{name: "custom tag scalar", raw: "x: !custom foo\n", wantMatch: "unsupported YAML tag"},
		{name: "custom tag map", raw: "!custom {name: x}\n", wantMatch: "unsupported YAML tag"},
		{name: "custom tag seq", raw: "!custom [1, 2]\n", wantMatch: "unsupported YAML tag"},
		{name: "syntax error", raw: "a: [1, 2\n", wantMatch: "invalid YAML"},
		{name: "malformed second doc", raw: "a: 1\n---\n[bad\n", wantMatch: "invalid YAML"},
		{name: "invalid utf8", raw: string([]byte{0xff, 0xfe}), wantMatch: "not valid UTF-8"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			_, err := config.ParseYAML12Strict([]byte(tc.raw), "test.yaml")
			if err == nil {
				t.Fatalf("expected error matching %q, got nil", tc.wantMatch)
			}
			if !strings.Contains(err.Error(), tc.wantMatch) {
				t.Errorf("error %q does not contain %q", err.Error(), tc.wantMatch)
			}
		})
	}
}

func TestParseYAML12Strict_EmptyAndNonObject(t *testing.T) {
	t.Parallel()

	if got, err := config.ParseYAML12Strict(nil, ""); err != nil || got != nil {
		t.Fatalf("empty YAML = (%#v, %v)", got, err)
	}
	if got, err := config.ParseYAML12ObjectStrict([]byte(""), "empty.yaml"); err != nil || len(got) != 0 {
		t.Fatalf("empty object = (%#v, %v)", got, err)
	}
	if _, err := config.ParseYAML12ObjectStrict([]byte("[1, 2]\n"), "list.yaml"); err == nil || !strings.Contains(err.Error(), "expected a YAML mapping") {
		t.Fatalf("expected mapping error, got %v", err)
	}
	if _, err := config.ParseYAML12Strict([]byte(strings.Repeat(" ", (1<<20)+1)), "huge.yaml"); err == nil || !strings.Contains(err.Error(), "maximum size") {
		t.Fatalf("expected size limit error, got %v", err)
	}
}
