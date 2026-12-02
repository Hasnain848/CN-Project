# Project phases and implementation plan

Status (2026-11-29): Phases 0-6 validated on the lab laptop (Fedora 44, Docker CE 29.10); Phase 7 not started. Check items only when their evidence exists. See [CONTEXT.md](CONTEXT.md) for constraints and unresolved choices.

## Phase roadmap

| Phase | Goal | Main deliverable | Status |
| --- | --- | --- | --- |
| 0 - Foundation | Define the project and organize the repository | Documentation and component folders | Complete |
| 1 - Environment and network | Establish the Linux lab and routed connectivity | Repeatable topology setup/teardown with route evidence | Validated; second cycle pending |
| 2 - Origin and caching | Serve content through three independent edge caches | Verified MISS/HIT and revalidation demonstrations | Validated; cache sizes calibrated (overshoot recorded per run) |
| 3 - DNS and health | Direct each client group to a healthy edge | Subnet-based DNS redirector with fallback | Validated |
| 4 - Workload clients | Generate repeatable traffic and record every attempt | Seeded schedules and direct/CDN clients | Validated |
| 5 - Integrated experiments | Control delays, failures, resets, and evidence collection | Experiment runner passing three smoke scenarios | Validated |
| 6 - Evaluation | Measure and compare the completed system | 117 runs, validated metrics, tables, and plots | Validated |
| 7 - Submission | Make the project reproducible and ready to demonstrate | Final report, evidence package, README, and live demo | Not started |

Work through the phases in this order. Workload schedule generation in Phase 4 can be developed alongside Phases 2-3, but its full client validation requires those services. The first integrated POC is complete at the end of Phase 5; full evaluation and submission follow in Phases 6-7.

Each phase ends with its acceptance check, saved evidence, and updated documentation. Code written without the required runtime validation remains in progress. Record blockers explicitly. Phase numbers replace the earlier M0-M7 milestone labels one-to-one.

## Phase 0 - Project foundation

Goal: establish the scope and a shared implementation reference.

Deliverables: README, context, implementation plan, supporting documents, and component folders.

- [x] Read the proposal, course requirements, and topology.
- [x] Create README, context, architecture, experiment, and development documents.
- [x] Create component folders and repository formatting/ignore conventions.

## Phase 1 - Linux environment and routed topology

Primary owner: Muhammad Ibrahim.

Goal: prove the network foundation before adding CDN behavior. Depends on Phase 0.

Deliverables: recorded environment versions, pinned container definitions, topology setup/teardown scripts, and routing/reachability evidence.

Build order: validate the Linux host first, then create the routed topology, then verify repeated setup and cleanup. Use container placeholders where application code belongs to later phases.

- [x] Verify the Linux host, Docker/Compose, namespace permissions, forwarding, `tc`, IFB, and capture tools; record versions. (`results/phase1-doctor.json`, `results/phase1-probe.json`; lab host is Fedora 44)
- [x] Add pinned application images and Compose services with `network_mode: none`.
- [x] Implement setup for R1/R2, bridges, veth interfaces, service/client interfaces, and static routes using [the addressing plan](docs/ARCHITECTURE.md).
- [x] Implement repeatable, scoped teardown and recovery after partial setup; account for changed container PIDs after recreation.
- [x] Save addressing, both routing tables, reachability checks, and C1-to-origin traceroute. (`results/phase1-*/`, 53/53 checks; C1 → 10.26.10.1 → 10.26.254.2 → origin)
- [ ] Verify a second setup/teardown cycle and absence of bypass paths. (Bypass check passed in `verify`. A second down/up cycle via `scripts/reset_lab.sh` succeeded and carried full workloads; `verify` has not been re-run on it.)

Acceptance: C1-C3 reach server networks through both routers; setup and cleanup operate only on lab-owned resources. Exact commands are added to the README/development guide.

## Phase 2 - Origin and edge caching

Primary owner: Muhammad Hasnain Siddiqui. Depends on Phase 1 for routed validation.

Goal: prove that repeated requests can be served from edges and reduce origin fetches.

