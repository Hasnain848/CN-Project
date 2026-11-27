#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# Mini-CDN 26  ·  Phase 2-3 smoke check
#
# Checks caching (MISS then HIT, only the MISS reaches the origin,
# body hashes, 304 revalidation) and DNS (per-subnet answers, TTL,
# TCP, failover when E1 is unplugged, SERVFAIL when all are down).
#
# Run after `docker compose up -d` and `lab.py up`:
#   sudo bash scripts/smoke_check.sh
# Starts the DNS redirector in the dns namespace if it is not
# already running, and leaves it running afterwards.
# ──────────────────────────────────────────────────────────────
set -u
cd "$(dirname "$0")/.."

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo: sudo bash scripts/smoke_check.sh" >&2
  exit 1
fi

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
OUT="results/smoke-$STAMP.txt"
mkdir -p results
exec > >(tee "$OUT") 2>&1

DNS_IP=10.26.40.53
ORIGIN_IP=10.26.40.10
declare -A EDGE_IP=([e1]=10.26.110.10 [e2]=10.26.120.10 [e3]=10.26.130.10)
declare -A CLIENT_EDGE=([c1]=e1 [c2]=e2 [c3]=e3)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

pass=0
fail=0
ns() { ip netns exec "mcdn26-$1" "${@:2}"; }
check() {  # label expected actual
  if [ "$2" = "$3" ]; then
    echo "  PASS  $1 ($3)"; pass=$((pass + 1))
  else
    echo "  FAIL  $1: expected '$2', got '$3'"; fail=$((fail + 1))
  fi
}
# GET from a client namespace; prints "<status> <X-Cache-Status> <X-Edge-ID>"
# and saves the body to $TMP/body.
get() {  # client ip path request-id
  ns "$1" curl -s --max-time 5 -o "$TMP/body" -D "$TMP/headers" \
    -H "Host: cdn.lab.test" -H "X-Request-ID: $4" "http://$2$3" >/dev/null
  local code cache edge
  code=$(awk 'NR==1{print $2}' "$TMP/headers" | tr -d '\r')
  cache=$(grep -i '^x-cache-status:' "$TMP/headers" | awk '{print $2}' | tr -d '\r')
  edge=$(grep -i '^x-edge-id:' "$TMP/headers" | awk '{print $2}' | tr -d '\r')
  echo "${code:-none} ${cache:--} ${edge:--}"
}
origin_hits() {  # request-id → number of origin log lines carrying it
  docker compose exec -T origin cat /var/log/nginx/origin-access.json 2>/dev/null | grep -c "\"$1\""
}
origin_status() {  # request-id → HTTP status the origin logged for it
  docker compose exec -T origin cat /var/log/nginx/origin-access.json 2>/dev/null \
    | grep "\"$1\"" | tail -1 | sed -n 's/.*"status":\([0-9]*\).*/\1/p'
}
manifest_sha() {  # object id → expected SHA-256
  python3 -c "import json,sys; m=json.load(open('data/catalogue-manifest.json'))
print(next(o['sha256'] for o in m['objects'] if o['id']==sys.argv[1]))" "$1"
}
dig_a() {  # client [extra dig args] → answer IP, or the rcode if there is none
  local out
  out=$(ns "$1" dig @"$DNS_IP" cdn.lab.test A +time=2 +tries=1 "${@:2}")
  local ip
  ip=$(echo "$out" | awk '/^cdn\.lab\.test\..*IN[[:space:]]+A/{print $5; exit}')
  if [ -n "$ip" ]; then echo "$ip"; else echo "$out" | sed -n 's/.*status: \([A-Z]*\).*/\1/p' | head -1; fi
}
set_link() {  # edge up|down — unplug/replug the edge's cable at its LAN bridge
  ns fabric ip link set "p$1" "$2"
}
wait_for() {  # client expected max-seconds → seconds taken, or "timeout"
  local start now
  start=$(date +%s.%N)
  while true; do
    [ "$(dig_a "$1")" = "$2" ] && break
    now=$(date +%s.%N)
    if (( $(echo "$now - $start > $3" | bc) )); then echo timeout; return; fi
    sleep 0.2
  done
  now=$(date +%s.%N)
  printf '%.1f\n' "$(echo "$now - $start" | bc)"
}

echo "Mini-CDN smoke check · $STAMP"
echo

# ── 0. Containers and topology ────────────────────────────────
echo "[0] Containers and topology"
for svc in origin e1 e2 e3 c1 c2 c3 dns; do
  check "container $svc running" "running" "$(docker compose ps --format '{{.State}}' "$svc" 2>/dev/null)"
done
check "topology namespaces present" "11" "$(ip netns list | grep -c '^mcdn26-')"
echo

# ── 1. Origin reachable through both routers ──────────────────
echo "[1] Direct origin fetch (C1 → R1 → R2 → origin)"
read -r code _ _ <<<"$(get c1 "$ORIGIN_IP" /objects/obj-0001 "smoke-$STAMP-direct")"
check "origin returns 200" "200" "$code"
check "body matches manifest hash" "$(manifest_sha obj-0001)" "$(sha256sum "$TMP/body" | cut -d' ' -f1)"
echo

