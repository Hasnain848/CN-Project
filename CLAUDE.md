# Project context for AI assistants

This file is the entry point for any AI assistant helping with this project.
Read it fully before making changes. Keep it updated after every work session.

Last updated: 2026-11-20 by Hasnain (Windows, Phases 0-4 code complete).

## What this project is

**Mini-CDN (Project 26)** for CS-3001 Computer Networks, Fall 2026, FAST-NUCES Karachi.

A local CDN lab that routes clients to three edge caches through DNS and measures
caching, latency, origin offload, and recovery after edge failure. Runs entirely
on a single Ubuntu 24.04 machine using Linux network namespaces and Docker containers.

## Repository map

```
├── README.md                  Project overview
├── CONTEXT.md                 Requirements, constraints, decisions
├── IMPLEMENTATION.md          Phase checklist (Phases 0-7)
├── CLAUDE.md                  ← YOU ARE HERE
├── compose.yaml               Docker Compose: nginx origin/edges + busybox clients/dns
│
├── configs/
│   ├── topology.json          IP addressing plan (8 subnets, 8 hosts, 2 routers)
│   ├── nginx/
│   │   ├── origin.conf        Nginx origin: serves /objects/, JSON logs, ETag
│   │   └── edge.conf          Nginx edge: proxy_cache, X-Cache-Status, /healthz
│   └── dns/
│       └── policy.json        DNS subnet→edge mappings + cyclic fallback order
│
├── scripts/
│   └── lab.py                 Topology lifecycle: doctor/probe/up/down/verify
│
├── src/
│   ├── dns_redirector/
│   │   ├── __init__.py
│   │   └── server.py          DNS redirector: UDP+TCP, subnet routing, health monitor
│   └── workload/
│       ├── __init__.py
│       ├── catalogue.py       Generate/verify 1000×64KiB deterministic objects
│       └── scheduler.py       Zipf schedule generator + HTTP workload client
│
├── tests/
│   ├── test_lab.py            14 tests: config validation, lifecycle safety
│   ├── test_catalogue.py      16 tests: determinism, integrity, corruption
│   ├── test_dns.py            25 tests: routing, fallback, health, wire format
│   └── test_scheduler.py      15 tests: Zipf distribution, allocations, determinism
│
├── docs/
│   ├── ARCHITECTURE.md        Topology diagram, addressing, protocol flows
│   ├── EXPERIMENTS.md         117-run matrix, metrics, delay profiles
│   ├── DEVELOPMENT.md         Prerequisites, conventions, verification layers
│   ├── PHASE1.md              Step-by-step Linux setup guide
│   └── AI_USE.md              AI assistance disclosure
│
├── data/                      Generated catalogue (gitignored, generate on Linux)
├── results/                   Run evidence (gitignored)
└── captures/                  Packet traces (gitignored)
```

## Current state (as of 2026-11-20)

| Phase | Status | What exists |
|-------|--------|-------------|
| **0 — Foundation** | ✅ Complete | All documentation, folder scaffold |
| **1 — Environment & Network** | ⚠️ Code complete, needs Linux validation | `lab.py`, `topology.json`, `compose.yaml`, 14 tests passing |
| **2 — Origin & Caching** | ⚠️ Code complete, needs Linux validation | `catalogue.py`, `origin.conf`, `edge.conf`, compose updated, 16 tests passing |
| **3 — DNS & Health** | ⚠️ Code complete, needs Linux validation | `server.py`, `policy.json`, 25 tests passing |
| **4 — Workload Clients** | ⚠️ Code complete, needs Linux validation | `scheduler.py`, 15 tests passing |
| **5 — Experiments** | ❌ Not started | Needs delay profiles, experiment runner, failure injection |
| **6 — Evaluation** | ❌ Not started | Needs 117 runs, analysis scripts, plots |
| **7 — Submission** | ❌ Not started | Report, evidence, reproducibility |

**70/70 unit tests pass on Windows.** All code is standard-library Python (no pip install needed).

## Network topology

```
Clients (R1 side)          Transit           Servers (R2 side)
─────────────────    ─────────────────    ─────────────────────
C1: 10.26.10.10/24                        E1: 10.26.110.10/24
C2: 10.26.20.10/24   R1 ←10.26.254.0/30→ R2   E2: 10.26.120.10/24
C3: 10.26.30.10/24                        E3: 10.26.130.10/24
                                          Origin: 10.26.40.10/24
                                          DNS:    10.26.40.53/24
```

- R1 is the client router (gateways: .10.1, .20.1, .30.1)
- R2 is the server router (gateways: .110.1, .120.1, .130.1, .40.1)
- Transit: R1=10.26.254.1/30, R2=10.26.254.2/30
- ALL client→server traffic crosses BOTH routers (no bypass allowed)

