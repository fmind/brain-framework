package eval

import (
	"encoding/json/v2"
	"fmt"
	"path/filepath"
	"strings"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/yaml12"
)

const (
	// DefaultFile is the default brain-relative path for retrieval evaluation cases.
	DefaultFile = "evals/cases.yaml"
	// DefaultWorkers bounds concurrent in-process evaluation workers.
	DefaultWorkers = 8
	// DefaultQueryLimit caps results inspected per eval query case when limit is omitted.
	DefaultQueryLimit = 100
	// DefaultMaxRank caps acceptable rank for lexical query cases asserting expect_refs.
	DefaultMaxRank = 10
)

// Options configures in-process bf eval execution.
type Options struct {
	File                 string
	AllowMissingMemories bool
	Workers              int
	Version              string
	BaselinePath         string
	UpdateBaseline       bool
}

// RankDrop reports a passing scored case whose expected ref ranked worse than baseline.
type RankDrop struct {
	Name     string `json:"name"`
	Ref      string `json:"ref"`
	Previous int    `json:"previous"`
	Current  int    `json:"current"`
}

// BaselineDiff summarizes comparison against an optional --baseline JSON file.
type BaselineDiff struct {
	Path        string     `json:"path"`
	Exists      bool       `json:"exists"`
	Updated     bool       `json:"updated,omitzero"`
	PreviousMRR float64    `json:"previous_mrr,omitzero"`
	MRRDelta    float64    `json:"mrr_delta,omitzero"`
	CommonCases int        `json:"common_cases,omitzero"`
	Regressions []string   `json:"regressions,omitempty"`
	NewFailures []string   `json:"new_failures,omitempty"`
	RankDrops   []RankDrop `json:"rank_drops,omitempty"`
	MRRDropped  bool       `json:"mrr_dropped,omitzero"`
}

// Case describes one deterministic retrieval assertion from evals/cases.yaml.
type Case struct {
	Name          string
	Engine        string // "query" or "read"
	Query         string
	Target        string
	Kind          string
	Scopes        []string
	Type          string
	Status        string
	Tag           string
	Since         string
	Until         string
	LinksTo       string
	LinksFrom     string
	Exclude       []string
	AllSources    bool
	AllStatuses   bool
	Limit         int
	View          string
	ExportView    string
	ExpectRefs    []string
	ExpectText    []string
	ExpectSources []string
	ForbidSources []string
	ExpectEngine  string
	ExpectKind    string
	ExpectAnchor  string
	ExpectError   string
	MinCount      *int
	MaxCount      *int
	MaxRank       *int
}

// CaseResult captures the scored outcome of a single Case.
type CaseResult struct {
	Name       string         `json:"name"`
	Engine     string         `json:"engine"`
	OK         bool           `json:"ok"`
	Scored     bool           `json:"scored,omitzero"`
	Skipped    bool           `json:"skipped,omitzero"`
	SkipReason string         `json:"skip_reason,omitempty"`
	Count      int            `json:"count,omitzero"`
	Rank       map[string]int `json:"rank,omitempty"`
	Reason     string         `json:"reason,omitempty"`
}

// Result is the top-level bf eval JSON envelope.
type Result struct {
	OK       bool          `json:"ok"`
	Brain    string        `json:"brain"`
	Root     string        `json:"root"`
	File     string        `json:"file"`
	Passed   int           `json:"passed"`
	Failed   int           `json:"failed"`
	Skipped  int           `json:"skipped"`
	Total    int           `json:"total"`
	MRR      float64       `json:"mrr"`
	Cases    []CaseResult  `json:"cases"`
	Baseline *BaselineDiff `json:"baseline,omitempty"`
}

type wireFile struct {
	Cases []wireCase `json:"cases"`
}

type wireCase struct {
	Name          string   `json:"name"`
	Engine        string   `json:"engine"`
	Query         string   `json:"query"`
	Target        string   `json:"target"`
	Kind          string   `json:"kind"`
	Scopes        []string `json:"scopes"`
	Type          string   `json:"type"`
	Status        string   `json:"status"`
	Tag           string   `json:"tag"`
	Since         string   `json:"since"`
	Until         string   `json:"until"`
	LinksTo       string   `json:"links_to"`
	LinksFrom     string   `json:"links_from"`
	Exclude       []string `json:"exclude"`
	AllSources    bool     `json:"all_sources"`
	AllStatuses   bool     `json:"all_statuses"`
	Limit         *int     `json:"limit"`
	View          string   `json:"view"`
	ExportView    string   `json:"export_view"`
	ExpectRefs    []string `json:"expect_refs"`
	ExpectText    []string `json:"expect_text"`
	ExpectSources []string `json:"expect_sources"`
	ForbidSources []string `json:"forbid_sources"`
	ExpectEngine  string   `json:"expect_engine"`
	ExpectKind    string   `json:"expect_kind"`
	ExpectAnchor  string   `json:"expect_anchor"`
	ExpectError   string   `json:"expect_error"`
	MinCount      *int     `json:"min_count"`
	MaxCount      *int     `json:"max_count"`
	MaxRank       *int     `json:"max_rank"`
}

