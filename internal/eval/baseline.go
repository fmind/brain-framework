package eval

import (
	"encoding/json/v2"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
)

type baselineTarget struct {
	root    *os.Root
	rel     string
	display string
	abs     string
}

func resolveBaselinePath(store *fsx.Store, raw string) (baselineTarget, error) {
	cleaned := strings.TrimSpace(raw)
	if cleaned == "" {
		return baselineTarget{}, model.NewUsageError("--baseline PATH must be non-empty")
	}
	if !strings.HasPrefix(cleaned, "/") && !strings.HasPrefix(cleaned, "~") {
		rel := filepath.ToSlash(cleaned)
		if err := fsx.ValidateRel(rel); err != nil {
			return baselineTarget{}, model.NewUsageError(fmt.Sprintf("invalid --baseline path %q: %v", raw, err))
		}
		return baselineTarget{
			root:    store.Root(),
			rel:     rel,
			display: rel,
			abs:     store.Abs(rel),
		}, nil
	}
	exp, err := config.ExpandHome(cleaned)
	if err != nil {
		return baselineTarget{}, err
	}
	for seg := range strings.SplitSeq(filepath.ToSlash(exp), "/") {
		if seg == ".." {
			return baselineTarget{}, model.NewUsageError("--baseline PATH must not contain '..' segments")
		}
	}
	abs, err := filepath.Abs(exp)
	if err != nil {
		return baselineTarget{}, err
	}
	abs = fsx.CanonicalizeOSPrefix(abs)
	if err := fsx.RejectSymlinkAncestors(abs); err != nil {
		return baselineTarget{}, model.NewUsageError(abs + ": " + err.Error())
	}
	return baselineTarget{
		display: abs,
		abs:     abs,
	}, nil
}

func loadBaseline(tgt baselineTarget) (*Result, error) {
	var raw []byte
	var err error
	if tgt.root != nil {
		raw, err = fsx.ReadRegular(tgt.root, tgt.rel, model.MaxSchema, false)
	} else {
		f, _, oerr := fsx.OpenRegularAbsNoFollow(tgt.abs, false)
		if oerr != nil {
			err = oerr
		} else {
			defer func() { _ = f.Close() }()
			raw, err = readBoundedFile(f, model.MaxSchema)
		}
	}
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, nil //nolint:nilnil // absent baseline returns nil pointer
		}
		return nil, model.NewUsageError(fmt.Sprintf("cannot read baseline %s: %v", tgt.display, err))
	}
	var prev Result
	if err := json.Unmarshal(raw, &prev); err != nil {
		return nil, model.NewUsageError(fmt.Sprintf("invalid baseline JSON %s: %v", tgt.display, err))
	}
	return &prev, nil
}

func readBoundedFile(f *os.File, limit int64) ([]byte, error) {
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, fmt.Errorf("file exceeds %d bytes", limit)
	}
	return data, nil
}

func saveBaseline(tgt baselineTarget, res Result) error {
	toSave := res
	toSave.Baseline = nil
	encoded, err := model.EncodeJSONPretty(toSave)
	if err != nil {
		return err
	}
	encoded = append(encoded, '\n')
	if tgt.root != nil {
		_, err = fsx.WriteAtomic(tgt.root, tgt.rel, encoded, fsx.FileModePrivate, true)
		return err
	}
	parent := filepath.Dir(tgt.abs)
	if err := fsx.OpenOrCreatePrivateDir(parent); err != nil {
		return err
	}
	parentRoot, err := os.OpenRoot(parent)
	if err != nil {
		return err
	}
	defer func() { _ = parentRoot.Close() }()
	_, err = fsx.WriteAtomic(parentRoot, filepath.Base(tgt.abs), encoded, fsx.FileModePrivate, true)
	return err
}

