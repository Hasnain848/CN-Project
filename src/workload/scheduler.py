#!/usr/bin/env python3
"""Deterministic Zipf schedule generator and workload client for the Mini-CDN lab.

Generates finite-Zipf request schedules and replays them in direct-origin
or CDN mode, recording every attempt (including failures and timeouts).

Usage:
    python3 -m src.workload.scheduler generate --seed 42 --skew 0.8 --output data/schedules
    python3 -m src.workload.scheduler check --schedule data/schedules/s42-0.8.json
    # inside a client namespace, e.g. via `sudo ip netns exec mcdn26-c1`:
    python3 -m src.workload.scheduler run --schedule data/schedules/s42-0.8.json \
        --client c1 --mode cdn --run-id demo --output results/demo/c1.jsonl
    python3 -m src.workload.scheduler summarize results/demo/*.jsonl
"""

import argparse
import hashlib
import http.client
import json
import logging
import math
import os
import random
import socket
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger("workload")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TOTAL_ATTEMPTS = 10000
CLIENT_ALLOCATIONS = {"c1": 3334, "c2": 3333, "c3": 3333}
OBJECT_COUNT = 1000
CONNECT_TIMEOUT = 1.0  # seconds
TOTAL_TIMEOUT = 3.0    # seconds
DNS_PORT = 53
HTTP_PORT = 80
DNS_TTL = 5


# ---------------------------------------------------------------------------
# Zipf schedule generator
# ---------------------------------------------------------------------------

def zipf_probabilities(skew, n=OBJECT_COUNT):
    """Return normalized finite-Zipf probabilities for ranks ``1..n``.

    Each rank ``i`` receives weight ``1 / i**skew``, normalized by the
    sum of weights across all ``n`` objects.
    """
    raw = [1.0 / (i ** skew) for i in range(1, n + 1)]
    total = sum(raw)
    return [p / total for p in raw]


def zipf_cdf(probs):
    """Return cumulative distribution function from probability list."""
    cdf = []
    cumulative = 0.0
    for p in probs:
        cumulative += p
        cdf.append(cumulative)
    cdf[-1] = 1.0  # Ensure no floating-point gap
    return cdf


def sample_zipf(cdf, rng):
    """Sample one 1-based rank from ``cdf`` using inverse transform sampling.

    Draws ``u ~ Uniform(0, 1)`` and binary-searches for the smallest index
    ``lo`` with ``cdf[lo] >= u``, returning ``lo + 1`` as the 1-based rank.
    """
    u = rng.random()
    # Binary search for the first CDF value >= u
    lo, hi = 0, len(cdf) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if cdf[mid] < u:
            lo = mid + 1
        else:
            hi = mid
    return lo + 1  # Convert 0-based CDF index to 1-based rank


def generate_schedule(seed, skew, output_dir=None):
    """Generate a deterministic request schedule.

    Returns the schedule dict and optionally writes it to disk.
    """
    rng = random.Random(seed)
    probs = zipf_probabilities(skew)
    cdf = zipf_cdf(probs)

    # Generate all requests
    all_requests = []
    for _ in range(TOTAL_ATTEMPTS):
        rank = sample_zipf(cdf, rng)
        obj_id = f"obj-{rank:04d}"
        all_requests.append({"rank": rank, "id": obj_id,
                             "path": f"/objects/{obj_id}"})

    # Distribute to clients in round-robin order
    clients = {}
    for client_name, count in CLIENT_ALLOCATIONS.items():
        clients[client_name] = []

    # Assign sequentially: first 3334 to c1, next 3333 to c2, last 3333 to c3
    idx = 0
    for client_name, count in CLIENT_ALLOCATIONS.items():
        for i in range(count):
            request = all_requests[idx].copy()
            request["sequence"] = i
            request["global_sequence"] = idx
            clients[client_name].append(request)
            idx += 1

    schedule = {
        "seed": seed,
        "skew": skew,
        "object_count": OBJECT_COUNT,
        "total_attempts": TOTAL_ATTEMPTS,
        "allocations": CLIENT_ALLOCATIONS,
        "schedule_hash": "",  # Filled below
        "clients": clients,
    }

    # Compute deterministic SHA-256 over the canonical JSON (with schedule_hash="")
    content = json.dumps(schedule, sort_keys=True).encode()
    schedule["schedule_hash"] = hashlib.sha256(content).hexdigest()

    if output_dir:
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        filename = f"s{seed}-{skew}.json"
        path = output / filename
        path.write_text(json.dumps(schedule, indent=2) + "\n", encoding="utf-8")
        print(f"Schedule written to {path}")
        print(f"  Seed: {seed}, Skew: {skew}")
        print(f"  Total attempts: {TOTAL_ATTEMPTS}")
        for name, reqs in clients.items():
            print(f"  {name}: {len(reqs)} requests")

    return schedule


