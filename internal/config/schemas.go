package config

import (
	"bytes"
	"embed"
	"fmt"
	"strings"
	"sync"

	"github.com/santhosh-tekuri/jsonschema/v6"

	"github.com/fmind/brain-framework/v41/internal/model"
)

const (
	// BFSchemaURL is the pinned canonical $id for bf.schema.json.
	BFSchemaURL = "https://raw.githubusercontent.com/fmind/brain-framework/v41.0.0/docs/bf.schema.json"
	// RecordSchemaURL is the pinned canonical $id for record.schema.json.
	RecordSchemaURL = "https://raw.githubusercontent.com/fmind/brain-framework/v41.0.0/docs/record.schema.json"
)

//go:embed schemas/bf.schema.json schemas/record.schema.json
var embeddedSchemas embed.FS

var (
	bfSchemaOnce sync.Once
	bfSchemaVal  *jsonschema.Schema
	errBFSchema  error
)

// BuiltinSchemaBytes returns the raw JSON bytes of the bundled "bf" or "record" schema.
func BuiltinSchemaBytes(name string) ([]byte, error) {
	norm := strings.TrimSpace(strings.ToLower(name))
	norm = strings.TrimSuffix(norm, ".json")
	norm = strings.TrimSuffix(norm, ".schema")
	switch norm {
	case "", "record":
		return embeddedSchemas.ReadFile("schemas/record.schema.json")
	case "bf":
		return embeddedSchemas.ReadFile("schemas/bf.schema.json")
	default:
		return nil, fmt.Errorf("unknown built-in schema %q (expected bf or record)", name)
	}
}

func compileBFSchema() (*jsonschema.Schema, error) {
	bfSchemaOnce.Do(func() {
		raw, err := BuiltinSchemaBytes("bf")
		if err != nil {
			errBFSchema = err
			return
		}
		doc, err := jsonschema.UnmarshalJSON(bytes.NewReader(raw))
		if err != nil {
			errBFSchema = err
			return
		}
		c := jsonschema.NewCompiler()
		if err := c.AddResource(BFSchemaURL, doc); err != nil {
			errBFSchema = err
			return
		}
		bfSchemaVal, errBFSchema = c.Compile(BFSchemaURL)
	})
	return bfSchemaVal, errBFSchema
}

// ValidateConfigDoc validates a parsed bf.yaml object against the embedded bf.schema.json.
func ValidateConfigDoc(obj map[string]any) error {
	sch, err := compileBFSchema()
	if err != nil {
		return model.NewRuntimeError("config_error", "compile embedded bf.schema.json: "+err.Error(), err)
	}
	raw, err := model.EncodeJSON(obj)
	if err != nil {
		return model.NewRuntimeError("config_error", "bf.yaml: "+err.Error(), err)
	}
	inst, err := jsonschema.UnmarshalJSON(bytes.NewReader(raw))
	if err != nil {
		return model.NewRuntimeError("config_error", "bf.yaml: "+err.Error(), err)
	}
	if err := sch.Validate(inst); err != nil {
		return model.NewRuntimeError("config_error", "bf.yaml: "+err.Error(), err)
	}
	return nil
}
