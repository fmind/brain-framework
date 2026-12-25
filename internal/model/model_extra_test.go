package model_test

import (
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v41/internal/model"
)

func TestModelHelpersPrettyCodeWrapAndDuration(t *testing.T) {
	t.Parallel()

	pretty, err := model.EncodeJSONPretty(map[string]any{"b": 1, "a": "x\u2028y\u2029z"})
	if err != nil {
		t.Fatalf("EncodeJSONPretty: %v", err)
	}
	got := string(pretty)
	if !strings.Contains(got, "\n  \"a\":") || !strings.Contains(got, `\u2028`) || !strings.Contains(got, `\u2029`) {
		t.Fatalf("unexpected pretty JSON: %q", got)
	}
	if _, err := model.EncodeJSONPretty(make(chan int)); err == nil {
		t.Fatal("expected EncodeJSONPretty error on chan")
	}

	coded := model.NewRuntimeError("bad_thing", "boom", nil)
	coded.Hint = "fix it"
	if code, hint := model.ErrorCodeOf(coded); code != "bad_thing" || hint != "fix it" {
		t.Fatalf("ErrorCodeOf coded: %q %q", code, hint)
	}
	usage := model.NewUsageError("bad flag")
	if code, hint := model.ErrorCodeOf(usage); code != "usage_error" || hint == "" {
		t.Fatalf("ErrorCodeOf usage: %q %q", code, hint)
	}
	if code, hint := model.ErrorCodeOf(errors.New("plain")); code != "runtime_error" || hint != "" {
		t.Fatalf("ErrorCodeOf plain: %q %q", code, hint)
	}

	wrapped := model.Errorf("wrap_code", errors.New("root"), "context %d", 42)
	if wrapped.Code != "wrap_code" || wrapped.Message != "context 42" || wrapped.Unwrap().Error() != "root" {
		t.Fatalf("Errorf mismatch: %+v", wrapped)
	}

	var nilRed *model.Redactor
	if nilRed.MaxSecretLen() != 0 {
		t.Fatal("expected 0 for nil redactor")
	}
	red := model.NewRedactor([]string{"short", "super-secret-value"})
	if red.MaxSecretLen() != len("super-secret-value") {
		t.Fatalf("MaxSecretLen = %d, want %d", red.MaxSecretLen(), len("super-secret-value"))
	}

	cases := []struct {
		d    time.Duration
		want string
	}{
		{-5 * time.Second, "0s"},
		{45 * time.Second, "45s"},
		{12 * time.Minute, "12m"},
		{3 * time.Hour, "3h"},
		{4 * 24 * time.Hour, "4d"},
	}
	for _, tc := range cases {
		if got := model.FormatCoarseDuration(tc.d); got != tc.want {
			t.Fatalf("FormatCoarseDuration(%v) = %q, want %q", tc.d, got, tc.want)
		}
	}

	if got := string(model.TrimIncompleteUTF8([]byte("ok\xc3"))); got != "ok" {
		t.Fatalf("TrimIncompleteUTF8 2-byte: %q", got)
	}
	if got := string(model.TrimIncompleteUTF8([]byte("ok\xe2\x82"))); got != "ok" {
		t.Fatalf("TrimIncompleteUTF8 3-byte: %q", got)
	}
	if got := string(model.TrimIncompleteUTF8([]byte("ok\xf0\x9f\x98"))); got != "ok" {
		t.Fatalf("TrimIncompleteUTF8 4-byte: %q", got)
	}
	// Earlier invalid UTF-8 byte must not cause TrimIncompleteUTF8 to truncate past the tail.
	if got := model.TrimIncompleteUTF8([]byte("a\xffbcde")); string(got) != "a\xffbcde" {
		t.Fatalf("TrimIncompleteUTF8 touched earlier byte: %q", got)
	}
	pemText := "prefix -----BEGIN " + "PRIVATE KEY-----\nMIIB\n-----END PRIVATE KEY----- suffix"
	if scrubbed := red.Redact(pemText); strings.Contains(scrubbed, "MIIB") {
		t.Fatalf("expected inline PEM redacted, got %q", scrubbed)
	}
	pf := model.NewPemFilter()
	if !pf.ScanDropped("-----BEGIN " + "RSA PRIVATE KEY-----") {
		t.Fatal("expected ScanDropped to report entering PEM")
	}
	if pf.ScanDropped("-----END RSA PRIVATE KEY-----") {
		t.Fatal("expected ScanDropped false on closing PEM")
	}

	type durSample struct {
		Timeout time.Duration `json:"timeout,omitzero"`
		Empty   time.Duration `json:"empty,omitzero"`
	}
	durRaw, err := model.EncodeJSON(durSample{Timeout: 5 * time.Minute})
	if err != nil {
		t.Fatalf("EncodeJSON duration: %v", err)
	}
	if string(durRaw) != `{"timeout":"5m0s"}` {
		t.Fatalf("EncodeJSON duration = %s, want %s", durRaw, `{"timeout":"5m0s"}`)
	}
}
