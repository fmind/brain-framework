"""Strictly read-only brain validation (`bf check`)."""

from __future__ import annotations

from contextlib import closing
from typing import Any

from bf import config, markdown, models, records, refs, schemas, verify_perms
from bf.markdown import authored_notes
from bf.models import MAX_TOTAL_FILES, NOTES_FILE, Error, InputError, encode
from bf.storage import Store
from bf.verify_links import IssueCollector, check_note_links, check_sibling_brains

__all__ = ["CHECK_SCOPES", "validate"]
CHECK_SCOPES = frozenset(("config", "loops", "notes", "memories"))


def _load_selected_schemas(store: Store, stems: set[str], issues: IssueCollector) -> dict[str, Any]:
    validators: dict[str, Any] = {}
    for stem in sorted(stems):
        sp = f"schemas/{stem}.json"
        try:
            if (loaded := schemas.load_validator(store, sp)) is not None:
                validators[stem] = loaded
        except Error as err:
            validators[stem] = None
            issues.add(issues.errors, "schema", str(err))
    return validators


def _load_schema_validators(store: Store, issues: IssueCollector) -> dict[str, Any]:
    validators: dict[str, Any] = {}
    schema_skips: list[str] = []
    schema_dirs, schema_files = store.subdirs("schemas", skipped=schema_skips)
    for sub in schema_dirs:
        issues.add(issues.errors, "schema", f"schemas/{sub}: schemas/ holds only flat <source>.json files")
    for sp in schema_files:
        if not sp.endswith(".json"):
            issues.add(issues.errors, "schema", f"{sp}: schemas/ holds only flat <source>.json files")
            continue
        stem = sp[8:-5]
        if not models.NAME_RE.fullmatch(stem) or stem in models.RESERVED_SOURCES:
            issues.add(issues.errors, "schema", f"{sp}: invalid or reserved schema name {stem!r}")
            continue
        try:
            validators[stem] = schemas.load_validator(store, sp)
        except Error as err:
            validators[stem] = None
            issues.add(issues.errors, "schema", str(err))
    issues.add(issues.errors, "schema", *schema_skips)
    return validators


def _check_sources(cfg: config.Config, validators: dict[str, Any], issues: IssueCollector) -> None:
    for src_name, src_spec in cfg.sources.items():
        if src_spec.schema_name and src_spec.schema_name not in validators:
            issues.add(
                issues.errors,
                "schema",
                f"sources.{src_name}: explicit schema schemas/{src_spec.schema_name}.json not found",
            )


def _check_loops(
    store: Store, cfg: config.Config, validators: dict[str, Any], issues: IssueCollector
) -> dict[str, str]:
    source_schema_map: dict[str, str] = {}
    for lp_name, loop in cfg.loops.items():
        if loop.ingest:
            source_schema_map[loop.ingest] = loop.schema_name or loop.ingest
            if loop.schema_name and loop.schema_name not in validators:
                issues.add(
                    issues.errors,
                    "schema",
                    f"loops.{lp_name}: explicit schema schemas/{loop.schema_name}.json not found",
                )
        if not loop.enabled:
            continue
        try:
            argv, _, _, _, _ = config.resolve_loop(store, loop, cfg.reserved_sources)
            config.validate_loop_scripts(store, argv, lp_name)
        except Error as err:
            issues.add(issues.errors, "loop", str(err))
    return source_schema_map


def _check_notes_jsonl(
    store: Store, rec_path: str, authored_set: set[str], built_notes: dict[str, dict[str, Any]], issues: IssueCollector
) -> None:
    verify_perms.warn_file_mode(store, rec_path, issues)
    try:
        with closing(records.iter_jsonl(store, rec_path, check_duplicates=True)) as note_rows:
            for _, obj in note_rows:
                ref_s = str(obj.get("ref") or "")
                if not ref_s or ref_s not in authored_set:
                    issues.add(issues.errors, "note", f"{rec_path}: orphaned compiled note {ref_s!r}; run bf build")
                elif ref_s in built_notes:
                    issues.add(issues.errors, "note", f"{rec_path}: duplicate compiled note {ref_s!r}; run bf build")
                else:
                    built_notes[ref_s] = obj
    except Error as err:
        issues.add(issues.errors, "note", str(err))


