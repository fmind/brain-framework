// Package records handles Draft 2020-12 record schema validation, streaming
// JSONL ingestion with .forgotten and snapshot guards, incremental Markdown
// note compilation (bf build), starter brain scaffolding (bf init), and
// scrubbed view exports (bf export).
package records

import (
	"encoding/json/v2"
	"fmt"

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
)

// CompileCoreSchema returns the cached compiled Draft 2020-12 core record schema.
func CompileCoreSchema() (*jsonschema.Resolved, error) {
	return config.CompileBuiltinSchema("record")
}

// LoadOptionalSourceSchema loads schemas/<name>.json if present (rejecting reserved "record").
func LoadOptionalSourceSchema(store *fsx.Store, name string) (*jsonschema.Resolved, bool, error) {
	if name == "" {
		return nil, false, nil
	}
	if name == "record" {
		return nil, false, model.NewRuntimeError("reserved_schema", "schemas/record.json is reserved and cannot override the built-in record schema", nil)
	}
	if !model.NameRe.MatchString(name) {
		return nil, false, model.NewRuntimeError("invalid_schema", fmt.Sprintf("invalid schema name %q", name), nil)
	}
	rel := "schemas/" + name + ".json"
	raw, err := fsx.ReadRegular(store.Root(), rel, model.MaxSchema, false)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, false, nil
		}
		return nil, false, model.NewRuntimeError("schema_error", rel+": "+err.Error(), err)
	}
	var sch jsonschema.Schema
	if err := json.Unmarshal(raw, &sch); err != nil {
		return nil, false, model.NewRuntimeError("schema_error", rel+": "+err.Error(), err)
	}
	resolved, err := sch.Resolve(&jsonschema.ResolveOptions{BaseURI: "https://fmind.local/schemas/" + name + ".json"})
	if err != nil {
		return nil, false, model.NewRuntimeError("schema_error", rel+": "+err.Error(), err)
	}
	return resolved, true, nil
}

// ValidatePrepared validates a pre-decoded JSON instance against coreSch and optional domainSch.
func ValidatePrepared(coreSch, domainSch *jsonschema.Resolved, inst any, label string) error {
	if coreSch != nil {
		if err := coreSch.Validate(inst); err != nil {
			return model.NewRuntimeError("schema_validation", fmt.Sprintf("%s: %v", label, err), err)
		}
	}
	if domainSch != nil {
		if err := domainSch.Validate(inst); err != nil {
			return model.NewRuntimeError("schema_validation", fmt.Sprintf("%s: %v", label, err), err)
		}
	}
	return nil
}
