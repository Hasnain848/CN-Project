# Live demonstration runbook

How to present the Mini-CDN live: what to prepare, what to say at each step, what the audience should see, and what to do when something goes wrong.

The demo is driven by one script. It prints a talking point, shows the real command, runs it, and waits for Enter:

```bash
sudo bash scripts/demo.sh            # the real thing
sudo bash scripts/demo.sh --auto     # rehearsal: no pauses
sudo bash scripts/demo.sh --list     # the nine steps
sudo bash scripts/demo.sh --from 7   # resume at a step (lab must already be up)
```

Each run saves a transcript and the DNS event log in `results/demo/<time>/`.

| Setting | Default | Why |
|---|---|---|
| `DEMO_PROFILE` | `N2` | 10 ms RTT to E1 vs 100 ms to the origin: big enough to see, small enough to stay quick |
| `DEMO_LIMIT` | `300` | Requests per client in step 7; the three replays take about 70 s together |
| `DEMO_SCHEDULE` | `data/schedules/s42-0.8.json` | The primary seed and the middle skew |
| `EDGE_CACHE` | `20` | Same cache budget as the failure experiments |

Example: `sudo DEMO_LIMIT=200 bash scripts/demo.sh` for a shorter step 7.

## The day before

- [ ] `python3 -m unittest discover -s tests` passes.
- [ ] `ls data/objects | wc -l` prints 1000 and `data/schedules/s42-0.8.json` exists. If not, follow "One-time setup" in [RUNNING.md](../RUNNING.md).
- [ ] `results/analysis/report.md` and `results/analysis/plots/*.png` exist (`python3 scripts/analyze.py`).
- [ ] Run `sudo bash scripts/demo.sh --auto` start to finish **twice**. Keep the better transcript from `results/demo/` as Plan B.
- [ ] Open `captures/cdn-z0.8-s42-c20-N2/r2-s40.pcapng` in Wireshark and save the display filters you want (see "Wireshark" below).
- [ ] Laptop on mains power, notifications off, terminal font large (at least 16 pt), dark-on-light theme for projectors.

## Screen layout

- **Left (about 60%):** terminal running `demo.sh`. Make the window at least 110 columns wide; tables in steps 7 and 9 need it.
- **Right:** the live dashboard: start it with `sudo python3 -m src.dashboard.app` before step 1 and open http://127.0.0.1:8026 in your normal browser (not as root). It picks up the demo's DNS log by itself. Without it, use a terminal with `tail -f results/dns-server.log`. See [DASHBOARD_PLAN.md](DASHBOARD_PLAN.md).
- **Behind:** Wireshark with the saved capture, and the four plots from `results/analysis/plots/` open in an image viewer.

## Running order (about 15 minutes with talking)

| Step | Script runtime | What the audience must take away |
|---|---|---|
| 1 Build the lab | ~1 min | It is a real routed network on one laptop, rebuilt from nothing, caches empty |
| 2 Two routers | ~5 s | Every packet crosses R1 and R2: traceroute shows 3 hops |
| 3 Delay | ~10 s | Edges are near (10 ms RTT), the origin is far (100 ms RTT) |
| 4 DNS | ~5 s | Our redirector answers by source subnet; C1→E1, C2→E2, C3→E3; `aa` flag on the wire |
| 5 Caching | ~2 s | MISS then HIT; only the MISS reaches the origin; body hash matches; caches are independent |
| 6 Revalidation | ~8 s | Expired copy: conditional GET, origin 304, client still gets 200 |
| 7 Workload | ~70 s | Same requests three times: direct, cold CDN, warm CDN; origin load and latency compared |
| 8 Failure | ~25 s | E1 unplugged: failures are visible, E1 excluded, C1 moved to E2, E1 restored on replug |
| 9 Results | instant | Numbers from 117 runs, with mean ± sd over 3 seeds, cross-checked against packet captures |

## Step by step

### 1. Build the lab

Runs `reset_lab.sh` with `DNS_EVENTS` set, so the DNS redirector also writes its event log. Expect `Lab ready: C1 resolves cdn.lab.test to E1` and eight running containers (origin, e1–e3, and the c1–c3/dns placeholders).

Say: containers start with `network_mode: none`; `lab.py` attaches every interface itself, so Docker never provides a shortcut between clients and servers.

### 2. Two-router topology

Expect C1's default route via `10.26.10.1`, R1's routes to `10.26.110/120/130/40.0/24` via `10.26.254.2`, and a 3-hop traceroute: `10.26.10.1`, `10.26.254.2`, `10.26.40.10`.

### 3. Network delay

Expect ping averages of about **10 ms** to E1 and **100 ms** to the origin with N2. Delay is added in both directions on R2's link to each server (netem on egress, an IFB device for ingress). DNS is never delayed.

### 4. DNS

A `tcpdump` in C1 prints the query and the answer, then `dig` shows `flags: qr aa rd` and `cdn.lab.test. 5 IN A 10.26.110.10`. Then one line per client: C1→E1, C2→E2, C3→E3.

Say: clients ask the redirector directly (not through a recursive resolver) so it sees their real source address. Unknown subnets get REFUSED, and SERVFAIL comes back when no edge is healthy.

### 5. Caching

Expect, from C1:

```
C1 → E1  1st GET /objects/obj-0777 → HTTP 200   X-Cache-Status: MISS  X-Edge-ID: e1   ~120 ms
C1 → E1  2nd GET /objects/obj-0777 → HTTP 200   X-Cache-Status: HIT   X-Edge-ID: e1    ~10 ms
```

then "1 origin log line" for the MISS and "0" for the HIT (matched by `X-Request-ID`, which the edge forwards to the origin), the SHA-256 check, and C2 getting a **MISS from E2** for the same object.

