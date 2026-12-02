# Live dashboard: implementation plan

Status (2026-11-30): D1-D5 implemented in `src/dashboard/` with 27 tests in `tests/test_dashboard.py`; checked against replayed runs, not yet against the live lab under sudo (D6). Stack: FastAPI + uvicorn for the web layer, standard library for everything else (decided 2026-11-30).

## Purpose

During the live demo ([DEMO.md](DEMO.md)) the audience has to follow several terminals at once. The dashboard is one browser page next to the demo terminal. It shows what the lab is doing right now:

- which edges are healthy and which links are up,
- where DNS is sending each client subnet,
- how many HITs, MISSes and origin fetches each edge has served,
- each request as it happens, with its latency.

It is a **window, not a control panel**. Every action stays a real command in the terminal (`demo.sh`, `ip link set pe1 down`, …), which is better evidence anyway.

## Non-goals

- No buttons that change the lab: no starting, stopping, unplugging or shaping from the page.
- No new measurement path. The dashboard reads logs and state that already exist and never sends traffic into the lab.
- Not used for, or during, the measured experiments. The 117 runs are already done; if any are re-run, stop the dashboard first.
- No frontend framework or build step: one HTML file with vanilla JavaScript. The web layer uses FastAPI, installed from Fedora's packages (see [Stack](#stack)). Everything else stays standard library.
- No authentication or remote access. It binds to 127.0.0.1 only.

## What the page shows

```
┌───────────────────────────────────────────────────────────────────────────────┐
│ Mini-CDN 26 · live          topology: UP · delay: N2 · cache: 20% · DNS: up   │
├──────────────────────────────────────────────┬────────────────────────────────┤
│  TOPOLOGY                                    │  DNS ANSWERS (TTL 5 s)         │
│                                    ┌──[E1]●  │  C1 10.26.10.0/24 → E1  0.4 s  │
│  [C1]──┐                           │         │  C2 10.26.20.0/24 → E2  1.2 s  │
│  [C2]──┼──(R1)═══transit═══(R2)────┼──[E2]●  │  C3 10.26.30.0/24 → E3  0.9 s  │
│  [C3]──┘                           │         │                                │
│                                    ├──[E3]●  │  HEALTH  E1 ● 0/3 fails        │
│                                    ├─[Origin]│          E2 ● E3 ●             │
│                                    └──[DNS]  │                                │
│  (active client→edge paths highlighted;      │  EVENTS                        │
│   unplugged link drawn red and dashed)       │  12:04:07 E1 link DOWN         │
│                                              │  12:04:11 E1 EXCLUDED          │
│                                              │  12:04:11 C1 → E2              │
├──────────────────────────────────────────────┴────────────────────────────────┤
│  EDGE CACHES            HIT    MISS  REVAL  hit ratio  objects cached         │
│  E1                     412    188      0     68.7%    187 / 200              │
│  E2                     ...                                                   │
│  ORIGIN  requests 562 · offload 62.4% · bytes 35.1 MiB                        │
├───────────────────────────────────────────────────────────────────────────────┤
│  REQUESTS (latest first)                       latency, last 200 per client   │
│  c1 obj-0042 E1 HIT  200 10.8 ms               c1 ▁▁▂▁▁█▁▁▁▂  p50 11 ms       │
│  c3 obj-0911 E3 MISS 200 142.0 ms              c2 ▂▂▁█▂▁▂▂▁▂  p50 22 ms       │
│  c1 obj-0002 E1 —    FAILED timeout            c3 ▃▃█▃▃▃▃█▃▃  p50 44 ms       │
└───────────────────────────────────────────────────────────────────────────────┘
  [Live]  [Results]   ← second tab: the four plots + key tables from analyze.py
```

Mapping to the demo steps:

| Demo step | What changes on the dashboard |
|---|---|
| 1 Build the lab | Header goes to `topology: UP`; all edges green; counters reset to 0 |
| 3 Delay | Header shows `delay: N2` |
| 4 DNS | DNS panel fills in C1→E1, C2→E2, C3→E3 |
| 5–6 Caching | E1 MISS then HIT; origin requests +1; REVAL +1; requests listed in the feed |
| 7 Workload | Counters climb live; per-client latency sparklines; offload % rises |
| 8 Failure | pe1 link red; E1 probe failures 1/3, 2/3, 3/3; E1 EXCLUDED; C1's path jumps to E2; then RESTORED |
| 9 Results | Switch to the Results tab |

