package runtime

import (
	"bytes"
	"io"
	"strings"

	"github.com/fmind/brain-framework/v45/internal/fsx"
	"github.com/fmind/brain-framework/v45/internal/model"
	"github.com/fmind/brain-framework/v45/internal/state"
)

const (
	stderrBatchLimit = 64
	pemTailOverlap   = 128
	minSecretMargin  = 512
)

type stderrDrainer struct {
	pem      *model.PemFilter
	red      *model.Redactor
	store    *fsx.Store
	loopName string
	runID    string
	secrets  []string
	tail     []byte
	lineBuf  []byte
	dropTail []byte
	batch    [][]byte
	dropping bool
}

func (d *stderrDrainer) appendTail(s string) {
	if s == "" {
		return
	}
	d.tail = append(d.tail, s...)
	d.tail = append(d.tail, '\n')
	if len(d.tail) > MaxStderrTailBytes {
		d.tail = append([]byte(nil), d.tail[len(d.tail)-MaxStderrTailBytes:]...)
	}
}

func (d *stderrDrainer) enqueueLine(raw []byte) {
	if len(bytes.TrimSpace(raw)) == 0 {
		return
	}
	cp := append([]byte(nil), raw...)
	d.batch = append(d.batch, cp)
	if len(d.batch) >= stderrBatchLimit {
		d.flushBatch()
	}
}

func (d *stderrDrainer) flushBatch() {
	if len(d.batch) == 0 {
		return
	}
	msg := state.AppendLoopStderrBatch(d.store, d.loopName, d.runID, d.batch, d.secrets)
	d.appendTail(d.red.Redact(msg))
	d.batch = d.batch[:0]
}

func (d *stderrDrainer) flushLine(raw []byte, truncated bool) {
	if len(bytes.TrimSpace(raw)) == 0 {
		return
	}
	txt := string(bytes.ToValidUTF8(raw, []byte("?")))
	// Run PEM state machine on the unredacted line before truncating the trailing secret margin,
	// so BEGIN headers inside the line cannot be masked or dropped before toggling inPEM.
	switch d.pem.FilterLine(txt, len(raw), truncated) {
	case model.PemDrop:
		return
	case model.PemRedact:
		d.enqueueLine([]byte("[REDACTED]"))
	default:
		if truncated {
			keep := max(d.red.MaxSecretLen(), minSecretMargin)
			txt = d.red.RedactTruncatedPrefix(txt, keep)
			raw = []byte(txt)
		}
		d.enqueueLine(raw)
	}
}

func (d *stderrDrainer) scanDroppedOverlap(frag []byte) {
	combined := make([]byte, 0, len(d.dropTail)+len(frag))
	combined = append(combined, d.dropTail...)
	combined = append(combined, frag...)
	if d.pem.ScanDropped(string(bytes.ToValidUTF8(combined, []byte("?")))) {
		d.enqueueLine([]byte("[REDACTED]"))
	}
	if len(combined) > pemTailOverlap {
		d.dropTail = append(d.dropTail[:0], combined[len(combined)-pemTailOverlap:]...)
	} else {
		d.dropTail = append(d.dropTail[:0], combined...)
	}
}

func (d *stderrDrainer) consumeFragment(frag []byte) {
	if d.dropping {
		d.scanDroppedOverlap(frag)
		return
	}
	if len(d.lineBuf)+len(frag) > MaxStderrLineBytes {
		rem := max(0, MaxStderrLineBytes-len(d.lineBuf))
		d.lineBuf = append(d.lineBuf, frag[:rem]...)
		d.flushLine(d.lineBuf, true)
		overlapStart := max(0, len(d.lineBuf)-pemTailOverlap)
		d.dropTail = append(d.dropTail[:0], d.lineBuf[overlapStart:]...)
		d.lineBuf = d.lineBuf[:0]
		d.dropping = true
		if rem < len(frag) {
			d.scanDroppedOverlap(frag[rem:])
		}
		return
	}
	d.lineBuf = append(d.lineBuf, frag...)
}

func (d *stderrDrainer) consumeChunk(chunk []byte) {
	for {
		before, after, hasNL := bytes.Cut(chunk, []byte{'\n'})
		if !hasNL {
			d.consumeFragment(before)
			return
		}
		d.consumeFragment(before)
		if !d.dropping {
			d.flushLine(d.lineBuf, false)
		}
		d.lineBuf = d.lineBuf[:0]
		d.dropTail = d.dropTail[:0]
		d.dropping = false
		chunk = after
	}
}

func drainStderr(r io.Reader, store *fsx.Store, loopName, runID string, secrets []string) string {
	d := &stderrDrainer{
		pem: model.NewPemFilter(), red: model.NewRedactor(secrets),
		store: store, loopName: loopName, runID: runID, secrets: secrets,
	}
	buf := make([]byte, 4096)
	for {
		n, err := r.Read(buf)
		if n > 0 {
			d.consumeChunk(buf[:n])
		}
		if err != nil {
			break
		}
	}
	if !d.dropping && len(d.lineBuf) > 0 {
		d.flushLine(d.lineBuf, false)
	}
	d.flushBatch()
	return strings.TrimSpace(string(d.tail))
}
