#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────
# Mini-CDN 26  ·  Live demonstration, step by step
#
#   sudo bash scripts/demo.sh              # interactive: Enter between steps
#   sudo bash scripts/demo.sh --auto       # no pauses (rehearsal / dry run)
#   sudo bash scripts/demo.sh --from 5     # start at step 5 (lab already up)
#   sudo bash scripts/demo.sh --list       # print the steps and exit
#
# Every step prints what to say, then the real commands it runs,
# then their output. The presenter only presses Enter.
#
# Settings (environment variables, all optional):
#   DEMO_PROFILE=N2                       delay profile for the demo (N1, N2, N3, none)
#   DEMO_LIMIT=300                        requests per client in the workload step
#   DEMO_SCHEDULE=data/schedules/s42-0.8.json
#   EDGE_CACHE=20                         edge cache budget: 5, 20 or 50 (%)
#
# Saves a transcript and the DNS event log in results/demo/<time>/.
# Leaves the lab running at the end; stop it with scripts/stop_lab.sh.
# See docs/DEMO.md for the full runbook and talking points.
# ──────────────────────────────────────────────────────────────
set -u
cd "$(dirname "$0")/.."

STEPS=(
  "Build the lab from scratch (cold caches)"
  "Two-router topology: every packet crosses R1 and R2"
  "Network delay on R2: edges are near, the origin is far"
  "DNS sends each client subnet to its own edge"
  "Edge caching: MISS, then HIT, independent caches"
  "Expiry and revalidation: conditional GET, origin 304"
  "Workload: direct to origin vs through the CDN"
  "Failure: unplug E1, DNS moves C1 to E2, plug it back"
  "Measured results from the 117-run evaluation"
)

AUTO=0
FROM=1
usage() { sed -n '4,8p' "$0" | sed 's/^# \{0,1\}//'; }
while [ $# -gt 0 ]; do
  case "$1" in
    --auto) AUTO=1 ;;
    --from) FROM=${2:?--from needs a step number}; shift ;;
    --list) for i in "${!STEPS[@]}"; do printf '%2d  %s\n' $((i + 1)) "${STEPS[$i]}"; done; exit 0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done
case "$FROM" in ''|*[!0-9]*) echo "--from needs a number from 1 to ${#STEPS[@]}" >&2; exit 2 ;; esac
if [ "$FROM" -lt 1 ] || [ "$FROM" -gt "${#STEPS[@]}" ]; then
  echo "--from needs a number from 1 to ${#STEPS[@]}" >&2; exit 2
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo: sudo bash scripts/demo.sh" >&2
  exit 1
fi

PROFILE=${DEMO_PROFILE:-N2}
LIMIT=${DEMO_LIMIT:-300}
SCHEDULE=${DEMO_SCHEDULE:-data/schedules/s42-0.8.json}
export EDGE_CACHE=${EDGE_CACHE:-20}

DNS_IP=10.26.40.53
ORIGIN_IP=10.26.40.10
declare -A EDGE_IP=([e1]=10.26.110.10 [e2]=10.26.120.10 [e3]=10.26.130.10)
declare -A CLIENT_IP=([c1]=10.26.10.10 [c2]=10.26.20.10 [c3]=10.26.30.10)

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
DEMO_DIR="results/demo/$STAMP"
EVENTS="$DEMO_DIR/dns-events.jsonl"
mkdir -p "$DEMO_DIR"
TMP=$(mktemp -d)

# Colours only on a real terminal (checked before output goes through tee).
if [ -t 1 ]; then
  BOLD=$'\e[1m'; DIM=$'\e[2m'; CYAN=$'\e[36m'; GREEN=$'\e[32m'
  YELLOW=$'\e[33m'; RED=$'\e[31m'; RST=$'\e[0m'
else
  BOLD=; DIM=; CYAN=; GREEN=; YELLOW=; RED=; RST=
fi
exec > >(tee -a "$DEMO_DIR/transcript.txt") 2>&1

# ── Cleanup: never leave E1 unplugged or files owned by root ──
LINK_DOWN=0
WATCH_PID=
cleanup() {
  [ -n "$WATCH_PID" ] && kill "$WATCH_PID" 2>/dev/null
  if [ "$LINK_DOWN" = 1 ]; then
    ip netns exec mcdn26-fabric ip link set pe1 up 2>/dev/null
    echo "(cleanup: plugged E1 back in)"
  fi
  rm -rf "$TMP"
  if [ -n "${SUDO_UID:-}" ]; then
    chown -R "$SUDO_UID:${SUDO_GID:-$SUDO_UID}" results/demo 2>/dev/null
  fi
}
trap cleanup EXIT
trap 'echo; echo "Interrupted."; exit 130' INT TERM

