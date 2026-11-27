#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# Mini-CDN 26  ·  Run one workload (C1-C3 in parallel)
#
#   sudo bash scripts/run_workload.sh cdn    data/schedules/s42-0.8.json [limit]
#   sudo bash scripts/run_workload.sh direct data/schedules/s42-0.8.json [limit]
#
# Each client runs inside its own network namespace and replays its
# part of the schedule. Records go to results/workload/<run-id>/.
# The DNS redirector must be running for cdn mode (smoke_check.sh
# starts it). Does not reset edge caches; that is Phase 5's runner.
# ──────────────────────────────────────────────────────────────
set -euo pipefail
cd "$(dirname "$0")/.."

usage="usage: sudo bash scripts/run_workload.sh cdn|direct <schedule.json> [limit]"
mode=${1:?$usage}
schedule=${2:?$usage}
limit=${3:-}
case "$mode" in cdn|direct) ;; *) echo "$usage" >&2; exit 2 ;; esac
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo. $usage" >&2; exit 1; }

run_id="$(basename "$schedule" .json)-$mode-$(date -u +%Y%m%dT%H%M%SZ)"
out="results/workload/$run_id"
mkdir -p "$out"
echo "Run $run_id${limit:+ (first $limit requests per client)}"

pids=()
for c in c1 c2 c3; do
  ip netns exec "mcdn26-$c" python3 -m src.workload.scheduler run \
    --schedule "$schedule" --client "$c" --mode "$mode" --run-id "$run_id" \
    --output "$out/$c.jsonl" ${limit:+--limit "$limit"} > "$out/$c.summary.json" &
  pids+=("$!")
done
status=0
for p in "${pids[@]}"; do wait "$p" || status=1; done

python3 -m src.workload.scheduler summarize "$out"/c?.jsonl > "$out/summary.json"
cat "$out/summary.json"
origin=$(docker compose exec -T origin cat /var/log/nginx/origin-access.json | grep -c "\"$run_id-" || true)
echo "Origin requests carrying this run's IDs: $origin" | tee "$out/origin-requests.txt"
echo "Records saved in $out"
exit "$status"
