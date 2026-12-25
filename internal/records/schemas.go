// Package records handles Draft 2020-12 record schema validation, streaming
// JSONL ingestion with .forgotten and snapshot guards, incremental Markdown
// note compilation (bf build), starter brain scaffolding (bf init), and
// scrubbed view exports (bf view export).
package records

import (
	"bytes"
	"encoding/json/v2"
	"fmt"
	"sync"

	"github.com/santhosh-tekuri/jsonschema/v6"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
)

var (
	coreSchemaOnce sync.Once
	coreSchemaVal  *jsonschema.Schema
	errCoreSchema  error
)

// CompileCoreSchema returns the cached compiled Draft 2020-12 core record schema.
func CompileCoreSchema() (*jsonschema.Schema, error) {
	coreSchemaOnce.Do(func() {
		raw, err := config.BuiltinSchemaBytes("record")
		if err != nil {
			errCoreSchema = err
			return
		}
		coreSchemaVal, errCoreSchema = compileSchemaBytes(raw, "https://raw.githubusercontent.com/fmind/brain-framework/v41.0.0/docs/record.schema.json")
	})
	return coreSchemaVal, errCoreSchema
}

// LoadOptionalSourceSchema loads schemas/<name>.json if present (rejecting reserved "record").
func LoadOptionalSourceSchema(store *fsx.Store, name string) (*jsonschema.Schema, bool, error) {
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
	sch, err := compileSchemaBytes(raw, "https://fmind.local/schemas/"+name+".json")
	if err != nil {
		return nil, false, model.NewRuntimeError("schema_error", rel+": "+err.Error(), err)
	}
	return sch, true, nil
}

func compileSchemaBytes(raw []byte, url string) (*jsonschema.Schema, error) {
	doc, err := jsonschema.UnmarshalJSON(bytes.NewReader(raw))
	if err != nil {
		return nil, err
	}
	c := jsonschema.NewCompiler()
	if err := c.AddResource(url, doc); err != nil {
		return nil, err
	}
	return c.Compile(url)
}

// ValidatePrepared validates a pre-decoded JSON instance against coreSch and optional domainSch.
func ValidatePrepared(coreSch, domainSch *jsonschema.Schema, inst any, label string) error {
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

// ValidateRecord decodes canon once and validates it against the supplied schemas.
func ValidateRecord(sch *jsonschema.Schema, rec any, label string) error {
	if sch == nil {
		return nil
	}
	canon, err := model.EncodeJSON(rec)
	if err != nil {
		return err
	}
	var inst any
	if err := json.Unmarshal(canon, &inst); err != nil {
		return model.NewRuntimeError("schema_error", label+": "+err.Error(), err)
	}
	return ValidatePrepared(sch, nil, inst, label)
}
