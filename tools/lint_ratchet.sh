#!/usr/bin/env bash
# Ratchet a linter against .github/<tool>-baseline.txt: findings already in
# the baseline pass, any other fails. Identity ignores line numbers (and, for
# prospector, every number), so moving code doesn't trip it. A linter crash
# fails: exit status other than 0/1, or 1 (an uncaught Python exception's
# status too) with no finding in the report.
# Fixed a finding? Delete its line from the baseline. Never add one.
#
# Usage: tools/lint_ratchet.sh {mypy|lizard|prospector}
# Used by CI (lint job) and pre-commit.
set -euo pipefail
export LC_ALL=C # comm needs the baseline's collation

tool=${1:?usage: $0 mypy|lizard|prospector}
baseline=".github/$tool-baseline.txt"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT

run() { uv run --locked --extra lint "$@"; }

# Run the linter; exit 1 means "found something", anything else is a crash.
# $1: grep pattern of a finding in the report, rest: the linter command.
lint() {
    local pattern=$1 status=0
    shift
    run "$@" >"$tmp/out" || status=$?
    if [ "$status" -eq 0 ] || { [ "$status" -eq 1 ] && grep -q "$pattern" "$tmp/out"; }; then
        return 0
    fi
    echo "$tool crashed (exit $status):" >&2
    cat "$tmp/out" >&2
    exit 2
}

case $tool in
mypy)
    lint ': error:' mypy src/
    { grep ': error:' "$tmp/out" || true; } \
        | sed -E 's/^([^:]+):[0-9]+: error: /\1: /; s/ on line [0-9]+/ on line N/g'
    ;;
lizard)
    lint ': warning:' lizard --CCN=15 -w src/
    sed -E 's/^([^:]+):[0-9]+: warning: ([^ ]+) has .*/\1 \2/' "$tmp/out"
    ;;
prospector)
    lint '"messages"' prospector --output-format json src/
    # json.load fails, and so does the script, if prospector wrote no report.
    run python -c '
import json, re, sys
for m in json.load(open(sys.argv[1]))["messages"]:
    msg = re.sub(r"[0-9]+", "N", m["message"])
    loc, src, code = m["location"]["path"], m["source"], m["code"]
    if code == "cyclic-import":  # pylint reports it on whichever module it visited
        loc = "*"
    print(f"{loc}: {src} {code}: {msg}")
' "$tmp/out"
    ;;
*)
    echo "unknown tool: $tool" >&2
    exit 2
    ;;
esac | sort -u >"$tmp/found"

new=$(comm -23 "$tmp/found" "$baseline")
fixed=$(comm -13 "$tmp/found" "$baseline")
if [ -n "$fixed" ]; then
    echo "Fixed; delete from $baseline:"
    echo "$fixed"
fi
if [ -n "$new" ]; then
    echo "New $tool findings (not in $baseline):"
    echo "$new"
    exit 1
fi
