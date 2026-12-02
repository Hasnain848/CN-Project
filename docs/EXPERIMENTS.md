# Experiment and evidence plan

Status (2026-11-28): all 117 runs are complete and valid (`results/runs/`); results are in `results/analysis/report.md`, produced by `scripts/analyze.py`. The controls below come from the proposal; the measured outcomes are in the report.

## Workload controls

- Catalogue: 1,000 equal-length 64 KiB objects with stable IDs, ranks, paths, and hashes.
- Each run: exactly 10,000 scheduled attempts; C1/C2/C3 receive 3,334/3,333/3,333.
- Finite Zipf sampling: probability of rank `i` is `i^(-s) / sum(j^(-s), j=1..1000)`; skew `s` is 0.6, 0.8, or 1.0.
- Select and record three seeds. Reuse each skew/seed schedule across matched configurations.
- One outstanding request per client, HTTP keep-alive, no client content cache, no hidden retries.
- Timeouts: 1 s connect and 3 s total HTTP attempt. Count failures/timeouts as attempts and completions for failure-trigger accounting.
- Query lab DNS directly; re-resolve and replace pooled connections when its TTL expires. Record DNS time separately.
- Each edge independently has a 5%, 20%, or 50% catalogue-equivalent byte budget (50, 200, or 500 objects before overhead).
- Calibrate Nginx `max_size` for cache-file overhead; record occupancy and overshoot because eviction is asynchronous.
- Measured 2026-11-27: each cached object takes 68 KiB on disk, and a 5% cache settles at exactly 50 files. nginx's cache manager checks `max_size` at most every 10 s and then evicts in a batch, so between checks a cache holds more than its budget (up to 135 files at 5% under N1). The overshoot grows with request rate, so it is largest under N1. We keep nginx and report it: the runner samples every edge's file count every 2 s (`occupancy.jsonl`), and `summary.json` gives the mean and peak occupancy next to the nominal budget.
- Main-run freshness/inactive timeouts exceed the longest run. Test expiry/revalidation separately.

## Delay conditions

| Condition | E1 link | E2 link | E3 link | Origin link | Added client-origin RTT target |
| --- | --- | --- | --- | --- | --- |
| N1 | 1 ms | 3 ms | 5 ms | 10 ms | 20 ms |
| N2 | 5 ms | 10 ms | 20 ms | 50 ms | 100 ms |
| N3 | 10 ms | 20 ms | 40 ms | 100 ms | 200 ms |

Link values are added **one-way delay in each direction**, not measured RTT. Shape at R2 with egress netem and ingress IFB. Filter `s40` by origin IP, leaving DNS traffic unshaped. Edge-origin paths include both the edge and origin shaped links. Use 0% configured loss and no bandwidth cap for this matrix; measure actual RTTs with ping and packet traces.

## Run matrix

| Mode | Skews | Capacities | Delay profiles | Repetitions | Runs |
| --- | --- | --- | --- | --- | --- |
| Direct origin | 0.6, 0.8, 1.0 | N/A | N1, N2, N3 | 3 | 27 |
| Healthy CDN | 0.6, 0.8, 1.0 | 5%, 20%, 50% | N1, N2, N3 | 3 | 81 |
| Edge failure | 0.8 | 20% | N1, N2, N3 | 3 | 9 |
| Total | | | | | 117 |

Total scheduled attempts: 1,170,000. Direct-origin runs are reused across capacity comparisons. Failure runs stop E1 after the 5,000th global attempt completes, including timeouts; record the trigger and actual stop timestamps. Other clients may already have in-flight requests at the boundary.

## Per-run procedure

1. Record run ID, revision if available, versions, seed, mode, skew, capacity, profile, timeouts, and host load.
2. Reset edge storage and client DNS/connection state; verify intended healthy state.
3. Verify routes, interfaces, shaping filters, cache limits, and measured RTTs.
4. Start synchronized logs and packet captures before replay.
5. Replay the saved schedule; inject the failure only in failure runs.
6. Collect every scheduled attempt and service log; close captures and save configuration snapshots.
7. Check attempt counts and artifact completeness before analysis; flag invalid runs with reasons.
8. Restore the edge and clean up lab state for the next run.

CDN runs start cold and warm naturally during the measured workload. Label any separate warm-cache demonstration. Vary and record run order to reduce host-load bias.

## Metric definitions

| Metric | Definition and reporting rule |
| --- | --- |
| Cache hit ratio | Fresh HIT responses / completed cache-eligible edge GETs, per edge and overall. Retain MISS, EXPIRED, REVALIDATED, HTTP errors, and transport failures as separate categories; show denominator and exclusions. |
| Response-time p50/p95 | HTTP attempt start to complete body, including connection setup when needed. Show direct-origin, all CDN, HIT, and MISS distributions per client group; report failed/timeout durations and counts separately. |
| DNS timing | Lookup duration separately; DNS-to-body duration for attempts requiring resolution. |
| Origin request count | Workload request IDs in origin logs, including conditional requests; exclude health/setup probes. Compare matched direct and CDN runs. |
| Origin request offload | Matched baseline origin count minus CDN origin count; show counts, percentage denominator, and delivery failures so failures cannot masquerade as useful offload. |
| Origin bytes offloaded | Matched baseline body bytes for IDs successfully delivered by CDN minus all CDN origin body bytes, including failed-fetch overhead. Percentage uses that matched baseline; report N/A if zero. Undelivered objects earn no credit. |
| DNS correctness | Policy-correct answers / eligible queries by source subnet, using health state at query time. Separately count answers to failed E1 before its exclusion. |
| Failure timing | From actual E1 stop to health exclusion, first fresh DNS answer excluding E1, and first successful C1 fallback HTTP completion. Report errors and TTL/connection delays. |

Origin byte accounting excludes headers, probes, and retransmission duplicates. Also report complete-run origin bytes, delivered bytes, and failures. Do not clamp negative offload values or discard unsuccessful runs silently.

Calculate each metric per run, then report its mean and sample standard deviation over the three repetitions. For latency percentiles, summarize the three per-run p50/p95 values rather than replacing them with a pooled percentile. Mark inapplicable baseline metrics N/A.

## Run artifacts

Each run writes `results/runs/<run-id>/`: metadata, request records, DNS/health events, edge/origin logs, route and shaping snapshots, occupancy samples, derived metrics and a validation verdict (listed in RUNNING.md). Runs made with `--capture` also write `captures/<run-id>/`. Raw data stays unchanged during analysis.

Each attempt record should identify run, request, client, object, mode, selected destination, start/end time, DNS duration if applicable, HTTP status or failure reason, cache status, and body bytes. Run metadata must link the exact catalogue and schedule hashes. Use a shared clock for cross-process events and monotonic duration measurement.

Required packet evidence:

- DNS queries/answers showing source subnet, selected A record, and TTL.
- TCP handshake and HTTP request/response to the selected edge.
- MISS with origin fetch, followed by HIT without another origin fetch.
- ETag revalidation with conditional request and origin 304.
- Edge failure, changed DNS selection, and successful fallback request.

The submitted excerpts are in `evidence/` (DNS routing, MISS then HIT), made by `scripts/evidence.py`; ETag revalidation is checked by `scripts/smoke_check.sh` and can be recorded with `evidence.py live`; the edge failure is shown by the per-run DNS event logs and the failover results. Save `.pcapng` files; convert tcpdump captures if necessary. Annotate IPs, ports, flags, headers, and request IDs. Export final evidence deliberately; generated results and captures are ignored by default to keep routine repository history small.
