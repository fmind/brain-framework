package safeio_test

import (
	"bytes"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"github.com/fmind/brain-framework/v42/safeio"
)

func TestHelpers(t *testing.T) {
	t.Parallel()

	t.Run("TruncateRunes", func(t *testing.T) {
		t.Parallel()
		if got := safeio.TruncateRunes("héllo wörld", 5); got != "héllo" {
			t.Errorf("got %q, want héllo", got)
		}
		if got := safeio.TruncateRunes("abc", 10); got != "abc" {
			t.Errorf("got %q, want abc", got)
		}
		if got := safeio.TruncateRunes("abc", 0); got != "" {
			t.Errorf("got %q, want empty", got)
		}
	})

	t.Run("TruncateUTF8Bytes", func(t *testing.T) {
		t.Parallel()
		if got := safeio.TruncateUTF8Bytes("héllo", 3); got != "hé" {
			t.Errorf("got %q, want hé", got)
		}
		if got := safeio.TruncateUTF8Bytes("héllo", 2); got != "h" {
			t.Errorf("got %q, want h", got)
		}
		if got := safeio.TruncateUTF8Bytes("abc", 10); got != "abc" {
			t.Errorf("got %q, want abc", got)
		}
		if got := safeio.TruncateUTF8Bytes("abc", 0); got != "" {
			t.Errorf("got %q, want empty", got)
		}
	})

	t.Run("ExpandHome", func(t *testing.T) {
		t.Parallel()
		if got := safeio.ExpandHome("~", "/tmp/h"); got != "/tmp/h" {
			t.Errorf("got %q", got)
		}
		if got := safeio.ExpandHome("~/a/b", "/tmp/h"); got != "/tmp/h/a/b" {
			t.Errorf("got %q", got)
		}
		if got := safeio.ExpandHome("/abs/p", "/tmp/h"); got != "/abs/p" {
			t.Errorf("got %q", got)
		}
	})

	t.Run("DedupStrings", func(t *testing.T) {
		t.Parallel()
		if got := safeio.DedupStrings(nil); got != nil {
			t.Errorf("got %v, want nil", got)
		}
		want := []string{"b", "a", "c"}
		if got := safeio.DedupStrings([]string{"b", "a", "b", "c", "a"}); !reflect.DeepEqual(want, got) {
			t.Errorf("got %#v, want %#v", got, want)
		}
	})

	t.Run("HasAnySymlink", func(t *testing.T) {
		t.Parallel()
		dir := realTempDir(t)
		realDir := filepath.Join(dir, "real")
		if err := os.MkdirAll(realDir, 0o700); err != nil {
			t.Fatal(err)
		}
		file := filepath.Join(realDir, "f.txt")
		if err := os.WriteFile(file, []byte("ok"), 0o600); err != nil {
			t.Fatal(err)
		}
		if safeio.HasAnySymlink(file) {
			t.Error("real file reported symlink")
		}
		link := filepath.Join(dir, "link")
		if err := os.Symlink(realDir, link); err != nil {
			t.Fatal(err)
		}
		if !safeio.HasAnySymlink(filepath.Join(link, "f.txt")) {
			t.Error("symlinked ancestor not detected")
		}
	})

	t.Run("WriteJSON and WriteIndentedJSON", func(t *testing.T) {
		t.Parallel()
		var buf bytes.Buffer
		if err := safeio.WriteJSON(&buf, map[string]int{"a": 1}); err != nil {
			t.Fatal(err)
		}
		if buf.String() != "{\"a\":1}\n" {
			t.Errorf("WriteJSON = %q", buf.String())
		}
		buf.Reset()
		if err := safeio.WriteIndentedJSON(&buf, map[string]int{"a": 1}); err != nil {
			t.Fatal(err)
		}
		if buf.String() != "{\n  \"a\": 1\n}\n" {
			t.Errorf("WriteIndentedJSON = %q", buf.String())
		}
	})

	t.Run("CmdRunner signature", func(t *testing.T) {
		t.Parallel()
		var runner safeio.CmdRunner = safeio.RunSubprocessBounded
		res, err := runner(t.Context(), safeio.SubprocessOptions{Argv: []string{"true"}})
		if err != nil || res.ExitCode != 0 {
			t.Fatalf("runner(true) = (%+v, %v)", res, err)
		}
	})
}