# ---------------------------------------------------------------------------
# DNS client (direct query, no system resolver)
# ---------------------------------------------------------------------------

def dns_resolve(server_ip, domain, port=DNS_PORT, timeout=CONNECT_TIMEOUT):
    """Send a UDP DNS A query and return ``(ip_address, duration_ms, ttl)`` or raise."""
    # Build query packet
    txn_id = random.randint(0, 65535)
    flags = 0x0100  # RD
    header = struct.pack("!HHHHHH", txn_id, flags, 1, 0, 0, 0)

    # Encode domain name
    labels = domain.split(".")
    qname = b""
    for label in labels:
        encoded = label.encode("ascii")
        qname += bytes([len(encoded)]) + encoded
    qname += b"\x00"
    question = qname + struct.pack("!HH", 1, 1)  # A, IN

    packet = header + question

    start = time.monotonic()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(packet, (server_ip, port))
        data, _ = sock.recvfrom(4096)
    finally:
        sock.close()
    duration_ms = (time.monotonic() - start) * 1000

    # Parse response
    if len(data) < 12:
        raise ValueError("DNS response too short")

    resp_id, resp_flags, qdcount, ancount = struct.unpack("!HHHH", data[:8])
    if resp_id != txn_id:
        raise ValueError("DNS response ID does not match the query")
    rcode = resp_flags & 0x0F

    if rcode == 2:
        raise ValueError("DNS SERVFAIL — all edges may be unhealthy")
    if rcode != 0:
        raise ValueError(f"DNS error rcode={rcode}")
    if ancount == 0:
        raise ValueError("DNS response has no answers")

    # Skip question section
    offset = 12
    for _ in range(qdcount):
        while offset < len(data) and data[offset] != 0:
            if (data[offset] & 0xC0) == 0xC0:
                offset += 2
                break
            offset += data[offset] + 1
        else:
            offset += 1
        offset += 4  # qtype + qclass

    # Read first answer
    # Skip name (may be compressed)
    if offset < len(data) and (data[offset] & 0xC0) == 0xC0:
        offset += 2
    else:
        while offset < len(data) and data[offset] != 0:
            offset += data[offset] + 1
        offset += 1

    if offset + 10 > len(data):
        raise ValueError("DNS answer truncated")

    atype, aclass, attl, rdlength = struct.unpack("!HHIH", data[offset:offset + 10])
    offset += 10

    if atype != 1 or rdlength != 4:
        raise ValueError(f"Expected A record, got type={atype}")

    ip_bytes = data[offset:offset + 4]
    ip_addr = ".".join(str(b) for b in ip_bytes)

    return ip_addr, duration_ms, attl


# ---------------------------------------------------------------------------
# HTTP workload client
# ---------------------------------------------------------------------------