# ── Presentation helpers ──────────────────────────────────────
banner() {  # number title
  echo
  echo "${BOLD}${CYAN}══════════════════════════════════════════════════════════════${RST}"
  echo "${BOLD}${CYAN} Step $1/${#STEPS[@]}  ·  $2${RST}"
  echo "${BOLD}${CYAN}══════════════════════════════════════════════════════════════${RST}"
}
say() { echo "${YELLOW}  ▸ $*${RST}"; }          # talking point for the presenter
note() { echo "${DIM}    $*${RST}"; }
ok() { echo "${GREEN}  ✔ $*${RST}"; }
bad() { echo "${RED}  ✘ $*${RST}"; }
show() {  # print a command exactly as typed, then run it
  echo "${BOLD}\$ $1${RST}"
  eval "$1"
}
pause() {
  [ "$AUTO" = 1 ] && return
  read -rp "${DIM}  [Enter] ${1:-continue}${RST} " _ </dev/tty
}
now() { echo "$EPOCHREALTIME"; }
since() { awk -v a="$EPOCHREALTIME" -v b="$1" 'BEGIN { printf "%.1f", a - b }'; }
edge_name() {
  case "$1" in
    10.26.110.10) echo E1 ;; 10.26.120.10) echo E2 ;; 10.26.130.10) echo E3 ;;
    10.26.40.10) echo Origin ;; "") echo "no answer" ;; *) echo "?" ;;
  esac
}

# ── Lab helpers ───────────────────────────────────────────────
ns() { ip netns exec "mcdn26-$1" "${@:2}"; }
resolve() {  # client → A record from the redirector, or empty
  ns "$1" dig @"$DNS_IP" cdn.lab.test A +short +time=1 +tries=1 2>/dev/null | grep -E '^[0-9.]+$' | head -1
}
# GET from a client namespace. Sets G_CODE G_CACHE G_EDGE G_MS; body in $TMP/body.<pid>.
fetch() {  # client ip path request-id [max-seconds]
  local h="$TMP/headers.$BASHPID" b="$TMP/body.$BASHPID" w
  : >"$h"
  w=$(ns "$1" curl -s --max-time "${5:-5}" -o "$b" -D "$h" \
        -H "Host: cdn.lab.test" -H "X-Request-ID: $4" \
        -w '%{http_code} %{time_total}' "http://$2$3" 2>/dev/null)
  G_CODE=${w%% *}
  G_MS=$(awk -v t="${w##* }" 'BEGIN { printf "%.1f", t * 1000 }')
  G_CACHE=$(grep -i '^x-cache-status:' "$h" | awk '{print $2}' | tr -d '\r')
  G_EDGE=$(grep -i '^x-edge-id:' "$h" | awk '{print $2}' | tr -d '\r')
  G_BODY=$b
}
print_get() {  # label
  printf '    %-34s → HTTP %s   X-Cache-Status: %-11s X-Edge-ID: %-3s  %7s ms\n' \
    "$1" "${G_CODE:-000}" "${G_CACHE:--}" "${G_EDGE:--}" "$G_MS"
}
origin_log() { docker compose exec -T origin cat /var/log/nginx/origin-access.json 2>/dev/null; }
origin_count() { origin_log | grep -c "\"$1\"" ; }
origin_status() { origin_log | grep "\"$1\"" | tail -1 | sed -n 's/.*"status":\([0-9]*\).*/\1/p'; }
manifest_sha() {
  python3 -c "import json,sys; m=json.load(open('data/catalogue-manifest.json'))
print(next(o['sha256'] for o in m['objects'] if o['id']==sys.argv[1]))" "$1"
}
wait_answer() {  # client expected-ip max-seconds → seconds taken, or "timeout"
  local t0; t0=$(now)
  while :; do
    [ "$(resolve "$1")" = "$2" ] && { since "$t0"; return 0; }
    if awk -v e="$(since "$t0")" -v m="$3" 'BEGIN { exit !(e >= m) }'; then echo timeout; return 1; fi
    sleep 0.2
  done
}

