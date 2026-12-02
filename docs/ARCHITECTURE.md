# Architecture and addressing

Status: implemented and validated on the lab laptop. This is the layout that `scripts/lab.py`, the Nginx configurations and the DNS redirector build; Fig. 1 of the technical report draws it with its flows.

## Routed layout

```mermaid
flowchart LR
    C1["C1: 10.26.10.10/24"] --- R1["R1: client router"]
    C2["C2: 10.26.20.10/24"] --- R1
    C3["C3: 10.26.30.10/24"] --- R1
    R1 ---|10.26.254.0/30| R2["R2: server router"]
    R2 --- E1["E1: 10.26.110.10/24"]
    R2 --- E2["E2: 10.26.120.10/24"]
    R2 --- E3["E3: 10.26.130.10/24"]
    R2 --- S["Unnumbered service bridge"]
    S --- O["Origin: 10.26.40.10/24"]
    S --- D["DNS: 10.26.40.53/24"]
```

R1/R2 are forwarding Linux namespaces. Each LAN uses an unnumbered bridge and veth connections; the transit uses a point-to-point veth pair. Docker starts application containers without networking; setup scripts attach their namespaces explicitly. All client-to-server traffic crosses both routers. Edge-to-origin traffic crosses R2.

## Host addresses

All host interfaces are `eth0`; all listed LANs use `/24`.

| Node | Address | Network | Default gateway |
| --- | --- | --- | --- |
| C1 | 10.26.10.10 | 10.26.10.0/24 | 10.26.10.1 |
| C2 | 10.26.20.10 | 10.26.20.0/24 | 10.26.20.1 |
| C3 | 10.26.30.10 | 10.26.30.0/24 | 10.26.30.1 |
| E1 | 10.26.110.10 | 10.26.110.0/24 | 10.26.110.1 |
| E2 | 10.26.120.10 | 10.26.120.0/24 | 10.26.120.1 |
| E3 | 10.26.130.10 | 10.26.130.0/24 | 10.26.130.1 |
| Origin | 10.26.40.10 | 10.26.40.0/24 | 10.26.40.1 |
| DNS | 10.26.40.53 | 10.26.40.0/24 | 10.26.40.1 |

## Router interfaces and routes

| Router | Interface | Address |
| --- | --- | --- |
| R1 | c10 | 10.26.10.1/24 |
| R1 | c20 | 10.26.20.1/24 |
| R1 | c30 | 10.26.30.1/24 |
| R1 | t0 | 10.26.254.1/30 |
| R2 | t0 | 10.26.254.2/30 |
| R2 | e110 | 10.26.110.1/24 |
| R2 | e120 | 10.26.120.1/24 |
| R2 | e130 | 10.26.130.1/24 |
| R2 | s40 | 10.26.40.1/24 |

R1 routes `10.26.40.0/24`, `10.26.110.0/24`, `10.26.120.0/24`, and `10.26.130.0/24` via `10.26.254.2`. R2 routes `10.26.10.0/24`, `10.26.20.0/24`, and `10.26.30.0/24` via `10.26.254.1`. Both retain connected routes and use explicit routes rather than a default gateway. Enable IPv4 forwarding inside both routers.

## Protocol flows

| Source -> destination | Protocol/port | Purpose |
| --- | --- | --- |
| Clients -> DNS | DNS, UDP/TCP 53 | Resolve `cdn.lab.test` directly |
| Clients -> selected edge | HTTP/1.1, TCP 80 | Fetch catalogue objects |
| Edges -> origin | HTTP/1.1, TCP 80 | Fetch misses or revalidate stale entries |
| Clients -> origin | HTTP/1.1, TCP 80 | Matched direct-origin baseline |
| DNS -> edges | HTTP, TCP 80 | Probe `/healthz` |

The default edge map is C1->E1, C2->E2, C3->E3. Fallback scans cyclically from the preferred edge: E1/E2/E3, E2/E3/E1, or E3/E1/E2. Return the first healthy edge; return SERVFAIL if none is healthy. The TTL is 5 seconds.

Probe each edge every second with a 500 ms timeout. Exclude after three consecutive failures; restore after two consecutive successes. Record timestamps rather than assuming a fixed recovery duration: probe scheduling, shaping, DNS caching, and live TCP connections affect it.

## Caching and observability

Each edge has independent storage and reports `X-Cache-Status`. Cache keys are based on object paths within the controlled catalogue. Forward a unique workload request ID through the edge to the origin; record run ID, edge, cache state, HTTP status, duration, and response-body bytes.

Use explicit HTTP/1.1 on both client and upstream connections. Main-run freshness and inactive windows must exceed run duration. In a separate expiry demonstration, enable `proxy_cache_revalidate on` and correlate `If-None-Match`, an origin 304, and the edge's 200 response with cached content to an ordinary GET.

Health probes must bypass caching and be excluded from workload metrics. Preserve logs for failures, expiry, and revalidation, not only successful HIT/MISS cases.

## Link impairments

Shape R2 `e110`, `e120`, and `e130` in both directions using egress netem and ingress IFB. On shared interface `s40`, filter traffic by origin IP so the DNS service is not delayed. Apply delay exactly once per direction per endpoint link. The [experiment plan](EXPERIMENTS.md) defines profiles and RTT checks.

`scripts/lab.py up` builds this layout and `down` removes it. All LAN bridges live in a separate `mcdn26-fabric` namespace, and each host attaches to its bridge through a veth pair whose bridge end is named `p<host>` (for example `pe1`; the failure runs set it down to unplug E1). Every resource the lab creates is recorded in `/run/minicdn26/state.json`, so `down` removes only lab-owned resources. A container that is restarted gets a new network namespace, so the lab must be rebuilt after a container restart (`scripts/reset_lab.sh`).
