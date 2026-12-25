package config

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"strconv"
	"strings"
	"unicode/utf8"

	"go.yaml.in/yaml/v4"
	"go.yaml.in/yaml/v4/plugin/aliasdata"
	"go.yaml.in/yaml/v4/plugin/loaderlimits"

	"github.com/fmind/brain-framework/v41/internal/model"
)

const (
	maxYAMLDepth = 32
	maxYAMLNodes = 20_000
)

// ParseYAML12Strict parses a strict YAML 1.2 document (<= MaxSchema bytes) using
// yaml.NewLoader with parse-time depth and alias-disabled plugins, returning
// native Go values (map[string]any, []any, string, int64, float64, bool, nil).
// Anchors, aliases, merge keys (<<), duplicate mapping keys, depth > 32, and
// node counts > 20,000 are rejected. YAML 1.1 booleans ("on", "off", "no", "yes")
// stay strings under YAML 1.2 core schema, and leading-zero integers stay base 10.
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
	aliasPlugin, err := aliasdata.New(aliasdata.WithDisable(true))
	if err != nil {
		return nil, model.NewRuntimeError("yaml_invalid", label+": init YAML parser: "+err.Error(), err)
	}
	loader, err := yaml.NewLoader(
		bytes.NewReader(data),
		yaml.WithPlugin(loaderlimits.New(loaderlimits.DepthValue(maxYAMLDepth))),
		yaml.WithPlugin(aliasPlugin),
	)
	if err != nil {
		return nil, model.NewRuntimeError("yaml_invalid", label+": init YAML loader: "+err.Error(), err)
	}
	var doc yaml.Node
	if err := loader.Load(&doc); err != nil {
		if errors.Is(err, io.EOF) {
			return nil, nil //nolint:nilnil // empty document decodes to nil
		}
		return nil, model.NewRuntimeError("yaml_invalid", label+": invalid YAML: "+err.Error(), err)
	}
	var extra yaml.Node
	if err := loader.Load(&extra); !errors.Is(err, io.EOF) {
		return nil, model.NewRuntimeError("yaml_invalid", label+": multiple YAML documents are not allowed", nil)
	}
	if doc.Kind != yaml.DocumentNode || len(doc.Content) == 0 {
		return nil, nil //nolint:nilnil // empty document node decodes to nil
	}
	nodes := 0
	return nodeToValue(doc.Content[0], label, 0, &nodes)
}

// ParseYAML12ObjectStrict parses a strict YAML 1.2 mapping object.
func ParseYAML12ObjectStrict(data []byte, label string) (map[string]any, error) {
	val, err := ParseYAML12Strict(data, label)
	if err != nil {
		return nil, err
	}
	if val == nil {
		return map[string]any{}, nil
	}
	m, ok := val.(map[string]any)
	if !ok {
		return nil, model.NewRuntimeError("yaml_invalid", label+": expected a YAML mapping", nil)
	}
	return m, nil
}

func nodeToValue(n *yaml.Node, label string, depth int, count *int) (any, error) {
	*count++
	if *count > maxYAMLNodes {
		return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s exceeds %d YAML nodes", label, maxYAMLNodes), nil)
	}
	if depth > maxYAMLDepth {
		return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s exceeds YAML depth %d", label, maxYAMLDepth), nil)
	}
	if n.Anchor != "" {
		return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: YAML anchors are forbidden", label, n.Line), nil)
	}
	switch n.Kind {
	case yaml.AliasNode:
		return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: YAML aliases are forbidden", label, n.Line), nil)
	case yaml.MappingNode:
		return mappingNodeToMap(n, label, depth, count)
	case yaml.SequenceNode:
		out := make([]any, 0, len(n.Content))
		for _, child := range n.Content {
			v, err := nodeToValue(child, label, depth+1, count)
			if err != nil {
				return nil, err
			}
			out = append(out, v)
		}
		return out, nil
	case yaml.ScalarNode:
		return scalarNodeToValue(n, label)
	default:
		return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: unsupported YAML node", label, n.Line), nil)
	}
}