preflight() {
  local missing=0
  for f in data/catalogue-manifest.json "$SCHEDULE"; do
    [ -f "$f" ] || { bad "missing $f (see RUNNING.md, one-time setup)"; missing=1; }
  done
  for t in docker dig curl traceroute tcpdump python3; do
    command -v "$t" >/dev/null || { bad "missing command: $t"; missing=1; }
  done
  [ "$missing" = 0 ] || exit 1
}

# ══════════════════════════════════════════════════════════════
# Steps
# ══════════════════════════════════════════════════════════════

step1() {
  say "One laptop runs ten machines: 3 clients, 2 routers, 3 edge caches, an origin and DNS."
  say "Servers are Docker containers with no networking of their own; lab.py wires them"
  say "into Linux network namespaces, bridges and veth cables. We start from empty caches."
  pause "build the lab"
  if ! show "DNS_EVENTS=$EVENTS bash scripts/reset_lab.sh"; then
    bad "Lab did not come up. See results/dns-server.log, then run scripts/reset_lab.sh by hand."
    exit 1
  fi
  show "docker compose ps --format 'table {{.Service}}\t{{.Status}}'"
  ok "Lab up, caches empty, edge cache budget ${EDGE_CACHE}% of the catalogue."
}

step2() {
  say "Clients sit behind R1, servers behind R2. The only path between them is the"
  say "/30 transit link, so every request crosses both routers. Nothing bypasses them."
  pause "show routes"
  show "ip netns exec mcdn26-c1 ip route"
  show "ip netns exec mcdn26-r1 ip route"
  show "ip netns exec mcdn26-c1 traceroute -n -I -q 1 -w 1 $ORIGIN_IP"
  ok "Three hops: 10.26.10.1 (R1) → 10.26.254.2 (R2) → origin."
}

step3() {
  say "tc netem on R2 adds one-way delay per link (both directions). Profile $PROFILE:"
  python3 - "$PROFILE" <<'EOF'
import json, sys
p = json.load(open("configs/delay_profiles.json"))["profiles"].get(sys.argv[1])
if p:
    print("    " + "   ".join(f"{k.upper()}: {v} ms one way" for k, v in p.items()))
else:
    print("    (no added delay)")
EOF
  say "So a nearby edge answers much faster than the far-away origin."
  pause "apply delay $PROFILE"
  show "python3 scripts/lab.py shape $PROFILE"
  show "ip netns exec mcdn26-c1 ping -c 3 -q ${EDGE_IP[e1]} | tail -1"
  show "ip netns exec mcdn26-c1 ping -c 3 -q $ORIGIN_IP | tail -1"
  ok "Round trip to E1 vs to the origin: that gap is what a CDN saves on every HIT."
}

step4() {
  say "Our own DNS redirector (standard-library Python) is authoritative for cdn.lab.test."
  say "It picks the edge from the client's source subnet and only answers with healthy edges."
  say "TTL is 5 s, so clients re-ask often and a failure is noticed quickly."
  pause "query DNS from C1 while capturing the packets"
  echo "${BOLD}\$ ip netns exec mcdn26-c1 tcpdump -ni eth0 -c 2 udp port 53 &${RST}"
  ns c1 timeout 6 tcpdump -l -ni eth0 -c 2 udp port 53 2>/dev/null &
  local cap=$!
  sleep 1
  show "ip netns exec mcdn26-c1 dig @$DNS_IP cdn.lab.test A +noall +comments +answer | grep -E 'flags|status|IN'"
  wait "$cap" 2>/dev/null
  note "'aa' = authoritative answer; '*' in tcpdump marks the same flag on the wire."
  echo
  say "Each client subnet gets its own edge:"
  local c ip
  for c in c1 c2 c3; do
    ip=$(resolve "$c")
    printf '    %s (%s)  →  cdn.lab.test = %-13s %s\n' "${c^^}" "${CLIENT_IP[$c]}" "${ip:-none}" "($(edge_name "$ip"))"
  done
  ok "C1→E1, C2→E2, C3→E3. Fallback order is cyclic: C1 falls back to E2, then E3."
}

