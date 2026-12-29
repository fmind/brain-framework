package model_test

import (
	"bytes"
	"encoding/json/v2"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v45/internal/model"
)

func TestEncodeAndDecodeJSONStrict(t *testing.T) {
	t.Parallel()
	raw, err := model.EncodeJSON(map[string]any{"b": 2, "a": "x<y>&z\u2028!"})
	if err != nil {
		t.Fatal(err)
	}
	want := `{"a":"x<y>&z\u2028!","b":2}`
	if string(raw) != want {
		t.Fatalf("EncodeJSON = %s, want %s", raw, want)
	}
	if _, err := model.DecodeJSONObjectStrict([]byte(`{"a":1,"a":2}`), "rec", true); err == nil {
		t.Fatal("expected duplicate key error")
	}
	nested := strings.Repeat(`{"a":`, model.MaxJSONDepth+1) + `1` + strings.Repeat(`}`, model.MaxJSONDepth+1)
	if _, err := model.DecodeJSONStrict([]byte(nested), "rec", true); err == nil {
		t.Fatal("expected depth limit error")
	}
	obj, err := model.DecodeJSONObjectStrict([]byte(`{"n":42,"f":1.5,"ok":true,"empty":null}`), "rec", true)
	okVal, isBool := obj["ok"].(bool)
	if err != nil || obj["n"] != int64(42) || obj["f"] != 1.5 || !isBool || !okVal || obj["empty"] != nil {
		t.Fatalf("unexpected decoded object: %+v err=%v", obj, err)
	}
}

func TestFoldASCIIAndSlugify(t *testing.T) {
	t.Parallel()
	if got := model.FoldASCII("Médéric Décision Sécurité"); got != "mederic decision securite" {
		t.Fatalf("FoldASCII = %q", got)
	}
	if got := model.Slugify("Décision — Architecture v2!"); got != "decision-architecture-v2" {
		t.Fatalf("Slugify = %q", got)
	}
	if got := model.Slugify("!!!"); got != "section" {
		t.Fatalf("Slugify empty = %q", got)
	}
}

func TestEscapeAndSanitize(t *testing.T) {
	t.Parallel()
	in := "ok\x1b[31mred\r\n\u202e"
	escaped := model.EscapeTerminal(in)
	if strings.ContainsRune(escaped, '\x1b') || strings.ContainsRune(escaped, '\r') || strings.ContainsRune(escaped, '\u202e') {
		t.Fatalf("EscapeTerminal leaked control: %q", escaped)
	}
	jsonRaw := model.EscapeJSONControls([]byte("{\"t\":\"\x1b\u202e\"}\n"))
	if bytes.ContainsRune(jsonRaw, '\x1b') || bytes.ContainsRune(jsonRaw, '\u202e') {
		t.Fatalf("EscapeJSONControls leaked control: %q", jsonRaw)
	}
	if _, err := model.SanitizeRecordStrings(map[string]any{"bad\x1bkey": "v"}, "rec"); err == nil {
		t.Fatal("expected unsafe key error")
	}
}

