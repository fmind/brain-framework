#!/bin/sh
set -eu
brain="$(CDPATH='' cd -- "$(dirname "$0")/.." && pwd)"
bf check --brain "$brain" >/dev/null
bf review --brain "$brain" --json | grep -q '"total_tasks_open": *1'
bf eval --brain "$brain" >/dev/null
