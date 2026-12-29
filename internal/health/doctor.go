package health

import (
	"context"
	"fmt"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v45/internal/config"
	"github.com/fmind/brain-framework/v45/internal/eval"
	"github.com/fmind/brain-framework/v45/internal/fsx"
)

// DoctorOptions configures bf doctor.
type DoctorOptions struct {
	MinFailures          int
	FailureGrace         time.Duration
	Strict               bool
	Citations            bool
	MaxSectionLines      int
	MaxSectionBytes      int
	RunEval              bool
	EvalFile             string
	BaselinePath         string
	AllowMissingMemories bool
	Version              string
	Now                  time.Time
}

// DoctorFinding is one unified diagnostic emitted by bf doctor.
type DoctorFinding struct {
	Severity string `json:"severity"` // "error" or "warning"
	Category string `json:"category"` // "loop", "corpus", "index", "orphans", "check", "eval"
	Ref      string `json:"ref,omitempty"`
	Message  string `json:"message"`
	Hint     string `json:"hint,omitempty"`
}

// DoctorResult is the top-level bf doctor JSON envelope.
type DoctorResult struct {
	OK           bool            `json:"ok"`
	Brain        string          `json:"brain"`
	Root         string          `json:"root"`
	WatchRunning bool            `json:"watch_running,omitzero"`
	ErrorCount   int             `json:"error_count"`
	WarningCount int             `json:"warning_count"`
	Findings     []DoctorFinding `json:"findings"`
	Status       *StatusResult   `json:"status"`
	Check        *CheckResult    `json:"check"`
	Eval         *eval.Result    `json:"eval,omitempty"`
}

// Doctor runs unified read-only health auditing across status, check, orphans, and optional evals.
func Doctor(ctx context.Context, store *fsx.Store, cfg *config.Config, opts DoctorOptions) (DoctorResult, error) {
	st, err := Status(ctx, store, cfg, StatusOptions{
		Loops:        true,
		MinFailures:  opts.MinFailures,
		FailureGrace: opts.FailureGrace,
		Now:          opts.Now,
	})
	if err != nil {
		return DoctorResult{}, err
	}
	chk, err := Check(ctx, store, cfg, CheckOptions{
		Strict:          opts.Strict,
		Citations:       opts.Citations,
		MaxSectionLines: opts.MaxSectionLines,
		MaxSectionBytes: opts.MaxSectionBytes,
	})
	if err != nil {
		return DoctorResult{}, err
	}

	res := DoctorResult{
		Brain:        cfg.Name,
		Root:         store.RootPath(),
		WatchRunning: st.WatchRunning,
		Findings:     []DoctorFinding{},
		Status:       &st,
		Check:        &chk,
	}

	appendStatusFindings(&res, st)
	appendCheckFindings(&res, chk)

	if opts.RunEval || strings.TrimSpace(opts.BaselinePath) != "" {
		ev, err := eval.Run(ctx, store, cfg, eval.Options{
			File:                 opts.EvalFile,
			AllowMissingMemories: opts.AllowMissingMemories,
			BaselinePath:         opts.BaselinePath,
			Version:              opts.Version,
		})
		if err != nil {
			return DoctorResult{}, err
		}
		res.Eval = &ev
		appendEvalFindings(&res, ev)
	}

	for _, f := range res.Findings {
		if f.Severity == "error" {
			res.ErrorCount++
		} else {
			res.WarningCount++
		}
	}
	res.OK = res.ErrorCount == 0 && (!opts.Strict || res.WarningCount == 0)
	return res, nil
}

func appendStatusFindings(res *DoctorResult, st StatusResult) {
	for _, row := range st.Attention {
		msg := strings.Join(row.Reasons, ", ")
		if row.Error != "" {
			msg += ": " + row.Error
		}
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "error",
			Category: "loop",
			Ref:      row.Name,
			Message:  msg,
			Hint:     "Inspect bf logs " + row.Name + " --errors.",
		})
	}
	for _, prob := range st.Problems {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "error",
			Category: "loop",
			Message:  prob,
		})
	}
	if len(st.UnbuiltNotes) > 0 {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "warning",
			Category: "corpus",
			Message:  fmt.Sprintf("%d unbuilt note(s)", len(st.UnbuiltNotes)),
			Hint:     "Run bf build.",
		})
	}
	if st.IndexStale {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "warning",
			Category: "index",
			Message:  "SQLite search cache is stale or missing",
			Hint:     "Run bf build.",
		})
	}
	if st.IndexWarning != "" {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "warning",
			Category: "index",
			Message:  st.IndexWarning,
		})
	}
	if total := st.Orphans.Total(); total > 0 {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "warning",
			Category: "orphans",
			Message:  fmt.Sprintf("%d orphaned state/log/lock artifact(s)", total),
			Hint:     "Run bf state prune.",
		})
	}
}

func appendCheckFindings(res *DoctorResult, chk CheckResult) {
	for _, iss := range chk.Errors {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "error",
			Category: "check",
			Ref:      iss.Ref,
			Message:  iss.Message,
			Hint:     iss.Hint,
		})
	}
	for _, iss := range chk.Warnings {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "warning",
			Category: "check",
			Ref:      iss.Ref,
			Message:  iss.Message,
			Hint:     iss.Hint,
		})
	}
}

func appendEvalFindings(res *DoctorResult, ev eval.Result) {
	for _, c := range ev.Cases {
		if c.OK || c.Skipped {
			continue
		}
		msg := c.Reason
		if msg == "" {
			msg = "eval case failed"
		}
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "error",
			Category: "eval",
			Ref:      c.Name,
			Message:  msg,
		})
	}
	if ev.Baseline == nil {
		return
	}
	for _, reg := range ev.Baseline.Regressions {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "error",
			Category: "eval",
			Ref:      reg,
			Message:  "baseline regression",
		})
	}
	for _, nf := range ev.Baseline.NewFailures {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "error",
			Category: "eval",
			Ref:      nf,
			Message:  "new eval failure vs baseline",
		})
	}
	for _, drop := range ev.Baseline.RankDrops {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "error",
			Category: "eval",
			Ref:      drop.Name,
			Message:  fmt.Sprintf("rank drop on %s: %d -> %d", drop.Ref, drop.Previous, drop.Current),
		})
	}
	if ev.Baseline.MRRDropped {
		res.Findings = append(res.Findings, DoctorFinding{
			Severity: "error",
			Category: "eval",
			Message:  fmt.Sprintf("MRR dropped (delta %.4f)", ev.Baseline.MRRDelta),
		})
	}
}