func TestRedactorAndPEMFilter(t *testing.T) {
	t.Parallel()
	red := model.NewRedactor([]string{"my-super-secret-value"})
	sample := "tok=my-super-secret-value https://" + "user:pass12345" + "@host/p Authorization: Bearer " + "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3OCJ9.signature123 api_key=abc123456"
	out := red.Redact(sample)
	for _, leaked := range []string{"my-super-secret-value", "pass12345", "eyJhbGci", "abc123456"} {
		if strings.Contains(out, leaked) {
			t.Errorf("leaked %q in %q", leaked, out)
		}
	}
	pf := model.NewPemFilter()
	if pf.FilterLine("-----BEGIN "+"PRIVATE KEY-----", 27, false) != model.PemRedact {
		t.Fatal("expected PemRedact on BEGIN")
	}
	if pf.FilterLine("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC", 51, false) != model.PemDrop {
		t.Fatal("expected PemDrop on body")
	}
	if pf.FilterLine("-----END PRIVATE KEY-----", 25, false) != model.PemDrop {
		t.Fatal("expected PemDrop on END")
	}
	if pf.FilterLine("normal line", 11, false) != model.PemPass {
		t.Fatal("expected PemPass after END")
	}
	val := red.RedactValue(map[string]any{
		"password":              "pw",
		"note":                  "ghp_1234567890abcdef",
		"my-super-secret-value": "label",
		"list":                  []string{"tok=my-super-secret-value", "ok"},
		"strmap":                map[string]string{"api_key": "abc123456", "k_my-super-secret-value": "v"},
	})
	m, ok := val.(map[string]any)
	if !ok || m["password"] != "[REDACTED]" || m["note"] != "[REDACTED]" {
		t.Fatalf("RedactValue = %+v", val)
	}
	if _, leaked := m["my-super-secret-value"]; leaked || m["[REDACTED]"] != "[REDACTED]" {
		t.Fatalf("RedactValue leaked map key: %+v", m)
	}
	if list, ok := m["list"].([]string); !ok || strings.Contains(list[0], "my-super-secret-value") || list[1] != "ok" {
		t.Fatalf("RedactValue leaked []string: %+v", m["list"])
	}
	if sm, ok := m["strmap"].(map[string]string); !ok || sm["api_key"] != "[REDACTED]" || sm["k_[REDACTED]"] != "[REDACTED]" {
		t.Fatalf("RedactValue leaked map[string]string: %+v", m["strmap"])
	}
	// Secret spanning truncation boundary must emit [REDACTED] and never leak prefix.
	spanning := "prefix-before-my-super-secret-value-after"
	// cut = len - 18 lands in the middle of "my-super-secret-value".
	trunc := red.RedactTruncatedPrefix(spanning, 18)
	if strings.Contains(trunc, "my-super") || !strings.HasSuffix(trunc, "[REDACTED]") {
		t.Fatalf("RedactTruncatedPrefix leaked or split marker: %q", trunc)
	}
}

func TestRedactorSlackAndProviderPatterns(t *testing.T) {
	t.Parallel()
	red := model.NewRedactor(nil)
	secrets := []string{
		"xoxe." + "xoxb-1234567890abcdef",
		"xoxe." + "xoxp-1234567890abcdef",
		"xoxe." + "xapp-1-A1234567890",
		"xoxe-" + "1-1234567890",
		"xoxe-" + "abcdefghijklmnop",
		"xapp-" + "1-A1234567890",
		"xwfp-" + "1-1234567890",
		"xai-" + strings.Repeat("A", 24),
		"gsk_" + strings.Repeat("B", 24),
		"pplx-" + strings.Repeat("C", 24),
		"dop_v1_" + strings.Repeat("a1", 16),
		"r8_" + strings.Repeat("D", 32),
		"SG." + strings.Repeat("E", 22) + "." + strings.Repeat("F", 43),
		"dapi" + strings.Repeat("0a", 16),
		"dapi" + strings.Repeat("0A", 16) + "-2",
	}
	for _, sec := range secrets {
		in := "before " + sec + " after"
		if got := red.Redact(in); got != "before [REDACTED] after" {
			t.Errorf("Redact(%q) = %q, want %q", in, got, "before [REDACTED] after")
		}
		// Ensure RedactTruncatedPrefix matches Redact when secret is before keepBytes margin.
		padded := in + strings.Repeat(" ", 64)
		if got := red.RedactTruncatedPrefix(padded, 32); got != "before [REDACTED] after" {
			t.Errorf("RedactTruncatedPrefix(%q) = %q, want %q", sec, got, "before [REDACTED] after")
		}
	}
	// Leading xoxe. must never survive when a rotated token crosses the truncation boundary.
	rot := "prefix xoxe." + "xoxb-" + strings.Repeat("9", 40)
	if got := red.RedactTruncatedPrefix(rot, 20); strings.Contains(got, "xoxe.") || !strings.HasSuffix(got, "[REDACTED]") {
		t.Errorf("RedactTruncatedPrefix rotated token = %q", got)
	}
	// Benign identifiers and domains must remain untouched.
	benign := []string{
		"xoxe-client-v1",
		"xapp-adapter-v2",
		"xwfp-handler-01",
		"xoxe.example.com",
		"rapidapi.com",
		"cloudapi.example.com",
		"MSG.delivery_failed",
		"var8_handler",
		"vertexai-client",
		"xai-adapter.go",
		"pplx-client-v2",
		"r8_" + strings.Repeat("x", 20), // below tightened 32-char threshold
	}
	for _, b := range benign {
		if got := red.Redact(b); got != b {
			t.Errorf("Redact benign %q = %q, want unchanged", b, got)
		}
		if got := red.RedactTruncatedPrefix(b+strings.Repeat(" ", 16), 8); got != b {
			t.Errorf("RedactTruncatedPrefix benign %q = %q, want unchanged", b, got)
		}
	}
}

