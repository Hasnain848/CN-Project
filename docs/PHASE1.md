# Phase 1 — Linux environment and routed topology

Primary owner: Muhammad Ibrahim.

Status: code complete; pending Linux validation.

## Overview

Phase 1 proves the network foundation before adding CDN behavior. All tools are in place:
- `compose.yaml` — 8 busybox placeholder containers with `network_mode: none`
- `scripts/lab.py` — topology lifecycle (`doctor`, `probe`, `up`, `down`, `verify`)
- `configs/topology.json` — addressing plan (8 subnets, 2 routers, 8 hosts)
- `tests/test_lab.py` — 14 unit tests (all passing)

## Prerequisites

- Ubuntu 24.04 (native or local VM; **not** WSL, Docker Desktop, or Windows)
- Docker Engine + Compose plugin (rootful, not rootless)
- Python ≥ 3.10
- `iproute2`, `tc`, `nsenter`, `sysctl`, `ping`, `traceroute`, `tcpdump`, `curl`, `dig`, `iperf3`, `editcap`, `modprobe`

## Step-by-step execution

### 1. Check prerequisites

```bash
sudo python3 scripts/lab.py doctor --output results/phase1-doctor.json
```

Review the output. Every check must pass. Install any missing tools:
```bash
sudo apt update && sudo apt install -y \
  iproute2 iputils-ping traceroute tcpdump curl dnsutils iperf3 wireshark-common
```

### 2. Probe kernel capabilities

```bash
sudo python3 scripts/lab.py probe --output results/phase1-probe.json
```

This creates a disposable namespace and tests: namespaces, bridges, veth pairs, IFB, netem, forwarding. All must pass.

### 3. Start placeholder containers

```bash
docker compose up -d
docker compose ps  # confirm all 8 running
```

### 4. Build the routed topology

```bash
sudo python3 scripts/lab.py up
```

This:
1. Verifies all 8 containers are running with `network_mode: none`
2. Creates the `mcdn26-fabric`, `mcdn26-r1`, `mcdn26-r2` namespaces
3. Attaches container namespaces as `mcdn26-c1` through `mcdn26-dns`
4. Creates bridges, veth pairs, assigns IPs, installs static routes
5. Saves state to `/run/minicdn26/state.json`

### 5. Collect routing evidence

```bash
sudo python3 scripts/lab.py verify
```

This collects:
- Addresses and routes for all 11 namespaces
- Ping from every client to every server
- Traceroute from C1 to origin (must show R1 → R2 → origin)
- Bypass test (disabling each router blocks all traffic)
- Results saved to `results/phase1-<timestamp>/`

### 6. Clean teardown

```bash
sudo python3 scripts/lab.py down
```

Removes only lab-owned resources (mcdn26-* namespaces and links). Containers keep running.

### 7. Verify repeatability (second cycle)

```bash
sudo python3 scripts/lab.py up
sudo python3 scripts/lab.py verify
sudo python3 scripts/lab.py down
```

A second cycle must succeed identically.

## Compose image details

| Field | Value |
|---|---|
| Image | `busybox:1.37.0-glibc` |
| Digest | `sha256:42a9ff19af33811ee466b24c66384461d37c32dcc28d1d27d49b8aca816bd5ee` |
| Purpose | Phase 1 placeholder; application images replace these in Phases 2-4 |
| Security | `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`, `restart: no` |

## Acceptance criteria

- [ ] `doctor` reports all tools present and correct versions
- [ ] `probe` passes (namespaces, bridges, veth, IFB, netem, forwarding)
- [ ] All 8 containers running with `network_mode: none`
- [ ] `up` completes without errors
- [ ] `verify` passes all checks:
  - C1-C3 reach all servers through both routers
  - Traceroute shows R1 (10.26.10.1) → R2 (10.26.254.2) → Origin (10.26.40.10)
  - Disabling either router blocks all client→server traffic
  - No bypass paths exist
- [ ] `down` cleans up only lab resources
- [ ] Second up/verify/down cycle succeeds
- [ ] Evidence saved in `results/`

## Troubleshooting

| Issue | Fix |
|---|---|
| `docker info` fails | Install Docker Engine (not Docker Desktop) |
| IFB probe fails | `sudo modprobe ifb` or check kernel config |
| Container has interfaces | `docker compose down && docker compose up -d` to recreate clean |
| Namespace collision | `sudo python3 scripts/lab.py down` first |
| Containers restarted | `down` then `up` to reattach new PIDs |
