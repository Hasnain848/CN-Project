#!/usr/bin/env python3
"""DNS-based request redirector for the Mini-CDN lab.

Authoritative for ``cdn.lab.test``.  Maps client source subnets to preferred
healthy edges, with cyclic fallback.  Returns SERVFAIL when no edge is healthy.

Health state is maintained by a background monitor that probes each edge's
``/healthz`` endpoint every second.

Standard library only.

Usage:
    python -m src.dns_redirector.server --config configs/dns/policy.json
"""

import argparse
import json
import logging
import socket
import struct
import sys
import threading
import time
import urllib.request
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger("dns_redirector")


class EventLog:
    """Optional JSON-lines event sink shared by the server and health monitor.

    Every event carries wall-clock `t` (comparable with workload records and
    other processes) and `mono` (CLOCK_MONOTONIC, also system-wide on Linux).
    Lines are flushed as they are written. Disabled when path is None.
    """

    def __init__(self, path=None):
        self._file = open(path, "a", encoding="utf-8") if path else None
        self._lock = threading.Lock()

    def emit(self, event, **fields):
        if self._file is None:
            return
        line = json.dumps({"t": time.time(), "mono": time.monotonic(), "event": event, **fields})
        with self._lock:
            self._file.write(line + "\n")
            self._file.flush()

    def close(self):
        if self._file is not None:
            self._file.close()
            self._file = None


NO_EVENTS = EventLog()

# ---------------------------------------------------------------------------
# DNS protocol helpers  (minimal, no dnslib dependency for core logic)
# ---------------------------------------------------------------------------

# Standard DNS constants
QTYPE_A = 1
QTYPE_AAAA = 28
QCLASS_IN = 1
RCODE_OK = 0
RCODE_NXDOMAIN = 3
RCODE_SERVFAIL = 2
RCODE_REFUSED = 5
DNS_FLAG_QR = 0x8000
DNS_FLAG_AA = 0x0400
DNS_FLAG_RD = 0x0100
DNS_FLAG_RA = 0x0080


def encode_name(name):
    """Encode a domain name as length-prefixed DNS wire-format labels.

    Strips any trailing dot and appends a zero-length root label (``\\x00``).
    """
    parts = name.rstrip(".").split(".")
    result = b""
    for part in parts:
        encoded = part.encode("ascii")
        result += bytes([len(encoded)]) + encoded
    result += b"\x00"
    return result


def decode_name(data, offset):
    """Decode a DNS name from wire format, handling RFC 1035 compression pointers.

    Returns ``(name, next_offset)``, where ``next_offset`` points immediately
    after the name (or after the first 2-byte compression pointer) in ``data``.
    """
    labels = []
    jumped = False
    return_offset = offset
    # Guard against malformed cyclic compression pointers in untrusted packets.
    max_jumps = 50
    jumps = 0

    while True:
        if offset >= len(data):
            break
        length = data[offset]
        if (length & 0xC0) == 0xC0:
            # Top two bits set (0xC0) indicate a 14-bit compression pointer.
            # Only the first jump advances return_offset past the 2-byte pointer.
            if not jumped:
                return_offset = offset + 2
            pointer = struct.unpack("!H", data[offset:offset + 2])[0] & 0x3FFF
            offset = pointer
            jumped = True
            jumps += 1
            if jumps > max_jumps:
                break
            continue
        if length == 0:
            if not jumped:
                return_offset = offset + 1
            break
        offset += 1
        labels.append(data[offset:offset + length].decode("ascii", errors="replace"))
        offset += length

    return ".".join(labels), return_offset


def parse_query(data):
    """Parse a raw DNS query packet into ``(txn_id, flags, questions)``.

    Returns ``None`` if the packet is shorter than the 12-byte DNS header,
    has the QR response bit set, or has a truncated question entry.
    """
    if len(data) < 12:
        return None
    # Header layout: ID (2B), flags (2B), QDCOUNT (2B), followed by AN/NS/AR counts.
    txn_id, flags, qdcount = struct.unpack("!HHH", data[:6])
    if flags & DNS_FLAG_QR:
        return None  # Not a query
    questions = []
    offset = 12
    for _ in range(qdcount):
        name, offset = decode_name(data, offset)
        if offset + 4 > len(data):
            return None
        qtype, qclass = struct.unpack("!HH", data[offset:offset + 4])
        offset += 4
        questions.append((name, qtype, qclass))
    return txn_id, flags, questions