func TestRedactorTokenCountExemptionsFailClosed(t *testing.T) {
	t.Parallel()
	red := model.NewRedactor(nil)
	keepText := []string{
		"prompt_token_count: 123",
		"token_count=1540",
		"tokencount: 0",
		`{"prompt_token_count":123}`,
		`{"prompt_token_count":9999999999}`,
		`{"prompt_tokens_details":{"cached":4}}`,
	}
	for _, s := range keepText {
		if got := red.Redact(s); got != s {
			t.Errorf("Redact(%q) = %q, want unchanged", s, got)
		}
		if got := red.RedactTruncatedPrefix(s+strings.Repeat(" ", 16), 8); got != s {
			t.Errorf("RedactTruncatedPrefix(%q) = %q, want unchanged", s, got)
		}
	}
	redactText := []string{
		`secret_token_count: "opaque"`,
		`secret_token_count: 123`,
		`api_token_count="` + "eyJ" + `hbGciOiJIUzI1NiJ9"`,
		`token_count="raw-secret"`,
		`{"prompt_token_count":"123"}`,
		`token_count=99999999999`,
		`prompt_token_count: -1`,
		`prompt_token_count: 12.3`,
		`prompt_token_count: 123secret`,
		`token_count=123&leak=abc`,
	}
	for _, s := range redactText {
		if got := red.Redact(s); !strings.Contains(got, "[REDACTED]") {
			t.Errorf("Redact(%q) = %q, want [REDACTED]", s, got)
		}
		if got := red.RedactTruncatedPrefix(s+strings.Repeat(" ", 16), 8); !strings.Contains(got, "[REDACTED]") {
			t.Errorf("RedactTruncatedPrefix(%q) = %q, want [REDACTED]", s, got)
		}
	}
	// RedactValue parity for int64, float64, tokens_details, and abuse cases.
	val, ok := red.RedactValue(map[string]any{
		"prompt_token_count":    int64(123),
		"completion_tokencount": float64(456),
		"prompt_tokens_details": map[string]any{
			"cached":       int64(4),
			"audio_tokens": float64(2),
			"nested":       map[string]any{"text_tokens": 9, "note": "raw-secret"},
			"secret":       4,
		},
		"tokens_details":        map[string]any{"access": "raw-secret", "bad_float": 1.5, "too_big": int64(10_000_000_000), "neg": -1, "flag": true},
		"secret_tokens_details": map[string]any{"cached": int64(4)},
		"bad_details_scalar":    "raw",
		"secret_token_count":    int64(123),
		"string_token_count":    "123",
		"overflow_token_count":  int64(99_999_999_999),
		"frac_token_count":      float64(12.5),
		"strmap":                map[string]string{"token_count": "123"},
	}).(map[string]any)
	if !ok {
		t.Fatalf("unexpected RedactValue type")
	}
	if val["prompt_token_count"] != int64(123) || val["completion_tokencount"] != float64(456) {
		t.Fatalf("numeric token_count lost: %+v", val)
	}
	ptd, ok := val["prompt_tokens_details"].(map[string]any)
	if !ok || ptd["cached"] != int64(4) || ptd["audio_tokens"] != float64(2) || ptd["secret"] != "[REDACTED]" {
		t.Fatalf("unexpected prompt_tokens_details: %+v", val["prompt_tokens_details"])
	}
	nested, ok := ptd["nested"].(map[string]any)
	if !ok || nested["text_tokens"] != 9 || nested["note"] != "[REDACTED]" {
		t.Fatalf("unexpected nested tokens_details: %+v", ptd["nested"])
	}
	td, ok := val["tokens_details"].(map[string]any)
	if !ok || td["access"] != "[REDACTED]" || td["bad_float"] != "[REDACTED]" || td["too_big"] != "[REDACTED]" || td["neg"] != "[REDACTED]" || td["flag"] != "[REDACTED]" {
		t.Fatalf("tokens_details failed open: %+v", val["tokens_details"])
	}
	for _, k := range []string{"secret_tokens_details", "secret_token_count", "string_token_count", "overflow_token_count", "frac_token_count"} {
		if val[k] != "[REDACTED]" {
			t.Errorf("val[%q] = %#v, want [REDACTED]", k, val[k])
		}
	}
	if sm, ok := val["strmap"].(map[string]string); !ok || sm["token_count"] != "[REDACTED]" {
		t.Fatalf("map[string]string token_count must redact: %+v", val["strmap"])
	}
	if val2, ok := red.RedactValue(map[string]any{"tokens_details": "raw-secret"}).(map[string]any); !ok || val2["tokens_details"] != "[REDACTED]" {
		t.Fatalf("scalar tokens_details failed open: %+v", val2)
	}
}

