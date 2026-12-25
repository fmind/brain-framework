package render

import (
	"fmt"
	"io"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v41/internal/model"
	"github.com/fmind/brain-framework/v41/internal/retrieve"
	"github.com/fmind/brain-framework/v41/internal/runtime"
)

// FormatWatchSnapshot renders one headless watch snapshot line for text or jsonl output.
func FormatWatchSnapshot(w io.Writer, format string, snap runtime.WatchSnapshot) error {
	switch format {
	case "jsonl":
		raw, err := model.EncodeJSONLine(snap)
		if err != nil {
			return err
		}
		_, err = w.Write(raw)
		return err
	default:
		netLbl := "online"
		if !snap.Online {
			netLbl = "offline"
		}
		pools := make([]string, 0, len(snap.Pools))
		for _, p := range snap.Pools {
			pools = append(pools, fmt.Sprintf("%s=%d/%d", p.Name, p.Active, p.Limit))
		}
		notice := ""
		if snap.RecentNotice != "" {
			notice = " | " + SanitizeLine(snap.RecentNotice)
		}
		line := fmt.Sprintf("[%s] %s (%s) seq=%d pools=[%s]%s\n",
			snap.Time.UTC().Format(time.RFC3339),
			SanitizeLine(snap.Brain),
			netLbl,
			snap.EventsSeq,
			strings.Join(pools, " "),
			notice,
		)
		_, err := io.WriteString(w, line)
		return err
	}
}

// FormatWatchANSI renders a compact, read-only, failure-first live ANSI status view
// combining supervisor pool telemetry with read-only brain status.
func FormatWatchANSI(snap runtime.WatchSnapshot, st retrieve.StatusResult, p ColorProfile) string {
	var b strings.Builder
	netLbl := Colorize(p, "32", "online")
	if !snap.Online {
		netLbl = Colorize(p, "31", "offline")
	}
	pools := make([]string, 0, len(snap.Pools))
	for _, pool := range snap.Pools {
		pools = append(pools, fmt.Sprintf("%s=%d/%d", SanitizeLine(pool.Name), pool.Active, pool.Limit))
	}
	ts := snap.Time.UTC().Format("15:04:05Z")
	fmt.Fprintf(&b, "%s  %s [%s]  %s  events=%d",
		Colorize(p, "1;36", "bf watch"),
		SanitizeLine(snap.Brain),
		netLbl,
		ts,
		snap.EventsSeq,
	)
	if len(pools) > 0 {
		fmt.Fprintf(&b, "  pools=[%s]", strings.Join(pools, " "))
	}
	if snap.RecentNotice != "" {
		fmt.Fprintf(&b, "  | %s", SanitizeLine(snap.RecentNotice))
	}
	b.WriteByte('\n')
	if snap.ConfigErr != "" {
		fmt.Fprintf(&b, "  %s %s\n", Colorize(p, "31", "config_error:"), SanitizeLine(snap.ConfigErr))
	}
	b.WriteString(FormatStatus(st, p))
	return b.String()
}
