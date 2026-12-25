#!/bin/sh
set -eu
brain="$(CDPATH='' cd -- "$(dirname "$0")/.." && pwd)"
bf check --brain "$brain" >/dev/null
bf review --brain "$brain" --json | grep -q '"total_tasks_open": *1'
bf query "keyboard navigation" --brain "$brain" --json | grep -q '"ref": *"issues:WEB-1"'
bf query --links-to issues:WEB-1 --brain "$brain" --json | grep -q 'projects/website.md'
bf query --links-to issues:WEB-1 --brain "$brain" --json | grep -q 'actions/launch-review/index.md'
bf read "projects/website.md#decision" --brain "$brain" --json | grep -q '"anchor": *"decision"'
bf read "policy:launch" --brain "$brain" --json | grep -q '"ref": *"concepts/launch-policy.md"'
