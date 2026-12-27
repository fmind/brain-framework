package config

import (
	"bytes"
	"unicode/utf8"

	"github.com/fmind/brain-framework/v43/internal/model"
	"github.com/fmind/brain-framework/v43/safeio" //nolint:staticcheck // SA1019: internal caller migrates when safeio moves to internal/ in v44
)

const (
	maxYAMLDepth = 32
	maxYAMLNodes = 20_000
)

// ParseYAML12Strict parses a strict YAML 1.2 document (<= MaxSchema bytes) via
// safeio.LoadStrictYAMLWithOptions with bounded depth and node counts, returning
// native Go values (map[string]any, []any, string, int64, float64, bool, nil).
// Anchors, aliases, merge keys (<<), duplicate mapping keys, non-finite floats,
// depth > 32, and node counts > 20,000 are rejected. YAML 1.1 booleans ("on",
// "off", "no", "yes") stay strings under YAML 1.2 core schema, and leading-zero
// integers stay base 10.
func ParseYAML12Strict(data []byte, label string) (any, error) {
	if int64(len(data)) > model.MaxSchema {
		return nil, model.NewRuntimeError("yaml_too_large", label+" exceeds maximum size (1 MiB)", nil)
	}
	if !utf8.Valid(data) {
		return nil, model.NewRuntimeError("yaml_invalid", label+" is not valid UTF-8", nil)
	}
	if len(bytes.TrimSpace(data)) == 0 {
		return nil, nil //nolint:nilnil // empty YAML document decodes to nil
	}
	val, err := safeio.LoadStrictYAMLWithOptions(string(data), safeio.YAMLOptions{
		Name:     label,
		MaxDepth: maxYAMLDepth,
		MaxNodes: maxYAMLNodes,
	})
	if err != nil {
		return nil, model.NewRuntimeError("yaml_invalid", err.Error(), err)
	}
	return normalizeYAMLInts(val), nil
}

// ParseYAML12ObjectStrict parses a strict YAML 1.2 mapping object.
func ParseYAML12ObjectStrict(data []byte, label string) (map[string]any, error) { //allow:dynamic-map YAML 1.2 strict decoder produces generic native maps
	val, err := ParseYAML12Strict(data, label)
	if err != nil {
		return nil, err
	}
	if val == nil {
		return map[string]any{}, nil //allow:dynamic-map YAML 1.2 strict decoder produces generic native maps
	}
	m, ok := val.(map[string]any) //allow:dynamic-map YAML 1.2 strict decoder produces generic native maps
	if !ok {
		return nil, model.NewRuntimeError("yaml_invalid", label+": expected a YAML mapping", nil)
	}
	return m, nil
}

func normalizeYAMLInts(v any) any {
	switch x := v.(type) {
	case int:
		return int64(x)
	case map[string]any: //allow:dynamic-map YAML 1.2 strict decoder produces generic native maps
		for k, item := range x {
			x[k] = normalizeYAMLInts(item)
		}
		return x
	case []any:
		for i, item := range x {
			x[i] = normalizeYAMLInts(item)
		}
		return x
	default:
		return v
	}
}
