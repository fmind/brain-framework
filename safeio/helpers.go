package safeio

import (
	"context"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"
)

// HTTPDoer executes a single HTTP request (implemented by *http.Client and test fakes).
type HTTPDoer interface {
	Do(req *http.Request) (*http.Response, error)
}

// CmdRunner executes a bounded subprocess command (injectable for hermetic unit tests).
type CmdRunner func(ctx context.Context, opts SubprocessOptions) (SubprocessResult, error)

// TruncateRunes truncates s to at most maxRunes Unicode code points.
func TruncateRunes(s string, maxRunes int) string {
	if maxRunes <= 0 {
		return ""
	}
	if utf8.RuneCountInString(s) <= maxRunes {
		return s
	}
	count := 0
	for i := range s {
		if count == maxRunes {
			return s[:i]
		}
		count++
	}
	return s
}

// TruncateUTF8Bytes truncates s to at most maxBytes without splitting a UTF-8 rune.
func TruncateUTF8Bytes(s string, maxBytes int) string {
	if maxBytes <= 0 {
		return ""
	}
	if len(s) <= maxBytes {
		return s
	}
	cut := maxBytes
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return strings.ToValidUTF8(s[:cut], "")
}

// ExpandHome expands a leading "~" or "~/" using homeDir (falling back to os.UserHomeDir).
func ExpandHome(path, homeDir string) string {
	if path != "~" && !strings.HasPrefix(path, "~/") {
		return path
	}
	home := strings.TrimSpace(homeDir)
	if home == "" {
		var err error
		home, err = os.UserHomeDir()
		if err != nil || home == "" {
			return path
		}
	}
	if path == "~" {
		return home
	}
	return filepath.Join(home, path[2:])
}

// DedupStrings returns values preserving first-seen order without duplicates.
func DedupStrings(values []string) []string {
	if len(values) == 0 {
		return nil
	}
	seen := make(map[string]struct{}, len(values))
	out := make([]string, 0, len(values))
	for _, v := range values {
		if _, dup := seen[v]; dup {
			continue
		}
		seen[v] = struct{}{}
		out = append(out, v)
	}
	return out
}

// HasAnySymlink reports whether path or any ancestor directory is a symbolic link.
func HasAnySymlink(path string) bool {
	cur := filepath.Clean(path)
	for {
		info, err := os.Lstat(cur)
		if err == nil && info.Mode()&os.ModeSymlink != 0 {
			return true
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return false
		}
		cur = parent
	}
}

// WriteJSON encodes v as compact JSON followed by a trailing newline.
func WriteJSON(w io.Writer, v any) error {
	if err := json.MarshalWrite(w, v); err != nil {
		return err
	}
	_, err := io.WriteString(w, "\n")
	return err
}

// WriteIndentedJSON encodes v as 2-space indented JSON followed by a trailing newline.
func WriteIndentedJSON(w io.Writer, v any) error {
	if err := json.MarshalWrite(w, v, jsontext.WithIndent("  ")); err != nil {
		return err
	}
	_, err := io.WriteString(w, "\n")
	return err
}
