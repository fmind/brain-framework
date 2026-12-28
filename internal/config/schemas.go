package config

import (
	"embed"
	"encoding/json/v2"
	"fmt"
	"strings"
	"sync"

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/v44/internal/model"
)

const (
	// BFSchemaURL is the pinned canonical $id for bf.schema.json.
	BFSchemaURL = "https://raw.githubusercontent.com/fmind/brain-framework/v44.0.0/docs/bf.schema.json"
	// RecordSchemaURL is the pinned canonical $id for record.schema.json.
	RecordSchemaURL = "https://raw.githubusercontent.com/fmind/brain-framework/v44.0.0/docs/record.schema.json"
	// EvalSchemaURL is the pinned canonical $id for eval.schema.json.
	EvalSchemaURL = "https://raw.githubusercontent.com/fmind/brain-framework/v44.0.0/docs/eval.schema.json"
)

//go:embed schemas/bf.schema.json schemas/record.schema.json schemas/eval.schema.json
var embeddedSchemas embed.FS

var (
	bfSchemaOnce   sync.Once
	bfSchemaVal    *jsonschema.Resolved
	errBFSchema    error
	evalSchemaOnce sync.Once
	evalSchemaVal  *jsonschema.Resolved
	errEvalSchema  error
)

// BuiltinSchemaBytes returns the raw JSON bytes of the bundled "bf", "record", or "eval" schema.
func BuiltinSchemaBytes(name string) ([]byte, error) {
	norm := strings.TrimSpace(strings.ToLower(name))
	norm = strings.TrimSuffix(norm, ".json")
	norm = strings.TrimSuffix(norm, ".schema")
	switch norm {
	case "", "record":
		return embeddedSchemas.ReadFile("schemas/record.schema.json")
	case "bf":
		return embeddedSchemas.ReadFile("schemas/bf.schema.json")
	case "eval":
		return embeddedSchemas.ReadFile("schemas/eval.schema.json")
	default:
		return nil, fmt.Errorf("unknown built-in schema %q (expected bf, record, or eval)", name)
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

func compileEvalSchema() (*jsonschema.Resolved, error) {
	evalSchemaOnce.Do(func() {
		raw, err := BuiltinSchemaBytes("eval")
		if err != nil {
			errEvalSchema = err
			return
		}
		var sch jsonschema.Schema
		if err := json.Unmarshal(raw, &sch); err != nil {
			errEvalSchema = err
			return
		}
		evalSchemaVal, errEvalSchema = sch.Resolve(&jsonschema.ResolveOptions{BaseURI: EvalSchemaURL})
	})
	return evalSchemaVal, errEvalSchema
}

// ValidateConfigDoc validates a parsed bf.yaml object against the embedded bf.schema.json.
func ValidateConfigDoc(obj map[string]any) error { //allow:dynamic-map validates arbitrary JSON/YAML config and eval documents
	_, err := validateConfigDocBytes(obj)
	return err
}

func validateConfigDocBytes(obj map[string]any) ([]byte, error) { //allow:dynamic-map validates arbitrary JSON/YAML config and eval documents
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

// ValidateEvalDocBytes validates a parsed evals/cases.yaml object against the embedded eval.schema.json
// and returns its canonical JSON encoding for typed decoding.
func ValidateEvalDocBytes(obj map[string]any, label string) ([]byte, error) { //allow:dynamic-map validates arbitrary JSON/YAML config and eval documents
	sch, err := compileEvalSchema()
	if err != nil {
		return nil, model.NewUsageError("compile embedded eval.schema.json: " + err.Error())
	}
	raw, err := model.EncodeJSON(obj)
	if err != nil {
		return nil, model.NewUsageError(label + ": " + err.Error())
	}
	var inst any
	if err := json.Unmarshal(raw, &inst); err != nil {
		return nil, model.NewUsageError(label + ": " + err.Error())
	}
	if err := sch.Validate(inst); err != nil {
		return nil, model.NewUsageError(label + ": " + err.Error())
	}
	return raw, nil
}