func mappingNodeToMap(n *yaml.Node, label string, depth int, count *int) (map[string]any, error) {
	out := make(map[string]any, len(n.Content)/2)
	for i := 0; i+1 < len(n.Content); i += 2 {
		kNode, vNode := n.Content[i], n.Content[i+1]
		if kNode.Anchor != "" || kNode.Kind == yaml.AliasNode {
			return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: YAML anchors/aliases are forbidden", label, kNode.Line), nil)
		}
		if kNode.Kind != yaml.ScalarNode {
			return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: YAML mapping keys must be scalar strings", label, kNode.Line), nil)
		}
		if kNode.Tag == "!!merge" || (kNode.Style == 0 && kNode.Value == "<<") {
			return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: YAML merge keys (<<) are forbidden", label, kNode.Line), nil)
		}
		key := kNode.Value
		if _, dup := out[key]; dup {
			return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: duplicate YAML key %q", label, kNode.Line, key), nil)
		}
		v, err := nodeToValue(vNode, label, depth+1, count)
		if err != nil {
			return nil, err
		}
		out[key] = v
	}
	return out, nil
}

// scalarNodeToValue implements strict YAML 1.2 Core Schema scalar resolution.
func scalarNodeToValue(n *yaml.Node, label string) (any, error) {
	if n.Style&(yaml.DoubleQuotedStyle|yaml.SingleQuotedStyle|yaml.LiteralStyle|yaml.FoldedStyle) != 0 && n.Tag == "!!str" {
		return n.Value, nil
	}
	switch n.Tag {
	case "!!str":
		return n.Value, nil
	case "!!null":
		return nil, nil //nolint:nilnil // YAML null decodes to Go nil with nil error
	case "!!bool":
		switch strings.ToLower(n.Value) {
		case "true":
			return true, nil
		case "false":
			return false, nil
		default:
			return n.Value, nil
		}
	case "!!int":
		iv, err := parseYAML12Int(n.Value)
		if err != nil {
			return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: invalid integer %q", label, n.Line, n.Value), err)
		}
		return iv, nil
	case "!!float":
		if strings.EqualFold(n.Value, ".nan") || strings.EqualFold(n.Value, ".inf") || strings.EqualFold(n.Value, "-.inf") || strings.EqualFold(n.Value, "+.inf") {
			return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: non-finite float %q is forbidden", label, n.Line, n.Value), nil)
		}
		fv, err := strconv.ParseFloat(strings.ReplaceAll(n.Value, "_", ""), 64)
		if err != nil {
			return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: invalid float %q", label, n.Line, n.Value), err)
		}
		return fv, nil
	case "!!timestamp":
		return n.Value, nil
	default:
		if n.Tag != "" && n.Tag != "!" {
			return nil, model.NewRuntimeError("yaml_invalid", fmt.Sprintf("%s:%d: unsupported YAML tag %q", label, n.Line, n.Tag), nil)
		}
		return n.Value, nil
	}
}

// parseYAML12Int enforces YAML 1.2 Core Schema: 0x/0X is hex, 0o/0O is octal,
// and leading-zero digits like "010" are base 10.
func parseYAML12Int(raw string) (int64, error) {
	cleaned := strings.ReplaceAll(raw, "_", "")
	if len(cleaned) >= 2 && (strings.HasPrefix(cleaned, "0x") || strings.HasPrefix(cleaned, "0X")) {
		return strconv.ParseInt(cleaned[2:], 16, 64)
	}
	if len(cleaned) >= 2 && (strings.HasPrefix(cleaned, "0o") || strings.HasPrefix(cleaned, "0O")) {
		return strconv.ParseInt(cleaned[2:], 8, 64)
	}
	return strconv.ParseInt(cleaned, 10, 64)
}