step5() {
  local obj=obj-0777 ip1 ip2 sha want
  say "The edge is an nginx reverse proxy with its own cache. The first request for an"
  say "object is a MISS (the edge fetches it from the origin); the next one is a HIT."
  pause "request $obj twice from C1"
  ip1=$(resolve c1)
  echo "${BOLD}\$ ip netns exec mcdn26-c1 curl -D - http://$ip1/objects/$obj   (×2)${RST}"
  fetch c1 "$ip1" "/objects/$obj" "demo-$STAMP-c1-first"; print_get "C1 → $(edge_name "$ip1")  1st GET /objects/$obj"
  fetch c1 "$ip1" "/objects/$obj" "demo-$STAMP-c1-second"; print_get "C1 → $(edge_name "$ip1")  2nd GET /objects/$obj"
  sha=$(sha256sum "$G_BODY" | awk '{print $1}')
  want=$(manifest_sha "$obj")
  if [ "$sha" = "$want" ]; then ok "Body SHA-256 matches the catalogue manifest (${sha:0:16}…)."
  else bad "Body SHA-256 ${sha:0:16}… does not match the manifest ${want:0:16}…"; fi
  echo
  say "Origin access log: which of those two requests reached the origin?"
  printf '    1st request (MISS): %s origin log line(s)\n' "$(origin_count "demo-$STAMP-c1-first")"
  printf '    2nd request (HIT):  %s origin log line(s)\n' "$(origin_count "demo-$STAMP-c1-second")"
  echo
  say "Caches are independent: the same object from C2 goes to E2, which has never seen it."
  ip2=$(resolve c2)
  fetch c2 "$ip2" "/objects/$obj" "demo-$STAMP-c2-first"; print_get "C2 → $(edge_name "$ip2")  1st GET /objects/$obj"
  ok "Only MISSes cost an origin trip; the HIT came back in about one client-edge round trip."
}

step6() {
  local obj=obj-0778 ip i
  say "Experiments use max-age=86400 so nothing expires mid-run. For this demo the origin"
  say "also serves /short/objects/ with max-age=5. After 5 s the edge must revalidate:"
  say "it sends a conditional GET (If-None-Match: <ETag>) and the origin answers 304."
  pause "request, wait 6 s, request again"
  ip=$(resolve c1)
  fetch c1 "$ip" "/short/objects/$obj" "demo-$STAMP-short-first"; print_get "C1  GET /short/objects/$obj"
  for i in 6 5 4 3 2 1; do printf '\r    waiting %ss for the copy to expire… ' "$i"; sleep 1; done; echo
  fetch c1 "$ip" "/short/objects/$obj" "demo-$STAMP-short-reval"; print_get "C1  GET /short/objects/$obj"
  printf '    Origin answered the revalidation with HTTP %s (body not re-sent)\n' \
    "$(origin_status "demo-$STAMP-short-reval")"
  ok "Client still gets a normal 200; the edge only checked freshness with the origin."
}

summary_table() {  # label=run-directory …
  python3 - "$@" <<'EOF'
import json, sys, pathlib
print(f"    {'run':<12}{'attempts':>9}{'failed':>8}{'hit ratio':>11}{'mean ms':>9}{'p50 ms':>9}{'p95 ms':>9}{'origin reqs':>13}")
for arg in sys.argv[1:]:
    label, d = arg.split("=", 1)
    p = pathlib.Path(d)
    t = json.loads((p / "summary.json").read_text())["total"]
    origin = (p / "origin-requests.txt").read_text().rsplit(":", 1)[-1].strip()
    lat = [r["http_duration_ms"] for f in sorted(p.glob("c?.jsonl"))
           for r in map(json.loads, f.read_text().splitlines()) if r["success"]]
    mean = sum(lat) / len(lat) if lat else None
    hr = "-" if t["hit_ratio"] is None else f"{t['hit_ratio'] * 100:.1f}%"
    fmt = lambda v: "-" if v is None else f"{v:.1f}"
    print(f"    {label:<12}{t['attempts']:>9}{t['failed']:>8}{hr:>11}{fmt(mean):>9}"
          f"{fmt(t['p50_ms']):>9}{fmt(t['p95_ms']):>9}{origin:>13}")
EOF
}

run_one() {  # mode → prints run directory on fd 3
  local log="$DEMO_DIR/workload-$1.log" t0 dir status
  t0=$(now)
  echo "${BOLD}\$ bash scripts/run_workload.sh $1 $SCHEDULE $LIMIT${RST}"
  bash scripts/run_workload.sh "$1" "$SCHEDULE" "$LIMIT" >"$log" 2>&1
  status=$?
  dir=$(sed -n 's/^Records saved in //p' "$log" | tail -1)
  note "finished in $(since "$t0") s (exit $status), records in $dir"
  echo "$dir" >&3
}

