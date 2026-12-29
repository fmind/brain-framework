// Package yaml12 provides a strict YAML 1.2 core-schema parser with bounded
// depth and node limits that rejects anchors, aliases, merge keys, duplicate
// mapping keys, non-finite floats, and YAML 1.1 boolean coercions.
package yaml12

import (
	"bytes"
	"unicode/utf8"

	"github.com/fmind/brain-framework/v45/internal/model"
)

const (
	maxYAMLDepth = 32
	maxYAMLNodes = 20_000
)

// ParseStrict parses a strict YAML 1.2 document (<= MaxSchema bytes) with
// bounded depth and node counts, returning native Go values.
func ParseStrict(data []byte, label string) (any, error) {
	if int64(len(data)) > model.MaxSchema {
		return nil, model.NewRuntimeError("yaml_too_large", label+" exceeds maximum size (1 MiB)", nil)
	}
	if !utf8.Valid(data) {
		return nil, model.NewRuntimeError("yaml_invalid", label+" is not valid UTF-8", nil)
	}
	if len(bytes.TrimSpace(data)) == 0 {
		return nil, nil //nolint:nilnil // empty YAML document decodes to nil
	}
	val, err := loadStrictYAML(string(data), strictYAMLOptions{
		Name:     label,
		MaxDepth: maxYAMLDepth,
		MaxNodes: maxYAMLNodes,
	})
	if err != nil {
		return nil, model.NewRuntimeError("yaml_invalid", err.Error(), err)
	}
	return normalizeYAMLInts(val), nil
}

// ParseObjectStrict parses a strict YAML 1.2 mapping object.
func ParseObjectStrict(data []byte, label string) (map[string]any, error) { //allow:dynamic-map YAML 1.2 strict decoder produces generic native maps
	val, err := ParseStrict(data, label)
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
