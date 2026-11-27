#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# Mini-CDN 26  ·  Stop the lab
#
#   sudo bash scripts/stop_lab.sh
#
# Stops the DNS redirector, removes the topology and stops the
# containers. Cache and log volumes are kept; reset_lab.sh empties them.
# ──────────────────────────────────────────────────────────────
set -euo pipefail
cd "$(dirname "$0")/.."
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo bash scripts/stop_lab.sh" >&2; exit 1; }

pkill -f "src.dns_redirector.server" || true
python3 scripts/lab.py down
docker compose down
echo "Lab stopped."