func compareBaseline(cur Result, prev *Result, displayPath string) *BaselineDiff {
	diff := &BaselineDiff{
		Path:   displayPath,
		Exists: prev != nil,
	}
	if prev == nil {
		for _, cc := range cur.Cases {
			if !cc.Skipped && !cc.OK {
				diff.NewFailures = append(diff.NewFailures, cc.Name)
			}
		}
		return diff
	}
	prevByName := make(map[string]CaseResult, len(prev.Cases))
	for _, pc := range prev.Cases {
		prevByName[pc.Name] = pc
	}
	curByName := make(map[string]CaseResult, len(cur.Cases))
	for _, cc := range cur.Cases {
		curByName[cc.Name] = cc
		if cc.Skipped {
			continue
		}
		pc, hadPrev := prevByName[cc.Name]
		if !cc.OK {
			if hadPrev && pc.OK && !pc.Skipped {
				diff.Regressions = append(diff.Regressions, cc.Name)
			} else {
				diff.NewFailures = append(diff.NewFailures, cc.Name)
			}
			continue
		}
		if hadPrev && pc.OK && !pc.Skipped && cc.Scored {
			diff.RankDrops = append(diff.RankDrops, caseRankDrops(cc, pc)...)
		}
	}
	prevMRR, curMRR, common, ok := compareBaselineMRR(cur, *prev, curByName, prevByName)
	if ok {
		diff.PreviousMRR = prevMRR
		diff.MRRDelta = math.Round((curMRR-prevMRR)*10000) / 10000
		diff.CommonCases = common
		diff.MRRDropped = curMRR < prevMRR
	}
	return diff
}

func caseRankDrops(cur, prev CaseResult) []RankDrop {
	refs := make([]string, 0, len(prev.Rank))
	for ref := range prev.Rank {
		refs = append(refs, ref)
	}
	slices.Sort(refs)
	var drops []RankDrop
	for _, ref := range refs {
		prevRank := prev.Rank[ref]
		curRank, ok := cur.Rank[ref]
		if ok && curRank > prevRank {
			drops = append(drops, RankDrop{
				Name:     cur.Name,
				Ref:      ref,
				Previous: prevRank,
				Current:  curRank,
			})
		}
	}
	return drops
}

func compareBaselineMRR(cur, prev Result, curByName, prevByName map[string]CaseResult) (prevMRR, curMRR float64, common int, ok bool) {
	curScored := scoredCaseSet(cur.Cases)
	prevScored := scoredCaseSet(prev.Cases)
	if len(prevScored) == 0 {
		return 0, 0, 0, false
	}
	if sameStringSet(curScored, prevScored) {
		return prev.MRR, cur.MRR, len(curScored), true
	}
	var commonNames []string
	for name := range curScored {
		if prevScored[name] {
			commonNames = append(commonNames, name)
		}
	}
	if len(commonNames) == 0 {
		return 0, 0, 0, false
	}
	var sumPrev, sumCur float64
	for _, name := range commonNames {
		sumPrev += reciprocalRank(prevByName[name])
		sumCur += reciprocalRank(curByName[name])
	}
	n := float64(len(commonNames))
	return math.Round((sumPrev/n)*10000) / 10000, math.Round((sumCur/n)*10000) / 10000, len(commonNames), true
}

func scoredCaseSet(cases []CaseResult) map[string]bool {
	out := make(map[string]bool)
	for _, c := range cases {
		if c.Scored && !c.Skipped {
			out[c.Name] = true
		}
	}
	return out
}

func sameStringSet(a, b map[string]bool) bool {
	if len(a) != len(b) {
		return false
	}
	for k := range a {
		if !b[k] {
			return false
		}
	}
	return true
}

func reciprocalRank(r CaseResult) float64 {
	if !r.OK || len(r.Rank) == 0 {
		return 0
	}
	maxPos := 0
	for _, pos := range r.Rank {
		if pos > maxPos {
			maxPos = pos
		}
	}
	if maxPos <= 0 {
		return 0
	}
	return 1.0 / float64(maxPos)
}