def _validate_memory_row(
    rec_obj: dict[str, Any],
    src: str,
    rec_path: str,
    idx: int,
    user_val: Any,
    cfg: config.Config,
    reserved: frozenset[str],
    seen_ids: set[str],
    refs_for_src: set[str],
    issues: IssueCollector,
) -> None:
    rec_id_str = rid if isinstance(rid := rec_obj.get("id"), str) else ""
    if rec_id_str:
        refs_for_src.add(f"{src}:{rec_id_str}")
        if rec_id_str in seen_ids:
            issues.add(issues.errors, "memory", f"{rec_path}:{idx}: duplicate record id {rec_id_str!r} in {src}")
        seen_ids.add(rec_id_str)
    label = f"{rec_path}:{idx}"
    rec_errs = schemas.validate_core_record(rec_obj, label)
    if user_val is not None:
        rec_errs.extend(schemas.validate_instance(user_val, rec_obj, label))
    checks: tuple[tuple[str, str], ...] = (("source", src), ("kind", "memory"))
    if rec_id_str:
        checks = (*checks, ("ref", f"{src}:{rec_id_str}"))
    for key, exp in checks:
        if rec_obj.get(key) != exp:
            rec_errs.append(f"{label}: {key} must equal {exp!r}")
    if isinstance(lks := rec_obj.get("links"), list):
        rec_errs.extend(
            f"{label}: {prob}"
            for lnk in lks
            if isinstance(lnk, dict) and (prob := refs.record_link_problem(lnk, note_dirs=cfg.notes, reserved=reserved))
        )
    if rec_errs:
        issues.add(issues.errors, "memory", *rec_errs)


def _check_memory_file(
    store: Store,
    cfg: config.Config,
    src: str,
    rec_path: str,
    user_val: Any,
    reserved: frozenset[str],
    source_refs: dict[str, set[str]],
    total_scanned: int,
    max_total_files: int,
    issues: IssueCollector,
) -> tuple[int, int]:
    seen_ids: set[str] = set()
    refs_for_src = source_refs.setdefault(src, set())
    src_rows = 0
    try:
        verify_perms.warn_file_mode(store, rec_path, issues)
        with closing(records.iter_jsonl(store, rec_path, check_duplicates=True)) as mem_rows:
            for idx, (_, rec_obj) in enumerate(mem_rows, 1):
                if (total_scanned := total_scanned + 1) > max_total_files:
                    raise Error(f"memories exceeds the {max_total_files:,}-record total scan limit")
                src_rows += 1
                _validate_memory_row(
                    rec_obj, src, rec_path, idx, user_val, cfg, reserved, seen_ids, refs_for_src, issues
                )
        size_b = store.stat(rec_path).st_size
        if src_rows > models.SCALE_WARN_RECORDS or size_b > models.SCALE_WARN_BYTES:
            mb = size_b / (1 << 20)
            issues.add(
                issues.warnings,
                "scale",
                f"{rec_path}: warning: {src_rows:,} records ({mb:.1f} MiB) exceeds recommended single-file sweet spot; consider partitioning",
            )
    except Error as err:
        if "total scan limit" in str(err):
            raise
        issues.add(issues.errors, "memory", str(err))
    return src_rows, total_scanned


def _check_forgotten_file(
    store: Store,
    rec_path: str,
    leaf: str,
    reserved: frozenset[str],
    forgotten_map: dict[str, set[str]],
    issues: IssueCollector,
) -> None:
    src = leaf.removesuffix(".forgotten")
    if not models.NAME_RE.fullmatch(src) or src in reserved:
        issues.add(issues.errors, "memory", f"{rec_path}: invalid or reserved source {src!r}")
        return
    try:
        forgotten_map.setdefault(src, set()).update(f"{src}:{fid}" for fid in records.forgotten_ids(store, src))
        verify_perms.warn_file_mode(store, rec_path, issues)
    except Error as err:
        issues.add(issues.errors, "memory", str(err))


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
    used_schemas = set(cfg.notes) | set(source_schema_map.values()) | set(source_refs) | set(forgotten_map)
    for stem in sorted(validators):
        if validators[stem] is not None and stem not in used_schemas:
            issues.add(
                issues.warnings,
                "schema",
                f"schemas/{stem}.json: warning: unused schema (no matching note folder, source, loop, or memories/{stem}.jsonl)",
            )
    known_sources = set(source_schema_map) | set(source_refs) | set(forgotten_map)
    for excl_src in cfg.top_search_exclude:
        if excl_src not in known_sources:
            issues.add(
                issues.warnings,
                "config",
                f"bf.yaml: search.exclude: warning: unused source {excl_src!r} (no matching source, ingest loop, or memories/{excl_src}.jsonl)",
            )


