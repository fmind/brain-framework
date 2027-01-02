package bf_test

import (
	"bytes"
	"encoding/json/v2"
	"os"
	"strings"
	"testing"
)

func TestPluginManifestAndSkillContract(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile("plugin.json")
	if err != nil {
		t.Fatalf("read plugin.json: %v", err)
	}
	var doc struct {
		Schema  string `json:"$schema"`
		Name    string `json:"name"`
		Version string `json:"version"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("decode plugin.json: %v", err)
	}
	ver := doc.Version
	if doc.Name != "brain-framework" || ver != "0.45.0" {
		t.Fatalf("unexpected plugin identity: %+v", doc)
	}
	if !strings.Contains(doc.Schema, "agent-plugins.org") {
		t.Fatalf("unexpected plugin $schema: %q", doc.Schema)
	}

	skillRaw, err := os.ReadFile("skills/bf/SKILL.md")
	if err != nil {
		t.Fatalf("read skills/bf/SKILL.md: %v", err)
	}
	skill := string(skillRaw)
	if strings.Contains(skill, "]("+"../") {
		t.Fatal("skills/bf/SKILL.md must stay self-contained without ../ links")
	}
	major, rest, _ := strings.Cut(ver, ".")
	series := major
	if major == "0" {
		minor, _, _ := strings.Cut(rest, ".")
		series = major + "." + minor
	}
	if !strings.Contains(skill, "Brain Framework "+series) {
		t.Fatalf("skills/bf/SKILL.md must reference Brain Framework %s", series)
	}
	if tag := strings.TrimSpace(os.Getenv("BF_RELEASE_TAG")); tag != "" {
		want := strings.TrimPrefix(tag, "v")
		if ver != want {
			t.Fatalf("plugin.json version %q does not match BF_RELEASE_TAG %q", ver, tag)
		}
	}
}

func TestDocsSchemasMatchEmbeddedSchemas(t *testing.T) {
	t.Parallel()
	for _, name := range []string{"bf.schema.json", "record.schema.json", "eval.schema.json"} {
		docBytes, err := os.ReadFile("docs/" + name)
		if err != nil {
			t.Fatalf("read docs/%s: %v", name, err)
		}
		embBytes, err := os.ReadFile("internal/config/schemas/" + name)
		if err != nil {
			t.Fatalf("read internal/config/schemas/%s: %v", name, err)
		}
		if !bytes.Equal(docBytes, embBytes) {
			t.Fatalf("docs/%s diverges from internal/config/schemas/%s", name, name)
		}
	}
}
