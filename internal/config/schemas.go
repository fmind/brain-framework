package config

import (
	"embed"
	"encoding/json/v2"
	"fmt"
	"strings"
	"sync"

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/v41/internal/model"
)

const (
	// BFSchemaURL is the pinned canonical $id for bf.schema.json.
	BFSchemaURL = "https://raw.githubusercontent.com/fmind/brain-framework/v41.2.0/docs/bf.schema.json"
	// RecordSchemaURL is the pinned canonical $id for record.schema.json.
	RecordSchemaURL = "https://raw.githubusercontent.com/fmind/brain-framework/v41.2.0/docs/record.schema.json"
)

//go:embed schemas/bf.schema.json schemas/record.schema.json
var embeddedSchemas embed.FS

var (
	bfSchemaOnce sync.Once
	bfSchemaVal  *jsonschema.Resolved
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

func compileBFSchema() (*jsonschema.Resolved, error) {
	bfSchemaOnce.Do(func() {
		raw, err := BuiltinSchemaBytes("bf")
		if err != nil {
			errBFSchema = err
			return
		}
		var sch jsonschema.Schema
		if err := json.Unmarshal(raw, &sch); err != nil {
			errBFSchema = err
			return
		}
		bfSchemaVal, errBFSchema = sch.Resolve(&jsonschema.ResolveOptions{BaseURI: BFSchemaURL})
	})
	return bfSchemaVal, errBFSchema
}

// ValidateConfigDoc validates a parsed bf.yaml object against the embedded bf.schema.json.
func ValidateConfigDoc(obj map[string]any) error {
	_, err := validateConfigDocBytes(obj)
	return err
}

func validateConfigDocBytes(obj map[string]any) ([]byte, error) {
	sch, err := compileBFSchema()
	if err != nil {
		return nil, model.NewRuntimeError("config_error", "compile embedded bf.schema.json: "+err.Error(), err)
	}
	raw, err := model.EncodeJSON(obj)
	if err != nil {
		return nil, model.NewRuntimeError("config_error", "bf.yaml: "+err.Error(), err)
	}
	var inst any
	if err := json.Unmarshal(raw, &inst); err != nil {
		return nil, model.NewRuntimeError("config_error", "bf.yaml: "+err.Error(), err)
	}
	if err := sch.Validate(inst); err != nil {
		return nil, model.NewRuntimeError("config_error", "bf.yaml: "+err.Error(), err)
	}
	return raw, nil
}
