package markdown_test

import (
	"bytes"
	"errors"
	"strings"
	"testing"

	"github.com/fmind/brain-framework/v44/internal/markdown"
	"github.com/fmind/brain-framework/v44/internal/model"
)

func TestHostileNotesSizeInvalidUTF8AndNUL(t *testing.T) {
	t.Parallel()

	t.Run("rejects note larger than 4 MiB", func(t *testing.T) {
		t.Parallel()
		oversize := make([]byte, model.MaxNote+1)
		copy(oversize, "# Too Big\n")
		if _, err := markdown.CompileNote("concepts/big.md", oversize, nil, false); err == nil {
			t.Fatal("expected MaxNote rejection")
		}
		if _, _, _, err := markdown.SplitFrontmatter(oversize, "concepts/big.md", true); err == nil {
			t.Fatal("expected SplitFrontmatter MaxNote rejection")
		}
	})

	t.Run("rejects invalid UTF-8 fail-closed", func(t *testing.T) {
		t.Parallel()
		badUTF8 := []byte("# Title\n\nBody with bad utf8 \xff\xfe tail.\n")
		assertInvalidUTF8 := func(name string, err error) {
			t.Helper()
			if err == nil {
				t.Fatalf("%s: expected invalid_utf8 error, got nil", name)
			}
			appErr, ok := errors.AsType[*model.AppError](err)
			if !ok || appErr.Code != "invalid_utf8" {
				t.Fatalf("%s: expected *model.AppError with Code=%q, got %T (%v)", name, "invalid_utf8", err, err)
			}
		}

		_, _, _, err := markdown.SplitFrontmatter(badUTF8, "concepts/badutf8.md", true)
		assertInvalidUTF8("SplitFrontmatter", err)

		_, err = markdown.CompileNote("concepts/badutf8.md", badUTF8, nil, false)
		assertInvalidUTF8("CompileNote", err)

		_, err = markdown.CompileNoteMeta("concepts/badutf8.md", badUTF8, nil)
		assertInvalidUTF8("CompileNoteMeta", err)
	})

	t.Run("escapes NUL deterministically at JSONL", func(t *testing.T) {
		t.Parallel()
		nulRaw := []byte("# Title\n\nBody with nul \x00 tail.\n")
		cn, err := markdown.CompileNote("concepts/nul.md", nulRaw, nil, false)
		if err != nil {
			t.Fatalf("CompileNote NUL returned error: %v", err)
		}
		line, err := model.EncodeJSONLine(cn.Record)
		if err != nil {
			t.Fatalf("EncodeJSONLine NUL note failed: %v", err)
		}
		if bytes.IndexByte(line, 0) >= 0 || !bytes.Contains(line, []byte(`\u0000`)) {
			t.Fatalf("EncodeJSONLine did not escape raw NUL byte: %q", line)
		}
		fmRaw := []byte("---\ntype: concept\ndescription: bad\x00desc\n---\n# Title\n")
		if fmNote, fmErr := markdown.CompileNote("concepts/fmnul.md", fmRaw, nil, false); fmErr == nil && strings.ContainsRune(fmNote.Record.Description, '\x00') {
			t.Fatalf("frontmatter description leaked raw NUL byte: %q", fmNote.Record.Description)
		}
	})
}
