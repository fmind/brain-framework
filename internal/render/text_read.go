package render

import (
	"fmt"
	"strconv"
	"strings"

	"github.com/fmind/brain-framework/v41/internal/model"
	"github.com/fmind/brain-framework/v41/internal/retrieve"
)

// FormatRead renders a single bf read envelope as text or raw body.
func FormatRead(env retrieve.ReadEnvelope, raw bool) string {
	if raw {
		return env.Text
	}
	header := formatReadHeader(env)
	body := formatReadBody(env)
	if body == "" {
		return header + "\n"
	}
	if env.Kind == "outline" || env.Kind == "links" {
		return header + "\n" + body
	}
	return header + "\n\n" + body
}

func formatReadHeader(env retrieve.ReadEnvelope) string {
	header := SanitizeLine(env.Ref)
	if env.Anchor != "" {
		header += "#" + SanitizeLine(env.Anchor)
	}
	if env.Kind == "meta" {
		header += fmt.Sprintf(" (%d bytes)", env.Bytes)
	}
	if env.Truncated {
		header += " [truncated]"
	}
	return header
}

func formatReadBody(env retrieve.ReadEnvelope) string {
	switch env.Kind {
	case "meta":
		encoded, err := model.EncodeJSON(env.Meta)
		if err != nil {
			return ""
		}
		return SanitizeText(string(encoded)) + "\n"
	case "outline":
		rows := make([][]string, len(env.Headings))
		for i, h := range env.Headings {
			rows[i] = []string{strconv.Itoa(h.Level), h.ID, h.Title, strconv.Itoa(h.Lines), strconv.Itoa(h.Bytes)}
		}
		return FormatTable([]string{"LVL", "ID", "TITLE", "LINES", "BYTES"}, rows)
	case "links":
		rows := make([][]string, len(env.Links))
		for i, lk := range env.Links {
			rows[i] = []string{strconv.Itoa(lk.ID), lk.Kind, lk.Ref, lk.Label}
		}
		return FormatTable([]string{"ID", "KIND", "REF", "LABEL"}, rows)
	default:
		var b strings.Builder
		if env.Text != "" {
			b.WriteString(SanitizeText(env.Text))
			b.WriteByte('\n')
		}
		if len(env.Subheadings) > 0 {
			b.WriteString("subheadings:\n")
			for _, sh := range env.Subheadings {
				fmt.Fprintf(&b, "  #%s %s (%d lines, %d bytes)\n",
					SanitizeLine(sh.ID), SanitizeLine(sh.Title), sh.Lines, sh.Bytes)
			}
		}
		return b.String()
	}
}

// FormatBatchRead renders multiple read envelopes honoring a strict byte budget
// using two-pass water-filling allocation. Guaranteed len(out) <= budget when budget > 0.
func FormatBatchRead(batch retrieve.BatchReadResult, budget int) string {
	if budget <= 0 {
		var b strings.Builder
		for i, env := range batch.Results {
			if i > 0 {
				b.WriteString("\n")
			}
			if !env.OK {
				fmt.Fprintf(&b, "=== %s (error) ===\n%s\n", SanitizeLine(env.Ref), SanitizeLine(env.Error))
				continue
			}
			fmt.Fprintf(&b, "=== %s ===\n%s", SanitizeLine(env.Ref), FormatRead(env, false))
		}
		return b.String()
	}
	return allocateBudgetedBatch(batch.Results, budget)
}

func allocateBudgetedBatch(envs []retrieve.ReadEnvelope, budget int) string {
	if len(envs) == 0 || budget <= 0 {
		return ""
	}
	headers := make([]string, len(envs))
	bodies := make([]string, len(envs))
	headerSum := 0
	for i, env := range envs {
		if !env.OK {
			headers[i] = fmt.Sprintf("=== %s (err) ===\n", SanitizeLine(env.Ref))
			bodies[i] = SanitizeLine(env.Error)
		} else {
			headers[i] = fmt.Sprintf("=== %s ===\n", SanitizeLine(env.Ref))
			bodies[i] = strings.TrimSuffix(FormatRead(env, false), "\n")
		}
		headerSum += len(headers[i]) + 1
	}
	avail := budget - headerSum
	if avail <= 0 {
		return strictTruncate(joinSimpleHeaders(headers), budget)
	}
	allocs := waterFill(bodies, avail)
	var b strings.Builder
	for i := range envs {
		body := bodies[i]
		if len(body) > allocs[i] {
			body = truncateWithEllipsis(body, allocs[i])
		}
		b.WriteString(headers[i])
		b.WriteString(body)
		b.WriteByte('\n')
	}
	return strictTruncate(b.String(), budget)
}

func waterFill(bodies []string, avail int) []int {
	n := len(bodies)
	allocs := make([]int, n)
	done := make([]bool, n)
	remaining := avail
	left := n
	for left > 0 {
		share := remaining / left
		progressed := false
		for i := range n {
			if done[i] {
				continue
			}
			if len(bodies[i]) <= share {
				allocs[i] = len(bodies[i])
				remaining -= len(bodies[i])
				done[i] = true
				left--
				progressed = true
			}
		}
		if !progressed {
			extra := remaining % left
			for i := range n {
				if done[i] {
					continue
				}
				allocs[i] = share
				if extra > 0 {
					allocs[i]++
					extra--
				}
			}
			break
		}
	}
	return allocs
}

func truncateWithEllipsis(s string, maxBytes int) string {
	const mark = "...\n"
	if maxBytes <= 0 {
		return ""
	}
	if len(s) <= maxBytes {
		return s
	}
	if maxBytes <= len(mark) {
		return string(model.TrimIncompleteUTF8([]byte(s[:maxBytes])))
	}
	prefix := string(model.TrimIncompleteUTF8([]byte(s[:maxBytes-len(mark)])))
	return prefix + "..."
}

func strictTruncate(s string, budget int) string {
	if len(s) <= budget {
		return s
	}
	return string(model.TrimIncompleteUTF8([]byte(s[:budget])))
}

func joinSimpleHeaders(headers []string) string {
	return strings.Join(headers, "")
}
