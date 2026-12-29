package yaml12

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"math"
	"strings"

	"go.yaml.in/yaml/v4"
	"go.yaml.in/yaml/v4/plugin/aliasdata"
	"go.yaml.in/yaml/v4/plugin/loaderlimits"
)

const (
	defaultMaxYAMLDepth = 64
	defaultMaxYAMLNodes = 100_000
)

type strictYAMLError struct {
	Name   string
	Detail string
}

func (e *strictYAMLError) Error() string {
	if e.Name != "" {
		return "invalid YAML in " + e.Name + ": " + e.Detail
	}
	return "invalid YAML: " + e.Detail
}

type strictYAMLOptions struct {
	Name     string
	MaxDepth int
	MaxNodes int
}

func loadStrictYAML(raw string, opts strictYAMLOptions) (any, error) {
	doc, err := parseAndValidateYAML(raw, opts)
	if err != nil {
		return nil, err
	}
	if doc == nil || len(doc.Content) == 0 {
		var empty any
		return empty, nil
	}
	return constructYAMLNode(doc.Content[0], opts.Name)
}

func parseAndValidateYAML(raw string, opts strictYAMLOptions) (*yaml.Node, error) {
	maxDepth := opts.MaxDepth
	if maxDepth <= 0 {
		maxDepth = defaultMaxYAMLDepth
	}
	maxNodes := opts.MaxNodes
	if maxNodes <= 0 {
		maxNodes = defaultMaxYAMLNodes
	}
	ad, err := aliasdata.New(aliasdata.WithDisable(true))
	if err != nil {
		return nil, &strictYAMLError{Name: opts.Name, Detail: err.Error()}
	}
	loader, err := yaml.NewLoader(
		bytes.NewBufferString(raw),
		yaml.WithUniqueKeys(true),
		yaml.WithPlugin(
			loaderlimits.New(loaderlimits.DepthValue(maxDepth), loaderlimits.AliasValue(0)),
			ad,
		),
	)
	if err != nil {
		return nil, &strictYAMLError{Name: opts.Name, Detail: err.Error()}
	}

	var doc yaml.Node
	if err := loader.Load(&doc); err != nil {
		if errors.Is(err, io.EOF) {
			return &yaml.Node{}, nil
		}
		return nil, &strictYAMLError{Name: opts.Name, Detail: normalizeYAMLLoadDetail(err.Error())}
	}

	var extra yaml.Node
	if err := loader.Load(&extra); !errors.Is(err, io.EOF) {
		if err == nil {
			return nil, &strictYAMLError{Name: opts.Name, Detail: "multiple YAML documents are not allowed"}
		}
		return nil, &strictYAMLError{Name: opts.Name, Detail: normalizeYAMLLoadDetail(err.Error())}
	}

	if doc.Kind == 0 || len(doc.Content) == 0 {
		return &doc, nil
	}
	count := 0
	if err := validateYAMLNode(doc.Content[0], 1, maxDepth, maxNodes, &count, opts.Name); err != nil {
		return nil, err
	}
	return &doc, nil
}

func normalizeYAMLLoadDetail(detail string) string {
	switch {
	case strings.Contains(detail, "exceeded max depth"):
		return "nesting too deep"
	case strings.Contains(detail, "aliases are disabled"), strings.Contains(detail, "exceeded max alias count"):
		return "YAML anchors and aliases are not allowed"
	default:
		return detail
	}
}

func validateYAMLNode(node *yaml.Node, depth, maxDepth, maxNodes int, count *int, name string) error {
	if node == nil {
		return nil
	}
	*count++
	if *count > maxNodes {
		return &strictYAMLError{Name: name, Detail: fmt.Sprintf("node count exceeds %d", maxNodes)}
	}
	if depth > maxDepth {
		return &strictYAMLError{Name: name, Detail: "nesting too deep"}
	}
	if node.Kind == yaml.AliasNode || node.Anchor != "" {
		return &strictYAMLError{Name: name, Detail: "YAML anchors and aliases are not allowed"}
	}

	switch node.Kind {
	case yaml.MappingNode:
		if tag := node.ShortTag(); tag != "" && tag != "!!map" {
			return &strictYAMLError{Name: name, Detail: fmt.Sprintf("unsupported YAML tag %q", tag)}
		}
		return validateYAMLMapping(node, depth, maxDepth, maxNodes, count, name)
	case yaml.SequenceNode:
		if tag := node.ShortTag(); tag != "" && tag != "!!seq" {
			return &strictYAMLError{Name: name, Detail: fmt.Sprintf("unsupported YAML tag %q", tag)}
		}
		for _, item := range node.Content {
			if err := validateYAMLNode(item, depth+1, maxDepth, maxNodes, count, name); err != nil {
				return err
			}
		}
	case yaml.DocumentNode, yaml.StreamNode:
		for _, item := range node.Content {
			if err := validateYAMLNode(item, depth+1, maxDepth, maxNodes, count, name); err != nil {
				return err
			}
		}
	case yaml.ScalarNode:
		return validateYAMLScalar(node, name)
	case yaml.AliasNode:
		return &strictYAMLError{Name: name, Detail: "YAML anchors and aliases are not allowed"}
	default:
		return &strictYAMLError{Name: name, Detail: "unsupported YAML node kind"}
	}
	return nil
}

