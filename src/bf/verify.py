"""Strictly read-only brain validation (`bf check`)."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from typing import Any

from bf import config, index, markdown, models, records, refs, schemas, verify_fs
from bf.markdown import authored_notes
from bf.models import (
    DEFAULT_NOTES,
    MAX_TOTAL_FILES,
    NOTE_DIRS,
    NOTES_FILE,
    RESERVED_MEMORY_SOURCES,
    Error,
    InputError,
    ScanLimitError,
    encode,
)
from bf.storage import Store, iter_jsonl
from bf.verify_links import (
    IssueCollector,
    check_note_citations,
    check_note_links,
    check_sibling_brains,
)

__all__ = ["CHECK_SCOPES", "validate"]
CHECK_SCOPES = frozenset(("config", "loops", "notes", "memories"))
_MAX_SECTION_LINES = 100_000


@dataclass(frozen=True, slots=True)
class _CheckOpts:
    citations_all: bool = False
    citation_prefixes: tuple[str, ...] = ()
    max_section_lines: int | None = None
    max_section_bytes: int | None = None

    @property
    def citations_enabled(self) -> bool:
        return self.citations_all or bool(self.citation_prefixes)


def _is_valid_mem_source(src: str) -> bool:
    return bool(models.NAME_RE.fullmatch(src)) and src not in RESERVED_MEMORY_SOURCES


def _load_selected_schemas(store: Store, stems: set[str], issues: IssueCollector) -> dict[str, Any]:
    validators: dict[str, Any] = {}
    for stem in sorted(stems):
        sp = f"schemas/{stem}.json"
        try:
            if (loaded := schemas.load_validator(store, sp)) is not None:
                validators[stem] = loaded
        except Error as err:
            validators[stem] = None
            issues.err("schema", str(err))
    return validators


def _load_schema_validators(store: Store, issues: IssueCollector) -> dict[str, Any]:
    schema_skips: list[str] = []
    schema_dirs, schema_files = store.subdirs("schemas", skipped=schema_skips)
    issues.err("schema", *(f"schemas/{sub}: schemas/ holds only flat <source>.json files" for sub in schema_dirs))
    valid_stems: set[str] = set()
    for sp in schema_files:
        if not sp.endswith(".json"):
            issues.err("schema", f"{sp}: schemas/ holds only flat <source>.json files")
            continue
        stem = sp[8:-5]
        if not models.NAME_RE.fullmatch(stem) or stem in models.RESERVED_SOURCES:
            issues.err("schema", f"{sp}: invalid or reserved schema name {stem!r}")
            continue
        valid_stems.add(stem)
    validators = _load_selected_schemas(store, valid_stems, issues)
    issues.err("schema", *schema_skips)
    return validators


def _check_sources(cfg: config.Config, validators: dict[str, Any], issues: IssueCollector) -> None:
    for src_name, src_spec in cfg.sources.items():
        if src_spec.schema_name and src_spec.schema_name not in validators:
            issues.err("schema", f"sources.{src_name}: explicit schema schemas/{src_spec.schema_name}.json not found")


def _check_loops(store: Store, cfg: config.Config, validators: dict[str, Any], issues: IssueCollector) -> None:
    if cfg.watch.network_probe:
        try:
            config.validate_loop_scripts(store, cfg.watch.network_probe, "watch")
        except Error as err:
            issues.err("loop", str(err))
    for lp_name, loop in cfg.loops.items():
        if loop.ingest and loop.schema_name and loop.schema_name not in validators:
            issues.err("schema", f"loops.{lp_name}: explicit schema schemas/{loop.schema_name}.json not found")
        if not loop.enabled:
            continue
        try:
            argv, _, _, _, _ = config.resolve_loop(store, loop)
            config.validate_loop_scripts(store, argv, lp_name)
            if loop.gate:
                config.validate_loop_scripts(store, loop.gate, lp_name)
        except Error as err:
            issues.err("loop", str(err))


def _check_notes_jsonl(
    store: Store, rec_path: str, authored_set: set[str], built_notes: dict[str, dict[str, Any]], issues: IssueCollector
) -> None:
    if not store.exists(rec_path):
        return
    verify_fs.warn_file_mode(store, rec_path, issues)
    try:
        with closing(iter_jsonl(store, rec_path, check_duplicates=True)) as note_rows:
            for _, obj in note_rows:
                ref_s = str(obj.get("ref") or "")
                if not ref_s or ref_s not in authored_set:
                    issues.err("note", f"{rec_path}: orphaned compiled note {ref_s!r}; run bf build")
                elif ref_s in built_notes:
                    issues.err("note", f"{rec_path}: duplicate compiled note {ref_s!r}; run bf build")
                else:
                    built_notes[ref_s] = obj
    except Error as err:
        issues.err("note", str(err))


def _validate_memory_row(
    rec_obj: dict[str, Any],
    src: str,
    rec_path: str,
    idx: int,
    user_val: Any,
    seen_ids: set[str],
    refs_for_src: set[str],
    issues: IssueCollector,
) -> None:
    rec_id_str = rid if isinstance(rid := rec_obj.get("id"), str) else ""
    if rec_id_str:
        refs_for_src.add(f"{src}:{rec_id_str}")
        if rec_id_str in seen_ids:
            issues.err("memory", f"{rec_path}:{idx}: duplicate record id {rec_id_str!r} in {src}")
        seen_ids.add(rec_id_str)
    label = f"{rec_path}:{idx}"
    rec_errs = schemas.validate_core_record(rec_obj, label)
    if user_val is not None:
        rec_errs.extend(schemas.validate_instance(user_val, rec_obj, label))
    checks: tuple[tuple[str, str], ...] = (("source", src), ("kind", "memory"))
    if rec_id_str:
        checks = (*checks, ("ref", f"{src}:{rec_id_str}"))
    rec_errs.extend(f"{label}: {key} must equal {exp!r}" for key, exp in checks if rec_obj.get(key) != exp)
    if isinstance(lks := rec_obj.get("links"), list):
        rec_errs.extend(
            f"{label}: {prob}" for lnk in lks if isinstance(lnk, dict) and (prob := refs.record_link_problem(lnk))
        )
    if rec_errs:
        issues.err("memory", *rec_errs)


def _check_memory_file(
    store: Store,
    src: str,
    rec_path: str,
    user_val: Any,
    source_refs: dict[str, set[str]],
    known_aliases: set[str] | None,
    total_scanned: int,
    issues: IssueCollector,
) -> tuple[int, int]:
    seen_ids: set[str] = set()
    refs_for_src = source_refs.setdefault(src, set())
    src_rows = 0
    try:
        verify_fs.warn_file_mode(store, rec_path, issues)
        with closing(iter_jsonl(store, rec_path, check_duplicates=True)) as mem_rows:
            for idx, (_, rec_obj) in enumerate(mem_rows, 1):
                models.check_scan_limit(total_scanned := total_scanned + 1, MAX_TOTAL_FILES)
                src_rows += 1
                _validate_memory_row(rec_obj, src, rec_path, idx, user_val, seen_ids, refs_for_src, issues)
                if known_aliases is not None:
                    known_aliases.update(refs.record_aliases(rec_obj))
        size_b = store.stat(rec_path).st_size
        if src_rows > models.SCALE_WARN_RECORDS or size_b > models.SCALE_WARN_BYTES:
            mb = size_b / (1 << 20)
            issues.warn(
                "scale",
                f"{rec_path}: warning: {src_rows:,} records ({mb:.1f} MiB) exceeds recommended single-file sweet spot; consider partitioning",
            )
    except ScanLimitError:
        raise
    except Error as err:
        issues.err("memory", str(err))
    return src_rows, total_scanned


def _check_forgotten_file(
    store: Store,
    rec_path: str,
    leaf: str,
    forgotten_map: dict[str, set[str]],
    issues: IssueCollector,
) -> None:
    src = leaf.removesuffix(".forgotten")
    if not _is_valid_mem_source(src):
        issues.err("memory", f"{rec_path}: invalid or reserved source {src!r}")
        return
    try:
        forgotten_map.setdefault(src, set()).update(f"{src}:{fid}" for fid in records.forgotten_ids(store, src))
        verify_fs.warn_file_mode(store, rec_path, issues)
    except Error as err:
        issues.err("memory", str(err))


def _memory_validator_for(
    store: Store,
    src: str,
    validators: dict[str, Any],
    source_schema_map: dict[str, str],
    issues: IssueCollector,
    *,
    lazy_schemas: bool,
) -> Any:
    eff_stem = source_schema_map.get(src, src)
    if lazy_schemas and eff_stem not in validators:
        validators.update(_load_selected_schemas(store, {eff_stem}, issues))
        validators.setdefault(eff_stem, None)
    return validators.get(eff_stem)


def _check_unused_declarations(
    cfg: config.Config,
    validators: dict[str, Any],
    source_schema_map: dict[str, str],
    source_refs: dict[str, set[str]],
    forgotten_map: dict[str, set[str]],
    issues: IssueCollector,
) -> None:
    used_schemas = set(NOTE_DIRS) | set(source_schema_map.values()) | set(source_refs) | set(forgotten_map)
    for stem in sorted(validators):
        if validators[stem] is not None and stem not in used_schemas:
            issues.warn(
                "schema",
                f"schemas/{stem}.json: warning: unused schema (no matching note folder, source, loop, or memories/{stem}.jsonl)",
            )
    known_sources = set(source_schema_map) | set(source_refs) | set(forgotten_map)
    for view_name, view_spec in cfg.views.items():
        for v_src in view_spec.sources:
            if v_src not in known_sources:
                issues.warn(
                    "config",
                    f"bf.yaml: views.{view_name}.sources: warning: unknown source {v_src!r} (no matching source, ingest loop, or memories/{v_src}.jsonl)",
                )


def _check_memories(
    store: Store,
    validators: dict[str, Any],
    source_schema_map: dict[str, str],
    issues: IssueCollector,
    *,
    lazy_schemas: bool,
    collect_aliases: bool = False,
) -> tuple[dict[str, set[str]], dict[str, set[str]], set[str], int]:
    forgotten_map: dict[str, set[str]] = {}
    source_refs: dict[str, set[str]] = {}
    known_aliases: set[str] = set()
    alias_sink = known_aliases if collect_aliases else None
    rec_count = total_scanned = 0
    b_skips: list[str] = []
    b_dirs, b_files = store.subdirs("memories", skipped=b_skips)
    issues.err("memory", *(f"memories/{sub}: memories/ holds flat <source>.jsonl files" for sub in b_dirs))
    for rec_path in b_files:
        leaf = rec_path.removeprefix("memories/")
        if leaf.endswith(".forgotten"):
            _check_forgotten_file(store, rec_path, leaf, forgotten_map, issues)
        elif not leaf.endswith(".jsonl"):
            issues.err("memory", f"{rec_path}: memories/ holds flat <source>.jsonl files")
        elif rec_path != NOTES_FILE:
            src = leaf.removesuffix(".jsonl")
            if not _is_valid_mem_source(src):
                issues.err("memory", f"{rec_path}: invalid or reserved source {src!r}")
                continue
            user_val = _memory_validator_for(
                store, src, validators, source_schema_map, issues, lazy_schemas=lazy_schemas
            )
            src_rows, total_scanned = _check_memory_file(
                store, src, rec_path, user_val, source_refs, alias_sink, total_scanned, issues
            )
            rec_count += src_rows
    issues.err("memory", *b_skips)
    return forgotten_map, source_refs, known_aliases, rec_count


def _check_leaf_sections(
    ref: str,
    body: str,
    parsed_headings: list[markdown.ParsedHeading],
    opts: _CheckOpts,
    issues: IssueCollector,
) -> None:
    max_l, max_b = opts.max_section_lines, opts.max_section_bytes
    if max_l is None and max_b is None:
        return
    for anchor, n_lines, n_bytes in markdown.leaf_sections(body, parsed_headings):
        parts: list[str] = []
        limits: list[str] = []
        if max_l is not None and n_lines > max_l:
            parts.append(f"{n_lines} lines")
            limits.append(f"{max_l} lines")
        if max_b is not None and n_bytes > max_b:
            parts.append(f"{n_bytes:,} bytes")
            limits.append(f"{max_b:,} bytes")
        if parts:
            origin = f"{ref} (#{anchor})" if anchor else ref
            issues.warn(
                "section",
                f"{origin}: warning: leaf section has {' and '.join(parts)} (exceeds {' / '.join(limits)}); subdivide with subheadings",
            )


def _warn_note_hygiene(
    ref: str,
    item: dict[str, Any],
    body: str,
    parsed_headings: list[markdown.ParsedHeading],
    opts: _CheckOpts,
    issues: IssueCollector,
) -> None:
    if "summary" in item and not item.get("description"):
        issues.warn(
            "note",
            f"{ref}: warning: frontmatter uses retired 'summary' without 'description'; rename to 'description'",
        )
    if item.get("superseded_by") and item.get("status") != "deprecated":
        issues.warn(
            "note",
            f"{ref}: warning: superseded_by is only meaningful when status is 'deprecated'",
        )
    _check_leaf_sections(ref, body, parsed_headings, opts, issues)


def _check_authored_notes(
    store: Store,
    cfg: config.Config,
    authored_list: list[str],
    validators: dict[str, Any],
    built_notes: dict[str, dict[str, Any]],
    opts: _CheckOpts,
    known_aliases: set[str],
    issues: IssueCollector,
) -> tuple[dict[tuple[str, str], set[str]], dict[str, list[dict[str, Any]]], dict[str, list[tuple[str, str]]]]:
    anchors: dict[tuple[str, str], set[str]] = {}
    note_links: dict[str, list[dict[str, Any]]] = {}
    note_citations: dict[str, list[tuple[str, str]]] = {}
    sib_roots = config.sibling_rel_roots(store.root, cfg.brains)
    for ref in authored_list:
        src = ref.split("/")[0]
        try:
            item, body, parsed_headings, cands = markdown.compile_note_for_check(
                ref,
                store.read(ref, models.MAX_NOTE),
                brain_name=cfg.name,
                collect_citations=opts.citations_enabled,
                sibling_roots=sib_roots,
            )
        except (Error, OSError) as err:
            issues.err("note", str(err) if isinstance(err, Error) else f"{ref}: unreadable file")
            continue
        anchors[("", ref)] = markdown.compiled_anchors(item)
        note_links[ref] = list(item.get("links") or ())
        if opts.citations_enabled:
            known_aliases.update(refs.record_aliases(item))
            if cands:
                note_citations[ref] = cands
        note_errs = schemas.validate_core_record(item, ref)
        if (dir_val := validators.get(src)) is not None:
            note_errs.extend(schemas.validate_instance(dir_val, item, ref))
        built_obj = built_notes.get(ref)
        if built_obj is None:
            note_errs.append(f"{NOTES_FILE}: missing compiled note for {ref}; run bf build")
        elif encode(built_obj) != encode(item):
            note_errs.append(f"{NOTES_FILE}: out of sync with {ref}; run bf build")
        if note_errs:
            issues.err("note", *note_errs)
        _warn_note_hygiene(ref, item, body, parsed_headings, opts, issues)
    return anchors, note_links, note_citations


def _load_scope_validators(store: Store, cfg: config.Config, scope: str, issues: IssueCollector) -> dict[str, Any]:
    if scope in {"all", "config"}:
        return _load_schema_validators(store, issues)
    if scope == "loops":
        stems = {lp.schema_name for lp in cfg.loops.values() if lp.ingest and lp.schema_name}
        return _load_selected_schemas(store, stems, issues)
    if scope == "notes":
        return _load_selected_schemas(store, set(DEFAULT_NOTES), issues)
    return {}


def _check_notes_and_links(
    store: Store,
    cfg: config.Config,
    scope: str,
    opts: _CheckOpts,
    authored_list: list[str],
    validators: dict[str, Any],
    built_notes: dict[str, dict[str, Any]],
    source_schema_map: dict[str, str],
    source_refs: dict[str, set[str]],
    forgotten_map: dict[str, set[str]],
    known_aliases: set[str],
    issues: IssueCollector,
) -> None:
    anchors, note_links, note_citations = _check_authored_notes(
        store, cfg, authored_list, validators, built_notes, opts, known_aliases, issues
    )
    preload_refs = scope == "notes"
    con = index.open_readonly(store) if preload_refs else None
    try:
        check_note_links(
            store,
            cfg,
            authored_list,
            note_links,
            anchors,
            source_refs,
            forgotten_map,
            issues,
            preload_refs=preload_refs,
            check_unused_brains=scope == "all",
            con=con,
        )
        if opts.citations_enabled:
            known_sources = set(source_schema_map) | set(source_refs) | set(forgotten_map)
            check_note_citations(
                store,
                note_citations,
                note_links,
                source_refs,
                known_aliases,
                known_sources,
                issues,
                brain_name=cfg.name,
                citations_all=opts.citations_all,
                explicit_prefixes=opts.citation_prefixes,
                preload_refs=preload_refs,
                con=con,
            )
    finally:
        if con is not None:
            con.close()


def _run_scoped_checks(
    store: Store, cfg: config.Config, scope: str, opts: _CheckOpts, issues: IssueCollector
) -> tuple[int | None, int | None]:
    if scope in {"all", "config"}:
        verify_fs.check_private_runtime_dirs(store, issues)
    if scope in {"all", "config", "loops"}:
        try:
            config.load_dotenv(store)
        except Error as err:
            issues.err("config", str(err))

    validators = _load_scope_validators(store, cfg, scope, issues)
    if scope in {"all", "config"}:
        _check_sources(cfg, validators, issues)
    if scope in {"all", "loops"}:
        _check_loops(store, cfg, validators, issues)
    if scope in {"config", "loops"}:
        if scope == "config":
            check_sibling_brains(store, cfg, issues)
        return None, None

    source_schema_map = dict(cfg.source_schemas)
    check_notes, check_memories = scope in {"all", "notes"}, scope in {"all", "memories"}
    authored_list: list[str] = []
    built_notes: dict[str, dict[str, Any]] = {}
    verify_fs.warn_memories_dir_mode(store, issues)
    if check_notes:
        note_skips: list[str] = []
        authored_list = authored_notes(store, skipped=note_skips)
        issues.err("note", *note_skips)
        _check_notes_jsonl(store, NOTES_FILE, set(authored_list), built_notes, issues)

    if check_memories:
        forgotten_map, source_refs, known_aliases, rec_count = _check_memories(
            store,
            validators,
            source_schema_map,
            issues,
            lazy_schemas=scope == "memories",
            collect_aliases=check_notes and opts.citations_enabled,
        )
    else:
        forgotten_map, source_refs, known_aliases, rec_count = {}, {}, set(), 0
    if scope == "all":
        _check_unused_declarations(cfg, validators, source_schema_map, source_refs, forgotten_map, issues)
    if check_notes:
        _check_notes_and_links(
            store,
            cfg,
            scope,
            opts,
            authored_list,
            validators,
            built_notes,
            source_schema_map,
            source_refs,
            forgotten_map,
            known_aliases,
            issues,
        )
    return (len(authored_list) if check_notes else None), (rec_count if check_memories else None)


def validate_check_args(
    *,
    only: str = "",
    limit: int = 50,
    all_problems: bool = False,
    max_section_lines: int | None = None,
    max_section_bytes: int | None = None,
) -> None:
    """Validate brain-independent `bf check` CLI arguments (raising `InputError`, exit 2)."""
    if only and only not in CHECK_SCOPES:
        raise InputError("only must be 'config', 'loops', 'notes', or 'memories'")
    models.check_limit(limit, all_items=all_problems)
    if max_section_lines is not None and not (1 <= max_section_lines <= _MAX_SECTION_LINES):
        raise InputError(f"--max-section-lines must be between 1 and {_MAX_SECTION_LINES}")
    if max_section_bytes is not None and not (1 <= max_section_bytes <= models.MAX_NOTE):
        raise InputError(f"--max-section-bytes must be between 1 and {models.MAX_NOTE}")


def validate(
    store: Store,
    *,
    limit: int = 50,
    all_problems: bool = False,
    strict: bool = False,
    only: str = "",
    check_citations: bool = False,
    max_section_lines: int | None = None,
    max_section_bytes: int | None = None,
) -> dict[str, Any]:
    """Strictly read-only config, schemas, JSONL records, notes, loops, and link checks."""
    validate_check_args(
        only=only,
        limit=limit,
        all_problems=all_problems,
        max_section_lines=max_section_lines,
        max_section_bytes=max_section_bytes,
    )
    scope = only or "all"
    issues = IssueCollector()
    try:
        cfg = config.load(store)
    except Error as err:
        return {
            "ok": False,
            "brain": store.root.name,
            "scope": scope,
            "counts": {
                "notes": 0 if scope in {"all", "notes"} else None,
                "memories": 0 if scope in {"all", "memories"} else None,
            },
            "summary": {"errors": 1, "warnings": 0, "by_kind": {"config": 1}},
            "truncated": False,
            "problems": [str(err)],
        }

    opts = _CheckOpts(
        citations_all=check_citations or cfg.check.citations_all,
        citation_prefixes=cfg.check.citation_prefixes,
        max_section_lines=max_section_lines if max_section_lines is not None else cfg.check.max_section_lines,
        max_section_bytes=max_section_bytes if max_section_bytes is not None else cfg.check.max_section_bytes,
    )
    notes_cnt, mem_cnt = _run_scoped_checks(store, cfg, scope, opts, issues)
    msgs, err_n, warn_n = [*issues.errors, *issues.warnings], len(issues.errors), len(issues.warnings)
    trunc = (not all_problems) and len(msgs) > limit
    return {
        "ok": err_n == 0 and (not strict or warn_n == 0),
        "brain": cfg.name,
        "scope": scope,
        "counts": {"notes": notes_cnt, "memories": mem_cnt},
        "summary": {"errors": err_n, "warnings": warn_n, "by_kind": issues.by_kind},
        "truncated": trunc,
        "problems": msgs if all_problems else msgs[:limit],
    }