def build_response(txn_id, flags_in, name, rcode, answers=None, ttl=5):
    """Build an authoritative DNS response packet for an A/IN query.

    Sets QR (response) and AA (authoritative), preserves RD from ``flags_in``,
    and encodes any IPv4 strings in ``answers`` as 4-byte A resource records.
    """
    flags = DNS_FLAG_QR | DNS_FLAG_AA
    if flags_in & DNS_FLAG_RD:
        flags |= DNS_FLAG_RD

    answer_list = answers or []
    # Header: QDCOUNT=1, ANCOUNT=len(answer_list), NSCOUNT=0, ARCOUNT=0.
    header = struct.pack("!HHHHHH", txn_id, flags | (rcode & 0x0F),
                         1, len(answer_list), 0, 0)
    question = encode_name(name) + struct.pack("!HH", QTYPE_A, QCLASS_IN)

    body = b""
    for ip_str in answer_list:
        parts = ip_str.split(".")
        ip_bytes = bytes(int(p) for p in parts)
        body += encode_name(name)
        body += struct.pack("!HHIH", QTYPE_A, QCLASS_IN, ttl, 4)
        body += ip_bytes

    return header + question + body


# ---------------------------------------------------------------------------
# Health monitor
# ---------------------------------------------------------------------------

@dataclass
class EdgeState:
    """Tracks health of one edge cache."""
    name: str
    address: str
    port: int = 80
    healthy: bool = True  # start healthy by default
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    last_check: float = 0.0
    last_transition: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record_success(self, now):
        """Record a passing health probe under ``self.lock``.

        Resets ``consecutive_failures`` to 0.  If the edge was excluded, two
        consecutive successes restore it and return ``"restored"``; otherwise
        returns ``"healthy"``.
        """
        with self.lock:
            self.consecutive_failures = 0
            self.consecutive_successes += 1
            self.last_check = now
            if not self.healthy and self.consecutive_successes >= 2:
                self.healthy = True
                self.last_transition = now
                logger.info("Edge %s RESTORED at %.3f", self.name, now)
                return "restored"
            return "healthy"

    def record_failure(self, now):
        """Record a failing health probe under ``self.lock``.

        Resets ``consecutive_successes`` to 0.  If the edge was healthy, three
        consecutive failures exclude it and return ``"excluded"``; otherwise
        returns ``"failing"``.
        """
        with self.lock:
            self.consecutive_successes = 0
            self.consecutive_failures += 1
            self.last_check = now
            if self.healthy and self.consecutive_failures >= 3:
                self.healthy = False
                self.last_transition = now
                logger.info("Edge %s EXCLUDED at %.3f", self.name, now)
                return "excluded"
            return "failing"


class HealthMonitor:
    """Periodically probes edge /healthz endpoints."""

    def __init__(self, edges, interval=1.0, timeout=0.5, events=NO_EVENTS):
        self.edges = edges  # dict name -> EdgeState
        self.events = events
        self.interval = interval
        self.timeout = timeout
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self):
        """Probe all edges sequentially each interval until stopped."""
        while not self._stop.is_set():
            for edge in self.edges.values():
                self._probe(edge)
            self._stop.wait(self.interval)

    def _probe(self, edge):
        """Issue one HTTP GET /healthz probe and emit probe/health events."""
        now = time.monotonic()
        url = f"http://{edge.address}:{edge.port}/healthz"
        error = ""
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if resp.status == 200:
                    result = edge.record_success(now)
                else:
                    error = f"HTTP {resp.status}"
                    result = edge.record_failure(now)
        except Exception as e:
            error = type(e).__name__
            result = edge.record_failure(now)
        self.events.emit("probe", edge=edge.name, ok=not error, error=error,
                         duration_ms=round((time.monotonic() - now) * 1000, 3),
                         healthy=edge.healthy)
        if result in ("excluded", "restored"):
            self.events.emit("health", edge=edge.name, state=result)
        logger.debug("Probe %s: %s (healthy=%s, fail=%d, ok=%d)",
                     edge.name, result, edge.healthy,
                     edge.consecutive_failures, edge.consecutive_successes)


# ---------------------------------------------------------------------------
# DNS policy engine
# ---------------------------------------------------------------------------

