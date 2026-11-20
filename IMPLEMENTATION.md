# Project phases and implementation plan

Status: Phase 0 complete; Phases 1-7 not started. Check items only when their evidence exists. See [CONTEXT.md](CONTEXT.md) for constraints and unresolved choices.

## Phase roadmap

| Phase | Goal | Main deliverable | Status |
| --- | --- | --- | --- |
| 0 - Foundation | Define the project and organize the repository | Documentation and component folders | Complete |
| 1 - Environment and network | Establish the Linux lab and routed connectivity | Repeatable topology setup/teardown with route evidence | Code complete; pending Linux validation |
| 2 - Origin and caching | Serve content through three independent edge caches | Verified MISS/HIT and revalidation demonstrations | Not started |
| 3 - DNS and health | Direct each client group to a healthy edge | Subnet-based DNS redirector with fallback | Not started |
| 4 - Workload clients | Generate repeatable traffic and record every attempt | Seeded schedules and direct/CDN clients | Not started |
| 5 - Integrated experiments | Control delays, failures, resets, and evidence collection | Experiment runner passing three smoke scenarios | Not started |
| 6 - Evaluation | Measure and compare the completed system | 117 runs, validated metrics, tables, and plots | Not started |
| 7 - Submission | Make the project reproducible and ready to demonstrate | Final report, evidence package, README, and live demo | Not started |

Work through the phases in this order. Workload schedule generation in Phase 4 can be developed alongside Phases 2-3, but its full client validation requires those services. The first integrated POC is complete at the end of Phase 5; full evaluation and submission follow in Phases 6-7.

Each phase ends with its acceptance check, saved evidence, and updated documentation. Code written without the required runtime validation remains in progress. Record blockers explicitly. Phase numbers replace the earlier M0-M7 milestone labels one-to-one.

## Phase 0 - Project foundation

Goal: establish the scope and a shared implementation reference.

Deliverables: README, context, implementation plan, supporting documents, and component folders.

- [x] Read the proposal, course requirements, and topology.
- [x] Create README, context, architecture, experiment, development, and disclosure documents.
- [x] Create component folders and repository formatting/ignore conventions.

## Phase 1 - Linux environment and routed topology

Primary owner: Muhammad Ibrahim.

Goal: prove the network foundation before adding CDN behavior. Depends on Phase 0.

Deliverables: recorded environment versions, pinned container definitions, topology setup/teardown scripts, and routing/reachability evidence.

Build order: validate the Linux host first, then create the routed topology, then verify repeated setup and cleanup. Use container placeholders where application code belongs to later phases.

- [ ] Verify Ubuntu, Docker/Compose, namespace permissions, forwarding, `tc`, IFB, and capture tools; record versions.
- [x] Add pinned application images and Compose services with `network_mode: none`.
- [x] Implement setup for R1/R2, bridges, veth interfaces, service/client interfaces, and static routes using [the addressing plan](docs/ARCHITECTURE.md).
- [x] Implement repeatable, scoped teardown and recovery after partial setup; account for changed container PIDs after recreation.
- [ ] Save addressing, both routing tables, reachability checks, and C1-to-origin traceroute.
- [ ] Verify a second setup/teardown cycle and absence of bypass paths.

Acceptance: C1-C3 reach server networks through both routers; setup and cleanup operate only on lab-owned resources. Exact commands are added to the README/development guide.

## Phase 2 - Origin and edge caching

Primary owner: Muhammad Hasnain Siddiqui. Depends on Phase 1 for routed validation.

Goal: prove that repeated requests can be served from edges and reduce origin fetches.

Deliverables: catalogue generator and manifest, origin/edge Nginx configurations, independent cache storage, structured logs, and cache demonstration traces.

- [ ] Generate 1,000 reproducible 64 KiB objects and a manifest of IDs, paths, sizes, and hashes.
- [ ] Configure origin headers, ETags, HTTP/1.1, and structured request/byte logs.
- [ ] Configure three independent edge stores, explicit HTTP/1.1 upstreams, object-path cache keys, and `X-Cache-Status`.
- [ ] Forward request IDs to the origin and log cache status, HTTP status, timing, and body bytes.
- [ ] Make edge `/healthz` uncached and independent of origin content retrieval.
- [ ] Capture MISS followed by HIT; verify only the MISS fetches from origin.
- [ ] Demonstrate expiry and conditional GET: origin 304, ordinary client GET served cached body as 200.
- [ ] Calibrate the three cache sizes, including storage overhead and eviction overshoot.

Acceptance: content hashes match; independent caches, cache headers, origin logs, and packet evidence agree.

## Phase 3 - DNS routing and health checks

Primary owner: Obaid Ullah. Depends on Phase 1 and edge health endpoints from Phase 2.

Goal: select a healthy edge for each client subnet and withdraw unhealthy edges from new answers.

Deliverables: Python DNS service, policy configuration, health monitor, policy tests, and DNS/health event logs.

