package config

import (
	"embed"
	"encoding/json/v2"
	"fmt"
	"strings"
	"sync"

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/v45/internal/model"
)

const (
	// BFSchemaURL is the pinned canonical $id for bf.schema.json.
	BFSchemaURL = "https://raw.githubusercontent.com/fmind/brain-framework/v45.0.0/docs/bf.schema.json"
	// RecordSchemaURL is the pinned canonical $id for record.schema.json.
	RecordSchemaURL = "https://raw.githubusercontent.com/fmind/brain-framework/v45.0.0/docs/record.schema.json"
	// EvalSchemaURL is the pinned canonical $id for eval.schema.json.
	EvalSchemaURL = "https://raw.githubusercontent.com/fmind/brain-framework/v45.0.0/docs/eval.schema.json"
)

//go:embed schemas/bf.schema.json schemas/record.schema.json schemas/eval.schema.json
var embeddedSchemas embed.FS

type cachedSchema struct {
	once     sync.Once
	resolved *jsonschema.Resolved
	err      error
}

var builtinSchemas = map[string]*cachedSchema{
	"bf":     {},
	"record": {},
	"eval":   {},
}

func canonicalSchemaName(name string) (canon, file, baseURI string, err error) {
	norm := strings.TrimSpace(strings.ToLower(name))
	norm = strings.TrimSuffix(norm, ".json")
	norm = strings.TrimSuffix(norm, ".schema")
	switch norm {
	case "", "record":
		return "record", "schemas/record.schema.json", RecordSchemaURL, nil
	case "bf":
		return "bf", "schemas/bf.schema.json", BFSchemaURL, nil
	case "eval":
		return "eval", "schemas/eval.schema.json", EvalSchemaURL, nil
	default:
		return "", "", "", fmt.Errorf("unknown built-in schema %q (expected bf, record, or eval)", name)
	}
}

// BuiltinSchemaBytes returns the raw JSON bytes of the bundled "bf", "record", or "eval" schema.
func BuiltinSchemaBytes(name string) ([]byte, error) {
	_, file, _, err := canonicalSchemaName(name)
	if err != nil {
		return nil, err
	}
	return embeddedSchemas.ReadFile(file)
}

// CompileBuiltinSchema returns the cached compiled Draft 2020-12 schema for "bf", "record", or "eval".
func CompileBuiltinSchema(name string) (*jsonschema.Resolved, error) {
	canon, file, baseURI, err := canonicalSchemaName(name)
	if err != nil {
		return nil, err
	}
	entry := builtinSchemas[canon]
	entry.once.Do(func() {
		raw, rerr := embeddedSchemas.ReadFile(file)
		if rerr != nil {
			entry.err = rerr
			return
		}
		var sch jsonschema.Schema
		if uerr := json.Unmarshal(raw, &sch); uerr != nil {
			entry.err = uerr
			return
		}
		entry.resolved, entry.err = sch.Resolve(&jsonschema.ResolveOptions{BaseURI: baseURI})
	})
	return entry.resolved, entry.err
}

// ValidateConfigDoc validates a parsed bf.yaml object against the embedded bf.schema.json.
func ValidateConfigDoc(obj map[string]any) error { //allow:dynamic-map validates arbitrary JSON/YAML config and eval documents
	_, err := validateConfigDocBytes(obj)
	return err
}

func validateConfigDocBytes(obj map[string]any) ([]byte, error) { //allow:dynamic-map validates arbitrary JSON/YAML config and eval documents
	sch, err := CompileBuiltinSchema("bf")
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
	sch, err := CompileBuiltinSchema("eval")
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
