package model_test

import (
	"bytes"
	"encoding/json/v2"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/fmind/brain-framework/v41/internal/model"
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