## Data sources

All of these already exist. The only change needed was letting `reset_lab.sh` start DNS with an event log (`DNS_EVENTS=…`). That change is done, and `demo.sh` uses it.

| What | Source | How it is read |
|---|---|---|
| Topology up | `/run/minicdn26/state.json` (`ready`) | Poll every 1 s |
| Delay profile | `/run/minicdn26/shaping.json` (absent = none) | Poll every 1 s |
| Edge link up/down | `ip -n mcdn26-fabric -j link show pe1` (and `pe2`, `pe3`): `operstate` | Poll every 1 s; fixed argv, no shell |
| Edge health, probe failures | DNS event log: `probe` events (`edge`, `ok`, `healthy`, `error`) and `health` events (`excluded`, `restored`) | Tail |
| DNS answer per client | DNS event log: `query` events (`client`, `answers`, `selected`, `rcode`) | Tail; keep last per client IP |
| HIT / MISS / REVALIDATED per edge | `edge-access.json` in each `minicdn26_eN-logs` volume: `upstream_cache_status`, `status`, `request_time` | Tail |
| Origin requests and bytes | `origin-access.json` in the `minicdn26_origin-logs` volume | Tail |
| Objects cached per edge | Walk the `minicdn26_eN-cache` volume (same logic as `experiment.py occupancy()`) | Every 2 s (≤ 1,000 small files) |
| Per-request client view (latency, failures) | Newest `c?.jsonl` under `results/workload/*/` or `results/runs/*/`, written as each attempt finishes | Tail; switch when a newer run directory appears |
| Results tab | `results/analysis/aggregate.csv`, `report.md`, `plots/*.png` | Read on request |

**Finding the DNS event log:** use `--dns-events PATH` if given, otherwise the most recently modified `results/demo/*/dns-events.jsonl` or `results/runs/*/dns-events.jsonl`, rechecked every 2 s.

**Volume paths:** `docker volume inspect -f '{{.Mountpoint}}' minicdn26_<name>` once at start-up and again whenever a tailed file disappears. These live under `/var/lib/docker`, which is why the server runs with `sudo` (see Security).

**Resets:** `reset_lab.sh` runs `docker compose down -v`, so the log files are recreated. The tailer remembers each file's inode and size. A new inode or a smaller size means the lab was rebuilt: reopen from offset 0 and zero the counters. This is also how counters reset at demo step 1 without any button.

**Start-up:** read each file from its start. The log volumes are recreated by every `reset_lab.sh`, so the counters mean "since the lab was built". `--from-end` counts only what happens from now on. The DNS event log is always read in full, because current health depends on its history.

**Request feed:** built from the edge and origin access logs, so it also shows the demo's `curl` requests. Failed attempts never reach an access log, so those rows come from the workload clients' records.

## Stack

| Layer | Choice | Notes |
|---|---|---|
| Web framework | **FastAPI** | Each endpoint is one decorated function, so the code reads like the API it serves and is easy to explain |
| Server | **uvicorn** | Started from `app.py`'s `main()` with the host fixed to 127.0.0.1 |
| Live updates | Server-Sent Events through FastAPI's `StreamingResponse` | One-way push of a JSON snapshot every 500 ms; the page uses the browser's built-in `EventSource` |
| Log reading and state | Plain Python (standard library) in `collector.py` | Knows nothing about FastAPI, so it can be tested on its own and explained separately |
| Page | One `index.html`: inline CSS, inline SVG topology, vanilla JavaScript | No build step, no npm |
| Tests | `unittest`; FastAPI's `TestClient` (needs `httpx`) for the endpoints | Endpoint tests are skipped where FastAPI is not installed, so the 102 existing tests still run anywhere |

**Install (once, on the lab laptop):**

```bash
sudo dnf install -y python3-fastapi python3-uvicorn python3-httpx
```