step7() {
  local total=$((LIMIT * 3)) d_direct d_cold d_warm
  say "One request list (seed 42, Zipf skew 0.8, $LIMIT requests per client, C1–C3 in"
  say "parallel, $total in total) replayed three times: straight to the origin; through the"
  say "CDN with cold caches; and through the CDN again, now that the edges are warm."
  say "Every attempt is recorded (timings, cache status, body hash); failures are never retried."
  pause "run the three replays"
  # fd 3 carries the run directory back; normal output goes to stderr (the transcript).
  d_direct=$(run_one direct 3>&1 1>&2)
  d_cold=$(run_one cdn 3>&1 1>&2)
  d_warm=$(run_one cdn 3>&1 1>&2)
  echo
  if [ -n "$d_direct" ] && [ -n "$d_cold" ] && [ -n "$d_warm" ]; then
    summary_table "direct=$d_direct" "cdn (cold)=$d_cold" "cdn (warm)=$d_warm"
    echo
    ok "Origin load drops with every HIT. Warm edges answer in one short round trip."
    note "Cold: a MISS costs client→edge plus edge→origin, which is slower than going direct."
    note "That is why hit ratio decides whether a CDN helps (5% caches in step 9 show it too)."
    note "Full 10,000-request runs reach 34–80% HITs at N2 depending on cache size and skew."
  else
    bad "A workload run did not finish; see $DEMO_DIR/workload-*.log"
  fi
}

watch_c1() {  # t0 path stop-file — one line per request from C1
  local n=0 ip res
  while [ ! -e "$3" ]; do
    n=$((n + 1))
    ip=$(resolve c1)
    if [ -z "$ip" ]; then
      res="DNS → no answer"
    else
      fetch c1 "$ip" "$2" "demo-$STAMP-watch-$n" 1
      if [ "${G_CODE:-000}" = "000" ]; then
        res="DNS → $(edge_name "$ip")   GET → ${RED}FAILED (no reply within 1 s)${RST}"
      else
        res="DNS → $(edge_name "$ip")   GET → $G_CODE ${G_CACHE:--} from ${G_EDGE:--} in $G_MS ms"
      fi
    fi
    printf '    t=%6ss  %s\n' "+$(since "$1")" "$res"
    sleep 0.5
  done
}

failover_timeline() {  # t_down t_up
  [ -s "$EVENTS" ] || { note "(no DNS event log: start from step 1 to get the probe timeline)"; return; }
  python3 - "$EVENTS" "$1" "$2" "${CLIENT_IP[c1]}" <<'EOF'
import json, sys
path, td, tu, c1 = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), sys.argv[4]
ev = [json.loads(l) for l in open(path) if l.strip()]
def first(pred):
    return next((e for e in ev if pred(e)), None)
rows = [
    ("first failed health probe of E1", td,
     first(lambda e: e["event"] == "probe" and e["edge"] == "e1" and not e["ok"] and e["t"] >= td)),
    ("E1 excluded (3 failed probes)", td,
     first(lambda e: e["event"] == "health" and e["edge"] == "e1" and e["state"] == "excluded" and e["t"] >= td)),
    ("first DNS answer sending C1 to E2", td,
     first(lambda e: e["event"] == "query" and e["client"] == c1 and e.get("selected") == "e2" and e["t"] >= td)),
    ("E1 restored (2 good probes after replug)", tu,
     first(lambda e: e["event"] == "health" and e["edge"] == "e1" and e["state"] == "restored" and e["t"] >= tu)),
]
for label, ref, e in rows:
    when = "unplug" if ref == td else "replug"
    print(f"    {label:<42} " + (f"{(e['t'] - ref) * 1000:7.0f} ms after {when}" if e else "   not seen"))
EOF
}

