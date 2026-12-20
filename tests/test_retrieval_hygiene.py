"""Tests for token-lean `bf read` (`--no-urls`, `--match`, compact `sources`), closed-action `bf query`, and lateral prose links in `bf review`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bf import cli, engine, index, markdown, query, reader, records, render_read, review, verify
from bf.models import Error, InputError, encode
from bf.storage import Store


def test_read_no_urls_strips_inline_links_and_autolinks_while_preserving_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "no-urls"
    engine.init_brain(root, name="no-urls")
    st = Store(root)
    st.write(
        "concepts/guide.md",
        (
            b"---\n"
            b"type: guide\n"
            b"status: stable\n"
            b"updated: 2026-12-01\n"
            b"url: https://example.test/guide\n"
            b"links:\n"
            b"  - /concepts/welcome.md\n"
            b"  - https://example.test/ext\n"
            b"---\n\n"
            b"# [Guide Home](https://example.test/home)\n\n"
            b"Read [Design Doc](https://example.test/wiki/Spec_(v2)) and "
            b"[Welcome](../concepts/welcome.md#conventions) plus "
            b"[Angle](<https://example.test/a b>) and [Ref Doc][r1].\n\n"
            b"Direct autolink <https://example.test/raw> and <mailto:ops@example.test> inline.\n\n"
            b"![Architecture diagram](https://example.test/arch.png)\n\n"
            b"- [ ] Keep checkbox and [Task Link](https://example.test/task) plus [`code link`](https://example.test/c)\n"
            b"- Inline code `[keep](https://example.test/in-code)` and `<https://example.test/in-code>` stay intact.\n\n"
            b"| Item | Link |\n"
            b"| :--- | :--- |\n"
            b"| Spec | [API Spec](https://example.test/api) |\n\n"
            b"## Code Sample {#code-sample}\n\n"
            b"```markdown\n"
            b"See [Fenced](https://example.test/fenced) and <https://example.test/fenced2>.\n"
            b"```\n\n"
            b"~~~text\n"
            b"[Tilde](https://example.test/tilde)\n"
            b"~~~\n\n"
            b"[r1]: https://example.test/ref-one\n"
        ),
    )
    assert engine.build(st)["ok"] is True

    # --format text --no-urls strips link targets, autolinks, ref defs, and url= metadata while keeping structure & code.
    txt = reader.read_target(st, "concepts/guide.md", fmt="text", no_urls=True)
    assert "# Guide Home" in txt
    assert "Read Design Doc and Welcome plus Angle and Ref Doc." in txt
    assert "{rel=" not in txt
    assert "Direct autolink and inline." in txt
    assert "Architecture diagram" in txt
    assert "!Architecture" not in txt
    assert "- [ ] Keep checkbox and Task Link plus `code link`" in txt
    assert "`[keep](https://example.test/in-code)`" in txt
    assert "`<https://example.test/in-code>`" in txt
    assert "| Spec | API Spec |" in txt
    assert "See [Fenced](https://example.test/fenced) and <https://example.test/fenced2>." in txt
    assert "[Tilde](https://example.test/tilde)" in txt
    assert "[r1]:" not in txt
    assert "url=https://example.test/guide" not in txt
    assert "https://example.test/ext" not in txt
    assert "links=concepts/welcome.md" in txt

    # Section JSON and raw honor --no-urls and preserve fenced code.
    sec_json = reader.read_target(st, "concepts/guide.md#code-sample", no_urls=True)
    assert "[Fenced](https://example.test/fenced)" in sec_json["text"]
    raw_out = reader.read_target(st, "concepts/guide.md", fmt="raw", no_urls=True)
    assert "Read Design Doc and Welcome plus Angle and Ref Doc." in raw_out
    assert "[Fenced](https://example.test/fenced)" in raw_out
    assert "url: https://example.test/guide" in raw_out  # YAML frontmatter preserved in raw mode.

    # CLI flags: --no-urls works in single & batch reads, and fails closed with --outline.
    assert cli.run(["read", "concepts/guide.md", "--format", "text", "--no-urls", "--brain", str(root)]) == 0
    cli_out = capsys.readouterr().out
    assert "https://example.test/wiki" not in cli_out
    assert "Design Doc" in cli_out

    assert (
        cli.run(
            [
                "read",
                "concepts/guide.md",
                "concepts/welcome.md",
                "--format",
                "text",
                "--no-urls",
                "--brain",
                str(root),
            ]
        )
        == 0
    )
    batch_out = capsys.readouterr().out
    assert "https://example.test/wiki" not in batch_out

    assert cli.run(["read", "concepts/guide.md", "--outline", "--no-urls", "--brain", str(root)]) == 2
    capsys.readouterr()


def test_read_compact_json_omits_sources_unless_full(tmp_path: Path) -> None:
    root = tmp_path / "compact-sources"
    engine.init_brain(root, name="compact-sources")
    st = Store(root)
    st.write(
        "concepts/provenance.md",
        (
            b"---\n"
            b"type: concept\n"
            b"status: stable\n"
            b"updated: 2026-12-01\n"
            b"owner: platform\n"
            b"sources:\n"
            b"  - resource: feed:item-1\n"
            b"    via: sensor\n"
            b"    at: '2026-12-01T10:00:00Z'\n"
            b"---\n\n"
            b"# Provenance Note\n\nSee [Welcome](welcome.md).\n\n- [ ] Verify provenance\n"
        ),
    )
    assert engine.build(st)["ok"] is True
    records.ingest(
        st,
        "feed",
        encode([{"id": "item-1", "title": "Feed Item", "sources": [{"via": "upstream"}]}]),
    )

    compact = reader.read_target(st, "concepts/provenance.md")
    assert compact["record"]["owner"] == "platform"
    for omitted in ("headings", "links", "tasks", "sha256", "sources"):
        assert omitted not in compact["record"]

    full_doc = reader.read_target(st, "concepts/provenance.md", full=True)
    assert full_doc["record"]["sources"] == [{"resource": "feed:item-1", "via": "sensor", "at": "2026-12-01T10:00:00Z"}]
    for kept in ("headings", "links", "tasks", "sha256", "sources"):
        assert kept in full_doc["record"]

    # Memory records keep their own fields intact in default JSON.
    mem_doc = reader.read_target(st, "feed:item-1")
    assert mem_doc["record"]["sources"] == [{"via": "upstream"}]


def test_query_excludes_closed_actions_by_default_across_fts5_and_scan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "closed-actions"
    engine.init_brain(root, name="closed-actions")
    st = Store(root)
    st.write(
        "actions/open-task.md",
        b"---\ntype: action\nstatus: open\ncreated: 2026-12-01\n---\n# Open Task\n\nShared zeta-needle.\n",
    )
    st.write(
        "actions/done-task.md",
        b"---\ntype: action\nstatus: done\ncreated: 2026-12-01\n---\n# Done Task\n\nShared zeta-needle.\n",
    )
    st.write(
        "actions/cancelled-task/index.md",
        b"---\ntype: action\nstatus: cancelled\ncreated: 2026-12-01\n---\n# Cancelled Task\n\nShared zeta-needle.\n",
    )
    st.write(
        "projects/done-proj.md",
        b"---\ntype: project\nstatus: done\ncreated: 2026-12-01\n---\n# Done Project\n\nShared zeta-needle.\n",
    )
    st.write(
        "concepts/dep-guide.md",
        b"---\ntype: concept\nstatus: deprecated\ncreated: 2026-12-01\n---\n# Dep Guide\n\nShared zeta-needle.\n",
    )
    assert engine.build(st)["ok"] is True

    for use_fallback in (False, True):
        if use_fallback:
            st.delete(f".bf/cache/{index.INDEX_NAME}")
        exp_engine = "scan" if use_fallback else "fts5"

        default_res = query.query(st, "zeta-needle")
        assert default_res["engine"] == exp_engine
        default_refs = {it["ref"] for it in default_res["items"]}
        assert default_refs == {"actions/open-task.md", "projects/done-proj.md", "concepts/dep-guide.md"}

        kind_note_refs = {it["ref"] for it in query.query(st, "zeta-needle", kind="note")["items"]}
        assert kind_note_refs == {"actions/open-task.md", "projects/done-proj.md", "concepts/dep-guide.md"}

        # Scoping explicitly to actions/ or actions/<slug> includes closed actions.
        scoped_all = {it["ref"] for it in query.query(st, "zeta-needle", scope="actions")["items"]}
        assert scoped_all == {
            "actions/open-task.md",
            "actions/done-task.md",
            "actions/cancelled-task/index.md",
        }
        scoped_one = {it["ref"] for it in query.query(st, "zeta-needle", scope="actions/done-task")["items"]}
        assert scoped_one == {"actions/done-task.md"}

        # Filtering by --status includes matching closed actions.
        done_refs = {it["ref"] for it in query.query(st, "zeta-needle", status="done")["items"]}
        assert done_refs == {"actions/done-task.md", "projects/done-proj.md"}
        cancelled_refs = {it["ref"] for it in query.query(st, "zeta-needle", status="cancelled")["items"]}
        assert cancelled_refs == {"actions/cancelled-task/index.md"}

        # Passing --all-statuses includes closed actions alongside everything else.
        all_refs = {it["ref"] for it in query.query(st, "zeta-needle", all_statuses=True)["items"]}
        assert all_refs == {
            "actions/open-task.md",
            "actions/done-task.md",
            "actions/cancelled-task/index.md",
            "projects/done-proj.md",
            "concepts/dep-guide.md",
        }

    # CLI --all-statuses works and requires a query or filter.
    assert engine.build(st)["ok"] is True
    assert cli.run(["query", "zeta-needle", "--all-statuses", "--brain", str(root)]) == 0
    cli_res = json.loads(capsys.readouterr().out)
    assert len(cli_res["items"]) == 5
    assert cli.run(["query", "--all-statuses", "--brain", str(root)]) == 2
    capsys.readouterr()


def test_review_unmarked_inline_prose_links_default_to_related_to(tmp_path: Path) -> None:
    root = tmp_path / "lateral-prose"
    engine.init_brain(root, name="lateral-prose")
    st = Store(root)
    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)

    st.write(
        "concepts/hub.md",
        (
            b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-20\n"
            b"aliases: [https://example.test/hub]\n---\n\n"
            b"# Hub\n\nLateral mention of [Prose Only](../projects/prose-only.md) and "
            b"[Site](https://example.test/prose-only).\n"
        ),
    )
    st.write(
        "projects/prose-only.md",
        (
            b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n"
            b"aliases: [https://example.test/prose-only]\n---\n\n"
            b"Pre-heading prose link [Hub Pre](../concepts/hub.md).\n\n"
            b"# Prose Only\n\n"
            b"Casual cross-ref to [Hub](../concepts/hub.md) and [Hub URL](https://example.test/hub).\n"
        ),
    )
    st.write(
        "projects/explicit-rel.md",
        (
            b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n"
            b"links:\n"
            b"  - { to: /concepts/hub.md, rel: evidence }\n"
            b"  - { to: /concepts/part.md, rel: part-of }\n"
            b"  - { to: /concepts/owner.md, rel: owner }\n"
            b"  - { to: 'feed:m1', rel: depends-on }\n"
            b"---\n\n"
            b"# Explicit Rel\n\n"
            b"Backed by [Hub](../concepts/hub.md), [Part](../concepts/part.md), "
            b"[Owner](../concepts/owner.md), and [Feed](feed:m1).\n"
        ),
    )
    st.write(
        "concepts/part.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-20\n---\n# Part\n",
    )
    st.write(
        "concepts/owner.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-11-20\n---\n# Owner\n",
    )
    st.write(
        "projects/fm-unmarked.md",
        (
            b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n"
            b"links:\n  - /concepts/hub.md\n---\n\n"
            b"# Frontmatter Unmarked\n\nDeclared dependency in frontmatter.\n"
        ),
    )
    st.write(
        "projects/record-prose.md",
        (
            b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n"
            b"links:\n  - { to: 'feed:m2', rel: related-to }\n---\n\n"
            b"# Record Prose\n\nCites memory [M1](feed:m1) directly.\n"
        ),
    )
    records.ingest(
        st,
        "feed",
        encode(
            [
                {"id": "m1", "title": "M1", "updated": "2026-11-21T10:00:00Z"},
                {"id": "m2", "title": "M2", "updated": "2026-11-22T10:00:00Z"},
            ]
        ),
        now=now,
    )
    assert engine.build(st)["ok"] is True
    assert verify.validate(st)["ok"] is True

    # Compiled note sets meta.rel = "related-to" on unmarked inline prose note/url links (including before H1).
    comp_prose = markdown.compile_note(
        "projects/prose-only.md", st.read("projects/prose-only.md"), brain_name="lateral-prose"
    )
    assert all(lk.get("meta", {}).get("rel") == "related-to" for lk in comp_prose["links"])

    # Unmarked inline prose memory record link stays evidence (no default related-to).
    comp_rec = markdown.compile_note(
        "projects/record-prose.md", st.read("projects/record-prose.md"), brain_name="lateral-prose"
    )
    rec_by_to = {lk["to"]: lk for lk in comp_rec["links"]}
    assert "meta" not in rec_by_to["feed:m1"]
    assert rec_by_to["feed:m2"]["meta"] == {"rel": "related-to"}

    # Review in both SQLite index and JSONL fallback skips unmarked prose note/url links while flagging explicit/fm/record evidence.
    for use_fallback in (False, True):
        if use_fallback:
            st.delete(f".bf/cache/{index.INDEX_NAME}")
        rep = review.review(st, now=now)
        stale_by_ref = {it["ref"]: it for it in rep["stale"]}
        assert "projects/prose-only.md" not in stale_by_ref
        assert "concepts/hub.md" not in stale_by_ref
        assert stale_by_ref["projects/explicit-rel.md"]["newer"] == [
            "concepts/hub.md",
            "concepts/owner.md",
            "concepts/part.md",
            "feed:m1",
        ]
        assert stale_by_ref["projects/fm-unmarked.md"]["newer"] == ["concepts/hub.md"]
        assert stale_by_ref["projects/record-prose.md"]["newer"] == ["feed:m1"]

        # Targeted --ref review agrees.
        tgt = review.review(st, now=now, refs=("projects/prose-only.md", "projects/explicit-rel.md"))
        assert [it["ref"] for it in tgt["stale"]] == ["projects/explicit-rel.md"]

        # Backlinks via bf query --links-to still include unmarked prose links!
        backlinks = {it["ref"] for it in query.query(st, links_to="concepts/hub.md")["items"]}
        assert "projects/prose-only.md" in backlinks

    # Defense-in-depth: pre-compiled legacy `_notes.jsonl` entry with sectioned unmarked note link skips newer_evidence.
    assert review._is_related_link({"to": "concepts/hub.md", "kind": "note", "section": "top"}) is True  # noqa: SLF001
    assert review._is_related_link({"to": "concepts/hub.md", "kind": "note"}) is False  # noqa: SLF001
    assert review._is_related_link({"to": "feed:m1", "kind": "record", "section": "top"}) is False  # noqa: SLF001


def test_read_match_filters_blocks_headings_tables_lists_accents_and_empty_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "read-match"
    engine.init_brain(root, name="read-match")
    st = Store(root)
    st.write(
        "concepts/handbook.md",
        (
            "---\n"
            "type: guide\n"
            "status: stable\n"
            "updated: 2026-12-01\n"
            "---\n\n"
            "# Engineering Handbook\n\n"
            "General welcome paragraph.\n\n"
            "## Café Pricing {#pricing}\n\n"
            "- Pro tier: $20 per seat\n"
            "- Enterprise tier: custom résumé support\n"
            "- Free tier: community only\n\n"
            "### SLA Matrix {#sla}\n\n"
            "| Service | Target | Link |\n"
            "| :--- | :--- | :--- |\n"
            "| Auth | 99.99% | [Auth Spec](https://example.test/secret-url-only) |\n"
            "| Billing | 99.9% | [Billing Spec](https://example.test/billing) |\n\n"
            "## Code Block {#code}\n\n"
            "```python\n"
            "# not a heading\n"
            "def billing_check():\n"
            "    return 'ok'\n"
            "```\n\n"
            "Unrelated closing note.\n"
        ).encode(),
    )
    assert engine.build(st)["ok"] is True

    # Accent-folded multi-term match splitting across enclosing heading + list item.
    m_price = reader.read_target(st, "concepts/handbook.md", fmt="text", match="cafe pro")
    assert "## Café Pricing {#pricing}" in m_price
    assert "- Pro tier: $20 per seat" in m_price
    assert "Enterprise tier" not in m_price
    assert "Free tier" not in m_price
    assert "General welcome" not in m_price
    assert "matches=1" in m_price

    # Accent folding works on résumé -> resume.
    m_resume = reader.read_target(st, "concepts/handbook.md", fmt="json", match="resume")
    assert m_resume["match"] == "resume"
    assert m_resume["match_count"] == 1
    assert "Enterprise tier" in m_resume["record"]["text"]
    assert "Pro tier" not in m_resume["record"]["text"]

    # Table row matching preserves table header + separator + only matching row, plus enclosing headings.
    m_tbl = reader.read_target(st, "concepts/handbook.md", fmt="text", match="auth")
    assert "## Café Pricing {#pricing}" in m_tbl
    assert "### SLA Matrix {#sla}" in m_tbl
    assert "| Service | Target | Link |" in m_tbl
    assert "| Auth | 99.99%" in m_tbl
    assert "| Billing |" not in m_tbl

    # Section read + --match + --no-urls: URL-only token does not match when --no-urls strips it.
    m_url_kept = reader.read_target(st, "concepts/handbook.md#sla", fmt="json", match="secret url")
    assert m_url_kept["match_count"] == 1
    m_url_stripped = reader.read_target(st, "concepts/handbook.md#sla", fmt="json", match="secret url", no_urls=True)
    assert m_url_stripped["match_count"] == 0
    assert m_url_stripped["text"] == ""

    # Section read + --no-urls + --match keeps clean table without URLs.
    m_sec_clean = reader.read_target(st, "concepts/handbook.md#sla", fmt="text", match="billing", no_urls=True)
    assert "| Billing | 99.9% | Billing Spec |" in m_sec_clean
    assert "https://example.test" not in m_sec_clean

    # Code fence stays intact as one block and respects --max-bytes.
    m_code = reader.read_target(st, "concepts/handbook.md", fmt="raw", match="billing_check")
    assert "```python" in m_code
    assert "return 'ok'" in m_code
    m_capped = reader.read_target(st, "concepts/handbook.md", fmt="text", match="billing", max_bytes=120)
    assert len(m_capped.encode("utf-8")) <= 120

    # Zero matches reported cleanly across JSON, text, and raw (exit 0).
    assert cli.run(["read", "concepts/handbook.md", "--match", "nonexistent-needle", "--brain", str(root)]) == 0
    zero_json = json.loads(capsys.readouterr().out)
    assert (zero_json["ok"], zero_json["match"], zero_json["match_count"], zero_json["record"]["text"]) == (
        True,
        "nonexistent-needle",
        0,
        "",
    )

    assert (
        cli.run(
            ["read", "concepts/handbook.md", "--format", "text", "--match", "nonexistent-needle", "--brain", str(root)]
        )
        == 0
    )
    zero_txt = capsys.readouterr().out
    assert "no blocks matched 'nonexistent-needle'" in zero_txt

    assert (
        cli.run(
            ["read", "concepts/handbook.md", "--format", "raw", "--match", "nonexistent-needle", "--brain", str(root)]
        )
        == 0
    )
    zero_raw = capsys.readouterr()
    assert zero_raw.out == ""
    assert "no blocks matched 'nonexistent-needle'" in zero_raw.err

    # Heading-only match emits the matching heading without dumping unrelated child blocks.
    m_head_only = reader.read_target(st, "concepts/handbook.md", fmt="json", match="handbook")
    assert m_head_only["match_count"] == 1
    assert m_head_only["record"]["text"] == "# Engineering Handbook"

    # Memory record and bundle attachment support --match and --no-urls cleanly.
    records.ingest(
        st,
        "memos",
        encode([{"id": "m1", "title": "Memo", "text": "See [Docs](https://example.test/x).\n\nKeep alpha detail."}]),
    )
    mem_match = reader.read_target(st, "memos:m1", fmt="text", match="alpha", no_urls=True)
    assert "Keep alpha detail." in mem_match
    assert "Docs" not in mem_match
    assert "matches=1" in mem_match

    # Invalid --match inputs fail closed with exit 2.
    for bad_args in (
        ["read", "concepts/handbook.md", "--match", "   ", "--brain", str(root)],
        ["read", "concepts/handbook.md", "--match", "---", "--brain", str(root)],
        ["read", "concepts/handbook.md", "--outline", "--match", "pro", "--brain", str(root)],
    ):
        assert cli.run(bad_args) == 2
        capsys.readouterr()
    with pytest.raises(InputError):
        reader.validate_read_args("concepts/handbook.md", match="")
    with pytest.raises(Error):
        reader.read_target(st, "concepts/missing.md", match="pro")


def test_reader_filter_edge_cases_and_bundle_file_matching(tmp_path: Path) -> None:
    from bf.reader_filter import filter_matching_blocks, strip_markdown_urls

    # Unclosed backticks, unclosed brackets/destinations, quoted titles, escaped brackets, and autolink punctuation.
    assert strip_markdown_urls("") == ""
    assert strip_markdown_urls("Unclosed `tick and [open and [bad](unclosed and [a](<unclosed") == (
        "Unclosed `tick and [open and [bad](unclosed and [a](<unclosed"
    )
    assert strip_markdown_urls(r'See [Esc \[ok\]](https://example.test "title") and <https://example.test>.') == (
        r"See Esc \[ok\] and."
    )
    assert strip_markdown_urls("Use ``double `tick` [keep](https://x)`` here.") == (
        "Use ``double `tick` [keep](https://x)`` here."
    )

    # Setext heading, prefix* and "quoted phrase" matching, table-header-only match, and list continuations.
    doc = (
        "Setext Overview\n"
        "===============\n\n"
        "- Primary item\n"
        "  continued detail about calibration\n"
        "- Secondary item\n\n"
        "| Telemetry | Status |\n"
        "| --- | --- |\n"
        "| Metrics | green |\n"
    )
    m_pref, cnt_pref = filter_matching_blocks(doc, 'calibrat* "continued detail"')
    assert cnt_pref == 1
    assert "Setext Overview" in m_pref
    assert "- Primary item\n  continued detail about calibration" in m_pref
    assert "Secondary item" not in m_pref

    m_th, cnt_th = filter_matching_blocks(doc, "telemetry")
    assert cnt_th == 1
    assert "| Telemetry | Status |" in m_th
    assert "| Metrics |" not in m_th

    assert filter_matching_blocks("", "anything") == ("", 0)

    # Bundle attachment file + section raw zero-match + note JSON --no-urls.
    root = tmp_path / "edge-read"
    engine.init_brain(root, name="edge-read")
    st = Store(root)
    st.write(
        "actions/b/index.md", b"---\ntype: action\nstatus: open\ncreated: 2026-12-01\n---\n# B\n\n## S {#s}\n\nHi.\n"
    )
    st.write("actions/b/raw.txt", b"See [Doc](https://example.test/doc).\n\nSecond needle block.\n")
    assert engine.build(st)["ok"] is True

    assert "Second needle block." in reader.read_target(st, "actions/b/raw.txt", fmt="text", match="needle")
    assert "no blocks matched" in reader.read_target(st, "actions/b/raw.txt", fmt="text", match="absent")
    assert reader.read_target(st, "actions/b/raw.txt", fmt="raw", no_urls=True).startswith("See Doc.")
    assert reader.read_target(st, "actions/b/index.md#s", fmt="raw", match="absent") == ""
    assert reader.read_target(st, "actions/b/index.md", fmt="json", no_urls=True)["kind"] == "note"


def test_reader_filter_link_map_replace_and_spec_parser() -> None:
    from bf.reader_filter import extract_link_map, extract_ref_defs, parse_link_spec, replace_markdown_urls_with_ids

    assert extract_link_map("") == {}
    assert extract_ref_defs("") == {}
    assert replace_markdown_urls_with_ids("", {}) == ""
    assert extract_link_map(r"[Esc](https://example.test/a\)b)") == {"1": r"https://example.test/a\)b"}

    body = (
        "# [Guide Home](https://example.test/home)\n\n"
        'See [Design Doc](https://example.test/wiki/Spec_(v2) "Spec") and '
        "[Welcome](../concepts/welcome.md#conventions) plus "
        "[Angle](<https://example.test/a b>) and [Ref Doc][r1] and [r2][].\n\n"
        "Duplicate [Home Again](https://example.test/home) and autolink <https://example.test/raw> "
        "plus <http://example.test/plain> and <mailto:ops@example.test>.\n\n"
        "![Architecture diagram](https://example.test/arch.png)\n\n"
        "- [ ] Keep checkbox and [Task](https://example.test/task) and [`code`](https://example.test/c) and [Empty]()\n"
        "- Inline code `[keep](https://example.test/in-code)` and `<https://example.test/in-code>` stay intact.\n\n"
        "| Item | Link |\n"
        "| :--- | :--- |\n"
        "| Spec | [API](https://example.test/api) |\n\n"
        "```markdown\n"
        "See [Fenced](https://example.test/fenced) and <https://example.test/fenced2>.\n"
        "```\n\n"
        "~~~text\n"
        "[Tilde](https://example.test/tilde)\n"
        "~~~\n\n"
        '[r1]: https://example.test/ref-one "Ref Title"\n'
        "[r2]: <https://example.test/ref two>\n"
        "[unused]: https://example.test/unused\n"
    )

    lmap = extract_link_map(body)
    assert lmap == {
        "1": "https://example.test/home",
        "2": "https://example.test/wiki/Spec_(v2)",
        "3": "../concepts/welcome.md#conventions",
        "4": "https://example.test/a b",
        "5": "https://example.test/ref-one",
        "6": "https://example.test/ref two",
        "7": "https://example.test/raw",
        "8": "http://example.test/plain",
        "9": "mailto:ops@example.test",
        "10": "https://example.test/arch.png",
        "11": "https://example.test/task",
        "12": "https://example.test/c",
        "13": "https://example.test/api",
    }

    replaced = replace_markdown_urls_with_ids(body, lmap)
    assert "# [Guide Home][1]" in replaced
    assert "See [Design Doc][2] and [Welcome][3] plus [Angle][4] and [Ref Doc][5] and [r2][6]." in replaced
    assert "{rel=" not in replaced
    assert "Duplicate [Home Again][1] and autolink [7] plus [8] and [9]." in replaced
    assert "![Architecture diagram][10]" in replaced
    assert "- [ ] Keep checkbox and [Task][11] and [`code`][12] and [Empty]()" in replaced
    assert "`[keep](https://example.test/in-code)`" in replaced
    assert "`<https://example.test/in-code>`" in replaced
    assert "| Spec | [API][13] |" in replaced
    assert "See [Fenced](https://example.test/fenced) and <https://example.test/fenced2>." in replaced
    assert "[Tilde](https://example.test/tilde)" in replaced
    assert "[r1]:" not in replaced
    assert "[unused]:" not in replaced

    # Partial link_map preserves unmatched links verbatim.
    partial = replace_markdown_urls_with_ids(
        "Keep [A](https://example.test/a) and [B](https://example.test/b) and <https://example.test/c>.",
        {"1": "https://example.test/a"},
    )
    assert partial == "Keep [A][1] and [B](https://example.test/b) and <https://example.test/c>."

    # parse_link_spec valid inputs.
    assert parse_link_spec("all") is None
    assert parse_link_spec(" ALL ") is None
    assert parse_link_spec("1") == {1}
    assert parse_link_spec("1, 4, 10-12") == {1, 4, 10, 11, 12}
    assert parse_link_spec("3-3,1,3") == {1, 3}
    assert len(parse_link_spec("1-10000") or set()) == 10_000

    # parse_link_spec invalid inputs raise ValueError.
    for bad in (
        "",
        "   ",
        "0",
        "-1",
        "0-3",
        "5-2",
        "1,",
        ",1",
        "1,,2",
        "abc",
        "all,1",
        "1-2-3",
        "1-10001",
        "1-6000,6001-10001",
    ):
        with pytest.raises(ValueError, match=r"."):
            parse_link_spec(bad)


def test_read_link_ids_and_lazy_links_resolution(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "link-ids"
    sib = tmp_path / "sib-brain"
    engine.init_brain(root, name="link-ids")
    engine.init_brain(sib, name="sib-brain")
    st = Store(root)
    st_sib = Store(sib)
    st.write(
        "bf.yaml",
        (
            f"version: 23\nname: link-ids\nbrains:\n  sib: {sib}\nviews:\n  public:\n    notes: [concepts/guide.md]\n"
        ).encode(),
    )
    st_sib.write(
        "concepts/policy.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-12-01\n---\n# Policy\n\nRead [Rule](https://example.test/rule).\n",
    )
    st.write(
        "concepts/guide.md",
        (
            b"---\n"
            b"type: guide\n"
            b"status: stable\n"
            b"updated: 2026-12-01\n"
            b"aliases: [guide-alias]\n"
            b"url: https://example.test/guide\n"
            b"links:\n"
            b"  - /concepts/welcome.md\n"
            b"  - https://example.test/fm-ext\n"
            b"---\n\n"
            b"# [Guide Home](https://example.test/home)\n\n"
            b"## Intro {#intro}\n\n"
            b"See [Spec](https://example.test/spec) and [Ref][r1].\n\n"
            b"## Details {#details}\n\n"
            b"Repeat [Spec Again](https://example.test/spec) and [Secret](https://example.test/secret-url-only) "
            b"plus [Ref Bottom][r1] and <https://example.test/auto>.\n\n"
            b"```python\n"
            b"# [Fenced](https://example.test/fenced)\n"
            b"```\n\n"
            b"[r1]: https://example.test/ref-one\n"
        ),
    )
    st.write(
        "concepts/empty.md",
        b"---\ntype: concept\nstatus: stable\nupdated: 2026-12-01\n---\n# Empty Note\n\nNo links here.\n",
    )
    st.write(
        "actions/b/index.md",
        b"---\ntype: action\nstatus: open\ncreated: 2026-12-01\n---\n# Bundle\n",
    )
    st.write("actions/b/raw.txt", b"Attachment [Doc](https://example.test/att).\n")
    records.ingest(
        st,
        "memos",
        encode([{"id": "m1", "title": "Memo", "text": "See [Memo Link](https://example.test/memo)."}]),
    )
    assert engine.build(st)["ok"] is True

    # Write an unbuilt note AFTER bf build to confirm --links and --link-ids work on plain unbuilt .md files.
    st.write(
        "concepts/unbuilt.md",
        b"# Unbuilt\n\nCheck [Fresh](https://example.test/fresh) and <https://example.test/fresh2>.\n",
    )

    # Full-note --link-ids in text mode: omits url= and external fm_links, keeps internal links, shows links_count=5.
    txt = reader.read_target(st, "concepts/guide.md", fmt="text", link_ids=True)
    assert "# [Guide Home][1]" in txt
    assert "See [Spec][2] and [Ref][3]." in txt
    assert "Repeat [Spec Again][2] and [Secret][4] plus [Ref Bottom][3] and [5]." in txt
    assert "# [Fenced](https://example.test/fenced)" in txt
    assert "[r1]:" not in txt
    assert "url=https://example.test/guide" not in txt
    assert "https://example.test/fm-ext" not in txt
    assert "links=concepts/welcome.md" in txt
    assert "links_count=5" in txt

    # Full-note --link-ids in JSON and raw modes.
    js = reader.read_target(st, "concepts/guide.md", fmt="json", link_ids=True)
    assert js["links_count"] == 5
    assert "[Guide Home][1]" in js["record"]["text"]
    assert "headings" not in js["record"]
    raw_lid = reader.read_target(st, "concepts/guide.md", fmt="raw", link_ids=True)
    assert "url: https://example.test/guide" in raw_lid
    assert "Repeat [Spec Again][2] and [Secret][4]" in raw_lid
    assert "[r1]:" not in raw_lid

    # #anchor section keeps canonical note-wide IDs (including [r1] defined at bottom of full note!).
    sec_js = reader.read_target(st, "concepts/guide.md#details", fmt="json", link_ids=True)
    assert sec_js["links_count"] == 4
    assert "Repeat [Spec Again][2] and [Secret][4] plus [Ref Bottom][3] and [5]." in sec_js["text"]
    sec_txt = reader.read_target(st, "concepts/guide.md#details", fmt="text", link_ids=True)
    assert "links_count=4" in sec_txt
    assert "[Ref Bottom][3]" in sec_txt
    sec_raw = reader.read_target(st, "concepts/guide.md#details", fmt="raw", link_ids=True)
    assert "[Ref Bottom][3]" in sec_raw

    # --link-ids composes with --match: stripped URL tokens do not false-match, matched block keeps [label][N].
    m_no_hit = reader.read_target(st, "concepts/guide.md#details", fmt="json", link_ids=True, match="secret-url-only")
    assert m_no_hit["match_count"] == 0
    assert m_no_hit["text"] == ""
    m_hit = reader.read_target(st, "concepts/guide.md", fmt="json", link_ids=True, match="repeat")
    assert m_hit["match_count"] == 1
    assert "[Spec Again][2]" in m_hit["record"]["text"]
    assert "[Ref Bottom][3]" in m_hit["record"]["text"]
    m_raw = reader.read_target(st, "concepts/guide.md", fmt="raw", link_ids=True, match="repeat")
    assert "[Spec Again][2]" in m_raw

    # --links all on full note across json, text, raw.
    all_js = reader.read_target(st, "concepts/guide.md", fmt="json", links="all")
    assert all_js["ok"] is True
    assert all_js["kind"] == "note"
    assert all_js["ref"] == "concepts/guide.md"
    assert all_js["links"] == {
        "1": "https://example.test/home",
        "2": "https://example.test/spec",
        "3": "https://example.test/ref-one",
        "4": "https://example.test/secret-url-only",
        "5": "https://example.test/auto",
    }
    assert "missing_ids" not in all_js

    all_txt = reader.read_target(st, "concepts/guide.md", fmt="text", links="all")
    assert "Guide Home  concepts/guide.md\n" in all_txt
    assert "  [1] https://example.test/home\n" in all_txt
    assert "  [5] https://example.test/auto\n" in all_txt

    all_raw = reader.read_target(st, "concepts/guide.md", fmt="raw", links="all")
    assert all_raw == (
        "[1] https://example.test/home\n"
        "[2] https://example.test/spec\n"
        "[3] https://example.test/ref-one\n"
        "[4] https://example.test/secret-url-only\n"
        "[5] https://example.test/auto\n"
    )

    # --links all on #anchor returns only section links with canonical note-wide IDs!
    sec_links = reader.read_target(st, "concepts/guide.md#details", fmt="json", links="all")
    assert sec_links["kind"] == "section"
    assert sec_links["anchor"] == "details"
    assert sec_links["links"] == {
        "2": "https://example.test/spec",
        "3": "https://example.test/ref-one",
        "4": "https://example.test/secret-url-only",
        "5": "https://example.test/auto",
    }

    # Specific IDs/ranges + missing IDs (on full note and on #anchor).
    sub_js = reader.read_target(st, "concepts/guide.md#details", fmt="json", links="1,3-4,99")
    assert sub_js["links"] == {
        "1": "https://example.test/home",
        "3": "https://example.test/ref-one",
        "4": "https://example.test/secret-url-only",
    }
    assert sub_js["missing_ids"] == [99]

    sub_txt = reader.read_target(st, "concepts/guide.md", fmt="text", links="1,99")
    assert "  [1] https://example.test/home\n" in sub_txt
    assert "  (missing ids: 99)\n" in sub_txt

    none_txt = reader.read_target(st, "concepts/guide.md", fmt="text", links="99")
    assert "(no links matched)" in none_txt
    assert "(missing ids: 99)" in none_txt

    empty_js = reader.read_target(st, "concepts/empty.md", fmt="json", links="all")
    assert empty_js["links"] == {}
    assert "missing_ids" not in empty_js
    assert "(no links matched)" in reader.read_target(st, "concepts/empty.md", fmt="text", links="all")
    assert reader.read_target(st, "concepts/empty.md", fmt="raw", links="all") == ""

    # Works on unbuilt .md note, note alias, bundle attachment file, and cross-brain URI.
    unbuilt = reader.read_target(st, "concepts/unbuilt.md", fmt="json", links="all")
    assert unbuilt["links"] == {"1": "https://example.test/fresh", "2": "https://example.test/fresh2"}
    assert reader.read_target(st, "guide-alias", fmt="json", links="1")["links"] == {"1": "https://example.test/home"}
    assert reader.read_target(st, "actions/b/raw.txt", fmt="json", links="all")["links"] == {
        "1": "https://example.test/att"
    }
    assert "links_count=1" in reader.read_target(st, "actions/b/raw.txt", fmt="text", link_ids=True)
    with pytest.raises(Error, match="missing anchor"):
        reader.read_target(st, "actions/b/raw.txt#missing", fmt="json", links="all")
    assert reader.read_target(st, "sib/concepts/policy.md", fmt="json", links="all")["links"] == {
        "1": "https://example.test/rule"
    }

    # --max-bytes works cleanly with --links json and text (including tight envelope drop).
    capped_js = reader.read_target(st, "concepts/guide.md", fmt="json", links="all", max_bytes=210)
    assert capped_js["truncated"] is True
    assert len(capped_js["links"]) < 5
    tight_js = reader.read_target(st, "concepts/guide.md", fmt="json", links="99", max_bytes=120)
    assert tight_js["truncated"] is True
    assert "missing_ids" not in tight_js

    # CLI batch reads, --view confinement, and raw missing-id stderr warning.
    assert (
        cli.run(
            ["read", "concepts/guide.md", "concepts/unbuilt.md", "--links", "1", "-f", "text", "--brain", str(root)]
        )
        == 0
    )
    batch_txt = capsys.readouterr().out
    assert "[1] https://example.test/home" in batch_txt
    assert "[1] https://example.test/fresh" in batch_txt

    assert (
        cli.run(
            [
                "read",
                "concepts/guide.md",
                "concepts/unbuilt.md",
                "--link-ids",
                "-f",
                "text",
                "--brain",
                str(root),
            ]
        )
        == 0
    )
    batch_lid = capsys.readouterr().out
    assert "[Guide Home][1]" in batch_lid
    assert "[Fresh][1]" in batch_lid

    assert cli.run(["read", "concepts/guide.md", "--links", "1,99", "-f", "raw", "--brain", str(root)]) == 0
    raw_cap = capsys.readouterr()
    assert raw_cap.out == "[1] https://example.test/home\n"
    assert "99" in raw_cap.err

    # --view allows allowlisted note and rejects out-of-view note with exit 2.
    assert cli.run(["read", "concepts/guide.md", "--links", "1", "--view", "public", "--brain", str(root)]) == 0
    capsys.readouterr()
    assert cli.run(["read", "concepts/empty.md", "--links", "all", "--view", "public", "--brain", str(root)]) == 2
    capsys.readouterr()
    assert cli.run(["read", "concepts/empty.md", "--link-ids", "--view", "public", "--brain", str(root)]) == 2
    capsys.readouterr()

    # Memory record supports --link-ids, fails closed with exit 2 on --links.
    mem_lid = reader.read_target(st, "memos:m1", fmt="json", link_ids=True)
    assert "[Memo Link][1]" in mem_lid["record"]["text"]
    assert cli.run(["read", "memos:m1", "--links", "all", "--brain", str(root)]) == 2
    capsys.readouterr()

    # All invalid combinations & malformed specs fail closed with exit 2.
    for bad_args in (
        ["read", "concepts/guide.md", "--link-ids", "--no-urls", "--brain", str(root)],
        ["read", "concepts/guide.md", "--link-ids", "--outline", "--brain", str(root)],
        ["read", "concepts/guide.md", "--link-ids", "--links", "all", "--brain", str(root)],
        ["read", "concepts/guide.md", "--links", "all", "--outline", "--brain", str(root)],
        ["read", "concepts/guide.md", "--links", "all", "--no-urls", "--brain", str(root)],
        ["read", "concepts/guide.md", "--links", "all", "--match", "spec", "--brain", str(root)],
        ["read", "concepts/guide.md", "--links", "all", "--full", "--brain", str(root)],
        ["read", "concepts/guide.md", "--links", "", "--brain", str(root)],
        ["read", "concepts/guide.md", "--links", "0", "--brain", str(root)],
        ["read", "concepts/guide.md", "--links", "5-2", "--brain", str(root)],
        ["read", "concepts/guide.md", "--links", "1-10001", "--brain", str(root)],
        ["read", "concepts/guide.md", "concepts/empty.md", "--links", "1", "-f", "raw", "--brain", str(root)],
    ):
        assert cli.run(bad_args) == 2, f"expected exit 2 for {bad_args}"
        capsys.readouterr()


def test_render_read_text_formats_meta_outline_section_record_and_batch_edges() -> None:
    """Cover `render_read` text formatting across meta, outline, links, section, memory attributes, and batch edges."""
    meta_out = render_read.format_read_text(
        {
            "kind": "meta",
            "ref": "concepts/m.md",
            "target_kind": "note",
            "title": "Meta Title",
            "bytes": 512,
            "metadata": {
                "type": "concept",
                "status": "stable",
                "trust": "generated",
                "generated": "2026-12-01",
                "links_count": 2,
                "sources_count": 1,
                "description": "Short summary",
                "resource": "https://example.test/res",
                "tags": ["ops", "bf"],
                "owner": "alice",
            },
        },
        color=False,
    )
    for token in (
        "generated=2026-12-01",
        "links=2",
        "sources=1",
        "Short summary",
        "resource=https://example.test/res",
        "tags=ops,bf",
        "owner=alice",
    ):
        assert token in meta_out

    outline_out = render_read.format_read_text(
        {
            "kind": "outline",
            "ref": "concepts/o.md",
            "target_kind": "note",
            "title": "Doc",
            "created": "2026-11-01",
            "resource": "issues:9",
            "lines": 10,
            "bytes": 120,
            "headings": [
                {"level": 1, "id": "doc", "title": "Doc", "lines": 10, "bytes": 120},
                "skip-non-mapping",
                {"level": 2, "id": "sec", "title": "Section", "lines": 4, "bytes": 40},
            ],
        },
        color=False,
    )
    assert "created=2026-11-01" in outline_out
    assert "resource=issues:9" in outline_out
    assert "#doc" not in outline_out
    assert "#sec" in outline_out

    links_empty = render_read.format_read_text(
        {"kind": "note", "ref": "concepts/x.md", "links": {}, "missing_ids": [9]},
        color=False,
    )
    assert "(no links matched)" in links_empty
    assert "missing ids: 9" in links_empty

    sec_out = render_read.format_read_text(
        {
            "kind": "section",
            "ref": "concepts/s.md",
            "anchor": "a",
            "heading": {"title": "Alpha"},
            "text": "",
            "match": "needle",
            "subheadings": ["ignore-non-mapping", {"level": 3, "id": "b", "title": "Beta", "lines": 2, "bytes": 15}],
        },
        color=False,
    )
    assert "no blocks matched" in sec_out
    assert "#b  Beta" in sec_out

    mem_attrs = {f"k{i}": f"v{i}" for i in range(10)}
    mem_out = render_read.format_read_text(
        {
            "kind": "memory",
            "ref": "src:1",
            "record": {
                "title": "Item",
                "url": "https://example.test/item",
                "resource": "concepts/s.md",
                "description": "Desc",
                "verified": [{"by": "human", "at": "2026-12-01"}],
                "attributes": mem_attrs,
                "links": ["", "https://example.test/ext"],
                "text": "Body",
            },
        },
        no_urls=True,
        color=False,
    )
    assert "trust=machine-confirmed" in mem_out
    assert "https://example.test/item" not in mem_out
    assert "links=" not in mem_out
    assert "k0=v0" in mem_out
    assert "k9=v9" not in mem_out

    # Unfiltered note renders url/resource/description and generated dict date cleanly.
    note_plain = render_read.format_read_text(
        {
            "kind": "note",
            "ref": "concepts/p.md",
            "record": {
                "title": "Plain",
                "url": "https://example.test/p",
                "resource": "src:1",
                "description": "Note desc",
                "generated": {"by": "bot", "at": "2026-12-02"},
                "text": "Hello",
            },
        },
        color=False,
    )
    assert "url=https://example.test/p" in note_plain
    assert "generated=2026-12-02" in note_plain

    batch_out = render_read.format_read_batch_text(
        {
            "results": [
                "skip-non-mapping",
                {"ok": True, "kind": "file", "ref": "actions/b/raw.txt", "text": "abcdef"},
                {"ok": False, "target": "missing:1", "error": "not found"},
            ]
        },
        cap_item=lambda s: s.replace("abcdef", "abc..."),
        color=False,
    )
    assert "abc..." in batch_out
    assert "ERROR  missing:1  not found" in batch_out
