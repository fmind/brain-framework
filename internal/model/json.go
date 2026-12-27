package model

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"math"
	"strings"
	"time"
)

var durationMarshalers = json.MarshalToFunc(func(enc *jsontext.Encoder, d time.Duration) error {
	return enc.WriteToken(jsontext.String(d.String()))
})

// DigestHex returns the lowercase SHA-256 hex digest of data.
func DigestHex(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

// EncodeJSON encodes value as canonical deterministic UTF-8 JSON without trailing newline.
// HTML characters (<, >, &) are not escaped; U+2028 and U+2029 are escaped for JSONL safety.
func EncodeJSON(value any) ([]byte, error) {
	raw, err := json.Marshal(
		value,
		json.Deterministic(true),
		jsontext.EscapeForHTML(false),
		json.WithMarshalers(durationMarshalers),
	)
	if err != nil {
		return nil, NewRuntimeError("json_encode", "JSON values must be finite UTF-8 data", err)
	}
	return EscapeJSONControls(raw), nil
}

// EncodeJSONLine encodes value as canonical deterministic UTF-8 JSON with trailing '\n'.
func EncodeJSONLine(value any) ([]byte, error) {
	raw, err := EncodeJSON(value)
	if err != nil {
		return nil, err
	}
	return append(raw, '\n'), nil
}

// EncodeJSONPretty encodes value as deterministic indented JSON without trailing newline.
func EncodeJSONPretty(value any) ([]byte, error) {
	raw, err := json.Marshal(
		value,
		json.Deterministic(true),
		jsontext.EscapeForHTML(false),
		jsontext.WithIndent("  "),
		json.WithMarshalers(durationMarshalers),
	)
	if err != nil {
		return nil, NewRuntimeError("json_encode", "JSON values must be finite UTF-8 data", err)
	}
	return EscapeJSONControls(raw), nil
}

// DecodeJSONStrict decodes JSON data enforcing finite numbers, nesting depth <= MaxJSONDepth,
// and optional duplicate object key rejection.
func DecodeJSONStrict(data []byte, label string, checkDuplicates bool) (any, error) {
	dec := jsontext.NewDecoder(bytes.NewReader(data))
	val, err := decodeValue(dec, label, 0, checkDuplicates)
	if err != nil {
		return nil, err
	}
	if tok, err := dec.ReadToken(); err != io.EOF {
		if err != nil {
			return nil, NewRuntimeError("invalid_json", label+": invalid JSON", err)
		}
		return nil, NewRuntimeError("invalid_json", fmt.Sprintf("%s: unexpected trailing token %v", label, tok.Kind()), nil)
	}
	return val, nil
}

// DecodeJSONObjectStrict decodes a top-level JSON object strictly.
func DecodeJSONObjectStrict(data []byte, label string, checkDuplicates bool) (map[string]any, error) { //allow:dynamic-map strict JSON decoder returns generic JSON objects
	val, err := DecodeJSONStrict(data, label, checkDuplicates)
	if err != nil {
		return nil, err
	}
	obj, ok := val.(map[string]any) //allow:dynamic-map strict JSON decoder returns generic JSON objects
	if !ok {
		return nil, NewRuntimeError("invalid_json", label+": expected JSON object", nil)
	}
	return obj, nil
}

func decodeValue(dec *jsontext.Decoder, label string, depth int, checkDup bool) (any, error) {
	tok, err := dec.ReadToken()
	if err != nil {
		if errors.Is(err, io.EOF) {
			return nil, NewRuntimeError("invalid_json", label+": empty JSON", err)
		}
		return nil, NewRuntimeError("invalid_json", label+": invalid JSON", err)
	}
	switch tok.Kind() {
	case '{':
		return decodeObject(dec, label, depth, checkDup)
	case '[':
		return decodeArray(dec, label, depth, checkDup)
	case '"':
		return tok.String(), nil
	case 't':
		return true, nil
	case 'f':
		return false, nil
	case 'n':
		return nil, nil //nolint:nilnil // JSON null decodes to Go nil with nil error
	case '0':
		return decodeNumber(tok, label)
	default:
		return nil, NewRuntimeError("invalid_json", label+": invalid JSON", nil)
	}
}

func decodeObject(dec *jsontext.Decoder, label string, depth int, checkDup bool) (map[string]any, error) { //allow:dynamic-map strict JSON decoder returns generic JSON objects
	if depth >= MaxJSONDepth {
		return nil, NewRuntimeError("json_depth", fmt.Sprintf("%s: JSON nesting exceeds %d levels", label, MaxJSONDepth), nil)
	}
	out := make(map[string]any) //allow:dynamic-map strict JSON decoder returns generic JSON objects
	for dec.PeekKind() != '}' {
		keyTok, err := dec.ReadToken()
		if err != nil || keyTok.Kind() != '"' {
			return nil, NewRuntimeError("invalid_json", label+": invalid object key", err)
		}
		key := keyTok.String()
		if checkDup {
			if _, exists := out[key]; exists {
				return nil, NewRuntimeError("duplicate_key", label+" contains a duplicate key", nil)
			}
		}
		val, err := decodeValue(dec, label, depth+1, checkDup)
		if err != nil {
			return nil, err
		}
		out[key] = val
	}
	if _, err := dec.ReadToken(); err != nil {
		return nil, NewRuntimeError("invalid_json", label+": unclosed object", err)
	}
	return out, nil
}

func decodeArray(dec *jsontext.Decoder, label string, depth int, checkDup bool) ([]any, error) {
	if depth >= MaxJSONDepth {
		return nil, NewRuntimeError("json_depth", fmt.Sprintf("%s: JSON nesting exceeds %d levels", label, MaxJSONDepth), nil)
	}
	out := []any{}
	for dec.PeekKind() != ']' {
		val, err := decodeValue(dec, label, depth+1, checkDup)
		if err != nil {
			return nil, err
		}
		out = append(out, val)
	}
	if _, err := dec.ReadToken(); err != nil {
		return nil, NewRuntimeError("invalid_json", label+": unclosed array", err)
	}
	return out, nil
}

func decodeNumber(tok jsontext.Token, label string) (any, error) {
	if !strings.ContainsAny(tok.String(), ".eE") {
		n, err := tok.Int()
		if err == nil {
			return n, nil
		}
		f, ferr := tok.Float()
		if ferr != nil || math.IsNaN(f) || math.IsInf(f, 0) {
			return nil, NewRuntimeError("invalid_json", label+" numbers must be finite", err)
		}
		return f, nil
	}
	f, err := tok.Float()
	if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
		return nil, NewRuntimeError("invalid_json", label+" numbers must be finite", err)
	}
	return f, nil
}