@dataclass
class SubnetMapping:
    """Maps a client subnet to a preferred edge with cyclic fallback order."""
    subnet: str
    prefix_bytes: bytes = field(init=False, repr=False)
    prefix_len: int = field(init=False)
    preferred: str = ""
    fallback_order: list = field(default_factory=list)

    def __post_init__(self):
        parts = self.subnet.split("/")
        addr = socket.inet_aton(parts[0])
        self.prefix_len = int(parts[1])
        mask = (0xFFFFFFFF << (32 - self.prefix_len)) & 0xFFFFFFFF
        addr_int = struct.unpack("!I", addr)[0]
        masked = addr_int & mask
        self.prefix_bytes = struct.pack("!I", masked)

    def matches(self, client_ip):
        """Check if client_ip falls within this subnet."""
        try:
            addr_int = struct.unpack("!I", socket.inet_aton(client_ip))[0]
        except (OSError, struct.error):
            return False
        mask = (0xFFFFFFFF << (32 - self.prefix_len)) & 0xFFFFFFFF
        prefix_int = struct.unpack("!I", self.prefix_bytes)[0]
        return (addr_int & mask) == prefix_int


class Policy:
    """DNS routing policy: subnet → preferred edge with cyclic healthy fallback."""

    def __init__(self, mappings, edges, domain="cdn.lab.test", ttl=5):
        self.mappings = mappings  # list of SubnetMapping
        self.edges = edges  # dict name -> EdgeState
        self.domain = domain.lower().rstrip(".")
        self.ttl = ttl

    def resolve(self, client_ip, qname, qtype, qclass):
        """Select an edge IP for ``(client_ip, qname, qtype, qclass)``.

        Returns ``(rcode, [ip_addresses], log_info)``:
        - ``RCODE_REFUSED`` for non-authoritative domains, unsupported qtypes,
          or unknown client subnets.
        - ``RCODE_OK`` with an empty list for ``AAAA`` queries (IPv4-only lab).
        - ``RCODE_OK`` with the first healthy edge in ``fallback_order``.
        - ``RCODE_SERVFAIL`` when all edges in ``fallback_order`` are unhealthy.
        """
        name = qname.lower().rstrip(".")

        # Only authoritative for our domain
        if name != self.domain:
            return RCODE_REFUSED, [], {"reason": "not_authoritative"}

        # Only answer A queries
        if qtype != QTYPE_A or qclass != QCLASS_IN:
            if qtype == QTYPE_AAAA:
                # Return empty answer for AAAA (no IPv6 in this lab)
                return RCODE_OK, [], {"reason": "no_ipv6"}
            return RCODE_REFUSED, [], {"reason": "unsupported_qtype"}

        # Find matching subnet
        mapping = None
        for m in self.mappings:
            if m.matches(client_ip):
                mapping = m
                break

        if mapping is None:
            return RCODE_REFUSED, [], {"reason": "unknown_subnet", "client": client_ip}

        # Try preferred edge first, then cyclic fallback
        for edge_name in mapping.fallback_order:
            edge = self.edges.get(edge_name)
            if edge and edge.healthy:
                return RCODE_OK, [edge.address], {
                    "selected": edge_name,
                    "preferred": mapping.preferred,
                    "client_subnet": mapping.subnet,
                }

        # All edges unhealthy
        return RCODE_SERVFAIL, [], {
            "reason": "all_unhealthy",
            "preferred": mapping.preferred,
            "client_subnet": mapping.subnet,
        }


# ---------------------------------------------------------------------------
# DNS server (UDP + TCP)
# ---------------------------------------------------------------------------