@dataclass
class AttemptRecord:
    """Records one HTTP request attempt."""
    run_id: str = ""
    client: str = ""
    sequence: int = 0
    global_sequence: int = 0
    mode: str = ""  # "cdn" or "direct"
    object_id: str = ""
    object_path: str = ""
    destination_ip: str = ""
    destination_port: int = 80
    dns_server: str = ""
    dns_duration_ms: float = 0.0
    dns_ttl: int = 0
    start_unix: float = 0.0  # wall clock, for correlating across processes
    end_unix: float = 0.0
    http_start: float = 0.0  # monotonic
    http_end: float = 0.0
    http_duration_ms: float = 0.0
    connection_reused: bool = False
    http_status: int = 0
    cache_status: str = ""
    edge_id: str = ""
    body_bytes: int = 0
    body_sha256: str = ""
    hash_ok: Optional[bool] = None  # None when no manifest was given
    request_id: str = ""
    error: str = ""
    success: bool = False

    def to_dict(self):
        return {k: v for k, v in self.__dict__.items()}


def _remaining(deadline):
    """Seconds left before the attempt deadline; raise once it has passed."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise socket.timeout("total attempt timeout")
    return left


def open_connection(destination_ip, port=HTTP_PORT, deadline=None):
    """Open a TCP connection, bounded by CONNECT_TIMEOUT and the deadline."""
    timeout = CONNECT_TIMEOUT
    if deadline is not None:
        timeout = min(timeout, _remaining(deadline))
    conn = http.client.HTTPConnection(destination_ip, port, timeout=timeout)
    conn.connect()
    return conn


def fetch(conn, path, request_id, deadline):
    """Send one GET on an open connection and read the whole body.

    Every socket operation is bounded by the time left before `deadline`,
    so the attempt as a whole cannot exceed TOTAL_TIMEOUT.
    Returns (response, body, keep_open).
    """
    sock = conn.sock  # http.client drops conn.sock when the server closes
    sock.settimeout(_remaining(deadline))
    conn.request("GET", path, headers={
        "Host": "cdn.lab.test",
        "X-Request-ID": request_id,
        "Connection": "keep-alive",
    })
    sock.settimeout(_remaining(deadline))
    resp = conn.getresponse()
    chunks = []
    # The response closes itself once the body is complete; when the server
    # also sent "Connection: close" (nginx does every keepalive_requests),
    # that closes the socket too, so stop before touching it again.
    while not resp.isclosed():
        sock.settimeout(_remaining(deadline))
        chunk = resp.read(16384)
        if not chunk:
            break
        chunks.append(chunk)
    return resp, b"".join(chunks), not resp.will_close


def run_client_schedule(client_name, requests, mode, dns_server, origin_ip,
                        run_id="", port=HTTP_PORT, manifest=None, on_record=None):
    """Execute a client's request schedule sequentially, one request at a time.

    CDN mode resolves cdn.lab.test directly at dns_server, caches the answer
    for its TTL, and keeps one keep-alive connection to the answer. When the
    TTL expires the client re-resolves and replaces the connection, so a new
    DNS answer takes effect on the next request. Direct mode keeps one
    keep-alive connection to origin_ip.

    Failures are recorded and never retried. After any failure the
    connection is discarded, and the next attempt opens a new one.

    `manifest` maps object id to SHA-256 to fill hash_ok. `on_record` is
    called with each record dict as soon as the attempt finishes.
    Returns the list of record dicts.
    """
    records = []
    cached_dns = None  # (ip, ttl, expiry_monotonic)
    conn = None
    conn_ip = None

    def drop_connection():
        nonlocal conn, conn_ip
        if conn is not None:
            conn.close()
        conn, conn_ip = None, None

    def finish(record):
        record.end_unix = time.time()
        d = record.to_dict()
        records.append(d)
        if on_record:
            on_record(d)

    for req in requests:
        request_id = f"{run_id}-{client_name}-{req['global_sequence']:05d}"
        record = AttemptRecord(
            run_id=run_id,
            client=client_name,
            sequence=req["sequence"],
            global_sequence=req["global_sequence"],
            mode=mode,
            object_id=req["id"],
            object_path=req["path"],
            request_id=request_id,
            destination_port=port,
            start_unix=time.time(),
        )

        if mode == "direct":
            record.destination_ip = origin_ip
        elif mode == "cdn":
            now = time.monotonic()
            if cached_dns and now < cached_dns[2]:
                record.destination_ip = cached_dns[0]
                record.dns_ttl = cached_dns[1]
            else:
                # TTL expired: re-resolve and replace the pooled connection.
                drop_connection()
                cached_dns = None
                record.dns_server = dns_server
                try:
                    ip, dns_ms, ttl = dns_resolve(dns_server, "cdn.lab.test")
                except Exception as e:
                    record.error = f"DNS: {e}"
                    finish(record)
                    continue
                record.destination_ip = ip
                record.dns_duration_ms = dns_ms
                record.dns_ttl = ttl
                cached_dns = (ip, ttl, time.monotonic() + ttl)
        else:
            raise ValueError(f"unknown mode {mode!r}")

        record.http_start = time.monotonic()
        deadline = record.http_start + TOTAL_TIMEOUT
        try:
            if conn is None or conn_ip != record.destination_ip:
                drop_connection()
                conn = open_connection(record.destination_ip, port, deadline)
                conn_ip = record.destination_ip
            else:
                record.connection_reused = True
            resp, body, keep_open = fetch(conn, req["path"], request_id, deadline)
            record.http_status = resp.status
            record.cache_status = resp.getheader("X-Cache-Status", "")
            record.edge_id = resp.getheader("X-Edge-ID", "")
            record.body_bytes = len(body)
            record.body_sha256 = hashlib.sha256(body).hexdigest()
            if manifest is not None:
                record.hash_ok = manifest.get(req["id"]) == record.body_sha256
            record.success = resp.status == 200 and record.hash_ok is not False
            if not keep_open:
                drop_connection()
        except Exception as e:
            record.error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            drop_connection()
        record.http_end = time.monotonic()
        record.http_duration_ms = (record.http_end - record.http_start) * 1000
        finish(record)

    drop_connection()
    return records


def load_manifest(path):
    """Return {object id: sha256} from a catalogue manifest."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    return {o["id"]: o["sha256"] for o in doc["objects"]}


