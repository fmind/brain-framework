//go:build unix

package fsx

import (
	"bytes"
	"encoding/json/v2"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"time"
)

const (
	tailInspectBytes = 64 << 10
)

// TailIssue describes corruption detected in the tail of a JSONL log file.
type TailIssue struct {
	HasNUL        bool
	MissingLF     bool
	CorruptLines  int
	HasCorruption bool
}

// JSONLLog manages a private append-only JSONL file (events.jsonl or logs/<loop>.jsonl)
// with tail healing, durable appends, size/line compaction, and bounded reverse reading.
type JSONLLog struct {
	Rel          string
	LockRel      string
	MaxLines     int
	MaxBytes     int64
	CompactBytes int64
	LockWait     time.Duration
}

// InspectTail checks the last 64 KiB of a confined JSONL file for NUL bytes,
// missing trailing newline, or unparseable JSON object lines.
func (l JSONLLog) InspectTail(root *os.Root) (TailIssue, error) {
	f, _, err := OpenRegularNoFollow(root, l.Rel, true)
	if err != nil {
		if IsNotExist(err) {
			return TailIssue{}, nil
		}
		return TailIssue{}, err
	}
	defer func() { _ = f.Close() }()
	return inspectTailFile(f)
}

// Append acquires LockRel (if non-empty and !locked), heals any corrupt tail,
// appends encoded JSON lines durably, and compacts only when thresholds are exceeded.
func (l JSONLLog) Append(root *os.Root, lines [][]byte, locked bool) error {
	if len(lines) == 0 {
		return nil
	}
	if !locked && l.LockRel != "" {
		wait := l.LockWait
		if wait <= 0 {
			wait = 10 * time.Second
		}
		lk, err := AcquireLock(root, l.LockRel, wait)
		if err != nil {
			return err
		}
		defer func() { _ = lk.Release() }()
	}

	dir := filepath.ToSlash(filepath.Dir(l.Rel))
	if dir != "." {
		if err := EnsureDir(root, dir, true); err != nil {
			return err
		}
	}

	issue, err := l.InspectTail(root)
	if err != nil {
		return err
	}
	if issue.HasCorruption {
		if err := l.healFile(root); err != nil {
			return err
		}
	}

	var buf bytes.Buffer
	for _, line := range lines {
		if len(line) == 0 {
			continue
		}
		buf.Write(line)
		if line[len(line)-1] != '\n' {
			buf.WriteByte('\n')
		}
	}
	if _, err := AppendRegular(root, l.Rel, buf.Bytes(), true); err != nil {
		return err
	}
	return l.MaybeCompact(root)
}

// MaybeCompact rewrites the log file keeping the newest valid lines only when
// the file size exceeds MaxBytes (avoiding full-file scans on every append).
func (l JSONLLog) MaybeCompact(root *os.Root) error {
	if l.MaxBytes <= 0 && l.MaxLines <= 0 {
		return nil
	}
	f, info, err := OpenRegularNoFollow(root, l.Rel, true)
	if err != nil {
		if IsNotExist(err) {
			return nil
		}
		return err
	}
	size := info.Size()
	if l.MaxBytes > 0 && size <= l.MaxBytes {
		return f.Close()
	}
	if l.MaxBytes <= 0 && size <= l.compactTarget() {
		return f.Close()
	}
	if size > l.maxCap() {
		err := l.compactTailFile(root, f)
		_ = f.Close()
		return err
	}
	var lines [][]byte
	scanErr := ScanJSONLLines(f, l.maxCap(), func(_ int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 || bytes.IndexByte(trimmed, 0) >= 0 {
			return nil
		}
		lines = append(lines, append(slices.Clone(trimmed), '\n'))
		return nil
	})
	closeErr := f.Close()
	if errors.Is(scanErr, ErrTooLarge) {
		return errors.Join(closeErr, l.compactTailFromPath(root))
	}
	if err := errors.Join(scanErr, closeErr); err != nil {
		return fmt.Errorf("compact %s: %w", l.Rel, err)
	}
	kept := trimLines(lines, l.MaxLines, l.compactTarget())
	var out bytes.Buffer
	for _, line := range kept {
		out.Write(line)
	}
	_, err = WriteAtomic(root, l.Rel, out.Bytes(), FileModePrivate, true)
	return err
}

