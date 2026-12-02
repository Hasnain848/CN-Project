# Project context

Last updated: 2026-11-08.

## Purpose

Build the Project 26 Mini-CDN described in the supplied proposal. Explain and measure how DNS request routing and HTTP caching affect latency, origin workload, and availability in a controlled routed network.

This file is the handoff context for contributors and future development sessions. Read it alongside [IMPLEMENTATION.md](IMPLEMENTATION.md); update both when work changes the actual project state.

## Source of requirements

- Course brief: common requirements, pages 1-2, and Project 26, page 24.
- Project proposal: selected architecture, addresses, experimental controls, and team responsibilities.
- Topology PDF: proposed interfaces and network connections.

Links to all original files are in [README.md](README.md#source-documents). Course requirements take precedence; if a proposal choice needs changing, record the reason and update affected documents. Preserve the supplied originals.

## Required scope

- Run locally with free tools and no required cloud account or external API.
- Use at least two routers and three subnets; this design uses two routers and eight subnets.
- Implement one origin, three edge caches, client groups on separate subnets, DNS subnet routing, health filtering, and a Zipf workload.
- Evaluate 10,000 requests over 1,000 objects, skews 0.6/0.8/1.0, and cache capacities 5%/20%/50%.
- Include direct-origin comparison, an edge failed mid-run, at least three network conditions, and at least three repetitions per condition.
- Provide a working POC, addressing diagram, saved `.pcapng` protocol evidence, annotated screenshots, reproducibility README, technical report (tentatively 6-10 pages), and AI-use disclosure.

## Selected proposal choices

These are design inputs, not verified implementation facts.

| Area | Proposed choice |
| --- | --- |
| Lab host | Ubuntu 24.04 native or local VM |
| Network | Linux router namespaces, veth pairs, unnumbered bridges, static routes |
| Applications | Docker Compose with `network_mode: none`; explicitly attach container namespaces |
| Origin and edges | Nginx, HTTP/1.1, TCP 80; independent edge caches |
| DNS | Python `dnslib`, UDP/TCP 53, `cdn.lab.test`, 5-second TTL |
| Selection | C1 -> E1, C2 -> E2, C3 -> E3; cyclic healthy fallback; SERVFAIL when none are healthy |
| Health | `/healthz` every 1 s, 500 ms timeout; down after 3 failures, up after 2 successes |
| Workload | Finite Zipf, seeded schedules, 64 KiB equal-length objects, one outstanding request per client |
| Client behavior | HTTP keep-alive, TTL-aware resolution, no content cache or hidden retries; 1 s connect / 3 s total-attempt timeouts |
| Delay | Three regional profiles; symmetric `tc netem` with ingress IFB, origin-only filtering on shared service link |

## Invariants during implementation

- All client-to-server paths must cross R1 and R2. Do not introduce a Docker bridge or NAT shortcut.
- Query the redirector directly from each client to preserve source-subnet identity.
- Regional selection is a configured subnet policy, not a measured nearest-edge algorithm.
- DNS changes cannot migrate an existing TCP connection. Model TTL expiry and connection replacement explicitly.
- Cache HIT, MISS, EXPIRED, REVALIDATED, HTTP errors, and transport failures must remain distinguishable.
- Match request schedules between baseline and CDN runs. Do not credit undelivered content as origin offload.
- Nginx cache limits are byte-based and asynchronously enforced; measure occupancy and overshoot.
- Preserve raw logs and traces. Never substitute expected outcomes for measured results.

## Current state

- Available inputs: course brief, proposal PDF/DOCX, topology PDF.
- Phase 0: ✅ Complete — documentation, folder scaffold, repository conventions.
- Phase 1: ⚠️ Code complete, pending Linux validation — `lab.py` (doctor/probe/up/down/verify), `topology.json`, `compose.yaml`, 14 tests passing, `PHASE1.md` guide.
- Phase 2: ⚠️ Code complete, pending Linux validation — `catalogue.py` (1000×64KiB objects), `origin.conf`, `edge.conf`, compose updated with nginx:1.27-alpine, 16 tests passing.
- Phase 3: ⚠️ Code complete, pending Linux validation — `server.py` (DNS redirector with UDP+TCP, subnet routing, health monitor), `policy.json`, 25 tests passing.
- Phase 4: ⚠️ Code complete, pending Linux validation — `scheduler.py` (Zipf schedule generator, workload client), 15 tests passing.
- Phase 5-7: ❌ Not started — experiment orchestration, evaluation, submission.
- Total: 70/70 unit tests passing on Windows. All code is standard-library Python.
- Not verified: Linux host capabilities, Docker permissions, IFB availability, runtime performance.
- Next step: Clone on Ubuntu 24.04 and validate Phases 1-4 end-to-end. See CLAUDE.md for detailed instructions.

## Decisions made during implementation

- Seeds: 42 (primary), 137 (secondary), 2026 (tertiary).
- Catalogue: 1000 objects × 64 KiB, deterministic from seed, SHA-256 manifest.
- DNS: standard library implementation (no dnslib dependency), starts all edges healthy.
- Unknown subnet → REFUSED, unsupported query type → REFUSED, AAAA → empty OK.
- Cache default: 50% (34560k max_size), configurable per-edge.
- Nginx image: nginx:1.27-alpine. Busybox: 1.37.0-glibc with pinned digest.
- Request IDs: `{run_id}-{client}-{global_sequence:05d}`.

## Decisions still to make during implementation

- Pin Python version after Linux compatibility check.
- Calibrate exact cache byte limits for 5%/20% and measure eviction overshoot.
- Define the shared clock source and monotonic timing for cross-process events.
- Build the experiment runner, delay profiles, and failure injection (Phase 5).
- Locate the editable draw.io topology source if needed.

## Deferred features

Active latency-based routing, anycast/OSPF, a purge API, and additional eviction-policy studies are optional extensions. Complete the required routed CDN and evaluation first.

## Decision history

| Date | Decision | Basis |
| --- | --- | --- |
| 2026-11-08 | Establish documentation and folder scaffold before service implementation | Initial project setup request |
| 2026-11-08 | Carry the supplied proposal forward as the initial design | Existing project-specific source documents |
| 2026-11-08 | Use Phases 0-7 with explicit deliverables and acceptance checks | Requested phased project organization; replaces M0-M7 labels without changing scope |
| 2026-11-20 | Implement Phases 1-4 code on Windows, defer Linux validation to teammate | Windows lacks namespaces/tc; code and tests are cross-platform |
| 2026-11-20 | Use stdlib DNS implementation instead of dnslib | Eliminates the only external dependency; full DNS wire protocol implemented |
| 2026-11-20 | Select seeds 42, 137, 2026 for reproducible experiments | Arbitrary but recorded; 2026 matches course year |
| 2026-11-20 | Default edge cache to 50% (34560k); sizing guide in edge.conf | Overshoot calibration deferred to Linux testing |
| 2026-11-30 | Optional demo dashboard uses FastAPI + uvicorn (Fedora packages); its log-reading core stays standard library | The team must be able to explain the web layer in the viva; FastAPI routes are easier to read than `http.server`. Lab, DNS, workload and experiment code remain standard library only |