# ---------------------------------------------------------------------------
# Summary of recorded attempts
# ---------------------------------------------------------------------------

def percentile(values, pct):
    """Nearest-rank percentile of a non-empty list (pct in 0..100)."""
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def summarize(records):
    """Aggregate attempt records into counts, hit ratio, and latency figures.

    ``hit_ratio`` is ``None`` when no responses carry ``X-Cache-Status``
    (e.g. in direct-origin mode).
    """
    ok = [r for r in records if r["success"]]
    errors = {}
    for r in records:
        if not r["success"]:
            kind = (r["error"].split(":")[0] if r["error"]
                    else f"HTTP {r['http_status']}" if r["http_status"] != 200
                    else "hash mismatch")
            errors[kind] = errors.get(kind, 0) + 1
    cache = {}
    for r in ok:
        if r["cache_status"]:
            cache[r["cache_status"]] = cache.get(r["cache_status"], 0) + 1
    edge_ok = sum(cache.values())
    lat = [r["http_duration_ms"] for r in ok]
    hits = [r["http_duration_ms"] for r in ok if r["cache_status"] == "HIT"]
    misses = [r["http_duration_ms"] for r in ok if r["cache_status"] == "MISS"]
    lookups = [r["dns_duration_ms"] for r in records if r["dns_server"]]
    return {
        "attempts": len(records),
        "succeeded": len(ok),
        "failed": len(records) - len(ok),
        "errors": errors,
        "hash_mismatches": sum(1 for r in records if r.get("hash_ok") is False),
        "cache_status": cache,
        "hit_ratio": cache.get("HIT", 0) / edge_ok if edge_ok else None,
        "p50_ms": percentile(lat, 50) if lat else None,
        "p95_ms": percentile(lat, 95) if lat else None,
        "hit_p50_ms": percentile(hits, 50) if hits else None,
        "miss_p50_ms": percentile(misses, 50) if misses else None,
        "dns_lookups": len(lookups),
        "dns_p50_ms": percentile(lookups, 50) if lookups else None,
        "reused_connections": sum(1 for r in records if r["connection_reused"]),
    }


