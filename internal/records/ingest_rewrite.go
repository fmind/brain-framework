package records

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"fmt"
	"io"
	"os"
	"slices"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/index"
	"github.com/fmind/brain-framework/v41/internal/model"
)

type rewriteStats struct {
	added       int
	updated     int
	unchanged   int
	removed     int
	forgotten   int
	total       int
	existingUnf int
	addedRefs   []string
	updatedRefs []string
	deletedRefs []string
	upserted    []index.IndexedEntry
	shifted     []index.OffsetShift
	seenIDs     map[string]bool
	forgSeen    map[string]bool
	updatedOffs map[int64]bool
	useDelta    bool
	preStat     index.SourceStat
}

func streamingRewrite(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	opts IngestOptions,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	batch ParsedBatch,
) (IngestResult, error) {
	rel := "memories/" + opts.Source + ".jsonl"
	snapComplete := opts.Mode == "snapshot" && !batch.Incomplete
	ftsIdx := !cfg.SearchExcl[opts.Source]

	st := &rewriteStats{
		seenIDs:     make(map[string]bool, len(incoming)),
		forgSeen:    map[string]bool{},
		updatedOffs: map[int64]bool{},
	}
	inFile, err := scanExistingPass(store, rel, ftsIdx, opts.Source, incoming, forgotten, snapComplete, st)
	if err != nil {
		return IngestResult{}, err
	}
	if inFile != nil {
		defer func() { _ = inFile.Close() }()
	}
	if err := checkRemovalGuard(opts, snapComplete, st); err != nil {
		return IngestResult{}, err
	}
	newKeys := sortedNewKeys(incoming, forgotten, st.seenIDs)
	st.added = len(newKeys)
	st.total += len(newKeys)
	for _, k := range newKeys {
		pr := incoming[k]
		if len(st.addedRefs) < maxChangedRefsEmit {
			st.addedRefs = append(st.addedRefs, pr.ref)
		}
	}
	for k := range incoming {
		if forgotten[k] && !st.forgSeen[k] {
			st.forgSeen[k] = true
			st.forgotten++
		}
	}
	res := IngestResult{
		OK:          true,
		Brain:       cfg.Name,
		Root:        store.RootPath(),
		Source:      opts.Source,
		Mode:        opts.Mode,
		Added:       st.added,
		Updated:     st.updated,
		Unchanged:   st.unchanged,
		Removed:     st.removed,
		Forgotten:   st.forgotten,
		Total:       st.total,
		Incomplete:  batch.Incomplete,
		Missed:      batch.Missed,
		DryRun:      opts.DryRun,
		AddedRefs:   st.addedRefs,
		UpdatedRefs: st.updatedRefs,
	}
	if opts.DryRun || (st.added == 0 && st.updated == 0 && st.removed == 0 && st.forgotten == 0) {
		return res, nil
	}
	if st.total == 0 && snapComplete {
		if err := fsx.DeleteRegular(store.Root(), rel); err != nil && !fsx.IsNotExist(err) {
			return IngestResult{}, err
		}
		if err := index.SyncAll(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, nil, false); err != nil {
			res.IndexWarning = err.Error()
		}
		return res, nil
	}
	idxWarn, err := writeRewritePass(ctx, store, cfg, opts, rel, inFile, ftsIdx, incoming, forgotten, newKeys, snapComplete, st)
	if err != nil {
		return IngestResult{}, err
	}
	res.IndexWarning = idxWarn
	return res, nil
}

func scanExistingPass(
	store *fsx.Store,
	rel string,
	ftsIdx bool,
	source string,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	snapComplete bool,
	st *rewriteStats,
) (*os.File, error) {
	f, info, err := fsx.OpenRegularNoFollow(store.Root(), rel, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return nil, nil //nolint:nilnil // absent source JSONL returns nil file handle
		}
		return nil, err
	}
	mt, sz, ino := fsx.FileStat(info)
	st.useDelta = true
	st.preStat = index.SourceStat{Source: source, Rel: rel, MtimeNs: mt, SizeBytes: sz, Ino: ino, FTSIndexed: ftsIdx}

	if err := fsx.ScanJSONLLines(f, model.MaxFile, func(oldOff int64, line []byte) error {
		return scanExistingLine(oldOff, line, rel, incoming, forgotten, snapComplete, st)
	}); err != nil {
		_ = f.Close()
		return nil, err
	}
	return f, nil
}

