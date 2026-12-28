package records

import (
	"bytes"
	"encoding/json/v2"
	"fmt"

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/v44/internal/markdown"
	"github.com/fmind/brain-framework/v44/internal/model"
)

// ParsedBatch holds validated incoming records and optional incomplete metadata.
type ParsedBatch struct {
	Items      []map[string]any //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	Incomplete bool
	Missed     int
}

type preparedRecord struct {
	id          string
	ref         string
	encoded     []byte // includes trailing '\n'
	compareHash string // SHA-256 hex of canonical JSON without ingested_at
}

// ParseBatch parses JSON array, single compact/pretty JSON object or
// {"records": [...], "incomplete": ...} envelope, or JSONL (with optional incomplete
// trailer) up to model.MaxBatch bytes.
func ParseBatch(data []byte) (ParsedBatch, error) {
	if int64(len(data)) > model.MaxBatch {
		return ParsedBatch{}, model.NewRuntimeError("batch_too_large", "ingest payload exceeds 16 MiB limit", nil)
	}
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 {
		return ParsedBatch{}, nil
	}
	if trimmed[0] == '[' {
		val, err := model.DecodeJSONStrict(trimmed, "ingest", true)
		if err != nil {
			return ParsedBatch{}, err
		}
		arr, ok := val.([]any)
		if !ok {
			return ParsedBatch{}, model.NewRuntimeError("invalid_batch", "expected JSON array of records", nil)
		}
		return batchFromSlice(arr, false, 0)
	}
	if trimmed[0] == '{' {
		return parseObjectOrJSONL(trimmed)
	}
	return parseJSONLBatch(trimmed)
}

func parseObjectOrJSONL(trimmed []byte) (ParsedBatch, error) {
	b, ok, singleErr := parseSingleObjectOrEnvelope(trimmed)
	if ok && singleErr == nil {
		return b, nil
	}
	if !bytes.Contains(trimmed, []byte{'\n'}) {
		return ParsedBatch{}, singleErr
	}
	b2, jerr := parseJSONLBatch(trimmed)
	if jerr == nil {
		return b2, nil
	}
	return ParsedBatch{}, jerr
}

func parseSingleObjectOrEnvelope(trimmed []byte) (ParsedBatch, bool, error) {
	obj, err := model.DecodeJSONObjectStrict(trimmed, "ingest", true)
	if err != nil {
		return ParsedBatch{}, false, err
	}
	if recRaw, hasRec := obj["records"]; hasRec {
		arr, ok := recRaw.([]any)
		if !ok {
			return ParsedBatch{}, true, model.NewRuntimeError("invalid_batch", "records field must be a JSON array", nil)
		}
		inc, missed, err := parseIncompleteField(obj["incomplete"], hasKey(obj, "incomplete"))
		if err != nil {
			return ParsedBatch{}, true, err
		}
		b, err := batchFromSlice(arr, inc, missed)
		return b, true, err
	}
	if _, hasInc := obj["incomplete"]; hasInc && len(obj) == 1 {
		inc, missed, err := parseIncompleteField(obj["incomplete"], true)
		if err != nil {
			return ParsedBatch{}, true, err
		}
		return ParsedBatch{Incomplete: inc, Missed: missed}, true, nil
	}
	return ParsedBatch{Items: []map[string]any{obj}}, true, nil //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
}

func hasKey(m map[string]any, k string) bool { //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	_, ok := m[k]
	return ok
}

func parseJSONLBatch(trimmed []byte) (ParsedBatch, error) {
	var out ParsedBatch
	lineNo := 0
	for rawLine := range bytes.SplitSeq(trimmed, []byte{'\n'}) {
		lineNo++
		line := bytes.TrimSpace(rawLine)
		if len(line) == 0 {
			continue
		}
		obj, err := model.DecodeJSONObjectStrict(line, fmt.Sprintf("ingest:%d", lineNo), true)
		if err != nil {
			return ParsedBatch{}, err
		}
		if _, hasInc := obj["incomplete"]; hasInc && len(obj) == 1 {
			inc, missed, err := parseIncompleteField(obj["incomplete"], true)
			if err != nil {
				return ParsedBatch{}, err
			}
			out.Incomplete = out.Incomplete || inc
			out.Missed += missed
			continue
		}
		out.Items = append(out.Items, obj)
	}
	return out, nil
}

func batchFromSlice(arr []any, inc bool, missed int) (ParsedBatch, error) {
	items := make([]map[string]any, 0, len(arr)) //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	for i, elem := range arr {
		m, ok := elem.(map[string]any) //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
		if !ok {
			return ParsedBatch{}, model.NewRuntimeError("invalid_batch", fmt.Sprintf("record[%d] must be a JSON object", i), nil)
		}
		items = append(items, m)
	}
	return ParsedBatch{Items: items, Incomplete: inc, Missed: missed}, nil
}

