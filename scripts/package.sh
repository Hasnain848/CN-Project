#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# Build the submission zip: code, configurations, tests, run guide,
# packet-trace excerpts and the analysed results of all runs.
#
#   bash scripts/package.sh                    # -> dist/mini-cdn-26.zip
#   bash scripts/package.sh ~/Desktop/x.zip    # another output path
#
# Files come from the last commit (git archive), so nothing untracked or
# uncommitted can slip in; results/analysis/ is added from the working tree.
# The zip is then unpacked into a temporary folder and its unit tests run.
# ──────────────────────────────────────────────────────────────
set -euo pipefail
cd "$(dirname "$0")/.."

name=mini-cdn-26
out=$(realpath -m "${1:-dist/$name.zip}")
include=(
  README.md RUNNING.md compose.yaml .gitattributes .editorconfig .gitignore
  configs src scripts tests evidence
  docs/ARCHITECTURE.md docs/EXPERIMENTS.md docs/DEMO.md docs/DASHBOARD_PLAN.md
  data/.gitkeep results/.gitkeep captures/.gitkeep
)

if [ -n "$(git status --porcelain -- "${include[@]}")" ]; then
  echo "Packaged files have uncommitted changes; commit them first:" >&2
  git status --short -- "${include[@]}" >&2
  exit 1
fi
if [ ! -f results/analysis/report.md ]; then
  echo "results/analysis/ is missing; run: python3 scripts/analyze.py" >&2
  exit 1
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git archive --format=tar --prefix="$name/" HEAD -- "${include[@]}" | tar -x -C "$tmp"
mkdir -p "$tmp/$name/results"
cp -r results/analysis "$tmp/$name/results/"
git rev-parse HEAD > "$tmp/$name/COMMIT"

mkdir -p "$(dirname "$out")"
rm -f "$out"
(cd "$tmp" && zip -qr -X "$out" "$name")

echo "Checking the package: unpack and run the unit tests"
check=$(mktemp -d)
trap 'rm -rf "$tmp" "$check"' EXIT
unzip -q "$out" -d "$check"
(cd "$check/$name" && python3 -m unittest discover -s tests >"$check/tests.log" 2>&1) \
  || { tail -20 "$check/tests.log" >&2; echo "Unit tests failed inside the package" >&2; exit 1; }
grep -E "^(Ran|OK)" "$check/tests.log"

echo "Wrote $out ($(du -h "$out" | cut -f1), $(unzip -Z1 "$out" | grep -vc '/$') files, commit $(cut -c1-7 "$tmp/$name/COMMIT"))"