func scanExistingLine(
	oldOff int64,
	line []byte,
	rel string,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	snapComplete bool,
	st *rewriteStats,
) error {
	trimmed := bytes.TrimSpace(line)
	if len(trimmed) == 0 {
		return nil
	}
	var hdr recordHeader
	if err := json.Unmarshal(trimmed, &hdr); err != nil {
		return model.NewRuntimeError("corrupt_jsonl", rel+": "+err.Error(), err)
	}
	if forgotten[hdr.ID] {
		if !st.forgSeen[hdr.ID] {
			st.forgSeen[hdr.ID] = true
			st.forgotten++
		}
		recordDeltaDelete(st, hdr.Ref)
		return nil
	}
	st.existingUnf++
	st.seenIDs[hdr.ID] = true
	if pr, inBatch := incoming[hdr.ID]; inBatch {
		return tallyIncomingMatch(oldOff, trimmed, rel, pr, st)
	}
	if snapComplete {
		st.removed++
		recordDeltaDelete(st, hdr.Ref)
		return nil
	}
	st.unchanged++
	st.total++
	return nil
}

func tallyIncomingMatch(oldOff int64, trimmed []byte, rel string, pr preparedRecord, st *rewriteStats) error {
	obj, err := model.DecodeJSONObjectStrict(trimmed, rel, false)
	if err != nil {
		return err
	}
	oldHash, _ := compareHash(obj)
	if oldHash == pr.compareHash {
		st.unchanged++
	} else {
		st.updated++
		st.updatedOffs[oldOff] = true
		if len(st.updatedRefs) < maxChangedRefsEmit {
			st.updatedRefs = append(st.updatedRefs, pr.ref)
		}
	}
	st.total++
	return nil
}

func checkRemovalGuard(opts IngestOptions, snapComplete bool, st *rewriteStats) error {
	if !snapComplete || opts.AllowRemoval || st.existingUnf == 0 || st.removed == 0 {
		return nil
	}
	surviving := st.existingUnf - st.removed
	if surviving == 0 || (st.existingUnf >= 10 && st.removed*2 > st.existingUnf) {
		return model.NewRuntimeError(
			"removal_guard",
			fmt.Sprintf("snapshot for %s would remove %d of %d existing records; pass --allow-removal to confirm", opts.Source, st.removed, st.existingUnf),
			nil,
		)
	}
	return nil
}

func writeRewritePass(
	ctx context.Context,
	store *fsx.Store,
	cfg *config.Config,
	opts IngestOptions,
	rel string,
	inFile *os.File,
	ftsIdx bool,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	newKeys []string,
	snapComplete bool,
	st *rewriteStats,
) (string, error) {
	if inFile != nil {
		if _, err := inFile.Seek(0, io.SeekStart); err != nil {
			return "", err
		}
	}
	var outOff int64
	_, err := fsx.WriteAtomicStream(store.Root(), rel, fsx.FileModePrivate, true, true, func(w io.Writer) error {
		if inFile != nil {
			if err := streamUpdatedLines(inFile, rel, incoming, forgotten, snapComplete, w, &outOff, st); err != nil {
				return err
			}
		}
		for _, k := range newKeys {
			pr := incoming[k]
			if outOff+int64(len(pr.encoded)) > model.MaxFile {
				return fmt.Errorf("%w: %s exceeds %d bytes", fsx.ErrTooLarge, rel, model.MaxFile)
			}
			if _, err := w.Write(pr.encoded); err != nil {
				return err
			}
			recordDeltaUpsert(st, pr.encoded, outOff)
			outOff += int64(len(pr.encoded))
		}
		if outOff > model.MaxFile {
			return fmt.Errorf("%w: %s exceeds %d bytes", fsx.ErrTooLarge, rel, model.MaxFile)
		}
		return nil
	})
	if err != nil {
		return "", err
	}
	return syncAfterRewrite(ctx, store, cfg, opts, rel, ftsIdx, st), nil
}

func streamUpdatedLines(
	inFile *os.File,
	rel string,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	snapComplete bool,
	w io.Writer,
	outOff *int64,
	st *rewriteStats,
) error {
	return fsx.ScanJSONLLines(inFile, model.MaxFile, func(oldOff int64, line []byte) error {
		return streamOneUpdatedLine(oldOff, line, rel, incoming, forgotten, snapComplete, w, outOff, st)
	})
}