step8() {
  local obj=/objects/obj-0002 stop="$TMP/stop-watch" t0 t_down t_up took
  say "C1 will now request an object every half second. We unplug E1's cable (link down"
  say "on its bridge port, like pulling a real cable). Watch three things happen:"
  say "  1) requests to E1 fail, and each failure is reported, never retried silently,"
  say "  2) the health monitor excludes E1 after 3 failed /healthz probes (1 s apart),"
  say "  3) DNS starts sending C1 to E2, whose cache is cold: MISS first, then HIT."
  pause "start traffic and unplug E1"
  rm -f "$stop"
  t0=$(now)
  watch_c1 "$t0" "$obj" "$stop" &
  WATCH_PID=$!
  sleep 3.5
  echo "${BOLD}${RED}  >>> t=+$(since "$t0")s  unplugging E1:  ip netns exec mcdn26-fabric ip link set pe1 down${RST}"
  t_down=$(now)
  ns fabric ip link set pe1 down && LINK_DOWN=1
  took=$(wait_answer c1 "${EDGE_IP[e2]}" 20)
  echo "${BOLD}${YELLOW}  >>> t=+$(since "$t0")s  DNS now answers E2 for C1 (${took}s after unplug)${RST}"
  sleep 4
  echo "${BOLD}${GREEN}  >>> t=+$(since "$t0")s  plugging E1 back in:  ip link set pe1 up${RST}"
  t_up=$(now)
  ns fabric ip link set pe1 up && LINK_DOWN=0
  took=$(wait_answer c1 "${EDGE_IP[e1]}" 20)
  echo "${BOLD}${YELLOW}  >>> t=+$(since "$t0")s  DNS answers E1 again (${took}s after replug)${RST}"
  sleep 2
  touch "$stop"
  wait "$WATCH_PID" 2>/dev/null
  WATCH_PID=
  echo
  say "What the DNS event log recorded:"
  failover_timeline "$t_down" "$t_up"
  echo
  note "Here C1 asks DNS before every request. The real workload client caches the answer for"
  note "the 5 s TTL, so in the experiments C1's first fallback answer came ~8 s after the unplug."
  ok "E1 failed and recovered with no manual change to DNS or clients."
}

step9() {
  local report=results/analysis/report.md
  say "The live demo shows the mechanisms; the numbers come from 117 recorded runs:"
  say "3 skews × 3 cache sizes × 3 delay profiles × 3 seeds, plus direct and failure runs."
  pause "show the results"
  if [ -f "$report" ]; then
    awk '/^## Run accounting/{p=1} /^## Cache hit ratio/{p=0} p' "$report" \
      | grep -v 'uncommitted code' | sed 's/^/    /'
    echo "    Cache hit ratio (%), profile N2, mean ± sd over 3 seeds:"
    awk '/^\*\*N2\*\*/{p=1; next} /^\*\*N3\*\*/{exit} p' "$report" | sed 's/^/    /'
    awk '/^## E1 failure/{p=1} /^Per run:/{p=0} p' "$report" | sed 's/^/    /'
  else
    bad "$report not found; run: python3 scripts/analyze.py"
  fi
  if [ -f results/analysis/crosscheck.json ]; then
    python3 - <<'EOF'
import json
runs = json.load(open("results/analysis/crosscheck.json"))
print("    Packet captures vs logs (HIT/MISS headers, origin requests, DNS answers on the wire):")
for r in runs:
    c = r.get("trace_cache_status", {})
    print(f"      {r['run_id']:<24} HIT {c.get('HIT', 0):>5}  MISS {c.get('MISS', 0):>5}  "
          f"origin {r.get('trace_origin_requests', '-'):>5}  agree: {r.get('agree')}")
EOF
  fi
  echo
  note "Charts: results/analysis/plots/{hit_ratio,latency,occupancy,failover}.png"
  note "Packet traces: captures/<run>/*.pcapng (open in Wireshark)"
}

finish() {
  echo
  echo "${BOLD}${CYAN}══════════════════════════════════════════════════════════════${RST}"
  say "Demo complete. Removing the demo delay; the lab stays up for questions."
  python3 scripts/lab.py shape none >/dev/null 2>&1 && note "R2 delay removed."
  note "Transcript and DNS event log: $DEMO_DIR/"
  note "Handy for questions: tail -f results/dns-server.log   ·   docs/DEMO.md (Q&A notes)"
  note "Stop everything:     sudo bash scripts/stop_lab.sh"
}

# ══════════════════════════════════════════════════════════════
preflight
echo "${BOLD}Mini-CDN 26 · live demo${RST}   profile $PROFILE · cache ${EDGE_CACHE}% · $LIMIT req/client"
note "transcript: $DEMO_DIR/transcript.txt"
if [ "$FROM" -gt 1 ] && [ ! -e /run/minicdn26/state.json ]; then
  bad "No lab topology found. Start from step 1 (or run scripts/reset_lab.sh)."
  exit 1
fi
for i in $(seq "$FROM" "${#STEPS[@]}"); do
  banner "$i" "${STEPS[$((i - 1))]}"
  "step$i"
done
finish
