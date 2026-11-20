# Development guide

## Current setup boundary

This repository is an initial scaffold. There is no Compose file, package manifest, runnable service, network script, or test suite yet. Commands below inspect prerequisites only; they do not start the project.

Use Ubuntu 24.04 native or a local VM for the proposed lab. Editing on Windows is fine, but Windows PowerShell does not provide the Linux namespace and traffic-control environment required by this design. Any alternative host arrangement must first be validated and documented.

## Prerequisite checklist

- Docker Engine and Docker Compose plugin.
- Python 3; the exact version and dependencies will be pinned with the first Python component.
- `iproute2` tools (`ip`, `ss`, `tc`), namespace/forwarding privileges, and IFB support.
- `curl`, `dig`, `ping`, `traceroute`, `iperf3`, and `tcpdump`.
- Wireshark and a capture-conversion tool such as `editcap`.
- Sufficient disk space for images, three independent caches, logs, and packet traces.

Read-only checks to run **inside the Linux lab host**:

```sh
cat /etc/os-release
docker --version
docker compose version
python3 --version
ip -V
tc -V
tcpdump --version
curl --version
dig -v
```

Record actual versions and missing capabilities. These commands have not been validated on the target lab host in this scaffold task.

## Setup sequence to implement

1. Pin and obtain required application images and Python dependencies.
2. Start application containers with `network_mode: none`.
3. Create lab-owned routers, bridges, and veth pairs; attach container interfaces using current namespace/PID information.
4. Assign addresses, enable router forwarding, and install static routes.
5. Generate the catalogue and initialize origin, edges, and DNS.
6. Validate routes, DNS policy, and MISS/HIT behavior before applying impairments.
7. Run a small smoke workload, then the documented experiment matrix.
8. Collect evidence and tear down only resources created for this lab.

Add exact, tested commands here as milestones complete. Do not present proposed filenames or commands as runnable before they exist.

## Code and configuration conventions

- Keep network lifecycle code in `scripts/`, Nginx configuration in `configs/nginx/`, and DNS policy in `configs/dns/`.
- Keep DNS service code in `src/dns_redirector/` and workload code in `src/workload/`.
- Use UTF-8, LF line endings, four-space Python indentation, and two-space shell/YAML indentation.
- Separate configuration from logic. Centralize addresses and experiment parameters once machine-readable configuration is introduced.
- Give all lab resources an identifiable project prefix; cleanup must never flush unrelated interfaces, routes, containers, or host firewall state.
- Record tool/image versions and deterministic seeds. Use unique request/run IDs and explicit timing units.
- Keep generated catalogue files, caches, logs, captures, and run data out of routine commits; retain final evidence through an intentional submission/export process.

## Verification to add with implementation

| Layer | Meaningful checks |
| --- | --- |
| DNS policy | Each subnet, cyclic fallback, all-down SERVFAIL, malformed/unsupported queries, health thresholds |
| Workload | Seed determinism, finite distribution bounds, exact allocation/counts, timeout accounting, TTL and connection lifecycle |
| Network | Two-router path, route symmetry, repeated setup/teardown, container recreation, no bypass |
| Cache | Body integrity, MISS/HIT origin counts, revalidation, independent stores, occupancy |
| Analysis | Known log fixtures produce correct denominators, bytes, failures, percentiles, and sample standard deviations |
| End-to-end | Direct, healthy CDN, and edge-failure smoke runs with correlated logs and traces |

Do not use localhost-only success as acceptance for the routed POC. Add tests alongside the behavior they validate; the initial documentation scaffold does not require application tests.

## Handoff routine

Update [CONTEXT.md](../CONTEXT.md) with actual state and decisions, check completed milestones in [IMPLEMENTATION.md](../IMPLEMENTATION.md), and update the README with verified commands. Record limitations and failed checks as well as successes. Maintain the [AI-use disclosure](AI_USE.md).