## Key design rules (DO NOT VIOLATE)

1. **Two-router path**: All client↔server traffic must cross R1 and R2. No Docker bridge shortcuts.
2. **network_mode: none**: All containers start with no networking; `lab.py up` attaches interfaces.
3. **Direct DNS queries**: Clients query the DNS redirector directly (not system resolver) to preserve source subnet identity.
4. **Deterministic workloads**: Same seed + skew = identical request schedule. Never lose this property.
5. **No hidden retries**: Failures count as attempts. Never retry silently or discard errors.
6. **Independent edge caches**: Each edge has its own cache volume. They don't share state.
7. **Cache key = URI**: The proxy_cache_key is `$uri`, not the full request.
8. **Standard library only**: No pip dependencies for core code (DNS uses stdlib, not dnslib). Sole exception: the optional demo dashboard's web layer uses FastAPI + uvicorn (decision 2026-11-30, see docs/DASHBOARD_PLAN.md).

## How each component works

### lab.py (Phase 1 — topology lifecycle)
```bash
sudo python3 scripts/lab.py doctor    # Check all prerequisites
sudo python3 scripts/lab.py probe     # Test kernel capabilities (namespaces, IFB, netem)
sudo python3 scripts/lab.py up        # Build topology: namespaces, bridges, veth, routes
sudo python3 scripts/lab.py verify    # Collect routing evidence (ping, traceroute, bypass test)
sudo python3 scripts/lab.py down      # Clean teardown (only lab-owned mcdn26-* resources)
sudo python3 scripts/lab.py plan      # Dry-run: print all ip commands (safe on any OS)
```

State saved to `/run/minicdn26/state.json`. Requires containers running first (`docker compose up -d`).

### catalogue.py (Phase 2 — static objects)
```bash
python3 -m src.workload.catalogue generate --seed 42 --output-dir data
python3 -m src.workload.catalogue verify --manifest data/catalogue-manifest.json --data-dir data
```
Generates 1000 files in `data/objects/obj-0001` through `data/objects/obj-1000`, each exactly 65536 bytes. Manifest at `data/catalogue-manifest.json` has SHA-256 for every object.

### Nginx configs (Phase 2 — HTTP caching)
- **Origin** (`configs/nginx/origin.conf`): Serves `/objects/` with ETags, `Cache-Control: public, max-age=60`, `X-Origin: true`. JSON access log to `/var/log/nginx/origin-access.json`.
- **Edge** (`configs/nginx/edge.conf`): Reverse proxy to origin `10.26.40.10:80`. Cache zone with configurable `max_size`. Reports `X-Cache-Status` (HIT/MISS/EXPIRED/REVALIDATED) and `X-Edge-ID` ($hostname). `/healthz` returns 200 directly (not cached).
- Cache sizing: 5% = 3456k (~50 objects), 20% = 13824k (~200), 50% = 34560k (~500). Default is 50%.

### DNS redirector (Phase 3 — subnet routing)
```bash
python3 -m src.dns_redirector.server --config configs/dns/policy.json --port 53
```
- Authoritative for `cdn.lab.test` only
- Maps subnets: C1(10.26.10.0/24)→E1, C2(10.26.20.0/24)→E2, C3(10.26.30.0/24)→E3
- Cyclic fallback: if E1 down, C1 gets E2, then E3
- All unhealthy → SERVFAIL; unknown subnet → REFUSED
- Health monitor: probes `/healthz` every 1s, 500ms timeout, exclude after 3 failures, restore after 2 successes
- TTL: 5 seconds
- Handles UDP and TCP on port 53

### Workload scheduler (Phase 4 — traffic generation)
```bash
python3 -m src.workload.scheduler generate --seed 42 --skew 0.8 --output data/schedules
```
- Finite Zipf: `P(rank i) = i^(-s) / Σ j^(-s)` for s ∈ {0.6, 0.8, 1.0}
- 10000 attempts total: C1=3334, C2=3333, C3=3333
- Each request has: rank, object ID, path, sequence, global_sequence
- Client modes: `cdn` (resolve via DNS then HTTP to edge) or `direct` (HTTP to origin)
- TTL-aware DNS caching; connection replacement on expiry
- Records everything: DNS timing, HTTP timing, cache status, body hash, errors

## compose.yaml services

| Service | Image | Purpose | Phase |
|---------|-------|---------|-------|
| origin | nginx:1.27-alpine | Serves catalogue objects | 2 |
| e1, e2, e3 | nginx:1.27-alpine | Edge caches with independent volumes | 2 |
| c1, c2, c3 | busybox:1.37.0-glibc | Client placeholders (upgrade in Phase 4+) | 1 |
| dns | busybox:1.37.0-glibc | DNS placeholder (upgrade in Phase 3+) | 1 |

