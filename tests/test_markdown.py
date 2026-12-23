"""Tests for CommonMark (`markdown-it-py`) compilation, keyed attr_list metadata, universal refs, and bundle discovery."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from tests.conftest import make_brain

from bf import markdown, models, refs, schemas
from bf.models import MAX_NOTE, Error
from bf.storage import Store


def test_note_roles_bundles_and_editor_locks(tmp_path: Path) -> None:
    assert markdown.note_role("projects/.#roadmap.md") is None
    assert markdown.note_role("projects/.hidden/note.md") is None
    assert markdown.note_role("projects/roadmap.txt") is None
    assert markdown.note_role("projects/sub/roadmap.md") == ("projects", False)
    assert markdown.note_role("concepts/aaif.md") == ("concepts", False)
    assert markdown.note_role("concepts/aaif/index.md") == ("concepts", True)
    assert markdown.note_role("notes/other.md") is None
    assert markdown.note_role("wiki/topic.md") is None
    assert markdown.note_role("wiki/topic/index.md") is None

    # Bundle subdirs with index.md compile only index.md, ignoring siblings and dotfiles.
    store = Store(tmp_path)
    store.write("actions/2026-11-15_ship/index.md", b"# Ship\n")
    store.write("actions/2026-11-15_ship/notes.md", b"# Sibling ignored\n")
    store.write("actions/2026-11-15_ship/outputs/decision.md", b"# Nested ignored\n")
    store.write("concepts/.hidden/secret.md", b"# Hidden ignored\n")
    store.write("concepts/nested/topic.md", b"# Nested flat note\n")
    assert markdown.authored_notes(store) == [
        "actions/2026-11-15_ship/index.md",
        "concepts/nested/topic.md",
    ]
    assert markdown.is_authored_note(store, "actions/2026-11-15_ship/index.md") is True
    assert markdown.is_authored_note(store, "actions/2026-11-15_ship/notes.md") is False
    assert markdown.is_authored_note(store, "actions/2026-11-15_ship/outputs/decision.md") is False
    assert markdown.is_authored_note(store, "concepts/nested/topic.md") is True
    assert markdown.is_authored_note(store, "AGENTS.md") is False

    # Pruned action bundles without index.md still skip inputs/ and outputs/ (including nested files),
    # while flat notes named inputs.md or grouped action notes outside inputs/outputs still compile.
    assert markdown.note_role("actions/done/inputs/raw.md") is None
    assert markdown.note_role("actions/done/outputs/sub/draft.md") is None
    assert markdown.note_role("actions/done/outputs/index.md") is None
    assert markdown.note_role("actions/inputs.md") == ("actions", False)
    assert markdown.note_role("actions/group/topic.md") == ("actions", False)
    store.write("actions/pruned/inputs/raw.md", b"# Raw input without frontmatter\n")
    store.write("actions/pruned/outputs/sub/draft.md", b"# Draft output without frontmatter\n")
    store.write("actions/pruned/outputs/index.md", b"# Output index ignored\n")
    store.write("actions/inputs.md", b"# Flat action literally named inputs\n")
    store.write("actions/group/topic.md", b"# Grouped action note\n")
    assert markdown.authored_notes(store) == [
        "actions/2026-11-15_ship/index.md",
        "actions/group/topic.md",
        "actions/inputs.md",
        "concepts/nested/topic.md",
    ]
    assert markdown.is_authored_note(store, "actions/pruned/inputs/raw.md") is False
    assert markdown.is_authored_note(store, "actions/pruned/outputs/sub/draft.md") is False
    assert markdown.is_authored_note(store, "actions/inputs.md") is True
    assert markdown.is_authored_note(store, "actions/group/topic.md") is True


def test_compile_note_extracts_frontmatter_headings_links_tasks_and_unescapes_html() -> None:
    raw = (
        b"---\n"
        b"type: architecture\n"
        b"status: stable\n"
        b"updated: 2026-11-15\n"
        b"stale_after: 30d\n"
        b"owner: platform\n"
        b"tags: [mcp, ai, 2026, mcp]\n"
        b"links:\n"
        b"  - /projects/launch.md\n"
        b"  - /projects/launch.md\n"
        b"  - to: github:acme/agent-protocol#1\n"
        b"    meta:\n"
        b"      rel: implements\n"
        b"  - to: https://github.com/example/agent-protocol\n"
        b"    rel: depends-on\n"
        b"  - to: urn:gcp:folder:123456789\n"
        b"    meta:\n"
        b"      rel: part-of\n"
        b"  - to: aaif.md#mcp\n"
        b"    rel: depends-on\n"
        b"sources:\n"
        b"  - resource: jira:WEB-1\n"
        b"---\n\n"
        b"# Agent Protocol\n\n"
        b"Lead claim for R&D (`a < b && c > d`) with a footnote[^1], "
        b"[inline link](aaif.md#mcp), "
        b"and [duplicate](../concepts/aaif.md#mcp).\n\n"
        b"<div>Raw HTML block with A &amp; B</div>\n\n"
        b"## [MCP](https://modelcontextprotocol.io) {#mcp .protocol update-date=2026-11-15 creator=Anthropic}\n\n"
        b"| Name | Value |\n"
        b"| :--- | ----: |\n"
        b"| Cap  | 100   |\n\n"
        b"```python\n"
        b"# {#not-an-error?inside=fence}\n"
        b"<<<<<<< also ignored inside fence\n"
        b"x = 1 & 2\n"
        b"```\n\n"
        b"- [ ] Open task\n"
        b"  {: #t1 due=2026-12-01}\n"
        b"- [x] Finished task\n\n"
        b"> - [ ] Quoted checkbox is not a note task\n\n"
        b"[^1]: Footnote citing [evidence](demo:retention).\n"
    )
    compiled = markdown.compile_note("concepts/protocol.md", raw, brain_name="demo-brain")
    assert "id" not in compiled
    assert compiled["ref"] == "concepts/protocol.md"
    assert compiled["source"] == "concepts"
    assert compiled["kind"] == "note"
    assert compiled["title"] == "Agent Protocol"
    assert compiled["owner"] == "platform"
    assert compiled["tags"] == ["mcp", "ai", "2026"]
    assert "a < b && c > d" in compiled["text"]
    assert "Raw HTML block with A & B" in compiled["text"]
    assert "&amp;" not in compiled["text"]
    assert "x = 1 & 2" in compiled["text"]
    assert "↩" not in compiled["text"]

    headings = {h["id"]: h for h in compiled["headings"]}
    assert headings["agent-protocol"] == {"id": "agent-protocol", "title": "Agent Protocol", "level": 1}
    assert headings["mcp"] == {
        "id": "mcp",
        "title": "MCP",
        "level": 2,
        "meta": {"class": "protocol", "update-date": "2026-11-15", "creator": "Anthropic"},
    }

    links = {(lnk["to"], lnk.get("anchor", "")): lnk for lnk in compiled["links"]}
    assert links[("projects/launch.md", "")]["kind"] == "note"
    assert links[("jira:WEB-1", "")]["meta"] == {"rel": "cites"}
    assert links[("github:acme/agent-protocol", "1")]["meta"] == {"rel": "implements"}
    assert links[("https://github.com/example/agent-protocol", "")] == {
        "to": "https://github.com/example/agent-protocol",
        "kind": "url",
        "meta": {"rel": "depends-on"},
    }
    assert links[("urn:gcp:folder:123456789", "")] == {
        "to": "urn:gcp:folder:123456789",
        "kind": "url",
        "meta": {"rel": "part-of"},
    }
    assert links[("concepts/aaif.md", "mcp")] == {
        "to": "concepts/aaif.md",
        "kind": "note",
        "anchor": "mcp",
        "meta": {"rel": "related-to"},
        "section": "agent-protocol",
    }
    assert any(
        lnk["to"] == "concepts/aaif.md"
        and lnk.get("anchor") == "mcp"
        and lnk.get("meta") == {"rel": "depends-on"}
        and not lnk.get("section")
        for lnk in compiled["links"]
    )
    assert links[("demo:retention", "")] == {
        "to": "demo:retention",
        "kind": "record",
        "section": "agent-protocol",
    }
    assert compiled["tasks"] == [
        {"text": "Open task", "done": False, "section": "mcp", "meta": {"due": "2026-12-01"}},
        {"text": "Finished task", "done": True, "section": "mcp"},
    ]


def test_compile_note_empty_body_isolation_setext_h1_and_unicode_sanitization() -> None:
    # Empty-body compile must not retain parser state from a prior note.
    rich = markdown.compile_note(
        "concepts/rich.md",
        b"---\ntype: guide\nstatus: stable\n---\n# Rich\n\nSee [ev](demo:1).\n\n- [ ] Task\n",
        brain_name="b",
    )
    assert rich["headings"]
    assert rich["links"]
    assert rich["tasks"]
    empty = markdown.compile_note("concepts/empty.md", b"---\ntitle: Empty\n---\n\n", brain_name="b")
    assert empty["title"] == "Empty"
    assert empty["text"] == ""
    assert "headings" not in empty
    assert "links" not in empty
    assert "tasks" not in empty

    # Setext H1 (===) must not trigger git merge-conflict detection.
    setext_h1 = "Main Title {#main}\n==========\n\nBody under H1.\n\n## Sub\n\nSub body.\n"
    c_h1 = markdown.compile_note("concepts/h1.md", setext_h1.encode(), brain_name="b")
    assert c_h1["title"] == "Main Title"
    assert c_h1["headings"][0] == {"id": "main", "title": "Main Title", "level": 1}
    assert (
        "Body under H1."
        in markdown.compile_note_section("concepts/h1.md", setext_h1.encode(), "main", brain_name="b")["text"]
    )

    # Strip invisible/control chars even when YAML-escaped or HTML-encoded.
    evil_yaml = (
        b"---\n"
        b'title: "Safe\\u202eTitle"\n'
        b'custom_note: "Hello\\U000E0041\\u001b[31mWorld"\n'
        b"---\n\n"
        b"# Heading\n\nBody with &#x202e; and normal text.\n"
    )
    c_san = markdown.compile_note("concepts/san.md", evil_yaml, brain_name="b")
    assert "\u202e" not in c_san["title"]
    assert "\U000e0041" not in c_san["custom_note"]
    assert "\x1b" not in c_san["custom_note"]
    assert "\u202e" not in c_san["text"]


def test_compile_note_supports_task_and_link_attr_meta() -> None:
    raw = (
        b"---\n"
        b"type: guide\n"
        b"status: stable\n"
        b"links:\n"
        b"  - to: /concepts/prior.md\n"
        b"    meta:\n"
        b"      rel: supersedes\n"
        b"  - to: demo:retention\n"
        b"    rel: cites\n"
        b"---\n\n"
        b"# Attrs Note\n\n"
        b"See [evidence](demo:retention).\n\n"
        b"- [ ] Ship release.\n"
        b"  {: priority=p0}\n"
    )
    compiled = markdown.compile_note("concepts/dprint.md", raw, brain_name="b")
    assert "{: priority=p0}" not in compiled["text"]
    assert compiled["tasks"] == [
        {"text": "Ship release.", "done": False, "section": "attrs-note", "meta": {"priority": "p0"}}
    ]
    assert compiled["links"] == [
        {"to": "concepts/prior.md", "kind": "note", "meta": {"rel": "supersedes"}},
        {"to": "demo:retention", "kind": "record", "meta": {"rel": "cites"}},
        {"to": "demo:retention", "kind": "record", "section": "attrs-note"},
    ]
    assert markdown.anchor_ids("concepts/dprint.md", raw) == {"attrs-note"}
    assert markdown.compiled_anchors(compiled) == {"attrs-note"}

    loose = markdown.compile_note(
        "concepts/loose-tasks.md",
        b"---\ntype: guide\nstatus: stable\n---\n\n# Loose Tasks\n\n"
        b"- [ ] Audit permissions\n  {: owner=sec}\n\n"
        b"- [x] Rotate keys\n  {: priority=p1}\n",
        brain_name="b",
    )
    assert loose["tasks"] == [
        {"text": "Audit permissions", "done": False, "section": "loose-tasks", "meta": {"owner": "sec"}},
        {"text": "Rotate keys", "done": True, "section": "loose-tasks", "meta": {"priority": "p1"}},
    ]
    assert "tags" not in loose
    assert "links" not in loose


def test_compile_note_fallbacks_and_custom_user_metadata() -> None:
    note_date = markdown.compile_note(
        "actions/2026-11-15_audit-trail/index.md",
        b"---\nstale_after: 2026-12-01\ncustom_field: 42\n---\n\nPlain body without headings.\n",
        brain_name="b",
    )
    assert note_date["title"] == "2026 11 15_audit trail"
    assert note_date["stale_after"] == "2026-12-01"
    assert note_date["custom_field"] == 42

    note_ts = markdown.compile_note(
        "projects/alpha.md",
        b"---\ntitle: Explicit Title\nstale_after: 2026-12-01T09:00:00+01:00\n---\n\n# Ignored H1\n",
        brain_name="b",
    )
    assert note_ts["title"] == "Explicit Title"


@pytest.mark.parametrize(
    ("path", "payload", "match"),
    [
        ("notes/bad.md", b"# Hi\n", "not an authored note path"),
        ("concepts/big.md", b"x" * (MAX_NOTE + 1), "exceeds"),
        ("concepts/utf.md", b"\xff\xfe", "not UTF-8"),
        ("concepts/unclosed.md", b"---\ntype: guide\n# Missing end\n", "unclosed YAML frontmatter"),
        ("concepts/reserved.md", b"---\nid: custom\n---\n# Hi\n", "cannot override computed field id"),
        ("concepts/conflict.md", b"# Hi\n<<<<<<< HEAD\n", "merge conflict marker"),
        ("concepts/badattr.md", b"## MCP {#mcp?license=mit}\n", "invalid attr_list syntax"),
        ("concepts/badtitle.md", b"---\ntitle: 123\n---\n# Hi\n", "title must be a string"),
        ("concepts/badtags.md", b"---\ntags: not-a-list\n---\n# Hi\n", "tags must be a list"),
        ("concepts/badtagval.md", b"---\ntags: ['has/slash']\n---\n# Hi\n", "without spaces, slashes"),
        ("concepts/badlinks.md", b"---\nlinks: [123]\n---\n# Hi\n", "frontmatter links must be a list"),
        ("concepts/badlinkmap.md", b"---\nlinks: nope\n---\n# Hi\n", "frontmatter links must be a list"),
        (
            "concepts/badlinkobj.md",
            b"---\nlinks:\n  - to: https://example.com\n    extra: 1\n---\n# Hi\n",
            "frontmatter links must be a list",
        ),
        ("concepts/badrecfm.md", b"---\nlinks: [concepts:welcome]\n---\n# Hi\n", "invalid record reference"),
        ("concepts/badprosebf.md", b"# Hi\n\nSee [bad](bf:///concepts:welcome).\n", "bf:// URIs are not supported"),
        (
            "concepts/badinlineattr.md",
            b"# Hi\n\nSee [x](../concepts/welcome.md){rel=cites}.\n",
            "inline link attributes",
        ),
        (
            "concepts/badrelconflict.md",
            b"---\nlinks:\n  - to: /concepts/a.md\n    rel: cites\n    meta:\n      rel: owner\n---\n# Hi\n",
            "conflicting",
        ),
        ("concepts/badslashprose.md", b"# Hi\n\nSee [x](/concepts/welcome.md).\n", "relative paths"),
        ("concepts/badrootprose.md", b"# Hi\n\nSee [x](concepts/welcome.md).\n", "relative paths"),
        ("concepts/badrecid.md", b"# Hi\n\nSee [bad](jira:).\n", "invalid record reference"),
        (
            "concepts/badhttpsfrag.md",
            b"# Hi\n\nSee [bad](doc:HTTPS://example.com/spec#).\n",
            "invalid record reference",
        ),
        ("concepts/duphid.md", b"## A {#dup}\n\n## B {#dup}\n", "duplicate heading anchor #dup"),
        ("concepts/badcal.md", b"---\ncreated: 2026-02-29\n---\n# Leap\n", "YYYY-MM-DD"),
        ("concepts/badurl.md", b"---\nurl: file:///etc/passwd\n---\n# Bad URL\n", "https://"),
    ],
)
def test_compile_note_rejects_invalid_inputs(path: str, payload: bytes, match: str) -> None:
    with pytest.raises(Error, match=match):
        markdown.compile_note(path, payload, brain_name="demo")


def test_parse_link_variants_and_rejections() -> None:
    same = refs.parse_link("projects/web.md", "#plan", "my-brain")
    assert (same["to"], same["kind"], same["anchor"]) == ("projects/web.md", "note", "plan")

    act = refs.parse_link("projects/web.md", "../actions/2026-11-15_go", "my-brain")
    assert act["to"] == "actions/2026-11-15_go"

    sib_roots = {"team-brain": "../team-brain", "my-brain": "../self-alias"}
    slash_concept = refs.parse_link(
        "projects/web.md", "/concepts/aaif.md#mcp", "my-brain", attr_meta={"rel": "uses"}, sibling_roots=sib_roots
    )
    assert slash_concept == {
        "to": "concepts/aaif.md",
        "kind": "note",
        "anchor": "mcp",
        "meta": {"rel": "uses"},
        "section": "",
    }
    extless = refs.parse_link("projects/web.md", "/concepts/aaif#mcp", "my-brain")
    assert (extless["to"], extless["kind"], extless["anchor"]) == ("concepts/aaif", "note", "mcp")

    rel_other = refs.parse_link(
        "projects/web.md",
        "../../team-brain/actions/2026-11-15_sync/index.md#done",
        "my-brain",
        sibling_roots=sib_roots,
    )
    assert (rel_other["to"], rel_other["kind"], rel_other["anchor"]) == (
        "team-brain/actions/2026-11-15_sync/index.md",
        "brain",
        "done",
    )
    rel_self = refs.parse_link(
        "projects/web.md",
        "../../self-alias/concepts/aaif.md",
        "my-brain",
        sibling_roots=sib_roots,
    )
    assert (rel_self["to"], rel_self["kind"], rel_self["anchor"]) == ("concepts/aaif.md", "note", "")

    cli_other = refs.parse_link(
        "target",
        "team-brain/concepts/shared.md#top",
        "my-brain",
        relative_base=False,
        sibling_roots={"team-brain": "../team-brain"},
    )
    assert (cli_other["to"], cli_other["kind"], cli_other["anchor"]) == (
        "team-brain/concepts/shared.md",
        "brain",
        "top",
    )

    urn_url = refs.parse_link("projects/web.md", "urn:ietf:rfc:3986", "my-brain", require_uri=True)
    assert urn_url["kind"] == "url"

    ext_url = refs.parse_link(
        "projects/web.md", "https://example.com/docs?x=1", "my-brain", attr_meta={"rel": "ref"}, require_uri=True
    )
    assert (ext_url["kind"], ext_url["meta"]) == ("url", {"rel": "ref"})

    http_rec = refs.parse_link("projects/web.md", "doc:https://example.com/spec", "my-brain")
    assert (http_rec["to"], http_rec["kind"]) == ("doc:https://example.com/spec", "record")

    rec_meta = refs.parse_link("projects/web.md", "jira:WEB-1#top", "my-brain", attr_meta={"role": "blocker"})
    assert (rec_meta["to"], rec_meta["anchor"], rec_meta["meta"]) == ("jira:WEB-1", "top", {"role": "blocker"})

    repo_link = refs.parse_link("projects/web.md", "../README.md#operations", "my-brain")
    assert (repo_link["to"], repo_link["kind"], repo_link["anchor"]) == ("README.md", "note", "operations")
    yaml_link = refs.parse_link("projects/web.md", "/bf.yaml", "my-brain", require_uri=True)
    assert (yaml_link["to"], yaml_link["kind"]) == ("bf.yaml", "note")

    assert not refs.is_allowed_note_path("concepts")
    assert refs.record_link_problem({"kind": "brain", "to": "team-brain/Logs/a.jsonl", "anchor": ""})
    assert refs.record_link_problem({"kind": "brain", "to": "team-brain/Memories/a.jsonl", "anchor": ""})

    for tracked_dotfile, expected_to in (
        ("../.env.example", ".env.example"),
        ("../.vale.ini", ".vale.ini"),
        ("../.agents/skills/demo.md", ".agents/skills/demo.md"),
        ("../.github/workflows/ci.yml", ".github/workflows/ci.yml"),
        ("/.env.example", ".env.example"),
        ("/.agents/README.md", ".agents/README.md"),
    ):
        parsed_dot = refs.parse_link("projects/web.md", tracked_dotfile, "my-brain")
        assert (parsed_dot["to"], parsed_dot["kind"]) == (expected_to, "note")

    for bad_target, match in (
        ("https://example.com/" + "a" * 8200, "exceeds 8192"),
        ("concepts/bi\u202edi.md", "invisible"),
        ("concepts/%00bad.md", "control characters"),
        ("concepts/%0abad.md", "control characters"),
        ("concepts/%20bad.md", "invalid Markdown link target"),
        ("../.env", "non-private brain file"),
        ("../.env.local", "non-private brain file"),
        ("../.env.prod", "non-private brain file"),
        ("../.private.fish", "non-private brain file"),
        ("../.mise.local.toml", "non-private brain file"),
        ("../.git/config", "non-private brain file"),
        ("../.bf/events.jsonl", "non-private brain file"),
        ("../.ssh/id_ed25519", "non-private brain file"),
        ("../.tls.key", "non-private brain file"),
        ("../logs/events.jsonl", "non-private brain file"),
        ("/logs/events.jsonl", "non-private brain file"),
        ("/.env", "non-private brain file"),
        ("../memories/gmail.jsonl", "non-private brain file"),
        ("../Memories/gmail.jsonl", "non-private brain file"),
        ("/memories/gmail.jsonl", "non-private brain file"),
        ("bf://concepts/aaif.md", "bf:// URIs are not supported"),
        ("bf:///concepts/aaif.md", "bf:// URIs are not supported"),
        ("bf://team-brain/concepts/a.md", "bf:// URIs are not supported"),
        ("bf:concepts/x.md", "bf:// URIs are not supported"),
        ("javascript:alert(1)", "unsupported link scheme"),
        ("BAD+SCHEME:123", "invalid record reference"),
        ("jira: has space", "invalid record reference"),
        ("jira:WEB-1#", "invalid record reference"),
        ("concepts/has space.md", "invalid Markdown link target"),
        ("concepts/x.md#", "trailing #"),
        ("concepts/%FF.md", "invalid UTF-8 percent-encoding"),
        ("/../etc/passwd", "must not contain . or .."),
        ("//etc/passwd", "invalid"),
        ("concepts//x.md", "invalid"),
        ("concepts/../x.md", "must not contain . or .."),
        ("../../escape.md", "leaves the brain"),
        ("concepts/x.md?", "query parameters"),
        ("/concepts/x.md?rel=cites", "query parameters"),
        ("jira:WEB-1?rel=blocks", "query parameters"),
        ("jira:?rel=a", "query parameters"),
    ):
        with pytest.raises(Error, match=match):
            refs.parse_link("projects/web.md", bad_target, "my-brain")

    with pytest.raises(Error, match="relative paths instead of leading '/'"):
        refs.parse_link("projects/web.md", "/etc/passwd", "my-brain", allow_root_slash=False)

    with pytest.raises(Error, match="control characters"):
        refs.parse_link("projects/web.md", "concepts/x.md", "my-brain", section="bad\nsec")
    with pytest.raises(Error, match="invisible"):
        refs.parse_link("projects/web.md", "concepts/x.md", "my-brain", section="bad\u202esec")
    with pytest.raises(Error, match="invalid link attribute"):
        refs.parse_link("projects/web.md", "concepts/x.md", "my-brain", attr_meta={"1bad": "v"})
    with pytest.raises(Error, match="fragment-only link"):
        refs.parse_link("projects/web.md", "#only-frag", "my-brain", relative_base=False)
    with pytest.raises(Error, match="cross-brain links target sibling notes only"):
        refs.parse_link(
            "projects/web.md",
            "../../team-brain/actions/act/inputs/secret.txt",
            "my-brain",
            sibling_roots=sib_roots,
        )
    with pytest.raises(Error, match="cross-brain links target sibling notes only"):
        refs.parse_link(
            "projects/web.md",
            "../../team-brain/memories/mail.jsonl",
            "my-brain",
            sibling_roots=sib_roots,
        )
    with pytest.raises(Error, match="prose links must use relative paths"):
        refs.parse_link("projects/web.md", "/concepts/x.md", "my-brain", allow_root_slash=False)
    with pytest.raises(Error, match="prose links must use relative paths"):
        refs.parse_link("projects/web.md", "concepts/x.md", "my-brain", allow_brain_root_unprefixed=False)

    q_url_rec = refs.parse_link("projects/web.md", "web:https://example.com/p?a=1&b=2", "my-brain")
    assert q_url_rec["to"] == "web:https://example.com/p?a=1&b=2"
    assert q_url_rec["meta"] == {}
    assert refs.record_link_problem({"kind": "note", "to": "concepts/a.md?rel=cites", "anchor": ""})
    assert refs.record_link_problem({"kind": "brain", "to": "team/concepts/a.md?rel=cites", "anchor": ""})
    assert refs.record_link_problem({"kind": "record", "to": "jira:WEB-1?rel=cites", "anchor": ""})
    assert refs.record_link_problem({"kind": "brain", "to": "team/jira:WEB-1", "anchor": ""})
    assert refs.record_link_problem({"kind": "brain", "to": "team/actions/a/inputs/x.txt", "anchor": ""})


def test_anchor_ids_handles_frontmatter_and_rejects_bad_files() -> None:
    raw = b"\xef\xbb\xbf---\ntitle: Attachment\n---\n\n# Overview\n\n## Details {#custom-id}\n\nBody.\n"
    assert markdown.anchor_ids("actions/a/outputs/out.md", raw) == {"overview", "custom-id"}
    with pytest.raises(Error, match="exceeds"):
        markdown.anchor_ids("out.md", b"x" * (MAX_NOTE + 1))
    with pytest.raises(Error, match="not UTF-8"):
        markdown.anchor_ids("out.md", b"\xff")

    tricky = (
        "Setext Section {#setext-id}\n--------------\n\n"
        "- list item\n  wrapped before hr\n---\n\nAfter hr.\n\n## Next\n\nTail.\n"
    )
    sliced = markdown.compile_note_section("concepts/setext.md", tricky.encode(), "setext-id", brain_name="demo")
    assert "After hr." in sliced["text"]
    assert "Tail." not in sliced["text"]


def test_universal_ref_links_schema_and_lazy_imports() -> None:
    raw = (
        b"---\n"
        b"links:\n"
        b"  - projects/launch.md\n"
        b"  - to: jira:WEB-1\n"
        b"    meta:\n"
        b"      rel: tracks\n"
        b"  - ../../work/concepts/shared.md\n"
        b"---\n\n"
        b"# Unified\n\n"
        b"See [same](other.md#sec), [rec](jira:WEB-3), "
        b"[urlrec](doc:HTTPS://example.com/spec#v2).\n"
    )
    compiled = markdown.compile_note("concepts/unified.md", raw, brain_name="demo", sibling_roots={"work": "../work"})
    assert schemas.validate_core_record(compiled, "concepts/unified.md") == []
    val = schemas.compile_schema(schemas.RECORD_SCHEMA, "record.json")
    assert schemas.validate_instance(val, compiled, "concepts/unified.md") == []
    assert {(lnk["kind"], lnk["to"], lnk.get("anchor", "")) for lnk in compiled["links"]} == {
        ("note", "projects/launch.md", ""),
        ("record", "jira:WEB-1", ""),
        ("brain", "work/concepts/shared.md", ""),
        ("note", "concepts/other.md", "sec"),
        ("record", "jira:WEB-3", ""),
        ("record", "doc:HTTPS://example.com/spec", "v2"),
    }

    assert refs.is_record_ref("jira:WEB-1")
    assert not refs.is_record_ref("concepts:welcome")
    assert not refs.is_record_ref("jira:bad id")
    assert refs.record_link_problem({"kind": "record", "to": "jira:WEB-1"}) == ""
    assert refs.record_link_problem({"kind": "brain", "to": "work/concepts/shared.md"}) == ""
    assert "must target a sibling note" in refs.record_link_problem({"kind": "brain", "to": "work/jira:WEB-1"})
    assert "must use <source>:<id>" in refs.record_link_problem({"kind": "record", "to": "concepts:welcome"})
    assert "#anchor" in refs.record_link_problem({"kind": "record", "to": "jira:WEB-1", "anchor": "frag"})
    assert "must target a sibling note" in refs.record_link_problem(
        {"kind": "brain", "to": "work/jira:WEB-1", "anchor": "frag"}
    )

    pct_ref = "local-docs:docs/My%20Report.pdf"
    assert refs.parse_link("concepts/a.md", pct_ref, "b")["to"] == pct_ref
    http_ref = "web:https://example.com/p?a=1&b=2"
    assert refs.parse_link("concepts/a.md", http_ref, "b")["to"] == http_ref


def test_url_whitespace_footnote_nested_list_and_html_comment_section() -> None:
    with pytest.raises(Error, match="must not contain whitespace"):
        refs.parse_link("concepts/a.md", "https://example.com/bad path", "brain")

    fn_md = (
        b"# Doc\n\n## Alpha {#alpha}\n\nRef[^1].\n\n## Omega {#omega}\n\nEnd.\n\n"
        b"[^1]: Footnote:\n\n    - [Cited](https://example.com/cited)\n"
    )
    comp = markdown.compile_note("concepts/fn.md", fn_md, brain_name="brain")
    cited = [lk for lk in comp["links"] if lk["to"] == "https://example.com/cited"]
    assert len(cited) == 1
    assert cited[0]["section"] == "alpha"

    comment_md = (
        "# Top\n\n<!--\n```\n## Fake heading inside fenced comment\n-->\n\n"
        "    <!-- indented code block, not a comment\n\n## Real {#real}\n\nActual body.\n"
    )
    sec = markdown.compile_note_section("concepts/c.md", comment_md.encode(), "real", brain_name="brain")
    assert "Actual body." in sec["text"]
    assert "Fake heading" not in sec["text"]


def test_markdown_inline_html_images_footnotes_and_bundle_detection(tmp_path: Path) -> None:
    md_rich = (
        b"---\ntype: guide\nstatus: stable\n---\n\n"
        b"# Rich\n\n"
        b"Hello <span>world &amp; friends</span> ![diagram](https://example.com/img.png)[^fn].\n\n"
        b"<div>Block &lt;html&gt;</div>\n\n"
        b"[^fn]: Footnote lead\n\tIndented tab line\n\n    ```\n    code in fn\n    ```\n"
    )
    comp = markdown.compile_note("concepts/rich.md", md_rich, brain_name="b")
    assert "world & friends" in comp["text"]
    assert "diagram" in comp["text"]
    assert "Block <html>" in comp["text"]
    assert "code in fn" in comp["text"]
    assert "Indented tab line" in comp["text"]

    md_edge = (
        b"# Main\n\n> ## Quoted Heading\n\n"
        b"![](https://example.com/noalt.png)\n\n"
        b"Paragraph with `{}` literal braces.\n\n"
        b"[^empty]:\n\n"
        b"[^multi]: First\n\n\n    Second line after double blank\n"
        b"Not indented closes footnote.\n"
    )
    comp_e = markdown.compile_note("concepts/edge.md", md_edge, brain_name="b")
    assert [h["id"] for h in comp_e["headings"]] == ["main"]
    assert "Second line after double blank" in comp_e["text"]

    for bad_md, err_re in (
        (b"# Bad {#bad.md}\n", "invalid heading anchor"),
        (b"---\ncreated: 123\n---\n# T\n", "ISO date"),
        (b"---\nurl: 123\n---\n# T\n", "url must be a string"),
        (b"---\nlinks:\n  - to: concepts/a.md\n    meta: {k: 1}\n---\n# T\n", "frontmatter links"),
        (b"---\nentity: bf:///concepts/a.md\n---\n# T\n", "bf:// URIs are not supported"),
        (b"---\naliases: [bf:///repo:demo]\n---\n# T\n", "bf:// URIs are not supported"),
    ):
        with pytest.raises(Error, match=err_re):
            markdown.compile_note("concepts/bad.md", bad_md, brain_name="b")

    st = make_brain(tmp_path, "md-bundle")
    (st.root / "concepts" / "symbun").mkdir(parents=True)
    (st.root / "concepts" / "symbun" / "index.md").symlink_to(st.root / "AGENTS.md")
    sk: list[str] = []
    markdown.authored_notes(st, skipped=sk)
    assert any("symbun/index.md" in s for s in sk)
    with pytest.raises(Error, match="symlinks"):
        markdown.authored_notes(st)

    with pytest.raises(Error, match="unsafe control or invisible"):
        markdown.compile_note("concepts/badkey.md", b"---\ni\xe2\x80\x8bd: spoof\n---\n# T\n", brain_name="b")
    # Guard against ReDoS on pathological HTML, attr blocks, and redaction.
    t0 = time.monotonic()
    evil_html = ("# ReDoS\n\n" + ("<!-- " * 4000) + "\n\n<div>\na" + ("<" * 10000) + "\n</div>\n").encode()
    assert markdown.compile_note("concepts/redos.md", evil_html, brain_name="b")["title"] == "ReDoS"
    evil_attr = b"# AttrReDoS\n\n[a](b.md){" + (b" " * 5000) + b"x\n"
    assert markdown.compile_note("concepts/attr_redos.md", evil_attr, brain_name="b")["title"] == "AttrReDoS"
    assert models.redact_secrets("secret_" * 20_000) == "secret_" * 20_000
    red_kv = models.redact_secrets("my_api_key=" + "val" * 4 + " auth_token=" + "abc" * 4)
    assert red_kv == "[REDACTED] [REDACTED]"
    assert time.monotonic() - t0 < 0.5

    reg_md = (
        b"---\ntype: guide\nstatus: stable\n---\n\n"
        b"# Top {#top}\n\n"
        b"- `[ ]` means open in Markdown syntax\n\n"
        b"- [ ] Loose item with attrs\n\n"
        b"  {: priority=p1 owner=alice}\n\n"
        b"## [Spec](https://example.com/spec) {#spec}\n\n"
        b"See footnote[^big].\n\n"
        b"[^big]: Lead\n" + (b"\n" * 4000) + b"    Continued after blanks\n"
    )
    # Footnote blank-line lookahead must stay O(N).
    t_fn = time.monotonic()
    reg_comp = markdown.compile_note("concepts/reg.md", reg_md, brain_name="b")
    assert time.monotonic() - t_fn < 0.5
    assert reg_comp["tasks"] == [
        {"text": "Loose item with attrs", "done": False, "section": "top", "meta": {"priority": "p1", "owner": "alice"}}
    ]
    spec_links = [lk for lk in reg_comp["links"] if lk["to"] == "https://example.com/spec"]
    assert len(spec_links) == 1
    assert spec_links[0]["section"] == "spec"
    assert "Continued after blanks" in reg_comp["text"]


def test_task_text_truncates_on_word_boundaries() -> None:
    prose = ("alpha beta gamma delta epsilon zeta " * 20).strip()
    assert len(prose) > 512
    exact = ("word " * 102 + "ab")[:512]
    unbroken = "x" * 600
    raw = (
        "---\ntype: project\nstatus: active\n---\n\n# Tasks\n\n"
        f"- [ ] {prose}\n"
        f"- [ ] {exact} trailing\n"
        f"- [ ] {unbroken}\n"
    ).encode()
    compiled = markdown.compile_note("projects/long-tasks.md", raw, brain_name="demo")
    t_prose, t_exact, t_unbroken = (task["text"] for task in compiled["tasks"])
    assert len(t_prose) <= 512
    assert prose.startswith(t_prose)
    assert prose[len(t_prose)].isspace()
    assert t_exact == exact.rstrip()
    assert len(t_unbroken) == 512
    assert t_unbroken == "x" * 512


def test_markdown_redos_linear_time_and_sanitize_multiline_age() -> None:
    """Regexes on adversarial attr_list / footnotes stay linear-time; multi-line PEM & age keys are redacted."""
    t0 = time.monotonic()
    assert (
        markdown.compile_note("concepts/redos-attr.md", ("# Title\n\n" + "{ " * 4000 + "\n").encode(), brain_name="b")[
            "title"
        ]
        == "Title"
    )
    assert time.monotonic() - t0 < 3.0
    t1 = time.monotonic()
    assert (
        markdown.compile_note("concepts/redos-fn.md", ("# Fn\n\n[^" + "a" * 12_000 + "\n").encode(), brain_name="b")[
            "title"
        ]
        == "Fn"
    )
    assert time.monotonic() - t1 < 3.0

    pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj\n-----END PRIVATE KEY-----"
    norm = models.normalize_secrets((pem,))
    assert "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj" in norm
    age_prefix = "AGE-"
    age_key = f"{age_prefix}SECRET-KEY-1{'Q' * 58}"
    redacted = models.redact_secrets(
        f"leaked line MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj and {age_key}", secrets=norm
    )
    assert "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj" not in redacted
    assert age_key not in redacted
    assert redacted.count("[REDACTED]") >= 2


def test_markdown_frontmatter_validation_titles_meta_shallow_and_bundles(tmp_path: Path) -> None:
    """Cover OKF attribution/sources/link validation, H1 fallbacks, `compile_note_meta`, shallow/outline, and bundle edge paths."""
    st = make_brain(tmp_path, "md-cov")
    # Bundle candidate edge paths: symlinked index.md, directory collision with flat note, plain subdir recursion.
    st.write("concepts/collide.md", b"# Flat\n")
    st.write("concepts/collide/index.md", b"# Bundle\n")
    (st.root / "concepts" / "symdir").mkdir(parents=True)
    (st.root / "concepts" / "symdir" / "index.md").symlink_to(st.root / "concepts" / "collide.md")
    st.write("concepts/plain/nested.md", b"# Nested\n")
    skipped: list[str] = []
    found = markdown.authored_notes(st, ("concepts",), skipped=skipped)
    assert "concepts/collide.md" in found
    assert "concepts/plain/nested.md" in found
    assert any("collide" in s for s in skipped)
    assert any("symdir" in s for s in skipped)

    # Frontmatter validation errors: attribution, license, verified, superseded_by, resource, sources, links object.
    bad_notes = (
        "---\ngenerated: bad\n---\n# T\n",
        "---\ngenerated:\n  by: ''\n  at: 2026-12-01\n---\n# T\n",
        "---\ngenerated:\n  by: bot\n  at: ''\n---\n# T\n",
        "---\nlicense: 123\n---\n# T\n",
        "---\nverified: bad\n---\n# T\n",
        "---\nsuperseded_by: 123\n---\n# T\n",
        "---\nresource: 123\n---\n# T\n",
        "---\nsources: bad\n---\n# T\n",
        "---\nsources:\n  - bad\n---\n# T\n",
        "---\nsources:\n  - id: ''\n---\n# T\n",
        "---\nsources:\n  - id: s1\n  - id: s1\n---\n# T\n",
        "---\nsources:\n  - title: 123\n---\n# T\n",
        "---\nsources:\n  - last_modified: 123\n---\n# T\n",
        "---\nsources:\n  - resource: 123\n---\n# T\n",
        "---\nlinks:\n  - to: concepts/collide.md\n    rel: ''\n---\n# T\n",
    )
    for raw in bad_notes:
        with pytest.raises(Error):
            markdown.compile_note("concepts/bad.md", raw.encode(), brain_name="md-cov")

    # Non-resource source entry compiles cleanly alongside reserved-field and invalid-path guards in compile_note_meta.
    with pytest.raises(Error, match="authored note path"):
        markdown.compile_note_meta("README.md", b"# Readme\n", brain_name="md-cov")
    with pytest.raises(Error, match=r"reserved|computed"):
        markdown.compile_note_meta("concepts/r.md", b"---\nkind: note\n---\n# R\n", brain_name="md-cov")

    meta_src = (
        b"---\n"
        b"type: concept\n"
        b"status: stable\n"
        b"generated:\n  by: tool\n  at: 2026-12-01\n"
        b"links: [concepts/collide.md]\n"
        b"sources:\n  - id: s1\n    title: Plain Source\n"
        b"---\n"
        b"```md\n# Ignored Fence Heading\n```\n"
        b"Setext Title\n============\n\nBody.\n"
    )
    meta = markdown.compile_note_meta("concepts/meta.md", meta_src, brain_name="md-cov")
    assert meta["title"] == "Setext Title"
    assert meta["metadata"]["frontmatter_links_count"] == 1
    assert meta["metadata"]["sources_count"] == 1
    assert meta["metadata"]["trust"] == "unverified"

    atx_trim = markdown.compile_note_meta("concepts/atx.md", b"# ATX Heading ###\n", brain_name="md-cov")
    assert atx_trim["title"] == "ATX Heading"
    stem_fallback = markdown.compile_note_meta("concepts/my-slug.md", b"No heading here.\n", brain_name="md-cov")
    assert stem_fallback["title"] == "my slug"

    # Outline/shallow/section edge cases: generated.at fallback, no-H2 shallow, empty outline headings.
    outline = markdown.compile_note_outline("concepts/meta.md", meta_src, brain_name="md-cov")
    assert outline["generated"] == "2026-12-01"
    assert outline["trust"] == "unverified"
    assert markdown.outline_headings_from_body("plain body", []) == []
    comp_sh, sh_body, _, sh_subs = markdown.compile_note_shallow(
        "concepts/flat.md", b"# Only H1\n\nFlat body.\n", brain_name="md-cov"
    )
    assert comp_sh["title"] == "Only H1"
    assert sh_body == "# Only H1\n\nFlat body."
    assert sh_subs == []
    sec_gen = markdown.compile_note_section("concepts/meta.md", meta_src, "setext-title", brain_name="md-cov")
    assert sec_gen["generated"] == "2026-12-01"