func (l JSONLLog) healFile(root *os.Root) error {
	f, info, err := OpenRegularNoFollow(root, l.Rel, true)
	if err != nil {
		if IsNotExist(err) {
			return nil
		}
		return err
	}
	if info.Size() > l.maxCap() {
		terr := l.compactTailFile(root, f)
		_ = f.Close()
		return terr
	}
	var valid [][]byte
	scanErr := ScanJSONLLines(f, l.maxCap(), func(_ int64, line []byte) error {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 || bytes.IndexByte(trimmed, 0) >= 0 {
			return nil
		}
		var obj map[string]any //allow:dynamic-map generic JSONL line reader decodes arbitrary log objects
		if uerr := json.Unmarshal(trimmed, &obj); uerr != nil || obj == nil {
			return nil //nolint:nilerr // healing deliberately skips malformed JSONL lines
		}
		valid = append(valid, append(slices.Clone(trimmed), '\n'))
		return nil
	})
	closeErr := f.Close()
	if errors.Is(scanErr, ErrTooLarge) {
		return errors.Join(closeErr, l.compactTailFromPath(root))
	}
	if err := errors.Join(scanErr, closeErr); err != nil {
		return err
	}
	valid = trimLines(valid, l.MaxLines, l.compactTarget())
	var out bytes.Buffer
	for _, line := range valid {
		out.Write(line)
	}
	_, err = WriteAtomic(root, l.Rel, out.Bytes(), FileModePrivate, true)
	return err
}

func (l JSONLLog) compactTailFromPath(root *os.Root) error {
	f, _, err := OpenRegularNoFollow(root, l.Rel, true)
	if err != nil {
		return err
	}
	defer func() { _ = f.Close() }()
	return l.compactTailFile(root, f)
}

func (l JSONLLog) compactTailFile(root *os.Root, f *os.File) error {
	startOff, data, err := TailBytes(f, l.compactTarget())
	if err != nil {
		return err
	}
	if startOff > 0 {
		nl := bytes.IndexByte(data, '\n')
		if nl < 0 {
			return fmt.Errorf("compact %s: trailing line exceeds %d bytes", l.Rel, l.compactTarget())
		}
		data = data[nl+1:]
	}
	var valid [][]byte
	for raw := range bytes.SplitSeq(data, []byte{'\n'}) {
		trimmed := bytes.TrimSpace(raw)
		if len(trimmed) == 0 || bytes.IndexByte(trimmed, 0) >= 0 {
			continue
		}
		var obj map[string]any //allow:dynamic-map generic JSONL line reader decodes arbitrary log objects
		if json.Unmarshal(trimmed, &obj) != nil || obj == nil {
			continue
		}
		valid = append(valid, append(slices.Clone(trimmed), '\n'))
	}
	if len(valid) == 0 {
		return fmt.Errorf("compact %s: refusing to truncate log with zero valid tail records", l.Rel)
	}
	valid = trimLines(valid, l.MaxLines, l.compactTarget())
	var out bytes.Buffer
	for _, line := range valid {
		out.Write(line)
	}
	_, err = WriteAtomic(root, l.Rel, out.Bytes(), FileModePrivate, true)
	return err
}

func (l JSONLLog) maxCap() int64 {
	if l.MaxBytes > 0 {
		return l.MaxBytes * 2
	}
	return 32 << 20
}

func (l JSONLLog) compactTarget() int64 {
	if l.CompactBytes > 0 {
		return l.CompactBytes
	}
	if l.MaxBytes > 0 {
		return (l.MaxBytes * 3) / 4
	}
	return 0
}

func inspectTailFile(f *os.File) (TailIssue, error) {
	start, tail, err := TailBytes(f, tailInspectBytes)
	if err != nil || len(tail) == 0 {
		return TailIssue{}, err
	}
	issue := TailIssue{
		HasNUL:    bytes.IndexByte(tail, 0) >= 0,
		MissingLF: tail[len(tail)-1] != '\n',
	}
	scan := tail
	if start > 0 {
		_, after, ok := bytes.Cut(tail, []byte{'\n'})
		if !ok {
			issue.HasCorruption = issue.HasNUL || issue.MissingLF
			return issue, nil
		}
		scan = after
	}
	for raw := range bytes.SplitSeq(scan, []byte{'\n'}) {
		line := bytes.TrimSpace(raw)
		if len(line) == 0 {
			continue
		}
		var obj map[string]any //allow:dynamic-map generic JSONL line reader decodes arbitrary log objects
		if err := json.Unmarshal(line, &obj); err != nil || obj == nil {
			issue.CorruptLines++
		}
	}
	issue.HasCorruption = issue.HasNUL || issue.MissingLF || issue.CorruptLines > 0
	return issue, nil
}

func trimLines(lines [][]byte, maxLines int, maxBytes int64) [][]byte {
	start := 0
	if maxLines > 0 && len(lines) > maxLines {
		start = len(lines) - maxLines
	}
	if maxBytes <= 0 {
		return lines[start:]
	}
	var total int64
	cut := len(lines)
	for i := len(lines) - 1; i >= start; i-- {
		next := total + int64(len(lines[i]))
		if next > maxBytes && cut < len(lines) {
			break
		}
		total = next
		cut = i
	}
	return lines[cut:]
}