- [ ] Implement authoritative responses for `cdn.lab.test` over UDP and TCP.
- [ ] Implement subnet mapping, cyclic healthy fallback, 5-second TTL, and all-unhealthy SERVFAIL.
- [ ] Define behavior for unknown subnets, other names/types, malformed requests, and startup health state.
- [ ] Implement probes with 1 s cadence, 500 ms timeout, 3-failure exclusion, and 2-success restoration.
- [ ] Log query source, selected edge, TTL, health state, and health transitions with timestamps.
- [ ] Check mapping from every subnet, each fallback order, all-unhealthy behavior, and restoration.

Acceptance: DNS answers match policy and health state, with packet evidence from all three client LANs.

## Phase 4 - Deterministic workload clients

Primary owner: Obaid Ullah. Schedule generation can proceed alongside Phases 2-3; end-to-end client validation depends on both.

Goal: compare direct-origin and CDN behavior using identical, reproducible requests.

Deliverables: seeded schedule generator, direct/CDN workload clients, attempt-record schema, and determinism/accounting checks.

- [ ] Generate finite-Zipf schedules for each skew and three recorded seeds.
- [ ] Allocate exactly 10,000 attempts: C1=3,334, C2=3,333, C3=3,333.
- [ ] Implement direct-origin and CDN modes using the same object schedules and HTTP settings.
- [ ] Implement direct DNS queries, TTL-aware caching, pooled-connection replacement on expiry, and bounded timeouts.
- [ ] Use one outstanding request per client, no content cache, and no hidden retries.
- [ ] Record every attempt, failures included; separate DNS timing from HTTP timing.

Acceptance: schedules are reproducible, counts are exact, returned object hashes match, and failures do not disappear from output.

## Phase 5 - Impairments, orchestration, and failover

Owners: Muhammad Ibrahim and Obaid Ullah. Depends on Phases 1-4.

Goal: turn the individual components into one repeatable POC and experiment workflow.

Deliverables: delay-profile scripts, experiment runner, failure injector, reset/capture/log collection workflow, and three validated smoke-run artifact sets.

- [ ] Apply N1/N2/N3 on R2 edge links and origin-address traffic using symmetric egress/ingress shaping.
- [ ] Verify measured RTTs, shaping filters, and unaffected DNS traffic; save configuration per run.
- [ ] Implement cache/client-state reset, capture lifecycle, log collection, and run metadata.
- [ ] Stop E1 once the global completion count reaches 5,000, including failed/timed-out attempts; log the trigger.
- [ ] Record exclusion, first fresh fallback DNS answer, first successful C1 fallback completion, and restoration.
- [ ] Complete a small end-to-end smoke run before launching the full matrix.

Acceptance: one direct, one healthy-CDN, and one failure run produce complete and correlated artifacts without manual state repair.

## Phase 6 - Evaluation and analysis

Owners: all members; caching analysis led by Muhammad Hasnain Siddiqui.

Goal: measure the project's benefits and limitations using the required experiment matrix. Depends on Phase 5 acceptance.

Deliverables: raw artifacts for 117 runs, analysis scripts, per-run and aggregate metrics, plots, and a record of invalid runs or limitations.

- [ ] Run 27 direct-origin, 81 healthy-CDN, and 9 failure experiments.
- [ ] Compute metrics according to [EXPERIMENTS.md](docs/EXPERIMENTS.md), retaining error counts and denominators.
- [ ] Report per-run values plus mean and sample standard deviation across repetitions.
- [ ] Produce tables/plots for capacity/skew, latency, origin offload, DNS correctness, and failure timelines.
- [ ] Cross-check representative metrics against raw logs and packet traces.

Acceptance: all reported measurements can be traced to a run ID and reproduced from saved raw artifacts.

## Phase 7 - Submission and live demonstration

Owners: all members.

Goal: package a reproducible project and explain its measured behavior. Depends on Phase 6; maintain documentation and evidence throughout earlier phases.

Deliverables: final README, technical report, topology diagram, annotated packet evidence, AI-use disclosure, and a rehearsed demonstration sequence.

- [ ] Complete the verified setup/run/experiment/analysis commands in the README.
- [ ] Save `.pcapng` protocol evidence and annotated Wireshark screenshots.
- [ ] Update the topology diagram to match the implemented addressing, ports, and interfaces.
- [ ] Write the technical report and complete the AI-use disclosure under course policy.
- [ ] Reproduce the POC from a clean Linux environment and rehearse failure recovery.

Acceptance: another group can reproduce the setup and experiments using the delivered files.

## Progress log

| Date | Change | Validation |
| --- | --- | --- |
| 2026-11-08 | Documentation and directory foundation | Cross-checked against supplied proposal, course brief, and topology; no runtime claims |
| 2026-11-08 | Organized implementation into Phases 0-7 with goals, dependencies, deliverables, and acceptance checks | Preserved the existing scope and task checklists; no implementation status advanced |
| 2026-11-20 | Phase 1 code validated on Windows: 14/14 unit tests pass, topology plan generates 100+ correct commands, compose.yaml verified, PHASE1.md guide created | Linux host validation still required (doctor, probe, up, verify, down, second cycle) |
