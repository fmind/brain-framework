package markdown

import (
	"strings"
	"testing"
	"time"
)

func TestRewriteInlineLineLinearTimeAndCorrectness(t *testing.T) {
	t.Parallel()
	budget := 10 * time.Second
	if testing.CoverMode() != "" {
		// Coverage instrumentation (-race -covermode=atomic) adds heavy overhead on CI runners.
		budget = 30 * time.Second
	}
	var descTicks strings.Builder
	for k := 256; k >= 1; k-- {
		descTicks.WriteString(strings.Repeat("`", k))
		descTicks.WriteByte('a')
	}
	descTicks.WriteString(strings.Repeat("a", 50_000))

	adversarial := []string{
		strings.Repeat("[", 200_000),
		strings.Repeat("[](", 70_000),
		strings.Repeat("<", 200_000),
		strings.Repeat("<", 200_000) + ">",
		strings.Repeat("<https://", 20_000) + strings.Repeat("a", 50_000) + " >",
		strings.Repeat("[", 50_000) + "A" + strings.Repeat("]", 50_000),
		strings.Repeat("`", 20_000),
		descTicks.String(),
	}
	refDefs := map[string]string{"r": "https://example.org/ref"}
	maxRefKeyLen := maxRefDefKeyLen(refDefs)
	start := time.Now()
	for _, in := range adversarial {
		if out := rewriteInlineLine(in, nil, nil, 0); out == "" {
			t.Fatal("unexpected empty rewriteInlineLine output")
		}
		if out := rewriteInlineLine(in, nil, refDefs, maxRefKeyLen); out == "" {
			t.Fatal("unexpected empty rewriteInlineLine output with refDefs")
		}
	}
	if elapsed := time.Since(start); elapsed > budget {
		t.Fatalf("adversarial inline link rewrite took %v (expected linear time)", elapsed)
	}

	doc := "See [a \\] b](https://example.org/1), `[keep](https://example.org/code)`, [nested [x](https://example.org/2)](https://example.org/3), and [ref link][r].\n\n[r]: https://example.org/ref\n"
	links := ExtractLinkMap(doc)
	got := ReplaceWithLinkIDs(doc, links)
	if !strings.Contains(got, "`[keep](https://example.org/code)`") {
		t.Fatalf("code span modified: %q", got)
	}
	if !strings.Contains(got, "[a \\] b][") {
		t.Fatalf("escaped bracket link not rewritten: %q", got)
	}
	if !strings.Contains(got, "[ref link][") {
		t.Fatalf("reference link not rewritten: %q", got)
	}
	stripped := StripURLs(doc)
	if strings.Contains(stripped, "https://example.org/1") || strings.Contains(stripped, "https://example.org/ref") {
		t.Fatalf("StripURLs leaked URL: %q", stripped)
	}

	// End-to-end adversarial goldmark tests covering StripURLs, ReplaceWithLinkIDs,
	// FilterMatchingBlocks, ExtractLinkMap, and CompileNote.
	e2eStart := time.Now()
	advLinks := strings.Repeat("[](", 20_000) + " [ok](https://example.org)"
	advClose := strings.Repeat("[](", 20_000) + ") [ok](https://example.org)"
	advBal := strings.Repeat("[](()", 20_000) + " [ok](https://example.org)"
	advEsc := strings.Repeat("[](", 20_000) + `\) [ok](https://example.org)`
	advNested := strings.Repeat("[](", 20_000) + strings.Repeat(")", 20_000) + ` [ok](https://example.org)`
	advAngle := strings.Repeat("[](<", 20_000) + "> [ok](https://example.org)"
	for _, adv := range []string{advLinks, advClose, advBal, advEsc, advNested, advAngle} {
		strippedAdv := StripURLs(adv)
		if strings.Contains(strippedAdv, "https://example.org") || !strings.Contains(strippedAdv, "ok") {
			t.Fatalf("StripURLs failed on adversarial input (len=%d)", len(adv))
		}
		lm := ExtractLinkMap(adv)
		foundOK := false
		for _, ent := range lm {
			if ent.Href == "https://example.org" && ent.Label == "ok" {
				foundOK = true
			}
		}
		if !foundOK {
			t.Fatalf("ExtractLinkMap dropped trailing [ok](https://example.org) on adversarial input (len=%d, got=%v)", len(adv), lm)
		}
		rw := ReplaceWithLinkIDs(adv, lm)
		if !strings.Contains(rw, "[ok][") {
			t.Fatalf("ReplaceWithLinkIDs dropped trailing link marker on adversarial input (len=%d)", len(adv))
		}
		if filtered, hits := FilterMatchingBlocks(adv, "ok", 0); hits != 1 || !strings.Contains(filtered, "[ok]") {
			t.Fatalf("FilterMatchingBlocks failed: hits=%d", hits)
		}
		cn, err := CompileNote("concepts/adv.md", []byte("---\ntype: concept\n---\n\n# Adv\n\n"+adv+"\n"), nil, false)
		if err != nil {
			t.Fatalf("CompileNote adversarial failed: %v", err)
		}
		foundCompiledOK := false
		for _, l := range cn.Record.Links {
			if l.To == "https://example.org" {
				foundCompiledOK = true
			}
		}
		if !foundCompiledOK {
			t.Fatalf("CompileNote dropped trailing link on adversarial input (len=%d, links=%+v)", len(adv), cn.Record.Links)
		}
	}
	if elapsed := time.Since(e2eStart); elapsed > budget {
		t.Fatalf("end-to-end adversarial goldmark tests took %v", elapsed)
	}

	// Ensure oversized prefix never suppresses a valid later titled, trailing-space, or angle-space link.
	validAfterPrefix := []string{
		`[a](` + strings.Repeat("(", 33) + `[real](https://example.com "title")`,
		`[a](` + strings.Repeat("(", 33) + `[real](https://example.com )`,
		`[a](` + strings.Repeat("(", 33) + `[real](<https://example.com/a b>)`,
		`[a](` + strings.Repeat("x", 4097) + `[real](https://example.com "title")`,
	}
	for _, s := range validAfterPrefix {
		lm := ExtractLinkMap(s)
		foundReal := false
		for _, ent := range lm {
			if strings.HasPrefix(ent.Href, "https://example.com") && ent.Label == "real" {
				foundReal = true
			}
		}
		if !foundReal {
			t.Fatalf("oversized prefix suppressed valid trailing link in %q: got %+v", s[:min(40, len(s))], lm)
		}
	}

	assertGuardBoundaries(t)
}