def read_records(paths):
    records = []
    for path in paths:
        with open(path, encoding="utf-8") as f:
            records.extend(json.loads(line) for line in f if line.strip())
    return records

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    # Schedule generator
    gen = sub.add_parser("generate", help="Generate a Zipf request schedule")
    gen.add_argument("--seed", type=int, required=True)
    gen.add_argument("--skew", type=float, required=True,
                     choices=[0.6, 0.8, 1.0])
    gen.add_argument("--output", type=Path, required=True,
                     help="Output directory for schedule JSON")

    # Schedule verification
    check = sub.add_parser("check", help="Verify schedule properties")
    check.add_argument("--schedule", type=Path, required=True)

    # Workload replay (run inside the client's network namespace)
    run = sub.add_parser("run", help="Replay one client's schedule")
    run.add_argument("--schedule", type=Path, required=True)
    run.add_argument("--client", required=True, choices=sorted(CLIENT_ALLOCATIONS))
    run.add_argument("--mode", required=True, choices=["cdn", "direct"])
    run.add_argument("--dns-server", default="10.26.40.53")
    run.add_argument("--origin", default="10.26.40.10")
    run.add_argument("--run-id", required=True)
    run.add_argument("--output", type=Path, required=True,
                     help="JSON-lines file; one record per attempt, written as it finishes")
    run.add_argument("--manifest", type=Path, default=Path("data/catalogue-manifest.json"),
                     help="Catalogue manifest for body hash checks")
    run.add_argument("--limit", type=int,
                     help="Replay only the first N requests (smoke tests only)")

    summ = sub.add_parser("summarize", help="Summarize recorded attempts")
    summ.add_argument("records", type=Path, nargs="+", help="JSON-lines record files")

    args = parser.parse_args()

    if args.command == "run":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                            datefmt="%H:%M:%S")
        doc = json.loads(args.schedule.read_text(encoding="utf-8"))
        requests = doc["clients"][args.client]
        if args.limit is not None:
            requests = requests[:args.limit]
        manifest = load_manifest(args.manifest)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with open(args.output, "x", encoding="utf-8") as out:
            def write(record):
                out.write(json.dumps(record) + "\n")
                out.flush()
                done = record["sequence"] + 1
                if done % 500 == 0 or done == len(requests):
                    logger.info("%s: %d/%d attempts", args.client, done, len(requests))
            records = run_client_schedule(
                args.client, requests, args.mode, args.dns_server, args.origin,
                run_id=args.run_id, manifest=manifest, on_record=write)
        print(json.dumps({"client": args.client, "schedule_hash": doc["schedule_hash"],
                          **summarize(records)}))
        return 0

    if args.command == "summarize":
        records = read_records(args.records)
        by_client = {}
        for r in records:
            by_client.setdefault(r["client"], []).append(r)
        report = {"total": summarize(records),
                  "clients": {c: summarize(rs) for c, rs in sorted(by_client.items())}}
        print(json.dumps(report, indent=2))
        return 0

    if args.command == "generate":
        generate_schedule(args.seed, args.skew, args.output)
    elif args.command == "check":
        doc = json.loads(args.schedule.read_text(encoding="utf-8"))
        total = sum(len(reqs) for reqs in doc["clients"].values())
        print(f"Seed: {doc['seed']}, Skew: {doc['skew']}")
        print(f"Total attempts: {total}")
        for name, reqs in doc["clients"].items():
            print(f"  {name}: {len(reqs)} requests")
        # Verify determinism
        regen = generate_schedule(doc["seed"], doc["skew"])
        match = all(
            regen["clients"][c][i]["id"] == doc["clients"][c][i]["id"]
            for c in doc["clients"]
            for i in range(len(doc["clients"][c]))
        )
        print(f"Determinism check: {'PASS' if match else 'FAIL'}")
        return 0 if match else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
