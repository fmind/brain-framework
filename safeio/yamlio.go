package safeio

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
	// DefaultMaxDepth caps YAML nesting depth to prevent stack/recursion DoS.
	DefaultMaxDepth = 64
	// DefaultMaxNodes caps total YAML AST nodes in a single document.
	DefaultMaxNodes = 100_000
)

// StrictYAMLError is returned when strict YAML 1.2 parsing or validation fails.
type StrictYAMLError struct {
	Name   string
	Detail string
}

func (e *StrictYAMLError) Error() string {
	if e.Name != "" {
		return "invalid YAML in " + e.Name + ": " + e.Detail
	}
	return "invalid YAML: " + e.Detail
}

// YAMLOptions configures strict YAML 1.2 validation bounds.
type YAMLOptions struct {
	Name     string
	MaxDepth int
	MaxNodes int
}

func loadStrict(raw string, opts YAMLOptions) (any, error) {
	doc, err := parseAndValidate(raw, opts)
	if err != nil {
		return nil, err
	}
	if doc == nil || len(doc.Content) == 0 {
		var empty any
		return empty, nil
	}
	return constructNode(doc.Content[0], opts.Name)
}

func loadStrictInto(raw, name string, dst any) error {
	doc, err := parseAndValidate(raw, YAMLOptions{Name: name})
	if err != nil {
		return err
	}
	if doc == nil || len(doc.Content) == 0 {
		return nil
	}
	if err := doc.Load(dst,
		yaml.WithUniqueKeys(true),
		yaml.WithKnownFields(),
		yaml.WithPlugin(
			loaderlimits.New(loaderlimits.DepthValue(DefaultMaxDepth), loaderlimits.AliasValue(0)),
		),
	); err != nil {
		return &StrictYAMLError{Name: name, Detail: err.Error()}
	}
	return nil
}

func parseAndValidate(raw string, opts YAMLOptions) (*yaml.Node, error) {
	maxDepth := opts.MaxDepth
	if maxDepth <= 0 {
		maxDepth = DefaultMaxDepth
	}
	maxNodes := opts.MaxNodes
	if maxNodes <= 0 {
		maxNodes = DefaultMaxNodes
	}
	ad, err := aliasdata.New(aliasdata.WithDisable(true))
	if err != nil {
		return nil, &StrictYAMLError{Name: opts.Name, Detail: err.Error()}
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
		return nil, &StrictYAMLError{Name: opts.Name, Detail: err.Error()}
	}

	var doc yaml.Node
	if err := loader.Load(&doc); err != nil {
		if errors.Is(err, io.EOF) {
			return &yaml.Node{}, nil
		}
		return nil, &StrictYAMLError{Name: opts.Name, Detail: normalizeLoadDetail(err.Error())}
	}

	var extra yaml.Node
	if err := loader.Load(&extra); !errors.Is(err, io.EOF) {
		if err == nil {
			return nil, &StrictYAMLError{Name: opts.Name, Detail: "multiple YAML documents are not allowed"}
		}
		return nil, &StrictYAMLError{Name: opts.Name, Detail: normalizeLoadDetail(err.Error())}
	}

	if doc.Kind == 0 || len(doc.Content) == 0 {
		return &doc, nil
	}
	count := 0
	if err := validateNode(doc.Content[0], 1, maxDepth, maxNodes, &count, opts.Name); err != nil {
		return nil, err
	}
	return &doc, nil
}

func normalizeLoadDetail(detail string) string {
	switch {
	case strings.Contains(detail, "exceeded max depth"):
		return "nesting too deep"
	case strings.Contains(detail, "aliases are disabled"), strings.Contains(detail, "exceeded max alias count"):
		return "YAML anchors and aliases are not allowed"
	default:
		return detail
	}
}

func validateNode(node *yaml.Node, depth, maxDepth, maxNodes int, count *int, name string) error {
	if node == nil {
		return nil
	}
	*count++
	if *count > maxNodes {
		return &StrictYAMLError{Name: name, Detail: fmt.Sprintf("node count exceeds %d", maxNodes)}
	}
	if depth > maxDepth {
		return &StrictYAMLError{Name: name, Detail: "nesting too deep"}
	}
	if node.Kind == yaml.AliasNode || node.Anchor != "" {
		return &StrictYAMLError{Name: name, Detail: "YAML anchors and aliases are not allowed"}
	}

	switch node.Kind {
	case yaml.MappingNode:
		if tag := node.ShortTag(); tag != "" && tag != "!!map" {
			return &StrictYAMLError{Name: name, Detail: fmt.Sprintf("unsupported YAML tag %q", tag)}
		}
		return validateMapping(node, depth, maxDepth, maxNodes, count, name)
	case yaml.SequenceNode:
		if tag := node.ShortTag(); tag != "" && tag != "!!seq" {
			return &StrictYAMLError{Name: name, Detail: fmt.Sprintf("unsupported YAML tag %q", tag)}
		}
		for _, item := range node.Content {
			if err := validateNode(item, depth+1, maxDepth, maxNodes, count, name); err != nil {
				return err
			}
		}
	case yaml.DocumentNode, yaml.StreamNode:
		for _, item := range node.Content {
			if err := validateNode(item, depth+1, maxDepth, maxNodes, count, name); err != nil {
				return err
			}
		}
	case yaml.ScalarNode:
		return validateScalar(node, name)
	case yaml.AliasNode:
		return &StrictYAMLError{Name: name, Detail: "YAML anchors and aliases are not allowed"}
	default:
		return &StrictYAMLError{Name: name, Detail: "unsupported YAML node kind"}
	}
	return nil
}

