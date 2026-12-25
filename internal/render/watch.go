package render

import (
	"fmt"
	"io"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v41/internal/model"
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