Deliverables: catalogue generator and manifest, origin/edge Nginx configurations, independent cache storage, structured logs, and cache demonstration traces.

- [x] Generate 1,000 reproducible 64 KiB objects and a manifest of IDs, paths, sizes, and hashes.
- [x] Configure origin headers, ETags, HTTP/1.1, and structured request/byte logs.
- [x] Configure three independent edge stores, explicit HTTP/1.1 upstreams, object-path cache keys, and `X-Cache-Status`.
- [x] Forward request IDs to the origin and log cache status, HTTP status, timing, and body bytes.
- [x] Make edge `/healthz` uncached and independent of origin content retrieval.
- [ ] Capture MISS followed by HIT; verify only the MISS fetches from origin. (Verified from origin logs by request ID in `scripts/smoke_check.sh`; `.pcapng` capture pending.)
- [x] Demonstrate expiry and conditional GET: origin 304, ordinary client GET served cached body as 200. (`/short/objects/`, max-age=5)
- [x] Calibrate the three cache sizes, including storage overhead and eviction overshoot. (68 KiB on disk per object: a 5% cache settles at exactly 50 files / 3,400 KiB. nginx enforces `max_size` only every <=10 s, so caches overshoot during runs (up to 135 files at 5%, N1); decided 2026-11-27 to keep nginx and report measured occupancy per run.)

Acceptance: content hashes match; independent caches, cache headers, origin logs, and packet evidence agree.

## Phase 3 - DNS routing and health checks

Primary owner: Obaid Ullah. Depends on Phase 1 and edge health endpoints from Phase 2.

Goal: select a healthy edge for each client subnet and withdraw unhealthy edges from new answers.

Deliverables: Python DNS service, policy configuration, health monitor, policy tests, and DNS/health event logs.

- [x] Implement authoritative responses for `cdn.lab.test` over UDP and TCP.
- [x] Implement subnet mapping, cyclic healthy fallback, 5-second TTL, and all-unhealthy SERVFAIL.
- [x] Define behavior for unknown subnets, other names/types, malformed requests, and startup health state.
- [x] Implement probes with 1 s cadence, 500 ms timeout, 3-failure exclusion, and 2-success restoration.
- [x] Log query source, selected edge, TTL, health state, and health transitions with timestamps. (`results/dns-server.log`)
- [ ] Check mapping from every subnet, each fallback order, all-unhealthy behavior, and restoration. (All live except the E2/E3 fallback orders, which are covered by unit tests only.)

Acceptance: DNS answers match policy and health state, with packet evidence from all three client LANs.

## Phase 4 - Deterministic workload clients

Primary owner: Obaid Ullah. Schedule generation can proceed alongside Phases 2-3; end-to-end client validation depends on both.

Goal: compare direct-origin and CDN behavior using identical, reproducible requests.

Deliverables: seeded schedule generator, direct/CDN workload clients, attempt-record schema, and determinism/accounting checks.

- [x] Generate finite-Zipf schedules for each skew and three recorded seeds. (`data/schedules/`, seeds 42/137/2026)
- [x] Allocate exactly 10,000 attempts: C1=3,334, C2=3,333, C3=3,333.
- [x] Implement direct-origin and CDN modes using the same object schedules and HTTP settings.
- [x] Implement direct DNS queries, TTL-aware caching, pooled-connection replacement on expiry, and bounded timeouts.
- [x] Use one outstanding request per client, no content cache, and no hidden retries.
- [x] Record every attempt, failures included; separate DNS timing from HTTP timing.

Acceptance: schedules are reproducible, counts are exact, returned object hashes match, and failures do not disappear from output.

## Phase 5 - Impairments, orchestration, and failover

Owners: Muhammad Ibrahim and Obaid Ullah. Depends on Phases 1-4.

Goal: turn the individual components into one repeatable POC and experiment workflow.

Deliverables: delay-profile scripts, experiment runner, failure injector, reset/capture/log collection workflow, and three validated smoke-run artifact sets.

