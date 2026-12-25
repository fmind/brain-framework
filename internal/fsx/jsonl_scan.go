//go:build unix

package fsx

import (
	"bufio"
	"bytes"
	"errors"
	"io"
	"os"
	"slices"
)

// PreadExact reads exactly length bytes starting at off from f.
func PreadExact(f *os.File, off, length int64) ([]byte, error) {
	if off < 0 || length < 0 {
		return nil, errors.New("negative offset or length")
	}
	buf := make([]byte, length)
	read := int64(0)
	for read < length {
		n, err := f.ReadAt(buf[read:], off+read)
		read += int64(n)
		if err != nil {
			if errors.Is(err, io.EOF) && read == length {
				break
			}
			return nil, err
		}
	}
	return buf, nil
}

// ScanJSONLLines streams a JSONL file line by line without holding the whole file
// in memory, invoking fn with exact byte offset and raw line bytes (including trailing '\n' if present).
func ScanJSONLLines(f *os.File, maxFile int64, fn func(off int64, line []byte) error) error {
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if maxFile > 0 && info.Size() > maxFile {
		return ErrTooLarge
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return err
	}
	var reader io.Reader = f
	if maxFile > 0 {
		reader = io.LimitReader(f, maxFile+1)
	}
	br := bufio.NewReaderSize(reader, 128<<10)
	var offset int64
	for {
		line, err := br.ReadBytes('\n')
		if len(line) > 0 {
			if maxFile > 0 && offset+int64(len(line)) > maxFile {
				return ErrTooLarge
			}
			if callErr := fn(offset, line); callErr != nil {
				return callErr
			}
			offset += int64(len(line))
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				return nil
			}
			return err
		}
	}
}

// TailBytes reads up to maxBytes from the end of f using ReadAt.
func TailBytes(f *os.File, maxBytes int64) (startOff int64, data []byte, err error) {
	info, err := f.Stat()
	if err != nil {
		return 0, nil, err
	}
	size := info.Size()
	if size == 0 || maxBytes <= 0 {
		return size, nil, nil
	}
	start := max(size-maxBytes, 0)
	buf, err := PreadExact(f, start, size-start)
	if err != nil {
		return 0, nil, err
	}
	return start, buf, nil
}

// EndsWithNewline checks whether a regular file is empty or ends with '\n'.
func EndsWithNewline(f *os.File) (bool, error) {
	info, err := f.Stat()
	if err != nil {
		return false, err
	}
	if info.Size() == 0 {
		return true, nil
	}
	var b [1]byte
	if _, err := f.ReadAt(b[:], info.Size()-1); err != nil {
		return false, err
	}
	return b[0] == '\n', nil
}

// ReadLinesReverse reads non-empty lines from the end of f (up to maxBytes total)
// returning them in reverse chronological order (newest first).
func ReadLinesReverse(f *os.File, maxBytes int64, limit int, keep func(line []byte) bool) ([][]byte, bool, error) {
	info, err := f.Stat()
	if err != nil {
		return nil, false, err
	}
	pos := info.Size()
	if pos == 0 {
		return nil, false, nil
	}
	var readTotal int64
	var carry []byte
	var out [][]byte
	for pos > 0 {
		step, hitLimit := nextReverseStep(pos, readTotal, maxBytes)
		if step <= 0 {
			return out, true, nil
		}
		chunk, err := PreadExact(f, pos-step, step)
		if err != nil {
			return nil, false, err
		}
		pos -= step
		readTotal += step
		if len(carry) > 0 {
			chunk = append(chunk, carry...)
		}
		var done bool
		out, carry, done = consumeReverseChunk(chunk, pos > 0, limit, keep, out)
		if done || hitLimit {
			return out, true, nil
		}
	}
	if line := bytes.TrimSpace(carry); len(line) > 0 && (limit <= 0 || len(out) < limit) && (keep == nil || keep(line)) {
		out = append(out, line)
	}
	return out, false, nil
}

func nextReverseStep(pos, readTotal, maxBytes int64) (step int64, hitLimit bool) {
	const chunkSize int64 = 64 << 10
	step = min(chunkSize, pos)
	if maxBytes > 0 && readTotal+step > maxBytes {
		return maxBytes - readTotal, true
	}
	return step, false
}

func consumeReverseChunk(chunk []byte, hasMore bool, limit int, keep func([]byte) bool, out [][]byte) ([][]byte, []byte, bool) {
	lines := bytes.Split(chunk, []byte{'\n'})
	var carry []byte
	if hasMore {
		carry = slices.Clone(lines[0])
		lines = lines[1:]
	}
	for _, raw := range slices.Backward(lines) {
		line := bytes.TrimSpace(raw)
		if len(line) == 0 {
			continue
		}
		if keep != nil && !keep(line) {
			continue
		}
		if limit > 0 && len(out) >= limit {
			return out, carry, true
		}
		out = append(out, slices.Clone(line))
	}
	return out, carry, false
}