func validateMapping(node *yaml.Node, depth, maxDepth, maxNodes int, count *int, name string) error {
	seen := make(map[string]struct{}, len(node.Content)/2)
	for i := 0; i+1 < len(node.Content); i += 2 {
		keyNode := node.Content[i]
		valNode := node.Content[i+1]
		if err := validateNode(keyNode, depth+1, maxDepth, maxNodes, count, name); err != nil {
			return err
		}
		if keyNode.Kind != yaml.ScalarNode || keyNode.ShortTag() != "!!str" {
			return &StrictYAMLError{Name: name, Detail: "YAML mapping keys must be strings"}
		}
		if keyNode.Tag == "!!merge" || (keyNode.Style == 0 && keyNode.Value == "<<") {
			return &StrictYAMLError{Name: name, Detail: "YAML merge keys (<<) are forbidden"}
		}
		if _, exists := seen[keyNode.Value]; exists {
			return &StrictYAMLError{Name: name, Detail: fmt.Sprintf("duplicate YAML key %q", keyNode.Value)}
		}
		seen[keyNode.Value] = struct{}{}
		if err := validateNode(valNode, depth+1, maxDepth, maxNodes, count, name); err != nil {
			return err
		}
	}
	return nil
}

func validateScalar(node *yaml.Node, name string) error {
	tag := node.ShortTag()
	switch tag {
	case "!!null", "!!str", "!!timestamp":
		return nil
	case "!!float":
		if isNonFiniteFloatToken(node.Value) {
			return &StrictYAMLError{Name: name, Detail: fmt.Sprintf("non-finite float %q is forbidden", node.Value)}
		}
		var f float64
		if err := node.Decode(&f); err != nil {
			return &StrictYAMLError{Name: name, Detail: err.Error()}
		}
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return &StrictYAMLError{Name: name, Detail: fmt.Sprintf("non-finite float %q is forbidden", node.Value)}
		}
		return nil
	case "!!int":
		normalizeYAML12IntNode(node)
		return nil
	case "!!bool":
		if _, ok := parseStrictBool(node.Value); !ok {
			return &StrictYAMLError{Name: name, Detail: fmt.Sprintf("invalid YAML 1.2 boolean %q", node.Value)}
		}
		return nil
	case "!!merge":
		return &StrictYAMLError{Name: name, Detail: "YAML merge keys (<<) are forbidden"}
	default:
		return &StrictYAMLError{Name: name, Detail: fmt.Sprintf("unsupported YAML tag %q", tag)}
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

func parseStrictBool(raw string) (val, ok bool) {
	switch raw {
	case "true", "True", "TRUE":
		return true, true
	case "false", "False", "FALSE":
		return false, true
	default:
		return false, false
	}
}

func constructNode(node *yaml.Node, name string) (any, error) {
	if node == nil {
		var empty any
		return empty, nil
	}
	switch node.Kind {
	case yaml.MappingNode:
		out := make(map[string]any, len(node.Content)/2) //allow:dynamic-map deprecated v43 public SDK YAML decoder produces generic maps
		for i := 0; i+1 < len(node.Content); i += 2 {
			val, err := constructNode(node.Content[i+1], name)
			if err != nil {
				return nil, err
			}
			out[node.Content[i].Value] = val
		}
		return out, nil
	case yaml.SequenceNode:
		out := make([]any, 0, len(node.Content))
		for _, item := range node.Content {
			val, err := constructNode(item, name)
			if err != nil {
				return nil, err
			}
			out = append(out, val)
		}
		return out, nil
	case yaml.ScalarNode:
		return constructScalar(node, name)
	default:
		return nil, &StrictYAMLError{Name: name, Detail: "unsupported YAML node kind"}
	}
}

func constructScalar(node *yaml.Node, name string) (any, error) {
	tag := node.ShortTag()
	switch tag {
	case "!!null":
		var empty any
		return empty, nil
	case "!!str", "!!timestamp":
		return node.Value, nil
	case "!!bool":
		b, ok := parseStrictBool(node.Value)
		if !ok {
			return nil, &StrictYAMLError{Name: name, Detail: fmt.Sprintf("invalid YAML 1.2 boolean %q", node.Value)}
		}
		return b, nil
	case "!!int":
		var out any
		if err := node.Decode(&out); err != nil {
			return nil, &StrictYAMLError{Name: name, Detail: err.Error()}
		}
		return out, nil
	case "!!float":
		var f float64
		if err := node.Decode(&f); err != nil {
			return nil, &StrictYAMLError{Name: name, Detail: err.Error()}
		}
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return nil, &StrictYAMLError{Name: name, Detail: fmt.Sprintf("non-finite float %q is forbidden", node.Value)}
		}
		return f, nil
	default:
		return nil, &StrictYAMLError{Name: name, Detail: fmt.Sprintf("unsupported YAML tag %q", tag)}
	}
}