func parseIncompleteField(raw any, present bool) (bool, int, error) {
	if !present {
		return false, 0, nil
	}
	if raw == nil {
		return false, 0, model.NewRuntimeError("invalid_incomplete", "incomplete must be true, false, or {missed: N} (null forbidden)", nil)
	}
	switch v := raw.(type) {
	case bool:
		return v, 0, nil
	case map[string]any: //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
		mVal, ok := v["missed"]
		if !ok {
			return true, 0, nil
		}
		n, ok := mVal.(int64)
		if !ok || n < 0 {
			return false, 0, model.NewRuntimeError("invalid_incomplete", "incomplete.missed must be a non-negative integer", nil)
		}
		return true, int(n), nil
	default:
		return false, 0, model.NewRuntimeError("invalid_incomplete", "incomplete must be a boolean or object", nil)
	}
}

func parseAndPrepareInput(raw []byte, source, nowISO string, siblingRoots map[string]string, coreSch, domainSch *jsonschema.Resolved) (map[string]preparedRecord, ParsedBatch, error) {
	batch, err := ParseBatch(raw)
	if err != nil {
		return nil, ParsedBatch{}, err
	}
	incoming, err := prepareBatch(batch.Items, source, nowISO, siblingRoots, coreSch, domainSch)
	if err != nil {
		return nil, ParsedBatch{}, err
	}
	batch.Items = nil
	return incoming, batch, nil
}

func prepareBatch(items []map[string]any, source, nowISO string, siblingRoots map[string]string, coreSch, domainSch *jsonschema.Resolved) (map[string]preparedRecord, error) { //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	out := make(map[string]preparedRecord, len(items))
	for i, raw := range items {
		items[i] = nil
		pr, err := prepareOneRecord(raw, source, nowISO, i+1, siblingRoots, coreSch, domainSch)
		if err != nil {
			return nil, err
		}
		if _, dup := out[pr.id]; dup {
			return nil, model.NewRuntimeError("duplicate_id", fmt.Sprintf("duplicate record id %q in %s batch", pr.id, source), nil)
		}
		out[pr.id] = pr
	}
	return out, nil
}

func prepareOneRecord(raw map[string]any, source, nowISO string, lineNo int, siblingRoots map[string]string, coreSch, domainSch *jsonschema.Resolved) (preparedRecord, error) { //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	sanitized, err := model.SanitizeRecordStrings(raw, fmt.Sprintf("%s:%d", source, lineNo))
	if err != nil {
		return preparedRecord{}, err
	}
	rec, ok := sanitized.(map[string]any) //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	if !ok {
		return preparedRecord{}, model.NewRuntimeError("invalid_record", "record must be an object", nil)
	}
	id := model.StringField(rec, "id")
	if !markdown.IsValidRecordID(id) {
		return preparedRecord{}, model.NewRuntimeError("invalid_id", fmt.Sprintf("%s:%d: invalid or missing record id %q", source, lineNo, id), nil)
	}
	if textVal := model.StringField(rec, "text"); len(textVal) > model.MaxNote {
		return preparedRecord{}, model.NewRuntimeError("text_too_large", fmt.Sprintf("%s:%s text exceeds 4 MiB", source, id), nil)
	}
	rec["id"] = id
	rec["source"] = source
	rec["kind"] = "memory"
	rec["ref"] = source + ":" + id
	rec["ingested_at"] = nowISO
	if err := normalizeMemoryFields(rec, source+":"+id, siblingRoots); err != nil {
		return preparedRecord{}, err
	}
	encoded, err := model.EncodeJSONLine(rec)
	if err != nil {
		return preparedRecord{}, err
	}
	var inst any
	if err := json.Unmarshal(bytes.TrimSpace(encoded), &inst); err != nil {
		return preparedRecord{}, model.NewRuntimeError("schema_error", source+":"+id+": "+err.Error(), err)
	}
	if err := ValidatePrepared(coreSch, domainSch, inst, source+":"+id); err != nil {
		return preparedRecord{}, err
	}
	cmpHash, err := compareHash(rec)
	if err != nil {
		return preparedRecord{}, err
	}
	return preparedRecord{
		id:          id,
		ref:         source + ":" + id,
		encoded:     encoded,
		compareHash: cmpHash,
	}, nil
}

func normalizeOptionalStringField(rec map[string]any, key, label string, normalize func(string, string) (string, error)) error { //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	raw, exists := rec[key]
	if !exists {
		return nil
	}
	s, ok := raw.(string)
	if !ok {
		return nil // leave non-strings intact so JSON Schema fails closed
	}
	if s == "" {
		delete(rec, key)
		return nil
	}
	norm, err := normalize(s, label+"."+key)
	if err != nil {
		return err
	}
	rec[key] = norm
	return nil
}

