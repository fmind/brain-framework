# Example brain

One minimal, offline brain showcasing every core `bf` feature: 3x3 notes (flat files and an `index.md` bundle), heading `#id` anchors, aliases, typed links, an optional domain JSON Schema, continuous loops using standalone POSIX `sh` executables under `bin/` (including a passive `daemon` and a scheduled plus event-driven agent), and declarative retrieval evals (`evals/cases.yaml`).

## Run on a disposable copy

From a repository checkout with `go` installed (or with `bf` already on your `PATH`):

```bash
bf_checkout=$PWD
bf_demo=$(mktemp -d)
cp -R examples/brain "$bf_demo/brain"
go build -o "$bf_demo/bf" ./cmd/bf
cd "$bf_demo/brain"
PATH="$bf_demo:$PATH"
```

## 1. Collect, build, and verify

```bash
bf run issues                  # Runs bin/issues fixtures/issues.jsonl -> validates against schemas/issues.json
bf build                       # Compiles Markdown notes -> memories/_notes.jsonl + FTS5 cache
bf check                       # Validates bf.yaml, schemas, records, and links
bf status                      # Shows note, memory, loop, and event counts
```

## 2. Search, read, and review (strictly read-only)

```bash
bf query "keyboard navigation"                 # Ranked BM25 search across notes and memories
bf query --links-to issues:WEB-1               # Backlinks to a record
bf read "projects/website.md#decision" --json  # Read one #anchor section with metadata
bf read "policy:launch" --json                 # Resolve a note alias
bf review                                      # Check open tasks and newer linked evidence
bf eval                                       # Run declarative retrieval eval (evals/cases.yaml)
sh evals/smoke.sh                              # Run the smoke wrapper script
```

## 3. Run routines, continuous daemons, and always-on agents

Run cycle loops once from the CLI:

```bash
bf run digest                                               # Cron routine writing memories/digest.jsonl + logs/digest.jsonl
bf run triage                                               # Run agent once to initialize its event cursor
bf emit loop.message --data '{"text":"check launch"}'       # Emit an event into .bf/state/events.jsonl
bf run --due                                                # Trigger triage with loop.message on stdin -> emits triage.done
bf events                                                   # Inspect recorded events
```

Or keep the passive `inbox` daemon, scheduled sensors, and `triage` agent running continuously with `bf watch`:

```bash
pwd                                                         # Note the demo path for a second terminal
bf watch                                                    # Supervises inbox daemon, schedules, note rebuilds, and triage live
```

In a second terminal, `cd` into that printed demo directory (adding `bf` to `PATH` if it is not installed globally), then append a JSON line to `.bf/state/inbox/inbox.jsonl` to watch `inbox` emit `loop.message` and wake `triage` live:

```bash
(umask 077 && mkdir -p .bf/state/inbox && printf '{"text":"urgent pricing change"}\n' >> .bf/state/inbox/inbox.jsonl)
bf events
```

Clean up when finished:

```bash
cd "$bf_checkout"
rm -rf -- "$bf_demo"
```