func streamOneUpdatedLine(
	oldOff int64,
	line []byte,
	rel string,
	incoming map[string]preparedRecord,
	forgotten map[string]bool,
	snapComplete bool,
	w io.Writer,
	outOff *int64,
	st *rewriteStats,
) error {
	trimmed := bytes.TrimSpace(line)
	if len(trimmed) == 0 {
		return nil
	}
	var hdr recordHeader
	if err := json.Unmarshal(trimmed, &hdr); err != nil {
		return model.NewRuntimeError("corrupt_jsonl", rel+": "+err.Error(), err)
	}
	if forgotten[hdr.ID] {
		return nil
	}
	if pr, inBatch := incoming[hdr.ID]; inBatch {
		return writeIncomingReplacement(oldOff, line, pr, w, outOff, st)
	}
	if snapComplete {
		return nil
	}
	outLine := ensureTrailingNewline(line)
	if *outOff != oldOff || len(outLine) != len(line) {
		recordDeltaShift(st, hdr.Ref, *outOff, int64(len(outLine)))
	}
	if _, err := w.Write(outLine); err != nil {
		return err
	}
	*outOff += int64(len(outLine))
	return nil
}

func writeIncomingReplacement(
	oldOff int64,
	line []byte,
	pr preparedRecord,
	w io.Writer,
	outOff *int64,
	st *rewriteStats,
) error {
	outLine := ensureTrailingNewline(line)
	if st.updatedOffs[oldOff] {
		outLine = pr.encoded
		recordDeltaUpsert(st, outLine, *outOff)
	} else if *outOff != oldOff || len(outLine) != len(line) {
		recordDeltaShift(st, pr.ref, *outOff, int64(len(outLine)))
	}
	if _, err := w.Write(outLine); err != nil {
		return err
	}
	*outOff += int64(len(outLine))
	return nil
}

func ensureTrailingNewline(line []byte) []byte {
	if len(line) > 0 && line[len(line)-1] != '\n' {
		return append(slices.Clone(line), '\n')
	}
	return line
}

func disableDelta(st *rewriteStats) {
	st.useDelta = false
	st.upserted = nil
	st.shifted = nil
	st.deletedRefs = nil
}

func recordDeltaDelete(st *rewriteStats, ref string) {
	if !st.useDelta {
		return
	}
	if len(st.deletedRefs) >= index.MaxDeltaDeletes {
		disableDelta(st)
		return
	}
	st.deletedRefs = append(st.deletedRefs, ref)
}

func recordDeltaShift(st *rewriteStats, ref string, off, length int64) {
	if !st.useDelta {
		return
	}
	if len(st.shifted) >= index.MaxDeltaShifts {
		disableDelta(st)
		return
	}
	st.shifted = append(st.shifted, index.OffsetShift{Ref: ref, Offset: off, Length: length})
}

func recordDeltaUpsert(st *rewriteStats, encoded []byte, off int64) {
	if !st.useDelta {
		return
	}
	if len(st.upserted) >= maxDeltaRecordsInMem {
		disableDelta(st)
		return
	}
	var rec model.Record
	if err := json.Unmarshal(bytes.TrimSpace(encoded), &rec); err != nil {
		disableDelta(st)
		return
	}
	st.upserted = append(st.upserted, index.IndexedEntry{Record: rec, Offset: off, Length: int64(len(encoded))})
}

func syncAfterRewrite(ctx context.Context, store *fsx.Store, cfg *config.Config, opts IngestOptions, rel string, ftsIdx bool, st *rewriteStats) string {
	if !st.useDelta {
		if err := index.SyncAll(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, nil, false); err != nil {
			return err.Error()
		}
		return ""
	}
	postInfo, err := store.Root().Lstat(rel)
	if err != nil {
		return err.Error()
	}
	if postInfo.Mode()&os.ModeSymlink == 0 && postInfo.Mode().IsRegular() {
		pmt, psz, pino := fsx.FileStat(postInfo)
		applied, err := index.SyncSourceDelta(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, index.DeltaChange{
			Source:      opts.Source,
			Rel:         rel,
			PreStat:     st.preStat,
			PostStat:    index.SourceStat{Source: opts.Source, Rel: rel, MtimeNs: pmt, SizeBytes: psz, Ino: pino, FTSIndexed: ftsIdx},
			FTSIndexed:  ftsIdx,
			DeletedRefs: st.deletedRefs,
			Upserted:    st.upserted,
			ShiftedOffs: st.shifted,
		}, false)
		if err == nil && applied {
			return ""
		}
	}
	if syncErr := index.SyncAll(ctx, store, cfg.Name, opts.BuildSig, cfg.SearchExcl, nil, false); syncErr != nil {
		return syncErr.Error()
	}
	return ""
}
