# Mini-CDN: DNS-Based Request Routing and Edge Caching

Project 26 for Computer Networks (CS-3001), Fall 2026, FAST-NUCES Karachi.

A local CDN lab that will route clients to three edge caches through DNS and measure caching, latency, origin offload, and recovery after an edge failure.

**Status: documentation and folder scaffold only.** Services, topology scripts, and experiments are not implemented yet. No performance results have been collected.

## Start here

1. Read [CONTEXT.md](CONTEXT.md) for scope, constraints, decisions, and current state.
2. Follow [IMPLEMENTATION.md](IMPLEMENTATION.md) for project phases, deliverables, and acceptance criteria.
3. Use the [architecture](docs/ARCHITECTURE.md), [experiment plan](docs/EXPERIMENTS.md), and [development guide](docs/DEVELOPMENT.md) during implementation.
4. Maintain the [AI-use disclosure](docs/AI_USE.md) as the project develops.

## Build phases

Phase 0 (documentation and scaffold) is complete. The remaining sequence is:

1. **Environment and network:** establish Linux, containers, and the two-router topology.
2. **Origin and caching:** serve the catalogue and verify edge cache behavior.
3. **DNS and health:** route clients to healthy edges with fallback.
4. **Workload clients:** generate seeded traffic and record direct/CDN requests.
5. **Integrated experiments:** automate delays, edge failure, resets, and evidence collection.
6. **Evaluation:** run the 117-experiment matrix and analyze measurements.
7. **Submission:** complete the report, reproducibility instructions, and live demonstration.

See the [phase roadmap](IMPLEMENTATION.md#phase-roadmap) for status and completion checks. Phase 1 is next; application implementation has not started.

## Planned system

- One Nginx origin serving a reproducible static-object catalogue.
- Three independent Nginx `proxy_cache` edges.
- A Python `dnslib` DNS redirector that maps client subnets to healthy edges.
- Three client groups replaying seeded Zipf request schedules.
- Two Linux router namespaces, static routing, and eight IP subnets.
- Controlled router-link delays, structured logs, and packet captures for evaluation.

Clients query `cdn.lab.test` directly at the lab DNS server, then request content from the returned edge. A fresh cache hit is served locally; a miss fetches content from the origin. Health checks exclude failed edges from new DNS answers.

## Environment and setup status

The proposal targets **Ubuntu 24.04, native or in a local VM**, with Docker Engine/Compose, Linux network namespaces, `iproute2`, `tc`/IFB, Nginx, Python, and packet-analysis tools. Windows can be used to edit this repository; the routed lab is intended to run inside Linux.

There is no working start command yet. See the [development guide](docs/DEVELOPMENT.md) for prerequisite checks and the setup sequence to implement. Exact dependency versions and runnable commands will be added after validation.

## Repository layout

```text
README.md                 Project overview and entry point
CONTEXT.md                Project context and decision record
IMPLEMENTATION.md         Phased build checklist
docs/                     Architecture, experiments, development, disclosure
configs/nginx/            Reserved for origin and edge configurations
configs/dns/              Reserved for DNS policy configuration
src/dns_redirector/       Reserved for DNS service and health checks
src/workload/             Reserved for catalogue and workload generation
scripts/                  Reserved for setup, teardown, and experiment tools
tests/                    Reserved for unit and integration checks
data/                     Reserved for generated catalogue and schedules
results/                  Reserved for run data, metrics, and plots
captures/                 Reserved for packet traces and annotations
```

Reserved folders currently contain only `.gitkeep` placeholders. Original proposal and course files remain at the repository root.

## Success criteria

- Demonstrate routed client traffic through both routers, with routing tables and traceroute evidence.
- Show subnet-based DNS routing, cache MISS/HIT behavior, ETag revalidation, and edge failover.
- Compare CDN and direct-origin requests using matched workloads under three delay conditions, with at least three repetitions.
- Report cache hit ratio, p50/p95 latency, origin requests and bytes offloaded, DNS correctness, and failure/recovery timings.
- Deliver reproducible commands, `.pcapng` evidence, annotated screenshots, and the course report.

The [experiment plan](docs/EXPERIMENTS.md) defines the proposed 117-run matrix and measurement rules.

## Team

| Member | Student ID | Planned responsibility |
| --- | --- | --- |
| Muhammad Ibrahim | 24K-0649 | Topology, routing, impairments, packet captures, network documentation |
| Muhammad Hasnain Siddiqui | 24K-0516 | Origin and edge caching, cache validation, latency/offload analysis |
| Obaid Ullah | 24K-0793 | DNS routing, health checks, workloads, experiment automation, failover analysis |

All members share experiment verification, reporting, and demonstration duties.

## Source documents

- [Course brief](CS3001%20Computer%20Networks_Fall%202026%20Project.pdf): common requirements on pages 1-2; Project 26 on page 24.
- [Project proposal](Project_26_Mini_CDN_Proposal.pdf), with an [editable Word copy](Project_26_Mini_CDN_Proposal.docx).
- [Proposed topology](Project_26_Topology.pdf).

The Markdown files translate these sources into a working plan. Proposed settings remain untested until implementation evidence is recorded.