All services: `network_mode: none`, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`.

## What needs to happen next

### IMMEDIATE: Linux validation (Phases 1-4)

This is what the Linux teammate must do:

1. **Clone and verify tests pass**:
   ```bash
   git clone https://github.com/Hasnain848/CN-Project.git
   cd CN-Project
   python3 -m unittest discover -s tests -v  # All 70 must pass
   ```

2. **Phase 1 — Topology** (follow docs/PHASE1.md):
   ```bash
   sudo python3 scripts/lab.py doctor --output results/phase1-doctor.json
   sudo python3 scripts/lab.py probe --output results/phase1-probe.json
   docker compose up -d
   sudo python3 scripts/lab.py up
   sudo python3 scripts/lab.py verify
   sudo python3 scripts/lab.py down
   sudo python3 scripts/lab.py up  # Second cycle
   sudo python3 scripts/lab.py verify
   sudo python3 scripts/lab.py down
   ```

3. **Phase 2 — Catalogue + Nginx**:
   ```bash
   python3 -m src.workload.catalogue generate --seed 42 --output-dir data
   docker compose up -d
   sudo python3 scripts/lab.py up
   # Test from inside c1 namespace:
   sudo ip netns exec mcdn26-c1 curl -s -o /dev/null -w '%{http_code}' http://10.26.40.10/objects/obj-0001
   # Should return 200
   # Test edge (after DNS is running):
   sudo ip netns exec mcdn26-c1 curl -sI http://10.26.110.10/objects/obj-0001
   # Should show X-Cache-Status: MISS first, then HIT on repeat
   ```

4. **Phase 3 — DNS**: Run the DNS server inside the dns container namespace and test:
   ```bash
   sudo ip netns exec mcdn26-dns python3 -m src.dns_redirector.server --config configs/dns/policy.json
   # From another terminal, test:
   sudo ip netns exec mcdn26-c1 dig @10.26.40.53 cdn.lab.test A
   # Should return 10.26.110.10 (E1)
   ```

5. **Phase 4 — Generate schedules**:
   ```bash
   python3 -m src.workload.scheduler generate --seed 42 --skew 0.6 --output data/schedules
   python3 -m src.workload.scheduler generate --seed 42 --skew 0.8 --output data/schedules
   python3 -m src.workload.scheduler generate --seed 42 --skew 1.0 --output data/schedules
   ```

### THEN: Phases 5-7 (experiment orchestration, evaluation, report)

These are not yet implemented. They require:

- **Phase 5**: `tc netem` delay profiles on R2 interfaces, experiment runner script, failure injector (stop E1 at request 5000), cache/state reset between runs
- **Phase 6**: Run all 117 experiments, compute metrics (hit ratio, p50/p95 latency, offload), generate plots
- **Phase 7**: Write report, save .pcapng evidence, annotated screenshots

## Three seeds to use

The project needs 3 recorded seeds for reproducibility. Use these:
- **Seed 42** (primary)
- **Seed 137** (secondary)
- **Seed 2026** (tertiary, matches course year)

## Experiment matrix (117 runs)

| Mode | Skews | Capacities | Delays | Reps | Runs |
|------|-------|-----------|--------|------|------|
| Direct origin | 0.6, 0.8, 1.0 | N/A | N1, N2, N3 | 3 | 27 |
| Healthy CDN | 0.6, 0.8, 1.0 | 5%, 20%, 50% | N1, N2, N3 | 3 | 81 |
| Edge failure | 0.8 | 20% | N1, N2, N3 | 3 | 9 |
| **Total** | | | | | **117** |

Delay profiles (one-way delay added at R2):
- N1: E1=1ms, E2=3ms, E3=5ms, Origin=10ms
- N2: E1=5ms, E2=10ms, E3=20ms, Origin=50ms
- N3: E1=10ms, E2=20ms, E3=40ms, Origin=100ms

## Team

| Member | ID | Responsibility |
|--------|------|---------------|
| Muhammad Ibrahim | 24K-0649 | Topology, routing, impairments, packet captures (HAS LINUX) |
| Muhammad Hasnain Siddiqui | 24K-0516 | Origin/edge caching, latency/offload analysis (Windows dev) |
| Obaid Ullah | 24K-0793 | DNS routing, workloads, experiment automation |

## Code conventions

- Python: 4-space indent, UTF-8, `#!/usr/bin/env python3`
- YAML/Nginx: 2-space indent
- All lab resources prefixed `mcdn26-`
- Standard library only (no pip)
- Tests use `unittest`, run with `python3 -m unittest discover -s tests`
- Generated files (data/, results/, captures/) are gitignored
