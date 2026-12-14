"""Tests for token-lean `bf read` (`--no-urls`, `--match`, compact `sources`), closed-action `bf query`, and lateral prose links in `bf review`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bf import cli, engine, index, markdown, query, reader, records, review, verify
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
            b"  - bf:///concepts/welcome.md\n"
            b"  - https://example.test/ext\n"
            b"---\n\n"
            b"# [Guide Home](https://example.test/home)\n\n"
            b"Read [Design Doc](https://example.test/wiki/Spec_(v2)) and "
            b"[Welcome](../concepts/welcome.md#conventions){rel=cites} plus "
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
    assert "{rel=cites}" not in txt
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
            b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n---\n\n"
            b"# Explicit Rel\n\n"
            b"Backed by [Hub](../concepts/hub.md){rel=evidence}, [Part](../concepts/part.md){rel=part-of}, "
            b"[Owner](../concepts/owner.md){rel=owner}, and [Feed](feed:m1){rel=depends-on}.\n"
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
            b"links:\n  - bf:///concepts/hub.md\n---\n\n"
            b"# Frontmatter Unmarked\n\nDeclared dependency in frontmatter.\n"
        ),
    )
    st.write(
        "projects/record-prose.md",
        (
            b"---\ntype: project\nstatus: active\nupdated: 2026-11-10\n---\n\n"
            b"# Record Prose\n\nCites memory [M1](feed:m1) directly and [M2](feed:m2){rel=related-to} laterally.\n"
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
