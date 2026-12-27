package config

import (
	"math"
	"slices"
	"strings"
)

// MatchesWhere reports whether obj satisfies every dot-path predicate in where.
func MatchesWhere(obj map[string]any, where map[string]EventPredicate) bool { //allow:dynamic-map evaluates predicates over schema-less event payloads
	for path, pred := range where {
		val, found := WalkMapPath(obj, strings.Split(path, "."))
		if !EvalPredicate(pred, val, found) {
			return false
		}
	}
	return true
}

// WalkMapPath traverses nested map[string]any values by path segments.
func WalkMapPath(cur any, parts []string) (any, bool) {
	node := cur
	for _, seg := range parts {
		m, ok := node.(map[string]any) //allow:dynamic-map evaluates predicates over schema-less event payloads
		if !ok {
			return nil, false
		}
		next, exists := m[seg]
		if !exists {
			return nil, false
		}
		node = next
	}
	return node, true
}

// EvalPredicate evaluates one declarative dot-path predicate against (val, found).
func EvalPredicate(pred EventPredicate, val any, found bool) bool {
	switch pred.Kind {
	case "exists":
		return found == pred.Exists
	case "eq":
		return found && ScalarsEqual(val, pred.Value)
	case "in":
		if !found {
			return false
		}
		return slices.ContainsFunc(pred.InVals, func(cand any) bool {
			return ScalarsEqual(val, cand)
		})
	case "prefix":
		if !found {
			return false
		}
		s, ok := val.(string)
		return ok && strings.HasPrefix(s, pred.Prefix)
	default:
		return false
	}
}

// ScalarsEqual compares two JSON scalar values without losing 64-bit integer precision
// and without matching composite arrays or objects.
func ScalarsEqual(a, b any) bool {
	if a == nil || b == nil {
		return a == b
	}
	if ia, oka := asInt64(a); oka {
		if ib, okb := asInt64(b); okb {
			return ia == ib
		}
		if fb, okb := b.(float64); okb {
			return intFloatEqual(ia, fb)
		}
		return false
	}
	if fa, oka := a.(float64); oka {
		if ib, okb := asInt64(b); okb {
			return intFloatEqual(ib, fa)
		}
		if fb, okb := b.(float64); okb {
			return !math.IsNaN(fa) && !math.IsNaN(fb) && fa == fb
		}
		return false
	}
	switch va := a.(type) {
	case string:
		vb, ok := b.(string)
		return ok && va == vb
	case bool:
		vb, ok := b.(bool)
		return ok && va == vb
	default:
		return false
	}
}

func asInt64(v any) (int64, bool) {
	switch n := v.(type) {
	case int:
		return int64(n), true
	case int64:
		return n, true
	default:
		return 0, false
	}
}

func intFloatEqual(i int64, f float64) bool {
	if math.IsNaN(f) || math.IsInf(f, 0) || math.Trunc(f) != f {
		return false
	}
	if f < -0x1p63 || f >= 0x1p63 {
		return false
	}
	return int64(f) == i && float64(i) == f
}