func normalizeMemoryFields(rec map[string]any, label string, siblingRoots map[string]string) error { //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	if rawText, exists := rec["text"]; exists && rawText == nil {
		rec["text"] = ""
	}
	if rawLinks, exists := rec["links"]; exists && rawLinks == nil {
		delete(rec, "links")
	}
	for _, k := range []string{"created", "updated"} {
		if err := normalizeOptionalStringField(rec, k, label, model.NormalizeISODateOrTime); err != nil {
			return err
		}
	}
	if err := normalizeOptionalStringField(rec, "url", label, markdown.ValidateURL); err != nil {
		return err
	}
	if rawSA, exists := rec["stale_after"]; exists && (rawSA == nil || rawSA == "") {
		delete(rec, "stale_after")
	} else if err := normalizeOptionalStringField(rec, "stale_after", label, model.ValidateStaleAfter); err != nil {
		return err
	}
	if rawTags, ok := rec["tags"]; ok {
		tags, err := markdown.NormalizeTags(rawTags)
		if err != nil {
			return err
		}
		if len(tags) > 0 {
			rec["tags"] = tags
		} else {
			delete(rec, "tags")
		}
	}
	return normalizeMemoryLinks(rec, label, siblingRoots)
}

func normalizeMemoryLinks(rec map[string]any, label string, siblingRoots map[string]string) error { //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	rawLinks, ok := rec["links"].([]any)
	if !ok {
		return nil
	}
	opts := markdown.ParseLinkOptions{
		RelativeBase:           false,
		AllowRootSlash:         true,
		AllowBrainRootUnprefix: true,
		SiblingRoots:           siblingRoots,
	}
	out := make([]any, 0, len(rawLinks))
	for _, item := range rawLinks {
		switch tv := item.(type) {
		case string:
			pl, err := markdown.ParseLink(tv, opts)
			if err != nil {
				return model.NewRuntimeError("invalid_link", label+": "+err.Error(), err)
			}
			to := pl.To
			if pl.Kind == "brain" && pl.Host != "" {
				to = pl.Host + "/" + pl.To
			}
			lm := map[string]any{"to": to, "kind": pl.Kind} //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
			if pl.Anchor != "" {
				lm["anchor"] = pl.Anchor
			}
			out = append(out, lm)
		case map[string]any: //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
			norm, err := normalizeObjectLink(tv, label, opts)
			if err != nil {
				return err
			}
			out = append(out, norm)
		default:
			return model.NewRuntimeError("invalid_link", label+": link must be string or object", nil)
		}
	}
	rec["links"] = out
	return nil
}

// normalizeObjectLink auto-infers link kind when omitted and moves top-level rel into meta.rel.
func normalizeObjectLink(tv map[string]any, label string, opts markdown.ParseLinkOptions) (map[string]any, error) { //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	toVal := model.StringField(tv, "to")
	if toVal == "" {
		return nil, model.NewRuntimeError("invalid_link", label+": link missing 'to'", nil)
	}
	kindVal := model.StringField(tv, "kind")
	if kindVal == "url" {
		cleaned, err := markdown.ValidateURL(toVal, label+".link")
		if err != nil {
			return nil, model.NewRuntimeError("invalid_link", label+": "+err.Error(), err)
		}
		tv["to"] = cleaned
	} else if err := normalizeParsedObjectLink(tv, toVal, kindVal, label, opts); err != nil {
		return nil, err
	}
	if err := hoistLinkRel(tv, label); err != nil {
		return nil, err
	}
	if prob := markdown.RecordLinkProblem(model.Link{To: model.StringField(tv, "to"), Kind: model.StringField(tv, "kind")}); prob != "" {
		return nil, model.NewRuntimeError("invalid_link", label+": "+prob, nil)
	}
	return tv, nil
}

func normalizeParsedObjectLink(tv map[string]any, toVal, kindVal, label string, opts markdown.ParseLinkOptions) error { //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	pl, err := markdown.ParseLink(toVal, opts)
	if err != nil {
		return model.NewRuntimeError("invalid_link", label+": "+err.Error(), err)
	}
	if kindVal == "" {
		tv["kind"] = pl.Kind
	} else if kindVal != pl.Kind {
		return model.NewRuntimeError("invalid_link", fmt.Sprintf("%s: link kind %q does not match target %q (%s)", label, kindVal, toVal, pl.Kind), nil)
	}
	to := pl.To
	if pl.Kind == "brain" && pl.Host != "" {
		to = pl.Host + "/" + pl.To
	}
	tv["to"] = to
	if pl.Anchor != "" && model.StringField(tv, "anchor") == "" {
		tv["anchor"] = pl.Anchor
	}
	return nil
}

func hoistLinkRel(tv map[string]any, label string) error { //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	rel := model.StringField(tv, "rel")
	if rel == "" {
		return nil
	}
	meta, _ := tv["meta"].(map[string]any) //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	if meta == nil {
		meta = map[string]any{} //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	}
	if existing := model.StringField(meta, "rel"); existing != "" && existing != rel {
		return model.NewRuntimeError("invalid_link", label+": conflicting rel and meta.rel", nil)
	}
	meta["rel"] = rel
	tv["meta"] = meta
	delete(tv, "rel")
	return nil
}

func compareHash(rec map[string]any) (string, error) { //allow:dynamic-map parses and normalizes arbitrary schema-less JSONL records
	saved, had := rec["ingested_at"]
	if had {
		delete(rec, "ingested_at")
		defer func() { rec["ingested_at"] = saved }()
	}
	b, err := model.EncodeJSON(rec)
	if err != nil {
		return "", err
	}
	return model.DigestHex(b), nil
}