func TestDurationsTimestampsAndRecordEmbed(t *testing.T) {
	t.Parallel()
	d, err := model.ParseDuration("1h30m", "timeout", false)
	if err != nil || d != 90*time.Minute {
		t.Fatalf("ParseDuration = %v, %v", d, err)
	}
	if _, err := model.ParseDuration("0s", "timeout", false); err == nil {
		t.Fatal("expected zero duration error")
	}
	if _, err := model.ParseDuration("300y", "timeout", false); err == nil {
		t.Fatal("expected int64 duration overflow error for 300y")
	}
	if _, err := model.ParseDuration("200y200y", "timeout", false); err == nil {
		t.Fatal("expected cumulative duration overflow error")
	}
	if secs, err := model.ParseDurationSeconds("0", "overlap", true); err != nil || secs != 0 {
		t.Fatalf("overlap 0 = %d, %v", secs, err)
	}
	if _, err := model.ParseDuration("30", "timeout", false); err == nil {
		t.Fatal("expected missing unit error")
	}
	if _, err := model.NormalizeDate("0001-01-01", "created"); err == nil {
		t.Fatal("expected sentinel date rejection")
	}
	if got, err := model.NormalizeTime("2026-11-15T11:00:00+02:00", "updated"); err != nil || got != "2026-11-15T09:00:00Z" {
		t.Fatalf("NormalizeTime = %q, %v", got, err)
	}
	// Verify typed Record round-trips unknown fields via json:",embed" and omits zero bools via ",omitzero".
	var rec model.Record
	if err := json.Unmarshal([]byte(`{"id":"1","source":"mail","kind":"memory","custom":"keep","nested":{"n":2}}`), &rec); err != nil {
		t.Fatalf("unmarshal Record: %v", err)
	}
	if rec.ID != "1" || rec.Extra["custom"] != "keep" {
		t.Fatalf("unexpected Record decode: %+v", rec)
	}
	raw, err := json.Marshal(rec)
	if err != nil {
		t.Fatalf("marshal Record: %v", err)
	}
	if strings.Contains(string(raw), "review_aliases") || !strings.Contains(string(raw), `"custom":"keep"`) {
		t.Fatalf("unexpected Record marshal: %s", raw)
	}
	appErr := model.NewUsageError("bad flag").WithHint("try again")
	if model.ExitCodeOf(appErr) != model.ExitUsage || appErr.Hint != "try again" || !errors.Is(appErr, appErr) {
		t.Fatalf("unexpected AppError: %+v", appErr)
	}
}