Use the Fedora packages, not `pip install --user`. The dashboard runs with `sudo`, and root's Python does not see packages in a user's `~/.local`. `sudo pip install` into the system Python is blocked on Fedora anyway.

This is the project's only third-party dependency. It is needed only for the dashboard: the lab, DNS, workload, experiment and analysis code stay standard library (decision recorded in [CONTEXT.md](../CONTEXT.md), rule 8 in CLAUDE.md).

## Design

```
src/dashboard/
  __init__.py
  collector.py   standard library only: LogTailer, LabState, path discovery, Poller thread
  app.py         FastAPI app: routes, start/stop the poller, main() runs uvicorn
  index.html     the whole UI: inline CSS, inline SVG topology, vanilla JS
tests/
  test_dashboard.py
  fixtures/dashboard/   short excerpts of a real failure run's logs
```

Run with:

```bash
sudo python3 -m src.dashboard.app            # then open http://127.0.0.1:8026 in your normal browser
sudo python3 -m src.dashboard.app --dns-events results/demo/<time>/dns-events.jsonl   # follow one log
sudo python3 -m src.dashboard.app --from-end                                          # count from now on
```

### collector.py (standard library)

- `LogTailer(path)`: `read_new_lines()` returns complete lines since the last call. Handles a partial last line, truncation and replacement (inode change), and a missing file (returns nothing, retries later).
- `LabState`: one object holding everything the page shows. Update methods `apply_dns_event(ev)`, `apply_edge_log(edge, rec)`, `apply_origin_log(rec)`, `apply_client_record(rec)`, `set_links(...)`, `set_occupancy(...)`. `snapshot()` returns a JSON-ready dict. A `threading.Lock` guards updates and snapshots. No file or network I/O inside, so it is easy to unit-test.
- Derived values, all computed in `snapshot()`:
  - hit ratio per edge = fresh HITs / successful edge responses, the same definition `analyze.py` uses;
  - origin offload = 1 − origin requests / edge requests since the last reset;
  - per-client rolling p50/p95 over the last 200 attempts, and a sparkline series;
  - events list (last 50): link down/up, probe failure count changes, excluded/restored, a client's DNS answer changing edge, request failures.
- `Poller(state, sources)`: a background thread. Every 250 ms it tails all logs into `LabState`; every 1 s it reads links and `/run` files; every 2 s it reads occupancy and rediscovers paths. Subprocesses use fixed argument lists, never a shell.
- Bounded memory: feeds and series are `collections.deque(maxlen=…)`.

### app.py (FastAPI)

The whole web layer, roughly 80 lines:

```python
app = FastAPI(lifespan=lifespan)          # lifespan starts the Poller, stops it on exit

@app.get("/")
def page():
    return FileResponse(HERE / "index.html")

@app.get("/api/state")
def api_state():
    return state.snapshot()               # FastAPI turns the dict into JSON

@app.get("/api/stream")
async def api_stream():
    async def events():
        while True:
            yield f"data: {json.dumps(state.snapshot())}\n\n"
            await asyncio.sleep(0.5)
    return StreamingResponse(events(), media_type="text/event-stream")

@app.get("/api/results")
def api_results():
    return load_results()                 # aggregate.csv rows + failover table

class Plot(str, Enum):
    hit_ratio = "hit_ratio"; latency = "latency"; occupancy = "occupancy"; failover = "failover"

@app.get("/plots/{name}.png")
def plot(name: Plot):                     # any other name → 422, checked by FastAPI
    return FileResponse(PLOTS / f"{name.value}.png")
```

- Only GET routes exist, so FastAPI answers 405 to anything else by itself.
- `main()` parses `--port`, `--dns-events` and `--from-start`, and calls `uvicorn.run(app, host="127.0.0.1", port=…)`. The host is not an option.
- Sync routes (`def`) run in FastAPI's thread pool. The stream route is `async`. Both only call `state.snapshot()`, which takes the lock for a moment, so the poller thread and the routes never see half-updated state.

### index.html