- [x] Apply N1/N2/N3 on R2 edge links and origin-address traffic using symmetric egress/ingress shaping. (`lab.py shape`, `configs/delay_profiles.json`)
- [x] Verify measured RTTs, shaping filters, and unaffected DNS traffic; save configuration per run. (N1 from C1: E1 2.25, E2 6.33, E3 10.3, origin 20.3, DNS 0.064 ms; `rtt` in `metadata.json`, `shaping-before/after.txt`)
- [x] Implement cache/client-state reset, capture lifecycle, log collection, and run metadata. (`scripts/experiment.py`; captures on R1 `t0` and R2 `s40`, 0 packets dropped, saved as `.pcapng`)
- [x] Stop E1 once the global completion count reaches 5,000, including failed/timed-out attempts; log the trigger. (E1's link is unplugged at the bridge 3 ms after the 5,000th completion was seen; `failure-trigger.json`)
- [x] Record exclusion, first fresh fallback DNS answer, first successful C1 fallback completion, and restoration. (`failure` and `restore` in `summary.json`)
- [x] Complete a small end-to-end smoke run before launching the full matrix. (`cdn-z0.8-s42-c5-N1-L200`: 600/600 valid)

Acceptance: one direct, one healthy-CDN, and one failure run produce complete and correlated artifacts without manual state repair.

## Phase 6 - Evaluation and analysis

Owners: all members; caching analysis led by Muhammad Hasnain Siddiqui.

Goal: measure the project's benefits and limitations using the required experiment matrix. Depends on Phase 5 acceptance.

Deliverables: raw artifacts for 117 runs, analysis scripts, per-run and aggregate metrics, plots, and a record of invalid runs or limitations.

- [x] Run 27 direct-origin, 81 healthy-CDN, and 9 failure experiments. (`results/runs/`; all 117 valid, 14.2 h of run time; 5 seed-42 runs re-run on 2026-11-29, see the progress log)
- [x] Compute metrics according to [EXPERIMENTS.md](docs/EXPERIMENTS.md), retaining error counts and denominators. (`scripts/analyze.py` → `results/analysis/runs.csv`)
- [x] Report per-run values plus mean and sample standard deviation across repetitions. (`aggregate.csv`, `report.md`)
- [x] Produce tables/plots for capacity/skew, latency, origin offload, DNS correctness, and failure timelines. (`report.md`, `plots/`; offload equals the hit ratio in healthy runs, so it is a table only)
- [x] Cross-check representative metrics against raw logs and packet traces. (`analyze.py crosscheck` → `results/analysis/crosscheck.json`: the c5-N1, c20-N2 and c20-N3 captures agree exactly with the logs)

Acceptance: all reported measurements can be traced to a run ID and reproduced from saved raw artifacts.

## Phase 7 - Submission and live demonstration

Owners: all members.

Goal: package a reproducible project and explain its measured behavior. Depends on Phase 6; maintain documentation and evidence throughout earlier phases.

Deliverables: final README, technical report, topology diagram, annotated packet evidence, and a rehearsed demonstration sequence.

- [x] Complete the verified setup/run/experiment/analysis commands in the README. (README rewritten 2026-12-02; full steps in RUNNING.md)
- [ ] Save `.pcapng` protocol evidence and annotated Wireshark screenshots. (`scripts/evidence.py`: DNS and MISS/HIT excerpts in `evidence/`; 304 revalidation needs `sudo python3 scripts/evidence.py live`; screenshots pending.)
- [x] Update the topology diagram to match the implemented addressing, ports, and interfaces. (`report/figures/topology.tex`, also built standalone)
- [ ] Write the technical report (`report/`, LaTeX).
- [ ] Reproduce the POC from a clean Linux environment and rehearse failure recovery.
- [x] Scripted live demonstration: `scripts/demo.sh` (9 steps) and the runbook [docs/DEMO.md](docs/DEMO.md). Parsers checked against saved runs; full run on the lab laptop still pending.
- [ ] Rehearse `sudo bash scripts/demo.sh` end to end twice and keep a transcript as a fallback.
- [x] Read-only live dashboard (FastAPI web layer, standard-library collector): `src/dashboard/`, 27 tests; plan in [docs/DASHBOARD_PLAN.md](docs/DASHBOARD_PLAN.md). D1-D5 done and checked on replayed runs.
- [ ] Dashboard D6: run it under sudo beside `demo.sh` on the live lab and check the acceptance list in the plan.

Acceptance: another group can reproduce the setup and experiments using the delivered files.

## Progress log

| Date | Change | Validation |
| --- | --- | --- |
| 2026-11-08 | Documentation and directory foundation | Cross-checked against supplied proposal, course brief, and topology; no runtime claims |
| 2026-11-08 | Organized implementation into Phases 0-7 with goals, dependencies, deliverables, and acceptance checks | Preserved the existing scope and task checklists; no implementation status advanced |
| 2026-11-20 | Phase 1 code validated on Windows: 14/14 unit tests pass, topology plan generates 100+ correct commands, compose.yaml verified, PHASE1.md guide created | Linux host validation still required (doctor, probe, up, verify, down, second cycle) |
| 2026-11-22 | Fixed nginx start-up under `cap_drop: ALL` (added CHOWN/SETUID/SETGID/NET_BIND_SERVICE, tmpfs `/var/cache/nginx`, SELinux `,z` mounts); origin `max-age` 60 → 86400 with a separate `/short/objects/` 5 s path for the revalidation demo; generated catalogue and all 9 schedules | Catalogue verified 1000/1000 against manifest; schedule regeneration byte-identical; nginx start-up failure reproduced before the fix |
| 2026-11-27 | Phase 1 validated on the lab laptop | doctor and probe pass; `verify` 53/53 including bypass check; traceroute crosses R1 and R2 |
| 2026-11-27 | Phases 2-3 validated with `scripts/smoke_check.sh` | 45/45 checks: MISS then HIT on all edges with only the MISS reaching origin, hashes match, 304 revalidation, per-subnet DNS over UDP/TCP with TTL 5. E1 unplugged: excluded after 4.5 s and C1 served by E2; restored after 1.8 s; all edges down gives SERVFAIL after 7.5 s |
| 2026-11-27 | Phase 4: added `run`/`summarize` to the workload client (keep-alive replaced on TTL expiry, 1 s connect / 3 s total timeout, manifest hash checks), `scripts/run_workload.sh`, `scripts/reset_lab.sh`, `tests/test_client.py` | First s42-0.8 runs (no delay profile, 50% cache): direct 10,000 attempts reached origin 10,000 times; CDN hit ratio 74.5%, origin requests 2,550 (2,548 MISS + 2 from below), 0 hash mismatches. 9 failures per run, at every 1,000th request on a connection, were a client bug (socket touched after nginx's `keepalive_requests` close); fixed with a regression test, 82/82 tests pass. Clean re-run pending |
| 2026-11-27 | Phase 4 validated: clean re-run after `scripts/reset_lab.sh` (cold caches) | s42-0.8, no delay profile, 50% cache. Direct: 10,000/10,000 succeeded, 10,000 origin requests. CDN: 10,000/10,000 succeeded, 0 hash mismatches, hit ratio 76.5% (C1 76.2%, C2 76.7%, C3 76.7%), origin requests 2,349 = MISS count. MISS count differed from the first run (2,548), likely asynchronous nginx eviction; to be measured with cache-size calibration in Phase 5 |
| 2026-11-27 | Phase 5 code: `lab.py shape` (R2 netem egress + IFB ingress, origin filtered by address so DNS stays unshaped), per-run cache budget via `EDGE_CACHE` and `configs/nginx/cache/`, DNS `--events` JSON log, `scripts/experiment.py` (run/matrix/check), `tests/test_experiment.py` | 97/97 unit tests pass. The Phase 4 CDN run's 2,349 MISSes equalled the distinct objects requested (793+778+778), so the 2.5 s run never evicted: nginx 1.27.5's cache manager checks `max_size` at most every 10 s. Decision: keep nginx, sample occupancy every 2 s and report it |
| 2026-11-27 | Phase 5 first lab runs (N1, seed 42, skew 0.8) | `cdn-...-c5-N1-L200`: 600/600, hit ratio 34.3%, 394 origin requests = non-HITs, 5% caches peaked at 129-135 files and settled to 50. `direct-...-N1`: 10,000/10,000, 10,000 origin requests, p50 21.1 ms, p95 21.4 ms. Short run superseded by the full runs below |
| 2026-11-27 | Phase 5 validated: the three acceptance runs (N1, seed 42, skew 0.8) are complete and correlated | `cdn-...-c5-N1 --capture`: 10,000/10,000, hit ratio 48.4%, 5,162 origin requests = MISS count. The captures agree: 4,838 HIT and 5,162 MISS headers on R1's transit link, 5,162 edge-to-origin GETs on s40, DNS answers per subnet with TTL 5, 0 packets dropped. 5% caches averaged 141-151 files (peak 372) and settled to 50. `fail-...-c20-N1`: 9,994/10,000 (6 C1 timeouts), E1 unplugged at completion 5,000; first failed probe +0.53 s, exclusion +3.60 s, C1's first E2 answer +8.01 s, first C1 success via E2 +8.03 s; restored 1.10 s after replug. The 8 s gap = the 3 s timeout of the in-flight request, then C1 re-resolved at +3.00 s, 0.6 s before exclusion, and kept E1 for the 5 s TTL (five 1 s connect timeouts). 20% caches averaged 247-282 files (peak 563) |
| 2026-11-28 | Phase 6: full matrix run (`experiment.py matrix`, 2026-11-27 17:23 to 2026-11-28 14:19 UTC, one 6.8 h pause), `scripts/analyze.py` and `tests/test_analyze.py` | 117/117 valid, 1,170,000 attempts, 57 failed (all C1 timeouts in the 9 failure runs, 6-8 each), 0 hash mismatches, DNS 16,616/16,616 policy-correct. Hit ratio rises with budget and skew (N3: 15.7% at 5%/0.6 to 80.2% at 50%/1.0). Small budgets score higher under N1 than N3 because nginx's overshoot is larger there (5% caches averaged 2.8x budget at N1, 1.2x at N3). A MISS is slower than going direct (it crosses the edge link and the origin link), so CDN p95 exceeds direct p95 in every profile. Failover: exclusion 3.9-4.7 s, C1's first success via E2 at 8.0-8.8 s (3 s timeout + 5 s TTL), restore 1.7-1.8 s. Three failure runs log one extra origin fetch: a request in flight to E1 at the unplug. 102/102 unit tests pass |
| 2026-11-29 | Phase 6 validated: re-ran the 3 seed-42 N1 runs that predated 904422d (direct, cdn-c5 with capture, fail-c20) and cdn-c20-N2/N3 with capture, all `--replace` (old runs kept in `results/runs/_superseded/`); re-ran `analyze.py` and `crosscheck` | All 5 valid. They record `git_dirty: true` at 904422d because only `scripts/analyze.py`, its test and docs were uncommitted; the runner, client, DNS and configs were unchanged. Captures agree exactly with the logs: c5-N1 4,828 HIT / 5,172 MISS, c20-N2 5,354 / 4,646, c20-N3 5,216 / 4,784; origin GETs on s40 equal the MISS count; DNS answers per subnet correct. 102/102 unit tests pass |
| 2026-12-02 | Phase 7: technical report (LaTeX, `report/`, 10 pages), packet-trace excerpts (`scripts/evidence.py`, `evidence/`), README rewritten, architecture/experiment docs brought up to date, submission packaging (`scripts/package.sh`); removed the stale Phase 1 guide and a test file | Report built with no overfull lines; DNS and MISS/HIT excerpts verified with tshark (AA flag, TTL 5, request IDs matched); 129 unit tests pass, also inside the package. Open: 304 revalidation capture (needs sudo), Wireshark screenshots, demo rehearsal |
| 2026-12-02 | Report shortened from 10 to 7 pages in plainer language: background merged into the introduction, implementation into the design section (now seven sections, `00-abstract` to `07-conclusion`); all tables, figures and measured results kept | Builds with no undefined references or overfull lines; section references in `docs/notes/` and README updated |
