#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# Mini-CDN 26  ·  Rebuild the lab from scratch
#
#   sudo bash scripts/reset_lab.sh
#
# Stops the DNS redirector, removes the topology, recreates every
# container with empty cache and log volumes, rebuilds the topology,
# and starts the DNS redirector again. Use it before a demo or
# whenever edge caches must start cold.
#
#   sudo EDGE_CACHE=20 bash scripts/reset_lab.sh   # cache budget 5, 20 or 50 (default 50)
#   sudo DNS_EVENTS=results/demo/x/dns-events.jsonl bash scripts/reset_lab.sh
#        # also write DNS query/probe/health events as JSON lines
# ──────────────────────────────────────────────────────────────
set -euo pipefail
cd "$(dirname "$0")/.."
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo bash scripts/reset_lab.sh" >&2; exit 1; }

echo "[1/5] Stopping DNS redirector"
pkill -f "src.dns_redirector.server" || true

echo "[2/5] Removing topology"
python3 scripts/lab.py down

echo "[3/5] Recreating containers with empty caches"
docker compose down -v
docker compose up -d

echo "[4/5] Building topology"
python3 scripts/lab.py up

echo "[5/5] Starting DNS redirector (log: results/dns-server.log)"
mkdir -p results
events_arg=()
if [ -n "${DNS_EVENTS:-}" ]; then
  mkdir -p "$(dirname "$DNS_EVENTS")"
  events_arg=(--events "$DNS_EVENTS")
  echo "      DNS event log: $DNS_EVENTS"
fi
ip netns exec mcdn26-dns setsid python3 -m src.dns_redirector.server \
  --config configs/dns/policy.json --port 53 "${events_arg[@]}" \
  >>results/dns-server.log 2>&1 < /dev/null &
sleep 2
answer=$(ip netns exec mcdn26-c1 dig @10.26.40.53 cdn.lab.test A +short +time=2 +tries=1 || true)
if [ "$answer" = "10.26.110.10" ]; then
  echo "Lab ready: C1 resolves cdn.lab.test to E1, caches are empty."
else
  echo "Lab rebuilt, but DNS check failed (got '$answer'). See results/dns-server.log." >&2
  exit 1
fi