def _check_memories(
    store: Store,
    cfg: config.Config,
    validators: dict[str, Any],
    source_schema_map: dict[str, str],
    authored_set: set[str],
    issues: IssueCollector,
    *,
    check_notes: bool,
    check_memories: bool,
    lazy_schemas: bool,
    max_total_files: int,
) -> tuple[dict[str, set[str]], dict[str, dict[str, Any]], dict[str, set[str]], int]:
    reserved = cfg.reserved_sources
    forgotten_map: dict[str, set[str]] = {}
    built_notes: dict[str, dict[str, Any]] = {}
    source_refs: dict[str, set[str]] = {}
    rec_count = total_scanned = 0
    b_skips: list[str] = []
    b_dirs, b_files = store.subdirs("memories", skipped=b_skips if check_memories else [])
    verify_perms.warn_memories_dir_mode(store, issues)
    if check_memories:
        issues.add(
            issues.errors, "memory", *(f"memories/{sub}: memories/ holds flat <source>.jsonl files" for sub in b_dirs)
        )
    for rec_path in b_files:
        leaf = rec_path.removeprefix("memories/")
        if leaf.endswith(".forgotten"):
            if check_memories:
                _check_forgotten_file(store, rec_path, leaf, reserved, forgotten_map, issues)
        elif not leaf.endswith(".jsonl"):
            if check_memories:
                issues.add(issues.errors, "memory", f"{rec_path}: memories/ holds flat <source>.jsonl files")
        elif rec_path == NOTES_FILE:
            if check_notes:
                _check_notes_jsonl(store, rec_path, authored_set, built_notes, issues)
        elif check_memories:
            src = leaf.removesuffix(".jsonl")
            if not models.NAME_RE.fullmatch(src) or src in reserved:
                issues.add(issues.errors, "memory", f"{rec_path}: invalid or reserved source {src!r}")
                continue
            user_val = _memory_validator_for(
                store, src, validators, source_schema_map, issues, lazy_schemas=lazy_schemas
            )
            src_rows, total_scanned = _check_memory_file(
                store, cfg, src, rec_path, user_val, reserved, source_refs, total_scanned, max_total_files, issues
            )
            rec_count += src_rows
    if check_memories:
        issues.add(issues.errors, "memory", *b_skips)
    return forgotten_map, built_notes, source_refs, rec_count


def _check_authored_notes(
    store: Store,
    cfg: config.Config,
    authored_list: list[str],
    validators: dict[str, Any],
    built_notes: dict[str, dict[str, Any]],
    issues: IssueCollector,
) -> tuple[dict[tuple[str, str], set[str]], dict[str, list[dict[str, Any]]]]:
    anchors: dict[tuple[str, str], set[str]] = {}
    note_links: dict[str, list[dict[str, Any]]] = {}
    for ref in authored_list:
        src = ref.split("/")[0]
        try:
            item = markdown.compile_note(
                ref, store.read(ref, models.MAX_NOTE), brain_name=cfg.name, note_dirs=cfg.notes
            )
        except (Error, OSError) as err:
            issues.add(issues.errors, "note", str(err) if isinstance(err, Error) else f"{ref}: unreadable file")
            continue
        anchors[("", ref)] = markdown.compiled_anchors(item)
        note_links[ref] = list(item.get("links") or ())
        note_errs = schemas.validate_core_record(item, ref)
        if (dir_val := validators.get(src)) is not None:
            note_errs.extend(schemas.validate_instance(dir_val, item, ref))
        built_obj = built_notes.get(ref)
        if built_obj is None:
            note_errs.append(f"{NOTES_FILE}: missing compiled note for {ref}; run bf build")
        elif encode(built_obj) != encode(item):
            note_errs.append(f"{NOTES_FILE}: out of sync with {ref}; run bf build")
        if note_errs:
            issues.add(issues.errors, "note", *note_errs)
        if "summary" in item and not item.get("description"):
            issues.add(
                issues.warnings,
                "note",
                f"{ref}: warning: frontmatter uses retired 'summary' without 'description'; rename to 'description'",
            )
        if (
            item.get("entity")
            and isinstance(raw_aliases := item.get("aliases"), list)
            and raw_aliases
            and "review_aliases" not in item
            and any(
                isinstance(a, str) and (norm := refs.strip_local_uri(a, cfg.name)) and not refs.is_identity_alias(norm)
                for a in raw_aliases
            )
        ):
            issues.add(
                issues.warnings,
                "note",
                f"{ref}: warning: hub note declares 'entity' and non-identity 'aliases' without 'review_aliases'; set 'review_aliases: false' (or 'true' to opt in) to avoid bf review staleness noise",
            )
    return anchors, note_links


