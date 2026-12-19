"""Black-box acceptance specs for offline search, reading, outlines, review, status, and FTS5 cache fallback."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import allure
from tests.acceptance.harness import BfCli, py_run, tree_snapshot, write_bf_yaml, write_note, write_text

pytestmark = allure.feature("Retrieval")


@allure.story("Ranked search and backlinks")
class TestRankedSearchAndBacklinks:
    @allure.title("Excluded source is hidden by default and returned with --all-sources")
    def test_excluded_source_hidden_until_requested(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`sources.<name>.search: exclude` MUST omit noisy feeds from default search while exposing them via `--all-sources`."""
        write_bf_yaml(fresh_brain, "sources:\n  rss-feeds:\n    search: exclude\n")
        bf_cli.ok(
            "ingest",
            "rss-feeds",
            stdin=json.dumps([{"id": "1", "title": "Launch feed", "text": "Quantumlaunch release"}]),
            brain=fresh_brain,
        )

        with allure.step("Query default scope vs --all-sources"):
            default_q = bf_cli.ok_json("query", "Quantumlaunch", brain=fresh_brain)
            all_q = bf_cli.ok_json("query", "Quantumlaunch", "--all-sources", brain=fresh_brain)

        assert default_q["count"] == 0
        assert default_q["excluded_count"] >= 1
        assert [r["ref"] for r in all_q["items"]] == ["rss-feeds:1"]

    @allure.title("Closed actions are hidden by default until scoped, status-filtered, or --all-statuses is passed")
    def test_closed_actions_hidden_until_requested(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf query` MUST skip `actions/` notes with `status: done|cancelled` unless `-s actions`, `--status`, or `--all-statuses` is set."""
        write_note(
            fresh_brain,
            "actions/open-item.md",
            "# Open item\n\nClosedActionNeedle active.\n",
            ntype="action",
            status="open",
        )
        write_note(
            fresh_brain,
            "actions/done-item.md",
            "# Done item\n\nClosedActionNeedle finished.\n",
            ntype="action",
            status="done",
        )
        write_note(
            fresh_brain,
            "actions/cancelled-item.md",
            "# Cancelled item\n\nClosedActionNeedle dropped.\n",
            ntype="action",
            status="cancelled",
        )
        bf_cli.ok("build", brain=fresh_brain)

        default_refs = {r["ref"] for r in bf_cli.ok_json("query", "ClosedActionNeedle", brain=fresh_brain)["items"]}
        assert default_refs == {"actions/open-item.md"}

        scoped_refs = {
            r["ref"] for r in bf_cli.ok_json("query", "ClosedActionNeedle", "-s", "actions", brain=fresh_brain)["items"]
        }
        assert scoped_refs == {"actions/open-item.md", "actions/done-item.md", "actions/cancelled-item.md"}

        status_refs = {
            r["ref"]
            for r in bf_cli.ok_json("query", "ClosedActionNeedle", "--status", "done", brain=fresh_brain)["items"]
        }
        assert status_refs == {"actions/done-item.md"}

        all_refs = {
            r["ref"]
            for r in bf_cli.ok_json("query", "ClosedActionNeedle", "--all-statuses", brain=fresh_brain)["items"]
        }
        assert all_refs == {"actions/open-item.md", "actions/done-item.md", "actions/cancelled-item.md"}

    @allure.title("Upper date bound filters dated records across FTS5 and JSONL fallback and rejects inverted ranges")
    def test_since_until_date_bounds_and_inverted_range(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`--since`/`--until` MUST include records in `[since, until]`, exclude undated records, and exit `2` when inverted."""
        records = [
            {"id": "early", "title": "Milestone", "text": "datedbound", "created": "2026-09-15T10:00:00Z"},
            {"id": "inside", "title": "Milestone", "text": "datedbound", "created": "2026-10-15T10:00:00Z"},
            {"id": "late", "title": "Milestone", "text": "datedbound", "created": "2026-11-15T10:00:00Z"},
            {"id": "undated", "title": "Milestone", "text": "datedbound"},
        ]
        bf_cli.ok("ingest", "logbook", stdin=json.dumps(records), brain=fresh_brain)
        bf_cli.ok("build", brain=fresh_brain)

        with allure.step("Query bounded range via FTS5 cache"):
            fts = bf_cli.ok_json(
                "query", "datedbound", "--since", "2026-10-01", "--until", "2026-11-01", brain=fresh_brain
            )
            assert [r["ref"] for r in fts["items"]] == ["logbook:inside"]

        with allure.step("Verify identical bounds via read-only JSONL fallback"):
            shutil.rmtree(fresh_brain / ".bf" / "cache")
            fallback = bf_cli.ok_json(
                "query", "datedbound", "--since", "2026-10-01", "--until", "2026-11-01", brain=fresh_brain
            )
            assert [r["ref"] for r in fallback["items"]] == ["logbook:inside"]

        with allure.step("Reject inverted --since > --until with exit 2"):
            inverted = bf_cli.run(
                "query", "datedbound", "--since", "2026-11-01", "--until", "2026-10-01", brain=fresh_brain
            )
            assert inverted.returncode == 2

    @allure.title("Repeatable scopes search a union of note folders and memory sources")
    def test_repeatable_scopes_union_and_kind_conflict(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`-s/--scope` MUST accept multiple note/memory scopes across FTS5 and fallback and exit `2` on `--kind` conflicts."""
        write_note(
            fresh_brain,
            "projects/q4.md",
            "# Q4\n\nBudgetunion note.\n",
            ntype="project",
            status="active",
            created="2026-10-05",
            updated="2026-10-05",
        )
        bf_cli.ok(
            "ingest",
            "gmail",
            stdin=json.dumps([{"id": "m1", "title": "Mail", "text": "Budgetunion message"}]),
            brain=fresh_brain,
        )
        bf_cli.ok(
            "ingest",
            "other",
            stdin=json.dumps([{"id": "o1", "title": "Other", "text": "Budgetunion ignored"}]),
            brain=fresh_brain,
        )
        bf_cli.ok("build", brain=fresh_brain)

        with allure.step("Query union -s projects -s gmail via FTS5"):
            res = bf_cli.ok_json("query", "Budgetunion", "-s", "projects", "-s", "gmail", brain=fresh_brain)
            refs = [r["ref"] for r in res["items"]]
            assert refs[0] == "projects/q4.md"  # curated note boosted ahead of memory
            assert set(refs) == {"projects/q4.md", "gmail:m1"}

        with allure.step("Query same union via JSONL fallback"):
            shutil.rmtree(fresh_brain / ".bf" / "cache")
            fb = bf_cli.ok_json("query", "Budgetunion", "-s", "projects", "-s", "gmail", brain=fresh_brain)
            assert {r["ref"] for r in fb["items"]} == {"projects/q4.md", "gmail:m1"}

        with allure.step("Reject conflicting --kind memory with -s projects"):
            conflict = bf_cli.run("query", "Budgetunion", "--kind", "memory", "-s", "projects", brain=fresh_brain)
            assert conflict.returncode == 2

    @allure.title("Whole-note H1 heading is omitted from query anchor while H2 section returns its anchor")
    def test_h1_omitted_from_query_anchor(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf query` MUST emit section anchors only for `level >= 2` headings, never whole-note H1 intros."""
        write_note(
            fresh_brain,
            "projects/launch.md",
            (
                "# Launch\n\n"
                "UniqueIntroToken appears only in the H1 intro.\n\n"
                "## Decision {#decision}\n\n"
                "UniqueSectionToken appears inside the H2 decision section.\n"
            ),
            ntype="project",
            status="active",
            created="2026-10-05",
            updated="2026-10-05",
        )
        bf_cli.ok("build", brain=fresh_brain)

        h1_hit = bf_cli.ok_json("query", "UniqueIntroToken", brain=fresh_brain)["items"][0]
        h2_hit = bf_cli.ok_json("query", "UniqueSectionToken", brain=fresh_brain)["items"][0]
        assert "anchor" not in h1_hit
        assert h2_hit["anchor"] == "decision"


@allure.story("Uniform bounded reading and outlines")
class TestBoundedReadingAndOutlines:
    @allure.title("Outline inspects heading sizes without loading body text")
    def test_outline_emits_heading_sizes_without_text(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf read --outline` MUST emit `"kind": "outline"` with heading `lines`/`bytes` and no `text` field."""
        payload = bf_cli.ok_json("read", "concepts/welcome.md", "--outline", brain=fresh_brain)
        assert payload["ok"] is True
        assert payload["kind"] == "outline"
        assert "text" not in payload
        assert payload["headings"]
        first = payload["headings"][0]
        assert {"level", "id", "title", "lines", "bytes"} <= set(first)

    @allure.title("Compact note JSON omits derived and provenance arrays unless --full is requested")
    def test_compact_note_json_vs_full(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Default `bf read` JSON MUST omit `headings`, `links`, `tasks`, `sources`, and `sha256` unless `--full` is passed."""
        write_note(
            fresh_brain,
            "projects/rich.md",
            "# Rich\n\n## Plan {#plan}\n\nSee [Welcome](../concepts/welcome.md).\n\n- [ ] Finish milestone.\n",
            ntype="project",
            status="active",
            created="2026-10-05",
            updated="2026-10-05",
            extra_fm="sources:\n  - resource: workspace:brief\n    via: manual\n",
        )
        bf_cli.ok("build", brain=fresh_brain)
        compact = bf_cli.ok_json("read", "projects/rich.md", brain=fresh_brain)["record"]
        full = bf_cli.ok_json("read", "projects/rich.md", "--full", brain=fresh_brain)["record"]

        for field in ("headings", "links", "tasks", "sources", "sha256"):
            assert field not in compact
            assert field in full

    @allure.title("No-urls and match filter token-lean reads while preserving code, headings, and table headers")
    def test_read_no_urls_and_match_filtering(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf read --no-urls` MUST strip link targets outside code, and `--match` MUST filter blocks with enclosing headings."""
        write_note(
            fresh_brain,
            "concepts/guide.md",
            (
                "# Guide\n\n"
                "## Café Pricing {#pricing}\n\n"
                "Read [Spec](https://example.test/spec) and `keep [code](https://example.test/code)`.\n\n"
                "| Tier | Price |\n"
                "| :--- | :--- |\n"
                "| Pro | $20 |\n"
                "| Free | $0 |\n"
            ),
            created="2026-10-05",
            updated="2026-10-05",
        )
        bf_cli.ok("build", brain=fresh_brain)

        no_url = bf_cli.ok("read", "concepts/guide.md", "-f", "text", "--no-urls", brain=fresh_brain).stdout
        assert "Read Spec and `keep [code](https://example.test/code)`." in no_url
        assert "https://example.test/spec" not in no_url

        matched = bf_cli.ok_json("read", "concepts/guide.md", "--match", "cafe pro", brain=fresh_brain)
        assert matched["match_count"] == 1
        assert "## Café Pricing {#pricing}" in matched["record"]["text"]
        assert "| Tier | Price |" in matched["record"]["text"]
        assert "| Pro | $20 |" in matched["record"]["text"]
        assert "| Free |" not in matched["record"]["text"]

        zero = bf_cli.ok_json("read", "concepts/guide.md", "--match", "absent-needle", brain=fresh_brain)
        assert (zero["match_count"], zero["record"]["text"]) == (0, "")
        assert bf_cli.run("read", "concepts/guide.md", "--outline", "--no-urls", brain=fresh_brain).returncode == 2
        assert bf_cli.run("read", "concepts/guide.md", "--outline", "--match", "pro", brain=fresh_brain).returncode == 2

    @allure.title("Link-IDs and lazy --links resolution preserve canonical per-note IDs and fail closed")
    def test_read_link_ids_and_lazy_links_resolution(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf read --link-ids` and `--links SPEC` MUST assign canonical note-wide IDs, preserve code, honor views, and fail closed."""
        write_bf_yaml(fresh_brain, "views:\n  scoped:\n    notes: [concepts/links.md]\n")
        write_note(
            fresh_brain,
            "concepts/links.md",
            (
                "# Links Guide\n\n"
                "## First {#first}\n\n"
                "See [Alpha](https://example.test/alpha) and [Ref][r1] and `keep [Code](https://example.test/code)`.\n\n"
                "## Second {#second}\n\n"
                "Repeat [Alpha Again](https://example.test/alpha) plus [Beta](https://example.test/beta-only) "
                "and <https://example.test/auto>.\n\n"
                "```markdown\n"
                "[Fenced](https://example.test/fenced)\n"
                "```\n\n"
                "[r1]: https://example.test/ref-one\n"
            ),
            created="2026-10-05",
            updated="2026-10-05",
            extra_fm="url: https://example.test/links-guide\n",
        )
        bf_cli.ok(
            "ingest",
            "workspace",
            stdin=json.dumps([{"id": "m1", "title": "Memo", "text": "See [M](https://example.test/m)."}]),
            brain=fresh_brain,
        )
        bf_cli.ok("build", brain=fresh_brain)
        write_note(
            fresh_brain,
            "concepts/unbuilt.md",
            "# Unbuilt\n\nRead [Fresh](https://example.test/fresh).\n",
            created="2026-10-05",
            updated="2026-10-05",
        )

        with allure.step("Read with --link-ids across full note, #anchor, and --match"):
            full_txt = bf_cli.ok("read", "concepts/links.md", "-f", "text", "--link-ids", brain=fresh_brain).stdout
            assert "[Alpha][1]" in full_txt
            assert "[Ref][2]" in full_txt
            assert "[Alpha Again][1]" in full_txt
            assert "[Beta][3]" in full_txt
            assert "[4]" in full_txt
            assert "`keep [Code](https://example.test/code)`" in full_txt
            assert "[Fenced](https://example.test/fenced)" in full_txt
            assert "url=https://example.test/links-guide" not in full_txt

            sec_js = bf_cli.ok_json("read", "concepts/links.md#second", "--link-ids", brain=fresh_brain)
            assert "[Alpha Again][1]" in sec_js["text"]
            assert "[Beta][3]" in sec_js["text"]

            no_url_match = bf_cli.ok_json(
                "read", "concepts/links.md#second", "--link-ids", "--match", "beta-only", brain=fresh_brain
            )
            assert no_url_match["match_count"] == 0
            matched = bf_cli.ok_json("read", "concepts/links.md", "--link-ids", "--match", "repeat", brain=fresh_brain)
            assert matched["match_count"] == 1
            assert "[Alpha Again][1]" in matched["record"]["text"]

        with allure.step("Resolve --links all, ranges, missing IDs, #anchor scoping, and unbuilt notes"):
            sec_all = bf_cli.ok_json("read", "concepts/links.md#second", "--links", "all", brain=fresh_brain)
            assert sec_all["links"] == {
                "1": "https://example.test/alpha",
                "3": "https://example.test/beta-only",
                "4": "https://example.test/auto",
            }
            sub = bf_cli.ok_json("read", "concepts/links.md", "--links", "1,3-4,99", brain=fresh_brain)
            assert sub["links"] == {
                "1": "https://example.test/alpha",
                "3": "https://example.test/beta-only",
                "4": "https://example.test/auto",
            }
            assert sub["missing_ids"] == [99]
            txt_sub = bf_cli.ok("read", "concepts/links.md", "--links", "1,99", "-f", "text", brain=fresh_brain).stdout
            assert "  [1] https://example.test/alpha\n" in txt_sub
            assert "(missing ids: 99)" in txt_sub
            raw_sub = bf_cli.ok("read", "concepts/links.md", "--links", "1,3", "-f", "raw", brain=fresh_brain).stdout
            assert raw_sub == "[1] https://example.test/alpha\n[3] https://example.test/beta-only\n"
            unbuilt = bf_cli.ok_json("read", "concepts/unbuilt.md", "--links", "all", brain=fresh_brain)
            assert unbuilt["links"] == {"1": "https://example.test/fresh"}

        with allure.step("Verify --view confinement and fail-closed exit 2 on invalid combinations"):
            assert bf_cli.ok_json("read", "concepts/links.md", "--links", "1", "--view", "scoped", brain=fresh_brain)[
                "links"
            ] == {"1": "https://example.test/alpha"}
            for bad in (
                ("read", "concepts/unbuilt.md", "--links", "all", "--view", "scoped"),
                ("read", "concepts/links.md", "--link-ids", "--no-urls"),
                ("read", "concepts/links.md", "--link-ids", "--outline"),
                ("read", "concepts/links.md", "--link-ids", "--links", "all"),
                ("read", "concepts/links.md", "--links", "all", "--outline"),
                ("read", "concepts/links.md", "--links", "all", "--no-urls"),
                ("read", "concepts/links.md", "--links", "all", "--match", "alpha"),
                ("read", "concepts/links.md", "--links", "all", "--full"),
                ("read", "concepts/links.md", "--links", "5-2"),
                ("read", "workspace:m1", "--links", "all"),
            ):
                assert bf_cli.run(*bad, brain=fresh_brain).returncode == 2

    @allure.title("Bounded --max-bytes read preserves valid JSON envelope")
    def test_bounded_read_preserves_envelope(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf read --max-bytes` MUST stay within the requested byte budget while emitting a valid JSON envelope."""
        long_body = "\n".join(f"Paragraph line {i} with repeated filler tokens." for i in range(40))
        write_note(
            fresh_brain, "concepts/long.md", f"# Long\n\n{long_body}\n", created="2026-10-05", updated="2026-10-05"
        )
        bf_cli.ok("build", brain=fresh_brain)

        payload = bf_cli.ok_json("read", "concepts/long.md", "--max-bytes", "500", brain=fresh_brain)
        assert payload["ok"] is True
        assert payload["truncated"] is True
        assert len(payload["record"]["text"].encode("utf-8")) <= 500

    @allure.title("Batch read resolves targets in order, reports missing refs, and rejects raw format")
    def test_batch_read_order_missing_and_raw_rejection(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Multi-target `bf read` MUST return ordered results, exit `1` if any ref is missing, and exit `2` on `--format raw`."""
        bf_cli.ok(
            "ingest",
            "workspace",
            stdin=json.dumps([{"id": "brief", "title": "Brief", "text": "Ship one page."}]),
            brain=fresh_brain,
        )

        with allure.step("Batch read two existing targets"):
            payload = bf_cli.ok_json("read", "concepts/welcome.md", "workspace:brief", brain=fresh_brain)
            assert (payload["count"], payload["found"], payload["missing"]) == (2, 2, 0)
            assert [r["ref"] for r in payload["results"]] == ["concepts/welcome.md", "workspace:brief"]

        with allure.step("Batch read with one missing target exits 1"):
            partial = bf_cli.run("read", "concepts/welcome.md", "workspace:missing", brain=fresh_brain)
            assert partial.returncode == 1
            pp = partial.json()
            assert (pp["count"], pp["found"], pp["missing"]) == (2, 1, 1)

        with allure.step("Batch read rejects --format raw with exit 2"):
            raw = bf_cli.run("read", "concepts/welcome.md", "workspace:brief", "--format", "raw", brain=fresh_brain)
            assert raw.returncode == 2


@allure.story("Read-only review and status")
class TestReviewAndStatus:
    @allure.title("Targeted review evaluates only specified refs and fails closed on missing ref")
    def test_targeted_review_ref_filter_and_missing_ref(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf review --ref` MUST restrict evaluation to named refs and exit `1` if any requested ref is absent."""
        for slug in ("a", "b"):
            write_note(
                fresh_brain,
                f"projects/{slug}.md",
                f"# Project {slug}\n",
                ntype="project",
                status="active",
                created="2026-10-01",
                updated="2026-10-01",
                extra_fm="stale_after: 1d\n",
            )
        bf_cli.ok("build", brain=fresh_brain)

        targeted = bf_cli.ok_json("review", "--ref", "projects/a.md", brain=fresh_brain)
        assert [item["ref"] for item in targeted["stale"]] == ["projects/a.md"]

        missing = bf_cli.run("review", "--ref", "projects/nonexistent.md", brain=fresh_brain)
        assert missing.returncode == 1

    @allure.title("Status text omits healthy loops unless --loops is passed")
    def test_status_text_omits_healthy_loops_by_default(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf status --format text` MUST stay concise by hiding healthy loops unless `--loops` is requested."""
        write_bf_yaml(fresh_brain, f"loops:\n  quiet-ok:\n    run: {py_run('pass')}\n")
        bf_cli.ok("run", "quiet-ok", brain=fresh_brain)

        summary_text = bf_cli.ok("status", "--format", "text", brain=fresh_brain)
        loops_text = bf_cli.ok("status", "--loops", "--format", "text", brain=fresh_brain)
        assert "quiet-ok" not in summary_text.stdout
        assert "quiet-ok" in loops_text.stdout

    @allure.title("Review flags newer evidence on cites links, skips related-to, and caps future record dates")
    def test_review_staleness_semantics(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf review` MUST flag `newer_evidence` on evidence links, skip `rel=related-to`, and fall back to `ingested_at` on future dates."""
        today = datetime.now(UTC).date().isoformat()
        future_iso = f"{datetime.now(UTC).year + 10}-07-12T10:00:00Z"
        records = [
            {
                "id": "fresh-cite",
                "title": "Newer evidence",
                "text": "Updated finding.",
                "created": "2026-11-20T10:00:00Z",
                "updated": "2026-11-20T10:00:00Z",
            },
            {
                "id": "future-event",
                "title": "Future event",
                "text": "Scheduled far ahead.",
                "created": future_iso,
                "updated": future_iso,
            },
        ]
        bf_cli.ok("ingest", "events", stdin=json.dumps(records), brain=fresh_brain)
        write_note(
            fresh_brain,
            "projects/cited.md",
            "# Cited\n\nSee [Evidence](events:fresh-cite).\n",
            ntype="project",
            status="active",
        )
        write_note(
            fresh_brain,
            "projects/related.md",
            "# Related\n\nSummary.\n",
            ntype="project",
            status="active",
            extra_fm="links:\n  - { to: 'events:fresh-cite', rel: related-to }\n",
        )
        write_note(
            fresh_brain,
            "concepts/newer-hub.md",
            "# Newer Hub\n",
            updated="2026-11-20",
        )
        write_note(
            fresh_brain,
            "projects/prose-nav.md",
            "# Prose Nav\n\nCasual link to [Hub](../concepts/newer-hub.md).\n",
            ntype="project",
            status="active",
        )
        write_note(
            fresh_brain,
            "projects/future-ok.md",
            "# Future ok\n\nSee [Event](events:future-event).\n",
            ntype="project",
            status="active",
            updated=today,
        )
        bf_cli.ok("build", brain=fresh_brain)
        before = tree_snapshot(fresh_brain)

        with allure.step("Run read-only bf review and verify staleness classification"):
            rev = bf_cli.ok_json("review", brain=fresh_brain)
            stale_by_ref = {entry["ref"]: entry for entry in rev["stale"]}
            assert "newer_evidence" in stale_by_ref["projects/cited.md"]["reasons"]
            assert "projects/related.md" not in stale_by_ref
            assert "projects/prose-nav.md" not in stale_by_ref
            assert "newer_evidence" not in stale_by_ref.get("projects/future-ok.md", {}).get("reasons", [])
            assert tree_snapshot(fresh_brain) == before

        with allure.step("Verify rel=related-to still indexes backlinks and passes bf check"):
            backlinks = bf_cli.ok_json("query", "--links-to", "events:fresh-cite", brain=fresh_brain)
            assert "projects/related.md" in {r["ref"] for r in backlinks["items"]}
            bf_cli.ok("check", brain=fresh_brain)

    @allure.title(
        "Review skips incoming owner/part-of/depends-on hub noise while keeping outgoing dependencies and evidence"
    )
    def test_review_structural_edge_directionality(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Structural edges (`owner`, `part-of`, `depends-on`) MUST be one-way in `bf review` (skip incoming hub noise, keep outgoing)."""
        write_note(fresh_brain, "concepts/team-hub.md", "# Team Hub\n", updated="2026-11-10")
        write_note(fresh_brain, "concepts/umbrella.md", "# Umbrella\n", updated="2026-11-10")
        write_note(fresh_brain, "concepts/platform.md", "# Platform\n", updated="2026-11-10")
        write_note(fresh_brain, "concepts/audit-target.md", "# Audit Target\n", updated="2026-11-10")
        write_note(fresh_brain, "concepts/upstream-api.md", "# Upstream API\n", updated="2026-11-22")

        write_note(
            fresh_brain,
            "projects/child-owned.md",
            "# Child Owned\n",
            ntype="project",
            status="active",
            updated="2026-11-20",
            extra_fm="links:\n  - { to: '/concepts/team-hub.md', rel: owner }\n",
        )
        write_note(
            fresh_brain,
            "projects/child-part.md",
            "# Child Part\n",
            ntype="project",
            status="active",
            updated="2026-11-20",
            extra_fm="links:\n  - { to: '/concepts/umbrella.md', rel: part-of }\n",
        )
        write_note(
            fresh_brain,
            "projects/child-dep.md",
            "# Child Dep\n",
            ntype="project",
            status="active",
            updated="2026-11-20",
            extra_fm="links:\n  - { to: '/concepts/platform.md', rel: depends-on }\n",
        )
        write_note(
            fresh_brain,
            "projects/child-ev.md",
            "# Child Evidence\n",
            ntype="project",
            status="active",
            updated="2026-11-20",
            extra_fm="links:\n  - { to: '/concepts/audit-target.md', rel: evidence }\n",
        )
        write_note(
            fresh_brain,
            "projects/downstream-client.md",
            "# Downstream Client\n",
            ntype="project",
            status="active",
            updated="2026-11-10",
            extra_fm="links:\n  - { to: '/concepts/upstream-api.md', rel: depends-on }\n",
        )
        bf_cli.ok("build", brain=fresh_brain)
        assert bf_cli.ok_json("check", "--strict", brain=fresh_brain)["ok"] is True

        with allure.step("Run full and targeted bf review to verify structural directionality"):
            rev = bf_cli.ok_json("review", brain=fresh_brain)
            stale_by_ref = {entry["ref"]: entry for entry in rev["stale"]}
            assert "concepts/team-hub.md" not in stale_by_ref
            assert "concepts/umbrella.md" not in stale_by_ref
            assert "concepts/platform.md" not in stale_by_ref
            assert stale_by_ref["concepts/audit-target.md"]["newer"] == ["projects/child-ev.md"]
            assert stale_by_ref["projects/downstream-client.md"]["newer"] == ["concepts/upstream-api.md"]

            targeted = bf_cli.ok_json(
                "review",
                "--ref",
                "concepts/team-hub.md",
                "--ref",
                "concepts/umbrella.md",
                "--ref",
                "concepts/platform.md",
                "--ref",
                "concepts/audit-target.md",
                "--ref",
                "projects/downstream-client.md",
                brain=fresh_brain,
            )
            t_by_ref = {entry["ref"]: entry for entry in targeted["stale"]}
            assert set(t_by_ref) == {"concepts/audit-target.md", "projects/downstream-client.md"}

        with allure.step("Verify structural links remain queryable as backlinks"):
            bl = bf_cli.ok_json("query", "--links-to", "concepts/team-hub.md", brain=fresh_brain)
            assert "projects/child-owned.md" in {item["ref"] for item in bl["items"]}

    @allure.title("Incoming alias review is opt-in and excluded feeds skip incoming review churn")
    def test_identity_aliases_and_excluded_feeds_skip_incoming_churn(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Incoming alias matching MUST be opt-in (`review_aliases: true`) and excluded sources MUST not cascade incoming `newer_evidence`."""
        write_bf_yaml(fresh_brain, "sources:\n  noisy-feed:\n    search: exclude\n")
        write_note(
            fresh_brain,
            "concepts/alice.md",
            "# Alice\n",
            created="2026-11-01",
            updated="2026-11-01",
            extra_fm="entity: person:alice\n",
        )
        write_note(
            fresh_brain,
            "concepts/hub.md",
            "# Acme Hub\n",
            created="2026-11-01",
            updated="2026-11-01",
            extra_fm="entity: org:acme\naliases: [crm:acme]\nreview_aliases: false\n",
        )
        write_note(
            fresh_brain,
            "projects/tracked.md",
            "# Tracked\n",
            ntype="project",
            status="active",
            created="2026-11-01",
            updated="2026-11-01",
        )
        bf_cli.ok(
            "ingest",
            "chat",
            stdin=json.dumps(
                [
                    {
                        "id": "m1",
                        "title": "Hi Alice",
                        "text": "Mention",
                        "created": "2026-11-20T10:00:00Z",
                        "updated": "2026-11-20T10:00:00Z",
                        "links": ["person:alice", "crm:acme"],
                    }
                ]
            ),
            brain=fresh_brain,
        )
        bf_cli.ok(
            "ingest",
            "noisy-feed",
            stdin=json.dumps(
                [
                    {
                        "id": "n1",
                        "title": "Noisy",
                        "text": "Chatter",
                        "created": "2026-11-20T10:00:00Z",
                        "updated": "2026-11-20T10:00:00Z",
                        "links": ["/projects/tracked.md"],
                    }
                ]
            ),
            brain=fresh_brain,
        )
        bf_cli.ok("build", brain=fresh_brain)

        rev = bf_cli.ok_json("review", brain=fresh_brain)
        stale_refs = {entry["ref"] for entry in rev["stale"]}
        assert "concepts/alice.md" not in stale_refs
        assert "concepts/hub.md" not in stale_refs
        assert "projects/tracked.md" not in stale_refs

    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Declarative read-only views confine query, read, review, and status fail-closed")
    def test_declarative_readonly_views_fail_closed(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`views:` (`--view` / `BF_VIEW`) MUST confine retrieval to allowlisted notes/sources and block writes/overrides."""
        write_bf_yaml(
            fresh_brain,
            "sources:\n  cal:\n    search: exclude\n  private-feed: {}\n"
            "views:\n  family:\n    notes: [concepts/shared.md]\n    sources: [cal]\n",
        )
        write_note(fresh_brain, "concepts/shared.md", "# Shared\n\nShared household token.\n", updated="2026-11-01")
        write_note(fresh_brain, "concepts/secret.md", "# Secret\n\nShared private secret.\n", updated="2026-11-01")
        bf_cli.ok(
            "ingest",
            "cal",
            stdin=json.dumps([{"id": "1", "title": "Visit", "text": "Shared calendar item"}]),
            brain=fresh_brain,
        )
        bf_cli.ok(
            "ingest",
            "private-feed",
            stdin=json.dumps([{"id": "1", "title": "Bank", "text": "Shared private bank"}]),
            brain=fresh_brain,
        )
        bf_cli.ok("build", brain=fresh_brain)

        with allure.step("Query, read, and status via BF_VIEW=family see only allowlisted slice"):
            q = bf_cli.ok_json("query", "Shared", brain=fresh_brain, env={"BF_VIEW": "family"})
            assert q["view"] == "family"
            assert {it["ref"] for it in q["items"]} == {"concepts/shared.md", "cal:1"}
            st = bf_cli.ok_json("status", brain=fresh_brain, env={"BF_VIEW": "family"})
            assert st["counts"] == {"notes": 1, "memories": 1, "sources": 1, "loops": 0}
            assert bf_cli.ok_json("read", "cal:1", brain=fresh_brain, env={"BF_VIEW": "family"})["ref"] == "cal:1"

        with allure.step("Out-of-view targets, view overrides, and write commands exit 2"):
            assert (
                bf_cli.run("read", "concepts/secret.md", brain=fresh_brain, env={"BF_VIEW": "family"}).returncode == 2
            )
            assert bf_cli.run("read", "private-feed:1", brain=fresh_brain, env={"BF_VIEW": "family"}).returncode == 2
            assert (
                bf_cli.run(
                    "query", "Shared", "--view", "other", brain=fresh_brain, env={"BF_VIEW": "family"}
                ).returncode
                == 2
            )
            assert bf_cli.run("build", brain=fresh_brain, env={"BF_VIEW": "family"}).returncode == 2


@allure.story("Disposable read-only FTS5 cache and fallback")
class TestDisposableFts5Cache:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Deleted or WAL-tainted cache falls back read-only and rebuilds cleanly")
    def test_deleted_and_wal_tainted_cache_fallback(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`.bf/cache/index.sqlite3` MUST stay disposable, refuse WAL sidecars read-only, and rebuild via `bf build`."""
        with allure.step("Delete .bf/cache/, confirm JSONL fallback, and rebuild"):
            shutil.rmtree(fresh_brain / ".bf" / "cache")
            fb = bf_cli.ok_json("query", "welcome", brain=fresh_brain)
            assert fb["count"] >= 1
            assert not (fresh_brain / ".bf" / "cache").exists()
            bf_cli.ok("build", brain=fresh_brain)
            assert (fresh_brain / ".bf" / "cache" / "index.sqlite3").is_file()

        with allure.step("Plant index.sqlite3-wal sidecar and confirm read-only fallback with index_stale=true"):
            write_text(fresh_brain, ".bf/cache/index.sqlite3-wal", "tainted-wal", mode=0o600)
            before = tree_snapshot(fresh_brain)
            q = bf_cli.ok_json("query", "welcome", brain=fresh_brain)
            st = bf_cli.ok_json("status", brain=fresh_brain)
            assert q["count"] >= 1
            assert st["index_stale"] is True
            assert tree_snapshot(fresh_brain) == before


@allure.story("Token-lean progressive reads (--meta, --shallow, normalized --links)")
class TestTokenLeanReads:
    @allure.title("bf read --meta, --shallow, and normalized --links support progressive token-lean inspection")
    def test_meta_shallow_and_normalized_links(self, bf_cli: BfCli, fresh_brain: Path, tmp_path: Path) -> None:
        """`--meta` returns frontmatter only, `--shallow` stops at child headings, and `--links` resolves relative paths."""
        sib = tmp_path / "sib-lean"
        bf_cli.ok("init", str(sib), "--name", "sib-lean")
        write_note(sib, "concepts/ext.md", "# Ext\n\n## Rule\n\nExternal rule.\n")
        bf_cli.ok("build", brain=sib)
        rel_sib = Path("..") / sib.name
        write_bf_yaml(fresh_brain, f"brains:\n  sib-lean: {sib}\n")

        write_note(
            fresh_brain,
            "concepts/guide.md",
            "# Guide\n\nOverview.\n\n## Parent\n\nParent intro line.\n\n### Child One\n\nChild detail.\n\n### Child Two\n\nMore detail.\n",
            updated="2026-12-01",
            extra_fm=(
                "x-owner: platform\n"
                "ok: spoofed\n"
                "generated:\n  by: agent/bot\n  at: 2026-12-01T08:00:00Z\n"
                "verified:\n  - by: human:bob\n    at: 2026-12-02T08:00:00Z\n"
            ),
        )
        write_note(
            fresh_brain,
            "projects/hub.md",
            f"# Hub\n\nSee [Guide](../concepts/guide.md#parent), [Local](#here), [Ext](../{rel_sib}/concepts/ext.md#rule), and [Web](https://example.test/doc).\n\n## Here\n\nBody.\n",
            ntype="project",
            status="active",
        )
        bf_cli.ok("build", brain=fresh_brain)

        with allure.step("Read metadata only with --meta"):
            meta = bf_cli.ok_json("read", "concepts/guide.md", "--meta", brain=fresh_brain)
            assert meta["ok"] is True
            assert meta["kind"] == "meta"
            assert meta["target_kind"] == "note"
            assert meta["metadata"]["x-owner"] == "platform"
            assert meta["metadata"]["trust"] == "human-reviewed"
            assert "text" not in meta
            assert "headings" not in meta
            meta_txt = bf_cli.ok("read", "concepts/guide.md", "--meta", "-f", "text", brain=fresh_brain).stdout
            assert "trust=human-reviewed" in meta_txt
            assert "x-owner=platform" in meta_txt
            assert bf_cli.run("read", "concepts/guide.md#parent", "--meta", brain=fresh_brain).returncode == 2
            assert bf_cli.run("read", "concepts/guide.md", "--meta", "-f", "raw", brain=fresh_brain).returncode == 2

        with allure.step("Read parent section shallowly without child subheading bodies"):
            sh = bf_cli.ok_json("read", "concepts/guide.md#parent", "--shallow", brain=fresh_brain)
            assert sh["shallow"] is True
            assert "Parent intro line." in sh["text"]
            assert "Child detail." not in sh["text"]
            assert [h["id"] for h in sh["subheadings"]] == ["child-one", "child-two"]
            sh_txt = bf_cli.ok("read", "concepts/guide.md#parent", "--shallow", "-f", "text", brain=fresh_brain).stdout
            assert "#child-one" in sh_txt
            assert "Child detail." not in sh_txt

            sh_note = bf_cli.ok_json("read", "concepts/guide.md", "--shallow", brain=fresh_brain)
            assert sh_note["shallow"] is True
            assert "Overview." in sh_note["record"]["text"]
            assert "Parent intro line." not in sh_note["record"]["text"]
            assert [h["id"] for h in sh_note["subheadings"]] == ["parent", "child-one", "child-two"]

        with allure.step("Normalize relative links returned by --links so they pass straight to bf read"):
            links = bf_cli.ok_json("read", "projects/hub.md", "--links", "all", brain=fresh_brain)["links"]
            assert links == {
                "1": "concepts/guide.md#parent",
                "2": "projects/hub.md#here",
                "3": f"{rel_sib}/concepts/ext.md#rule",
                "4": "https://example.test/doc",
            }
            for target_id in ("1", "2", "3"):
                bf_cli.ok_json("read", links[target_id], brain=fresh_brain)