func validateYAMLMapping(node *yaml.Node, depth, maxDepth, maxNodes int, count *int, name string) error {
	seen := make(map[string]struct{}, len(node.Content)/2)
	for i := 0; i+1 < len(node.Content); i += 2 {
		keyNode := node.Content[i]
		valNode := node.Content[i+1]
		if err := validateYAMLNode(keyNode, depth+1, maxDepth, maxNodes, count, name); err != nil {
			return err
		}
		if keyNode.Kind != yaml.ScalarNode || keyNode.ShortTag() != "!!str" {
			return &strictYAMLError{Name: name, Detail: "YAML mapping keys must be strings"}
		}
		if keyNode.Tag == "!!merge" || (keyNode.Style == 0 && keyNode.Value == "<<") {
			return &strictYAMLError{Name: name, Detail: "YAML merge keys (<<) are forbidden"}
		}
		if _, exists := seen[keyNode.Value]; exists {
			return &strictYAMLError{Name: name, Detail: fmt.Sprintf("duplicate YAML key %q", keyNode.Value)}
		}
		seen[keyNode.Value] = struct{}{}
		if err := validateYAMLNode(valNode, depth+1, maxDepth, maxNodes, count, name); err != nil {
			return err
		}
	}
	return nil
}

func validateYAMLScalar(node *yaml.Node, name string) error {
	tag := node.ShortTag()
	switch tag {
	case "!!null", "!!str", "!!timestamp":
		return nil
	case "!!float":
		if isNonFiniteFloatToken(node.Value) {
			return &strictYAMLError{Name: name, Detail: fmt.Sprintf("non-finite float %q is forbidden", node.Value)}
		}
		var f float64
		if err := node.Decode(&f); err != nil {
			return &strictYAMLError{Name: name, Detail: err.Error()}
		}
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return &strictYAMLError{Name: name, Detail: fmt.Sprintf("non-finite float %q is forbidden", node.Value)}
		}
		return nil
	case "!!int":
		normalizeYAML12IntNode(node)
		return nil
	case "!!bool":
		if _, ok := parseStrictYAMLBool(node.Value); !ok {
			return &strictYAMLError{Name: name, Detail: fmt.Sprintf("invalid YAML 1.2 boolean %q", node.Value)}
		}
		return nil
	case "!!merge":
		return &strictYAMLError{Name: name, Detail: "YAML merge keys (<<) are forbidden"}
	default:
		return &strictYAMLError{Name: name, Detail: fmt.Sprintf("unsupported YAML tag %q", tag)}
	}
}

func isNonFiniteFloatToken(raw string) bool {
	return strings.EqualFold(raw, ".nan") ||
		strings.EqualFold(raw, ".inf") ||
		strings.EqualFold(raw, "-.inf") ||
		strings.EqualFold(raw, "+.inf")
}

func normalizeYAML12IntNode(node *yaml.Node) {
	v := strings.ReplaceAll(node.Value, "_", "")
	sign := ""
	if strings.HasPrefix(v, "+") || strings.HasPrefix(v, "-") {
		sign = v[:1]
		v = v[1:]
	}
	if len(v) < 2 || v[0] != '0' {
		return
	}
	if v[1] == 'x' || v[1] == 'X' || v[1] == 'o' || v[1] == 'O' || v[1] == 'b' || v[1] == 'B' {
		return
	}
	trimmed := strings.TrimLeft(v, "0")
	if trimmed == "" {
		trimmed = "0"
	}
	node.Value = sign + trimmed
}

func parseStrictYAMLBool(raw string) (val, ok bool) {
	switch raw {
	case "true", "True", "TRUE":
		return true, true
	case "false", "False", "FALSE":
		return false, true
	default:
		return false, false
	}
}

func constructYAMLNode(node *yaml.Node, name string) (any, error) {
	if node == nil {
		var empty any
		return empty, nil
	}
	switch node.Kind {
	case yaml.MappingNode:
		out := make(map[string]any, len(node.Content)/2) //allow:dynamic-map strict YAML 1.2 decoder produces generic native maps
		for i := 0; i+1 < len(node.Content); i += 2 {
			val, err := constructYAMLNode(node.Content[i+1], name)
			if err != nil {
				return nil, err
			}
			out[node.Content[i].Value] = val
		}
		return out, nil
	case yaml.SequenceNode:
		out := make([]any, 0, len(node.Content))
		for _, item := range node.Content {
			val, err := constructYAMLNode(item, name)
			if err != nil {
				return nil, err
			}
			out = append(out, val)
		}
		return out, nil
	case yaml.ScalarNode:
		return constructYAMLScalar(node, name)
	default:
		return nil, &strictYAMLError{Name: name, Detail: "unsupported YAML node kind"}
	}
}

func constructYAMLScalar(node *yaml.Node, name string) (any, error) {
	tag := node.ShortTag()
	switch tag {
	case "!!null":
		var empty any
		return empty, nil
	case "!!str", "!!timestamp":
		return node.Value, nil
	case "!!bool":
		b, ok := parseStrictYAMLBool(node.Value)
		if !ok {
			return nil, &strictYAMLError{Name: name, Detail: fmt.Sprintf("invalid YAML 1.2 boolean %q", node.Value)}
		}
		return b, nil
	case "!!int":
		var out any
		if err := node.Decode(&out); err != nil {
			return nil, &strictYAMLError{Name: name, Detail: err.Error()}
		}
		return out, nil
	case "!!float":
		var f float64
		if err := node.Decode(&f); err != nil {
			return nil, &strictYAMLError{Name: name, Detail: err.Error()}
		}
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return nil, &strictYAMLError{Name: name, Detail: fmt.Sprintf("non-finite float %q is forbidden", node.Value)}
		}
		return f, nil
	default:
		return nil, &strictYAMLError{Name: name, Detail: fmt.Sprintf("unsupported YAML tag %q", tag)}
	}
}