### 6. Revalidation

Expect a MISS, a 6-second countdown, then `REVALIDATED` and `Origin answered … with HTTP 304`.

### 7. Workload

Three replays of the same 900 requests. Typical shape (numbers vary by run):

| run | hit ratio | mean | p50 | origin requests |
|---|---|---|---|---|
| direct | – | ~100 ms | ~100 ms | 900 |
| cdn (cold) | ~35–40% | lower than direct | can be **higher** than direct | ~560 |
| cdn (warm) | ~90%+ | far lower | ~10–40 ms | small |

**Explain the cold row, don't hide it.** A MISS pays client→edge *and* edge→origin, so a cold or tiny cache can be slower than going direct. Your 5% cache results show the same effect (N2, skew 0.6: CDN mean 128 ms vs direct 102 ms). Hit ratio decides whether a CDN helps, and that's exactly what the 117-run matrix measures.

### 8. Failure

One line per request from C1, every half second. Expected sequence:

1. `DNS → E1 … 200 MISS`, then `HIT` (healthy).
2. `>>> unplugging E1`, followed by several `FAILED (no reply within 1 s)` lines. These are real failed attempts, not hidden or retried.
3. About 4 s later: `>>> DNS now answers E2`. Lines change to `DNS → E2 … MISS from e2`, then `HIT from e2` (E2's cache was cold for this object).
4. `>>> plugging E1 back in`, and about 2 s later `DNS answers E1 again`.

Then the DNS event log timeline: first failed probe (~1 s), excluded (~4 s), first answer sending C1 to E2, and restore after replug (~1.5–2 s).

Say why the experiment numbers are longer (about 8 s to C1's first fallback answer): the real client caches the DNS answer for the 5 s TTL, while the demo loop asks DNS before every request.

### 9. Results

Prints the run accounting, the N2 hit-ratio table, the E1 failure table and the packet-capture cross-check. Then switch to the plots and Wireshark.

## Wireshark (optional, after step 9)

Open `captures/cdn-z0.8-s42-c20-N2/r2-s40.pcapng` (R2's link to the origin and DNS) or `r1-t0.pcapng` (the transit link). Useful display filters:

| Filter | Shows |
|---|---|
| `dns` | Queries from 10.26.10/20/30.10 and the A answers; check the `aa` flag and TTL 5 |
| `http.response and http.response.code == 200` | Origin responses: these are MISSes; their number equals the run's origin requests |
| `tcp.flags.syn == 1 and tcp.flags.ack == 0` | New connections; few of them, because of keep-alive |
| `http.request.line contains "If-None-Match"`, `http.response.code == 304` | Revalidation. Not in the experiment captures (objects stay fresh for 24 h there): capture step 6 live with `sudo ip netns exec mcdn26-r2 tcpdump -ni s40 -w /tmp/reval.pcapng port 80` |

## Extra commands for questions

```bash
# All edges down → SERVFAIL
for e in pe1 pe2 pe3; do sudo ip netns exec mcdn26-fabric ip link set $e down; done
sudo ip netns exec mcdn26-c1 dig @10.26.40.53 cdn.lab.test A | grep status
for e in pe1 pe2 pe3; do sudo ip netns exec mcdn26-fabric ip link set $e up; done

# What delay is applied right now
sudo python3 scripts/lab.py shape show

# Is the topology really isolated? (bypass test and routes)
sudo python3 scripts/lab.py verify
```

Never use `docker compose restart e1` to fail an edge. It gives E1 a new network namespace and cuts its cable for good. Unplug with `pe1 down` instead; `demo.sh` always plugs E1 back in, even after Ctrl+C.

## If something goes wrong

| Symptom | Do this |
|---|---|
| Step 1 ends with `DNS check failed` | `cat results/dns-server.log`, then rerun `sudo bash scripts/demo.sh` (step 1 rebuilds everything) |
| Any later step misbehaves | Ctrl+C, then `sudo bash scripts/demo.sh --from <step>`. If the lab itself is broken, start from step 1 |
| Step 7 is too slow | Ctrl+C, rerun with `DEMO_LIMIT=150 … --from 7` |
| Step 8 never switches to E2 | Check `tail results/dns-server.log` for `EXCLUDED`; `sudo ip netns exec mcdn26-fabric ip link show pe1` must say `DOWN` |
| Nothing works at all | Plan B: show the rehearsal transcript from `results/demo/<time>/transcript.txt`, then the plots and Wireshark |

## Likely questions

- **Why DNS-based redirection?** It needs no client changes and works per subnet. The cost is reaction time, bounded by TTL plus health detection: about 4 s to exclusion and about 8 s until a caching client moves.
- **Why does C1 take ~8 s to move when E1 is excluded after ~4 s?** C1 keeps its DNS answer for the 5 s TTL. Shorter TTLs mean faster failover but more DNS queries.
- **Why is the CDN sometimes slower than direct?** A MISS costs two legs. With a 5% cache and low skew, MISSes dominate (see the latency table at N2/N3).
- **How do you know the numbers are right?** Every attempt is logged with a body hash (0 mismatches in 1,170,000 attempts). Captured runs were recounted from the packets (HIT/MISS headers, origin requests, DNS answers), and the counts agree exactly with the logs.
- **Why is the 5% cache bigger than 5%?** nginx enforces `max_size` only every few seconds, so occupancy overshoots between checks. We report measured average and peak occupancy next to the nominal size.
- **Why `$uri` as the cache key?** Objects are identified by path only. Query strings and Host don't change the content, so they mustn't split the cache.
- **What were the 57 failed attempts?** All in the 9 failure runs: requests sent to E1 between the unplug and C1's next DNS lookup. Healthy runs had 0 failures.