// LoadCases reads and strictly validates evaluation cases from a confined brain-relative YAML 1.2 file.
func LoadCases(store *fsx.Store, relFile string) ([]Case, error) {
	if relFile == "" {
		relFile = DefaultFile
	}
	relFile = filepath.ToSlash(relFile)
	if err := fsx.ValidateRel(relFile); err != nil {
		return nil, model.NewUsageError(fmt.Sprintf("invalid eval file path %q: %v", relFile, err))
	}
	raw, err := fsx.ReadRegular(store.Root(), relFile, model.MaxSchema, false)
	if err != nil {
		return nil, model.NewUsageError(fmt.Sprintf("cannot read %s: %v", relFile, err))
	}
	top, err := yaml12.ParseObjectStrict(raw, relFile)
	if err != nil {
		return nil, model.NewUsageError(err.Error())
	}
	rawJSON, err := config.ValidateEvalDocBytes(top, relFile)
	if err != nil {
		return nil, err
	}
	var doc wireFile
	if err := json.Unmarshal(rawJSON, &doc); err != nil {
		return nil, model.NewUsageError(fmt.Sprintf("%s: %v", relFile, err))
	}
	out := make([]Case, 0, len(doc.Cases))
	seen := make(map[string]bool, len(doc.Cases))
	for i, wc := range doc.Cases {
		ec, err := convertWireCase(wc, relFile, i, seen)
		if err != nil {
			return nil, err
		}
		out = append(out, ec)
	}
	return out, nil
}

func convertWireCase(wc wireCase, label string, idx int, seen map[string]bool) (Case, error) {
	if strings.TrimSpace(wc.Name) == "" {
		return Case{}, model.NewUsageError(fmt.Sprintf("%s: cases[%d].name must be a non-empty string", label, idx))
	}
	if seen[wc.Name] {
		return Case{}, model.NewUsageError(fmt.Sprintf("%s: duplicate case name %q", label, wc.Name))
	}
	seen[wc.Name] = true
	if wc.Engine == "read" && strings.TrimSpace(wc.Target) == "" {
		return Case{}, model.NewUsageError(fmt.Sprintf("%s: case %q (read) requires non-empty target", label, wc.Name))
	}
	if wc.View != "" && wc.ExportView != "" {
		return Case{}, model.NewUsageError(fmt.Sprintf("%s: case %q cannot set both view and export_view", label, wc.Name))
	}
	limit := DefaultQueryLimit
	if wc.Limit != nil {
		limit = *wc.Limit
	}
	expectEngine := wc.ExpectEngine
	if wc.Engine == "query" && expectEngine == "" && wc.ExpectError == "" {
		expectEngine = "fts5"
	}
	return Case{
		Name:          wc.Name,
		Engine:        wc.Engine,
		Query:         wc.Query,
		Target:        wc.Target,
		Kind:          wc.Kind,
		Scopes:        wc.Scopes,
		Type:          wc.Type,
		Status:        wc.Status,
		Tag:           wc.Tag,
		Since:         wc.Since,
		Until:         wc.Until,
		LinksTo:       wc.LinksTo,
		LinksFrom:     wc.LinksFrom,
		Exclude:       wc.Exclude,
		AllSources:    wc.AllSources,
		AllStatuses:   wc.AllStatuses,
		Limit:         limit,
		View:          wc.View,
		ExportView:    wc.ExportView,
		ExpectRefs:    wc.ExpectRefs,
		ExpectText:    wc.ExpectText,
		ExpectSources: wc.ExpectSources,
		ForbidSources: wc.ForbidSources,
		ExpectEngine:  expectEngine,
		ExpectKind:    wc.ExpectKind,
		ExpectAnchor:  wc.ExpectAnchor,
		ExpectError:   wc.ExpectError,
		MinCount:      wc.MinCount,
		MaxCount:      wc.MaxCount,
		MaxRank:       wc.MaxRank,
	}, nil
}
