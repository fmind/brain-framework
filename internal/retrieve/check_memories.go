package retrieve

import (
	"bytes"
	"fmt"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"

	"github.com/google/jsonschema-go/jsonschema"

	"github.com/fmind/brain-framework/v43/internal/config"
	"github.com/fmind/brain-framework/v43/internal/fsx"
	"github.com/fmind/brain-framework/v43/internal/markdown"
	"github.com/fmind/brain-framework/v43/internal/model"
	"github.com/fmind/brain-framework/v43/internal/records"
)

type memCheckTask struct {
	src string
	rel string
}

type memCheckResult struct {
	count   int
	refSet  map[string]bool
	aliases map[string]bool
	issues  *issueCollector
}

func checkMemories(
	store *fsx.Store,
	cfg *config.Config,
	validators map[string]*jsonschema.Resolved,
	sourceRefs map[string]map[string]bool,
	forgottenMap map[string]map[string]bool,
	knownAliases map[string]bool,
	collectAliases bool,
	issues *issueCollector,
) int {
	coreSch, err := records.CompileCoreSchema()
	if err != nil {
		issues.err("schema", "record.schema.json", err.Error(), "")
		return 0
	}
	entries, err := readDirSafe(store, "memories")
	if err != nil {
		return 0
	}
	var tasks []memCheckTask
	for _, e := range entries {
		name := e.Name()
		rel := "memories/" + name
		if e.IsDir() {
			issues.err("memory", rel, rel+": memories/ holds flat <source>.jsonl files", "")
			continue
		}
		if src, isForg := strings.CutSuffix(name, ".forgotten"); isForg {
			checkForgottenFile(store, rel, src, forgottenMap, issues)
			continue
		}
		if !strings.HasSuffix(name, ".jsonl") {
			issues.err("memory", rel, rel+": memories/ holds flat <source>.jsonl files", "")
			continue
		}
		if rel == model.NotesFile {
			continue
		}
		src := strings.TrimSuffix(name, ".jsonl")
		if !model.NameRe.MatchString(src) || model.ReservedMemorySources[src] {
			issues.err("memory", rel, fmt.Sprintf("%s: invalid or reserved source %q", rel, src), "")
			continue
		}
		tasks = append(tasks, memCheckTask{src: src, rel: rel})
	}
	if len(tasks) == 0 {
		return 0
	}
	results := make([]memCheckResult, len(tasks))
	var scanned atomic.Int64
	workers := min(max(1, runtime.GOMAXPROCS(0)), 8, len(tasks))
	jobs := make(chan int, len(tasks))
	for i := range tasks {
		jobs <- i
	}
	close(jobs)
	var wg sync.WaitGroup
	for range workers {
		wg.Go(func() {
			for idx := range jobs {
				t := tasks[idx]
				localIssues := newIssueCollector()
				localRefs := make(map[string]map[string]bool, 1)
				localAliases := make(map[string]bool)
				effSchema := cfg.EffectiveSourceSchema(t.src)
				n := checkMemoryFile(store, t.src, t.rel, coreSch, validators[effSchema], localRefs, localAliases, collectAliases, &scanned, localIssues)
				results[idx] = memCheckResult{
					count:   n,
					refSet:  localRefs[t.src],
					aliases: localAliases,
					issues:  localIssues,
				}
			}
		})
	}
	wg.Wait()
	total := 0
	for i, r := range results {
		total += r.count
		if r.refSet != nil {
			sourceRefs[tasks[i].src] = r.refSet
		}
		for a := range r.aliases {
			knownAliases[a] = true
		}
		mergeIssues(issues, r.issues)
	}
	return total
}

func mergeIssues(dst, src *issueCollector) {
	if src == nil {
		return
	}
	for _, iss := range src.errors {
		dst.err(iss.Kind, iss.Ref, iss.Message, iss.Hint)
	}
	for _, iss := range src.warnings {
		dst.warn(iss.Kind, iss.Ref, iss.Message, iss.Hint)
	}
	for _, iss := range src.advisories {
		dst.advisory(iss.Kind, iss.Ref, iss.Message, iss.Hint)
	}
}

func checkForgottenFile(store *fsx.Store, rel, src string, forgottenMap map[string]map[string]bool, issues *issueCollector) {
	if !model.NameRe.MatchString(src) || model.ReservedMemorySources[src] {
		issues.err("memory", rel, fmt.Sprintf("%s: invalid or reserved source %q", rel, src), "")
		return
	}
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), rel, false)
	if err != nil {
		issues.err("memory", rel, rel+": "+err.Error(), "")
		return
	}
	_ = f.Close()
	warnModeInfo(info, rel, "0600", "memory", issues)
	ids, err := records.ForgottenIDs(store, src)
	if err != nil {
		issues.err("memory", rel, err.Error(), "")
		return
	}
	dst := map[string]bool{}
	for id := range ids {
		dst[src+":"+id] = true
	}
	forgottenMap[src] = dst
}

