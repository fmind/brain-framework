# Example brain

One minimal, offline brain showcasing every core `bf` feature: 3x3 notes (flat files and an `index.md` bundle), heading `#id` anchors, aliases, typed links, an optional domain JSON Schema, continuous loops (`sensors/`, `routines/` including a passive `daemon`, and a scheduled plus event-driven agent in `agents/`), and a Python retrieval eval.

## Run on a disposable copy

From a repository checkout after `uv sync --locked`:

```bash
bf_checkout=$PWD
bf_demo=$(mktemp -d)
cp -R examples/brain "$bf_demo/brain"
cd "$bf_demo/brain"
bf() { env -u BF_BRAIN uv run --project "$bf_checkout" bf "$@"; }
```

## 1. Collect, build, and verify

```bash
bf run issues                  # Runs sensors/issues.py -> validates against schemas/issues.json
bf build                       # Compiles Markdown notes -> memories/_notes.jsonl + FTS5 cache
bf check --format text         # Validates bf.yaml, schemas, records, and links
bf status --format text        # Shows note, memory, loop, and event counts
```

## 2. Search, read, and review (strictly read-only)

```bash
bf query "keyboard navigation" --format text        # Ranked BM25 search across notes and memories
bf query --links-to issues:WEB-1 --format text      # Backlinks to a record
bf read "projects/website.md#decision"              # Read one #anchor section with attr_list metadata
bf read "policy:launch"                             # Resolve a note alias
bf review --format text                             # Check open tasks and newer linked evidence
env -u BF_BRAIN uv run --project "$bf_checkout" python evals/smoke.py  # Run the user-owned retrieval eval
```

## 3. Run routines, continuous daemons, and always-on agents

Run cycle loops once from the CLI:

```bash
bf run digest                                               # Cron routine writing memories/digest.jsonl + logs/digest.jsonl
bf run triage                                               # Run agent once to initialize its event cursor
bf emit loop.message --data '{"text":"check launch"}'       # Emit an event into .bf/state/events.jsonl
bf run --due                                                # Trigger triage with loop.message on stdin -> emits triage.done
bf events --format text                                     # Inspect recorded events
```

Or keep the passive `inbox` daemon, scheduled sensors, and `triage` agent running continuously with `bf watch`:

```bash
pwd                                                         # Note the demo path for a second terminal
bf watch                                                    # Supervises inbox daemon, schedules, note rebuilds, and triage live
```

In a second terminal, `cd` into that printed demo directory (redefining the `bf()` helper if `bf` is not on your `PATH`), then append a JSON line to `.bf/state/inbox/inbox.jsonl` to watch `inbox` emit `loop.message` and wake `triage` live:

```bash
(umask 077 && mkdir -p .bf/state/inbox && printf '{"text":"urgent pricing change"}\n' >> .bf/state/inbox/inbox.jsonl)
bf events --format text
```

Clean up when finished:

```bash
cd "$bf_checkout"
unset -f bf
rm -rf -- "$bf_demo"
```