- Topology drawn as inline SVG with fixed coordinates (no layout library). Edge nodes are coloured from health (green = healthy, amber = failing probes, red = excluded). Edge links turn red and dashed when `pe<n>` is down. A client→edge path is highlighted from the latest DNS answer. A node pulses briefly when it serves a request.
- `new EventSource("/api/stream")` delivers each snapshot. Tables and the feed are plain DOM updates. Sparklines are small inline SVG polylines. If the stream drops, the page polls `/api/state` every second until it reconnects.
- Large type, high contrast and no animation beyond the pulse. It must read well on a projector.
- Results tab: the four PNGs plus the N2 hit-ratio and failover tables from `/api/results`.

## Security

The server runs as root because Docker volumes and `ip -n` need it. That is acceptable only with these limits:

- uvicorn binds to `127.0.0.1` only; the address is hard-coded, not an option.
- GET routes only. No route takes a file path or command from the request; plot names are an `Enum`, so FastAPI rejects anything else before our code runs.
- Subprocesses use fixed argument lists (`ip -n mcdn26-fabric -j link show pe1`, `docker volume inspect …`), never a shell and never request data.
- FastAPI's automatic API docs (`/docs`, `/redoc`, `/openapi.json`) are turned off (`docs_url=None, redoc_url=None, openapi_url=None`); they are not needed in the demo.
- Open the page in the normal user's browser. Never run a browser as root.

## Milestones

| # | Work | Done when | Estimate |
|---|---|---|---|
| D1 | `collector.py`: `LogTailer`, `LabState`, path discovery | Unit tests pass on fixtures cut from a real failure run | 2–3 h |
| D2 | `app.py`: FastAPI routes, SSE stream, poller start/stop | `curl 127.0.0.1:8026/api/state` returns a sensible snapshot while the lab runs | 1 h |
| D3 | `index.html`: header, topology, health, DNS panel | Unplugging E1 by hand turns it red, then C1's path moves to E2 | 2 h |
| D4 | Cache counters, origin offload, request feed, sparklines | Demo step 7 counters match `run_workload.sh`'s summary for that run | 1.5 h |
| D5 | Results tab | Plots and tables shown with no lab running | 1 h |
| D6 | Rehearsal and docs | Two full `demo.sh` runs with the dashboard open; RUNNING.md and DEMO.md updated | 1 h |

About one working day in total. D1–D3 alone already cover the most important demo moment (failover).

## Tests (`tests/test_dashboard.py`: `unittest`, no root, no lab)

- `LogTailer`: partial lines are held until complete; a truncated file restarts at 0; a replaced file (new inode) restarts at 0; a missing file returns nothing.
- `LabState` replaying fixtures cut from `results/runs/fail-z0.8-s42-c20-N2/` (the DNS events and a few hundred edge-log lines around the unplug, committed under `tests/fixtures/dashboard/` because `results/` is gitignored): E1 goes excluded then restored; C1's answer goes E1 → E2 → E1; per-edge HIT/MISS counts equal a count made directly from the fixture lines.
- Hit ratio and offload with zero requests return `null`, never divide by zero.
- App, with FastAPI's `TestClient` and a `LabState` filled from fixtures (no poller, no root): `/api/state` returns the expected JSON; `POST /api/state` gives 405; `/plots/passwd.png` gives 422; `/docs` gives 404. These tests are skipped when FastAPI is not installed.

## Acceptance

1. `python3 -m unittest discover -s tests` still passes: the new tests run where FastAPI is installed and are skipped elsewhere; the 102 existing tests are unaffected.
2. While `demo.sh` runs, every row of the "Mapping to the demo steps" table is visible on the page within 1 s of it happening in the terminal.
3. Demo step 7 counters (HIT, MISS, origin requests) equal the numbers `demo.sh` prints for the same runs.
4. In demo step 8 the page shows, in order: link down, probe failures, E1 excluded, C1 moved to E2, link up, E1 restored. The times agree with `demo.sh`'s timeline to within 1 s.
5. With the dashboard running, `scripts/smoke_check.sh` still reports `45 passed, 0 failed`.
6. Killing the dashboard mid-demo changes nothing in the lab.

## Open decisions

- Port: 8026 proposed (course year, unlikely to clash).
- Whether to show the Results tab at all, or just open the PNGs in an image viewer. The tab is cheap, so the recommendation is to keep it.
- Whether to put a dashboard screenshot in the report as a figure. It is not evidence, so it would only go in the POC section.
