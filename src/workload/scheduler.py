#!/usr/bin/env python3
"""Deterministic Zipf schedule generator and workload client for the Mini-CDN lab.

Generates finite-Zipf request schedules and replays them in direct-origin
or CDN mode, recording every attempt (including failures and timeouts).

Usage:
    python -m src.workload.scheduler generate --seed 42 --skew 0.8 --output schedules/
    python -m src.workload.client run --schedule schedules/s42-0.8.json --mode cdn \
        --dns-server 10.26.40.53 --origin 10.26.40.10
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
    """Return normalized Zipf probabilities for ranks 1..n."""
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
    """Sample one rank (1-based) from the Zipf CDF using inverse transform."""
    u = rng.random()
    # Binary search for the first CDF value >= u
    lo, hi = 0, len(cdf) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if cdf[mid] < u:
            lo = mid + 1
        else:
            hi = mid
    return lo + 1  # Convert to 1-based rank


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

    # Compute deterministic hash of the schedule content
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
    """Send a DNS A query and return (ip_address, duration_ms) or raise."""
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
    http_start: float = 0.0
    http_end: float = 0.0
    http_duration_ms: float = 0.0
    http_status: int = 0
    cache_status: str = ""
    edge_id: str = ""
    body_bytes: int = 0
    body_sha256: str = ""
    request_id: str = ""
    error: str = ""
    success: bool = False

    def to_dict(self):
        return {k: v for k, v in self.__dict__.items()}


def make_request(destination_ip, path, request_id, port=HTTP_PORT):
    """Make a single HTTP/1.1 GET request and return AttemptRecord fields."""
    result = {
        "http_status": 0, "cache_status": "", "edge_id": "",
        "body_bytes": 0, "body_sha256": "", "error": "", "success": False,
        "http_duration_ms": 0.0,
    }

    start = time.monotonic()
    try:
        conn = http.client.HTTPConnection(
            destination_ip, port, timeout=TOTAL_TIMEOUT
        )
        headers = {
            "Host": "cdn.lab.test",
            "X-Request-ID": request_id,
            "Connection": "keep-alive",
        }
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()

        result["http_status"] = resp.status
        result["body_bytes"] = len(body)
        result["body_sha256"] = hashlib.sha256(body).hexdigest()
        result["cache_status"] = resp.getheader("X-Cache-Status", "")
        result["edge_id"] = resp.getheader("X-Edge-ID", "")
        result["success"] = resp.status == 200

        conn.close()
    except Exception as e:
        result["error"] = str(e)
    finally:
        result["http_duration_ms"] = (time.monotonic() - start) * 1000

    return result


def run_client_schedule(client_name, requests, mode, dns_server, origin_ip,
                        run_id="", port=HTTP_PORT):
    """Execute a client's request schedule sequentially.

    In CDN mode: resolve cdn.lab.test via dns_server, then HTTP to that edge.
    In direct mode: HTTP directly to origin_ip.

    Returns list of AttemptRecord dicts.
    """
    records = []
    cached_dns = None  # (ip, expiry_monotonic)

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
        )

        if mode == "direct":
            record.destination_ip = origin_ip
            record.destination_port = port
        elif mode == "cdn":
            # DNS resolution with TTL-aware caching
            now = time.monotonic()
            if cached_dns and now < cached_dns[1]:
                record.destination_ip = cached_dns[0]
                record.dns_duration_ms = 0.0
                record.dns_ttl = int(cached_dns[1] - now)
            else:
                try:
                    ip, dns_ms, ttl = dns_resolve(dns_server, "cdn.lab.test")
                    record.destination_ip = ip
                    record.dns_duration_ms = dns_ms
                    record.dns_ttl = ttl
                    record.dns_server = dns_server
                    cached_dns = (ip, now + ttl)
                except Exception as e:
                    record.error = f"DNS: {e}"
                    records.append(record.to_dict())
                    continue
            record.destination_port = port

        # HTTP request
        record.http_start = time.monotonic()
        http_result = make_request(
            record.destination_ip, req["path"], request_id, record.destination_port
        )
        record.http_end = time.monotonic()

        record.http_status = http_result["http_status"]
        record.http_duration_ms = http_result["http_duration_ms"]
        record.cache_status = http_result["cache_status"]
        record.edge_id = http_result["edge_id"]
        record.body_bytes = http_result["body_bytes"]
        record.body_sha256 = http_result["body_sha256"]
        record.success = http_result["success"]
        if http_result["error"]:
            record.error = http_result["error"]

        records.append(record.to_dict())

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

    args = parser.parse_args()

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