func assertGuardBoundaries(t *testing.T) {
	t.Helper()
	// closeAt == n at depth 33 suppressed; depth 32 preserved.
	for _, s := range []string{
		"[a](" + strings.Repeat("(", 33) + " ",
		"[a](" + strings.Repeat("(", 33) + ")",
	} {
		if lm := ExtractLinkMap(s); len(lm) != 0 {
			t.Fatalf("depth 33 bare dest was not suppressed for %q: %+v", s, lm)
		}
	}
	if lm := ExtractLinkMap("[a](" + strings.Repeat("(", 32) + strings.Repeat(")", 32) + ")"); len(lm) != 1 {
		t.Fatalf("depth 32 balanced bare dest should be preserved, got %+v", lm)
	}

	// closeAt < n: valid link closing with ')' before an oversized/deep tail in same bare token.
	if lm := ExtractLinkMap("[bad](" + strings.Repeat("(", 33) + "[ok](https://example.com/ok)" + strings.Repeat("(", 40)); len(lm) != 1 || lm[0].Href != "https://example.com/ok" {
		t.Fatalf("closeAt < n valid link suppressed or wrong: %+v", lm)
	}

	// Backslash-escape boundaries and long () / \( destinations.
	if lm := ExtractLinkMap(`[esc](<https://example.com/a\>b>)`); len(lm) != 1 || lm[0].Href != `https://example.com/a\>b` {
		t.Fatalf("escaped angle dest failed: %+v", lm)
	}
	if lm := ExtractLinkMap("[esc](<" + strings.Repeat("a", 4097) + ">)"); len(lm) != 0 {
		t.Fatalf("oversized angle dest not suppressed: %d", len(lm))
	}
	if lm := ExtractLinkMap(`[esc](https://example.com/\(\))`); len(lm) != 1 || lm[0].Href != `https://example.com/\(\)` {
		t.Fatalf("escaped bare parens failed: %+v", lm)
	}
	if lm := ExtractLinkMap("[esc](" + strings.Repeat(`\(`, 2049) + ")"); len(lm) != 0 {
		t.Fatalf("oversized escaped paren dest not suppressed: %d", len(lm))
	}
	if lm := ExtractLinkMap("[esc](" + strings.Repeat("()", 2049) + ")"); len(lm) != 0 {
		t.Fatalf("oversized empty paren dest not suppressed: %d", len(lm))
	}

	// Exact 4096 vs 4097 bare destination lengths ending in ')' and ' '.
	prefix := "https://e.co/"
	dest4096 := prefix + strings.Repeat("a", 4096-len(prefix))
	dest4097 := dest4096 + "a"
	if lm := ExtractLinkMap("[ok](" + dest4096 + ")"); len(lm) != 1 || lm[0].Href != dest4096 {
		t.Fatalf("4096-byte bare dest ending in ) should be preserved, got len=%d", len(lm))
	}
	if lm := ExtractLinkMap("[ok](" + dest4096 + " )"); len(lm) != 1 || lm[0].Href != dest4096 {
		t.Fatalf("4096-byte bare dest ending in space should be preserved, got len=%d", len(lm))
	}
	if lm := ExtractLinkMap("[bad](" + dest4097 + ")"); len(lm) != 0 {
		t.Fatalf("4097-byte bare dest ending in ) should be suppressed, got len=%d", len(lm))
	}
	if lm := ExtractLinkMap("[bad](" + dest4097 + " )"); len(lm) != 0 {
		t.Fatalf("4097-byte bare dest ending in space should be suppressed, got len=%d", len(lm))
	}

	if lm := ExtractLinkMap("[bad](" + strings.Repeat("(", 33) + "[ok](" + dest4096 + ")"); len(lm) != 1 || lm[0].Href != dest4096 {
		t.Fatalf("cached 4096-byte bare dest ending in ) should be preserved, got len=%d", len(lm))
	}
	if lm := ExtractLinkMap("[bad](" + strings.Repeat("(", 33) + "[ok](" + dest4097 + ")"); len(lm) != 0 {
		t.Fatalf("cached 4097-byte bare dest ending in ) should be suppressed, got len=%d", len(lm))
	}

	// Leading newline / CRLF after ](.
	for _, nl := range []string{"\n", "\r\n"} {
		if lm := ExtractLinkMap("[ok](" + nl + "https://example.com/ml" + nl + ")"); len(lm) != 1 || lm[0].Href != "https://example.com/ml" {
			t.Fatalf("valid multiline dest (%q) should be preserved, got %+v", nl, lm)
		}
		for _, s := range []string{
			"[bad](" + nl + strings.Repeat("(", 33) + ")",
			"[bad](" + nl + strings.Repeat("a", 4097) + ")",
		} {
			if lm := ExtractLinkMap(s); len(lm) != 0 {
				t.Fatalf("multiline pathological dest (%q, len=%d) was not suppressed: %+v", nl, len(s), lm)
			}
		}
	}
}