def _load_scope_validators(store: Store, cfg: config.Config, scope: str, issues: IssueCollector) -> dict[str, Any]:
    if scope in {"all", "config"}:
        return _load_schema_validators(store, issues)
    if scope == "loops":
        stems = {lp.schema_name for lp in cfg.loops.values() if lp.ingest and lp.schema_name}
        return _load_selected_schemas(store, stems, issues)
    if scope == "notes":
        return _load_selected_schemas(store, set(cfg.notes), issues)
    return {}


def _run_scoped_checks(
    store: Store, cfg: config.Config, scope: str, issues: IssueCollector
) -> tuple[int | None, int | None]:
    if scope in {"all", "config"}:
        verify_perms.check_private_runtime_dirs(store, issues)
    if scope in {"all", "config", "loops"}:
        try:
            config.load_dotenv(store)
        except Error as err:
            issues.add(issues.errors, "config", str(err))

    validators = _load_scope_validators(store, cfg, scope, issues)
    source_schema_map = dict(cfg.source_schemas)
    if scope in {"all", "config"}:
        _check_sources(cfg, validators, issues)
    if scope in {"all", "loops"}:
        source_schema_map.update(_check_loops(store, cfg, validators, issues))
    if scope == "config":
        check_sibling_brains(store, cfg, issues)
        return None, None
    if scope == "loops":
        return None, None

    check_notes = scope in {"all", "notes"}
    check_memories = scope in {"all", "memories"}
    authored_list: list[str] = []
    if check_notes:
        note_skips: list[str] = []
        authored_list = authored_notes(store, cfg.notes, skipped=note_skips)
        issues.add(issues.errors, "note", *note_skips)

    forgotten_map, built_notes, source_refs, rec_count = _check_memories(
        store,
        cfg,
        validators,
        source_schema_map,
        set(authored_list),
        issues,
        check_notes=check_notes,
        check_memories=check_memories,
        lazy_schemas=scope == "memories",
        max_total_files=MAX_TOTAL_FILES,
    )
    if scope == "all":
        _check_unused_declarations(cfg, validators, source_schema_map, source_refs, forgotten_map, issues)
    if check_notes:
        anchors, note_links = _check_authored_notes(store, cfg, authored_list, validators, built_notes, issues)
        check_note_links(
            store,
            cfg,
            authored_list,
            note_links,
            anchors,
            source_refs,
            forgotten_map,
            issues,
            preload_refs=not check_memories,
            check_unused_brains=scope == "all",
        )
    return (len(authored_list) if check_notes else None), (rec_count if check_memories else None)


def validate(
    store: Store, *, limit: int = 50, all_problems: bool = False, strict: bool = False, only: str = ""
) -> dict[str, Any]:
    """Strictly read-only config, schemas, JSONL records, notes, loops, and link checks."""
    if only and only not in CHECK_SCOPES:
        raise InputError("only must be 'config', 'loops', 'notes', or 'memories'")
    if not all_problems and (limit < 1 or limit > 5000):
        raise InputError("limit must be between 1 and 5000")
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

    notes_cnt, mem_cnt = _run_scoped_checks(store, cfg, scope, issues)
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