# ── 2. Edge caching: MISS then HIT, only MISS reaches origin ──
echo "[2] Edge caching (each client → its own edge)"
for client in c1 c2 c3; do
  edge=${CLIENT_EDGE[$client]}
  # Find an object this edge has not cached yet (earlier runs may have cached some).
  for _ in 1 2 3 4 5 6 7 8; do
    id=$(printf 'obj-%04d' $((RANDOM % 1000 + 1)))
    rid="smoke-$STAMP-$client-$id"
    read -r code cache got_edge <<<"$(get "$client" "${EDGE_IP[$edge]}" "/objects/$id" "$rid-1")"
    [ "$cache" = "MISS" ] && break
  done
  echo "  -- $client → $edge, $id"
  check "first request is a MISS" "MISS" "$cache"
  check "answered by $edge" "$edge" "$got_edge"
  check "body matches manifest hash" "$(manifest_sha "$id")" "$(sha256sum "$TMP/body" | cut -d' ' -f1)"
  check "MISS fetched from origin once" "1" "$(origin_hits "$rid-1")"
  read -r code cache _ <<<"$(get "$client" "${EDGE_IP[$edge]}" "/objects/$id" "$rid-2")"
  check "second request is a HIT" "HIT" "$cache"
  check "HIT did not touch origin" "0" "$(origin_hits "$rid-2")"
done
echo

# ── 3. Expiry and revalidation (5-second objects) ─────────────
echo "[3] Expiry and ETag revalidation (/short/objects/, max-age=5)"
id=$(printf 'obj-%04d' $((RANDOM % 1000 + 1)))
rid="smoke-$STAMP-short-$id"
get c1 "${EDGE_IP[e1]}" "/short/objects/$id" "$rid-1" >/dev/null
echo "  waiting 6 s for the cached copy to expire..."
sleep 6
read -r code cache _ <<<"$(get c1 "${EDGE_IP[e1]}" "/short/objects/$id" "$rid-2")"
check "client still gets 200" "200" "$code"
check "edge reports REVALIDATED" "REVALIDATED" "$cache"
check "origin answered 304 Not Modified" "304" "$(origin_status "$rid-2")"
check "body matches manifest hash" "$(manifest_sha "$id")" "$(sha256sum "$TMP/body" | cut -d' ' -f1)"
echo

# ── 4. DNS redirector ─────────────────────────────────────────
echo "[4] DNS routing"
if ! ns dns ss -lun 2>/dev/null | grep -q ':53 '; then
  echo "  starting DNS redirector (log: results/dns-server.log)"
  ns dns setsid python3 -m src.dns_redirector.server --config configs/dns/policy.json --port 53 \
    >>results/dns-server.log 2>&1 < /dev/null &
  sleep 3
fi
for client in c1 c2 c3; do
  edge=${CLIENT_EDGE[$client]}
  check "$client (UDP) → $edge" "${EDGE_IP[$edge]}" "$(dig_a "$client")"
done
check "c1 over TCP → e1" "${EDGE_IP[e1]}" "$(dig_a c1 +tcp)"
check "answer TTL is 5 s" "5" "$(ns c1 dig @"$DNS_IP" cdn.lab.test A +noall +answer | awk '{print $2; exit}')"
echo

# ── 5. Failover ───────────────────────────────────────────────
echo "[5] Failover: unplug E1, C1 should be sent to E2"
set_link e1 down
t=$(wait_for c1 "${EDGE_IP[e2]}" 15)
echo "  DNS stopped answering E1 after ${t} s (health check: 3 misses at 1 s intervals)"
check "c1 now gets e2" "${EDGE_IP[e2]}" "$(dig_a c1)"
read -r code _ got_edge <<<"$(get c1 "$(dig_a c1)" /objects/obj-0001 "smoke-$STAMP-failover")"
check "c1 request succeeds via fallback" "200 e2" "$code $got_edge"
check "c2 unaffected" "${EDGE_IP[e2]}" "$(dig_a c2)"
check "c3 unaffected" "${EDGE_IP[e3]}" "$(dig_a c3)"

echo "  replugging E1..."
set_link e1 up
t=$(wait_for c1 "${EDGE_IP[e1]}" 15)
echo "  E1 back in DNS answers after ${t} s (2 successful checks)"
check "c1 back on e1" "${EDGE_IP[e1]}" "$(dig_a c1)"
echo

echo "[6] All edges down → SERVFAIL"
for e in e1 e2 e3; do set_link "$e" down; done
t=$(wait_for c1 SERVFAIL 15)
echo "  SERVFAIL after ${t} s"
check "DNS returns SERVFAIL" "SERVFAIL" "$(dig_a c1)"
for e in e1 e2 e3; do set_link "$e" up; done
for client in c1 c2 c3; do
  wait_for "$client" "${EDGE_IP[${CLIENT_EDGE[$client]}]}" 15 >/dev/null
done
check "all edges restored (c3 → e3)" "${EDGE_IP[e3]}" "$(dig_a c3)"
echo

echo "Result: $pass passed, $fail failed"
echo "Transcript saved to $OUT"
[ "$fail" -eq 0 ]