func checkMemoryFile(
	store *fsx.Store,
	src, rel string,
	coreSch, userSch *jsonschema.Resolved,
	sourceRefs map[string]map[string]bool,
	knownAliases map[string]bool,
	collectAliases bool,
	scanned *atomic.Int64,
	issues *issueCollector,
) int {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), rel, false)
	if err != nil {
		issues.err("memory", rel, rel+": "+err.Error(), "")
		return 0
	}
	defer func() { _ = f.Close() }()
	warnModeInfo(info, rel, "0600", "memory", issues)
	seenIDs := map[string]bool{}
	refSet := map[string]bool{}
	sourceRefs[src] = refSet
	lineNo := 0
	scanErr := fsx.ScanJSONLLines(f, model.MaxFile, func(_ int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 {
			return nil
		}
		lineNo++
		if scanned.Add(1) > model.MaxTotalFiles {
			return model.NewRuntimeError("too_many_records", "check exceeded 1,000,000 total records", nil)
		}
		validateMemoryRow(trimmed, src, rel, lineNo, coreSch, userSch, seenIDs, refSet, knownAliases, collectAliases, issues)
		return nil
	})
	if scanErr != nil {
		issues.err("memory", rel, scanErr.Error(), "")
	}
	if lineNo > model.ScaleWarnRecords || info.Size() > model.ScaleWarnBytes {
		mb := float64(info.Size()) / float64(1<<20)
		issues.advisory("scale", rel, fmt.Sprintf("%s: %d records (%.1f MiB) exceeds single-file sweet spot", rel, lineNo, mb), "Consider partitioning into smaller sources.")
	}
	return lineNo
}

func validateMemoryRow(
	trimmed []byte,
	src, rel string,
	lineNo int,
	coreSch, userSch *jsonschema.Resolved,
	seenIDs, refSet, knownAliases map[string]bool,
	collectAliases bool,
	issues *issueCollector,
) {
	label := fmt.Sprintf("%s:%d", rel, lineNo)
	rawMap, err := model.DecodeJSONObjectStrict(trimmed, label, true)
	if err != nil {
		issues.err("memory", label, err.Error(), "")
		return
	}
	if err := records.ValidatePrepared(coreSch, userSch, rawMap, label); err != nil {
		issues.err("memory", label, err.Error(), "")
	}
	rec := model.Record{
		ID:      model.StringField(rawMap, "id"),
		Ref:     model.StringField(rawMap, "ref"),
		Source:  model.StringField(rawMap, "source"),
		Kind:    model.StringField(rawMap, "kind"),
		Entity:  model.StringField(rawMap, "entity"),
		Aliases: model.StringSlice(rawMap, "aliases"),
	}
	if rawLinks, ok := rawMap["links"].([]any); ok {
		for _, item := range rawLinks {
			if lm, ok := item.(map[string]any); ok { //allow:dynamic-map inspects dynamic JSONL memory record link objects
				rec.Links = append(rec.Links, model.Link{
					To:   model.StringField(lm, "to"),
					Kind: model.StringField(lm, "kind"),
				})
			}
		}
	}
	if rec.ID != "" {
		refSet[src+":"+rec.ID] = true
		if seenIDs[rec.ID] {
			issues.err("memory", label, fmt.Sprintf("%s: duplicate record id %q in %s", label, rec.ID, src), "")
		}
		seenIDs[rec.ID] = true
	}
	checkMemoryRowIdentity(rec, src, label, issues)
	checkMemoryRowLinksAndAliases(rec, label, knownAliases, collectAliases, issues)
}

func checkMemoryRowIdentity(rec model.Record, src, label string, issues *issueCollector) {
	if rec.Source != src {
		issues.err("memory", label, fmt.Sprintf("%s: source must equal %q", label, src), "")
	}
	if rec.Kind != "memory" {
		issues.err("memory", label, label+": kind must equal \"memory\"", "")
	}
	if rec.ID != "" && rec.Ref != src+":"+rec.ID {
		issues.err("memory", label, fmt.Sprintf("%s: ref must equal %q", label, src+":"+rec.ID), "")
	}
}

func checkMemoryRowLinksAndAliases(rec model.Record, label string, knownAliases map[string]bool, collectAliases bool, issues *issueCollector) {
	for _, lk := range rec.Links {
		if prob := markdown.RecordLinkProblem(lk); prob != "" {
			issues.err("memory", label, label+": "+prob, "")
		}
	}
	if !collectAliases {
		return
	}
	for _, a := range rec.CombinedAliases() {
		knownAliases[a] = true
	}
}

func checkUnusedDeclarations(
	cfg *config.Config,
	validators map[string]*jsonschema.Resolved,
	sourceRefs, forgottenMap map[string]map[string]bool,
	issues *issueCollector,
) {
	used := map[string]bool{}
	for _, d := range model.DefaultNoteDirs {
		used[d] = true
	}
	for s, sch := range cfg.SrcSchemas {
		used[sch] = true
		used[s] = true
	}
	for s := range cfg.Sources {
		used[s] = true
	}
	for name, lp := range cfg.Loops {
		if lp.Ingest != nil {
			used[name] = true
		}
	}
	for s := range sourceRefs {
		used[s] = true
	}
	for s := range forgottenMap {
		used[s] = true
	}
	for stem := range validators {
		if !used[stem] {
			issues.warn("schema", "schemas/"+stem+".json", fmt.Sprintf("schemas/%s.json: unused schema", stem), "")
		}
	}
	for vName, vSpec := range cfg.Views {
		for _, s := range vSpec.Sources {
			if !used[s] {
				issues.warn("config", "bf.yaml", fmt.Sprintf("bf.yaml: views.%s.sources: unknown source %q", vName, s), "")
			}
		}
	}
}