class DNSServer:
    """Handles DNS queries on UDP and TCP, delegating to Policy."""

    def __init__(self, policy, bind_addr="0.0.0.0", port=53, events=NO_EVENTS):
        self.policy = policy
        self.events = events
        self.bind_addr = bind_addr
        self.port = port
        self._stop = threading.Event()

    def handle_query(self, data, client_addr, proto="udp"):
        """Process a raw DNS query and return response bytes."""
        parsed = parse_query(data)
        if parsed is None:
            logger.warning("Malformed query from %s", client_addr)
            return None

        txn_id, flags, questions = parsed
        if not questions:
            return build_response(txn_id, flags, "", RCODE_REFUSED)

        qname, qtype, qclass = questions[0]
        client_ip = client_addr[0] if isinstance(client_addr, tuple) else client_addr

        rcode, answers, info = self.policy.resolve(client_ip, qname, qtype, qclass)

        logger.info("Query from %s for %s type=%d → rcode=%d answers=%s %s",
                     client_ip, qname, qtype, rcode, answers, info)
        self.events.emit("query", client=client_ip, proto=proto, qname=qname, qtype=qtype,
                         rcode=rcode, answers=answers, selected=info.get("selected"),
                         healthy=sorted(n for n, e in self.policy.edges.items() if e.healthy))

        return build_response(txn_id, flags, qname, rcode,
                              answers=answers, ttl=self.policy.ttl)

    def serve_udp(self):
        """Listen for UDP DNS queries."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.bind_addr, self.port))
        sock.settimeout(1.0)
        logger.info("UDP DNS listening on %s:%d", self.bind_addr, self.port)

        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(4096)
                response = self.handle_query(data, addr)
                if response:
                    sock.sendto(response, addr)
            except socket.timeout:
                continue
            except Exception:
                logger.exception("UDP handler error")
        sock.close()

    def serve_tcp(self):
        """Listen for TCP DNS queries (length-prefixed)."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.bind_addr, self.port))
        sock.listen(8)
        sock.settimeout(1.0)
        logger.info("TCP DNS listening on %s:%d", self.bind_addr, self.port)

        while not self._stop.is_set():
            try:
                conn, addr = sock.accept()
                conn.settimeout(5.0)
                threading.Thread(target=self._handle_tcp_conn,
                                 args=(conn, addr), daemon=True).start()
            except socket.timeout:
                continue
            except Exception:
                logger.exception("TCP accept error")
        sock.close()

    def _handle_tcp_conn(self, conn, addr):
        """Handle one RFC 1035 Section 4.2.2 length-prefixed TCP DNS query."""
        try:
            length_data = conn.recv(2)
            if len(length_data) < 2:
                return
            length = struct.unpack("!H", length_data)[0]
            data = b""
            while len(data) < length:
                chunk = conn.recv(length - len(data))
                if not chunk:
                    return
                data += chunk
            response = self.handle_query(data, addr, proto="tcp")
            if response:
                conn.sendall(struct.pack("!H", len(response)) + response)
        except Exception:
            logger.exception("TCP handler error for %s", addr)
        finally:
            conn.close()

    def start(self):
        """Start UDP and TCP listeners in background threads."""
        self._udp_thread = threading.Thread(target=self.serve_udp, daemon=True)
        self._tcp_thread = threading.Thread(target=self.serve_tcp, daemon=True)
        self._udp_thread.start()
        self._tcp_thread.start()

    def stop(self):
        self._stop.set()
        self._udp_thread.join(timeout=5)
        self._tcp_thread.join(timeout=5)


# ---------------------------------------------------------------------------
# Configuration loader
# ---------------------------------------------------------------------------

def load_policy(config_path):
    """Load DNS policy from a JSON configuration file."""
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))

    edges = {}
    for name, info in config["edges"].items():
        edges[name] = EdgeState(
            name=name,
            address=info["address"],
            port=info.get("port", 80),
            healthy=info.get("initial_healthy", True),
        )

    mappings = []
    for m in config["mappings"]:
        sm = SubnetMapping(subnet=m["subnet"])
        sm.preferred = m["preferred"]
        sm.fallback_order = m["fallback_order"]
        mappings.append(sm)

    policy = Policy(
        mappings=mappings,
        edges=edges,
        domain=config.get("domain", "cdn.lab.test"),
        ttl=config.get("ttl", 5),
    )
    return policy, edges


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True,
                        help="DNS policy JSON file")
    parser.add_argument("--bind", default="0.0.0.0", help="Bind address")
    parser.add_argument("--port", type=int, default=53, help="DNS port")
    parser.add_argument("--events", type=Path,
                        help="Append JSON-lines query/probe/health events here")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    policy, edges = load_policy(args.config)
    events = EventLog(args.events)
    events.emit("start", domain=policy.domain, ttl=policy.ttl,
                healthy=sorted(n for n, e in edges.items() if e.healthy))
    monitor = HealthMonitor(edges, events=events)
    server = DNSServer(policy, bind_addr=args.bind, port=args.port, events=events)

    logger.info("Starting DNS redirector for %s", policy.domain)
    monitor.start()
    server.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Shutting down")
        server.stop()
        monitor.stop()

    return 0


if __name__ == "__main__":
    sys.exit(main())
