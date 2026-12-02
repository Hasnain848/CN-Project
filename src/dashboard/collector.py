#!/usr/bin/env python3
"""Live lab state for the Mini-CDN dashboard. Standard library only.

Reads only what the lab already writes, and never sends traffic into it:

- the DNS redirector's event log (probes, health changes, answers),
- the nginx JSON access logs in the edge and origin log volumes,
- the workload clients' per-attempt records (c1.jsonl ... c3.jsonl),
- /run/minicdn26 (topology and delay profile), fabric link state,
  and the edge cache directories (objects cached).

Three parts:
  LogTailer  follows one growing file and returns complete new lines.
  LabState   holds everything the page shows; apply_* methods update it,
             snapshot() returns a JSON-ready dict. No I/O inside.
  Poller     a background thread that feeds LabState from the files.
"""

import collections
import json
import os
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = Path("/run/minicdn26")
COMPOSE_PROJECT = "minicdn26"
NETNS_PREFIX = "mcdn26"

EDGES = {"e1": "10.26.110.10", "e2": "10.26.120.10", "e3": "10.26.130.10"}
CLIENTS = {"c1": "10.26.10.10", "c2": "10.26.20.10", "c3": "10.26.30.10"}
ORIGIN_IP = "10.26.40.10"
EDGE_BY_IP = {ip: name for name, ip in EDGES.items()}
CLIENT_BY_IP = {ip: name for name, ip in CLIENTS.items()}
FAILS_TO_EXCLUDE = 3  # matches the DNS health monitor

MAX_READ = 4 * 1024 * 1024  # bytes per file per poll, keeps each tick short


# ---------------------------------------------------------------------------
# LogTailer
# ---------------------------------------------------------------------------

class LogTailer:
    """Follow one log file, like `tail -F`, returning complete new lines.

    - A missing file returns no lines; when it appears it is read from the start.
    - A file that is replaced (new inode) or truncated is read again from the
      start, and `restarted` is set so the caller can reset its counters.
      This is what happens to the nginx logs when reset_lab.sh recreates the
      volumes.
    - A half-written last line is kept until its newline arrives.
    """

    def __init__(self, path=None, from_start=True):
        self.path = Path(path) if path else None
        self.from_start = from_start
        self.restarted = False
        self._inode = None
        self._pos = 0
        self._partial = b""
        self._lost = False  # the file existed, then disappeared

    def set_path(self, path):
        """Follow a different file from its start (e.g. a newer run's log)."""
        path = Path(path) if path else None
        if path != self.path:
            self.path = path
            self._inode = None
            self._pos = 0
            self._partial = b""
            self._lost = False
            self.from_start = True

    def read_new_lines(self):
        self.restarted = False
        if self.path is None:
            return []
        try:
            st = os.stat(self.path)
        except OSError:
            if self._inode is not None:  # it existed and is gone: next one is new
                self._inode = None
                self._pos = 0
                self._partial = b""
                self._lost = True
            self.from_start = True
            return []
        if self._inode is None:
            self._inode = st.st_ino
            self._pos = 0 if self.from_start else st.st_size
            self.restarted = self._lost
            self._lost = False
        elif st.st_ino != self._inode or st.st_size < self._pos:
            self._inode = st.st_ino
            self._pos = 0
            self._partial = b""
            self.restarted = True
        if st.st_size == self._pos:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self._pos)
                data = f.read(MAX_READ)
        except OSError:
            return []
        self._pos += len(data)
        pieces = (self._partial + data).split(b"\n")
        self._partial = pieces.pop()
        return [p.decode("utf-8", "replace") for p in pieces if p.strip()]


def parse_json_lines(lines):
    """Decode JSON lines, skipping any that are not valid JSON objects."""
    out = []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def nginx_time(rec, default):
    """Unix time of an nginx log record, from its time_iso8601 field."""
    try:
        return datetime.fromisoformat(rec["time_iso8601"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# LabState
# ---------------------------------------------------------------------------

def _percentile(values, pct):
    ordered = sorted(values)
    if not ordered:
        return None
    rank = max(1, -(-pct * len(ordered) // 100))  # nearest rank, as in scheduler.py
    return ordered[int(rank) - 1]


class LabState:
    """Everything the dashboard shows. Thread-safe; does no I/O."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.topology = {"up": False, "profile": None}
        self.links = {e: None for e in EDGES}  # True = plugged in, False = unplugged
        self.occupancy = {e: None for e in EDGES}
        self.events = collections.deque(maxlen=50)
        self.reset_dns()
        self.reset_traffic()
        self.reset_clients(None)

    # -- resets ------------------------------------------------------------

    def reset_dns(self):
        """Forget health and DNS answers (a new DNS event log is being read)."""
        self.health = {e: {"healthy": None, "failures": 0, "error": "", "t": None} for e in EDGES}
        self.dns = {c: {"edge": None, "rcode": None, "t": None} for c in CLIENTS}
        self.dns_t = None

    def reset_traffic(self):
        """Zero the edge and origin counters (the lab was rebuilt)."""
        self.edges = {e: {"status": collections.Counter(), "requests": 0, "ok": 0,
                          "errors": 0, "last_t": None} for e in EDGES}
        self.origin = {"requests": 0, "bytes": 0, "from_edges": 0, "direct": 0,
                       "not_modified": 0, "last_t": None}
        self.feed = collections.deque(maxlen=40)

    def reset_clients(self, run):
        """Start following a new workload run."""
        self.run = run
        self.clients = {c: {"attempts": 0, "failed": 0,
                            "latency": collections.deque(maxlen=200)} for c in CLIENTS}

    def add_event(self, t, kind, text):
        self.events.appendleft({"t": t, "kind": kind, "text": text})

    # -- DNS redirector events ---------------------------------------------

    def apply_dns_event(self, ev):
        with self.lock:
            self._dns_event(ev)

    def _dns_event(self, ev):
        t = ev.get("t", self.clock())
        kind = ev.get("event")
        if kind == "start":
            healthy = set(ev.get("healthy", []))
            for e, h in self.health.items():
                h.update(healthy=e in healthy, failures=0, error="", t=t)
            self.add_event(t, "info", "DNS redirector started")
        elif kind == "probe" and ev.get("edge") in self.health:
            h = self.health[ev["edge"]]
            if ev.get("ok"):
                h["failures"] = 0
                h["error"] = ""
            else:
                h["failures"] += 1
                h["error"] = ev.get("error", "")
                if h["failures"] == 1:
                    self.add_event(t, "warn", f"{ev['edge'].upper()} health probe failed "
                                              f"({h['error'] or 'error'})")
            h["healthy"] = bool(ev.get("healthy"))
            h["t"] = t
        elif kind == "health" and ev.get("edge") in self.health:
            excluded = ev.get("state") == "excluded"
            self.health[ev["edge"]]["healthy"] = not excluded
            if excluded:
                self.add_event(t, "bad", f"{ev['edge'].upper()} excluded from DNS answers "
                                         f"({FAILS_TO_EXCLUDE} failed probes)")
            else:
                self.add_event(t, "good", f"{ev['edge'].upper()} restored to DNS answers")
        elif kind == "query":
            client = CLIENT_BY_IP.get(ev.get("client"))
            if client is None:
                return
            self.dns_t = t
            d = self.dns[client]
            edge = ev.get("selected")
            rcode = ev.get("rcode")
            if d["t"] is not None and (edge != d["edge"] or rcode != d["rcode"]):
                if rcode == 2:
                    self.add_event(t, "bad", f"{client.upper()} got SERVFAIL: no healthy edge")
                elif edge:
                    self.add_event(t, "info", f"DNS now sends {client.upper()} to {edge.upper()}")
            d.update(edge=edge, rcode=rcode, t=t)

    # -- nginx access logs -------------------------------------------------

    def apply_edge_log(self, edge, rec):
        with self.lock:
            t = nginx_time(rec, self.clock())
            e = self.edges[edge]
            cache = rec.get("upstream_cache_status") or "-"
            status = rec.get("status", 0)
            e["requests"] += 1
            e["status"][cache] += 1
            if status == 200:
                e["ok"] += 1
            elif status >= 400:
                e["errors"] += 1
            e["last_t"] = t
            self.feed.appendleft({
                "t": t, "client": CLIENT_BY_IP.get(rec.get("remote_addr"), rec.get("remote_addr")),
                "server": edge, "uri": rec.get("request_uri", ""), "status": status,
                "cache": cache, "ms": round(float(rec.get("request_time", 0)) * 1000, 1),
            })

    def apply_origin_log(self, rec):
        with self.lock:
            t = nginx_time(rec, self.clock())
            o = self.origin
            o["requests"] += 1
            o["bytes"] += int(rec.get("body_bytes_sent", 0))
            o["last_t"] = t
            if rec.get("status") == 304:
                o["not_modified"] += 1
            addr = rec.get("remote_addr")
            if addr in EDGE_BY_IP:
                o["from_edges"] += 1
            else:
                o["direct"] += 1
                self.feed.appendleft({
                    "t": t, "client": CLIENT_BY_IP.get(addr, addr), "server": "origin",
                    "uri": rec.get("request_uri", ""), "status": rec.get("status", 0),
                    "cache": "-", "ms": round(float(rec.get("request_time", 0)) * 1000, 1),
                })

    # -- workload client records -------------------------------------------

    def apply_client_record(self, rec):
        with self.lock:
            c = self.clients.get(rec.get("client"))
            if c is None:
                return
            c["attempts"] += 1
            if rec.get("success"):
                c["latency"].append(rec.get("http_duration_ms", 0.0))
                return
            c["failed"] += 1
            # Failed attempts never reach an access log, so they are shown from here.
            server = EDGE_BY_IP.get(rec.get("destination_ip"),
                                    "origin" if rec.get("destination_ip") == ORIGIN_IP else "-")
            self.feed.appendleft({
                "t": rec.get("end_unix") or self.clock(), "client": rec["client"], "server": server,
                "uri": rec.get("object_path", ""), "status": rec.get("http_status") or 0,
                "cache": "-", "ms": round(rec.get("http_duration_ms", 0.0), 1),
                "error": (rec.get("error") or "failed").split(":")[0],
            })

    # -- polled facts --------------------------------------------------------

    def set_topology(self, up, profile):
        with self.lock:
            if up != self.topology["up"]:
                self.add_event(self.clock(), "info", "Topology up" if up else "Topology down")
            if up and profile != self.topology["profile"]:
                self.add_event(self.clock(), "info", f"Delay profile: {profile or 'none'}")
            self.topology = {"up": up, "profile": profile}

    def set_links(self, links):
        with self.lock:
            for e, plugged in links.items():
                old = self.links.get(e)
                if old is not None and plugged is not None and plugged != old:
                    self.add_event(self.clock(), "good" if plugged else "bad",
                                   f"{e.upper()} cable {'plugged in' if plugged else 'unplugged'}")
                self.links[e] = plugged

    def set_occupancy(self, occupancy):
        with self.lock:
            self.occupancy.update(occupancy)

    # -- snapshot ------------------------------------------------------------

    def snapshot(self):
        with self.lock:
            edges = {}
            edge_total = 0
            for name, e in self.edges.items():
                hits = e["status"].get("HIT", 0)
                edge_total += e["requests"]
                edges[name] = {
                    "requests": e["requests"],
                    "status": dict(e["status"]),
                    "errors": e["errors"],
                    # Fresh HITs / successful edge responses, as in analyze.py.
                    "hit_ratio": hits / e["ok"] if e["ok"] else None,
                    "last_t": e["last_t"],
                    "objects": self.occupancy.get(name),
                    "link": self.links.get(name),
                    **self.health[name],
                }
            o = dict(self.origin)
            offload = None
            if edge_total:
                offload = max(0.0, 1 - o["from_edges"] / edge_total)
            clients = {}
            for name, c in self.clients.items():
                lat = list(c["latency"])
                clients[name] = {
                    "ip": CLIENTS[name],
                    "dns": dict(self.dns[name]),
                    "attempts": c["attempts"],
                    "failed": c["failed"],
                    "p50_ms": _percentile(lat, 50),
                    "p95_ms": _percentile(lat, 95),
                    "latency": [round(v, 1) for v in lat[-60:]],
                }
            return {
                "now": self.clock(),
                "topology": dict(self.topology),
                "dns_t": self.dns_t,
                "edges": edges,
                "origin": {**o, "offload": offload},
                "clients": clients,
                "run": self.run,
                "feed": list(self.feed),
                "events": list(self.events),
            }


# ---------------------------------------------------------------------------
# Finding the files
# ---------------------------------------------------------------------------

def run_cmd(args, timeout=3):
    """Run a fixed argument list (never a shell); return stdout or None."""
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def volume_dir(name):
    """Host directory of a lab Docker volume, e.g. volume_dir('e1-logs')."""
    out = run_cmd(["docker", "volume", "inspect", "-f", "{{.Mountpoint}}",
                   f"{COMPOSE_PROJECT}_{name}"])
    return Path(out.strip()) if out and out.strip() else None


def newest(paths):
    """The most recently modified existing path, or None."""
    best, best_m = None, -1.0
    for p in paths:
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        if m > best_m:
            best, best_m = p, m
    return best


def find_dns_events(root=ROOT):
    return newest(list(root.glob("results/demo/*/dns-events.jsonl")) +
                  list(root.glob("results/runs/*/dns-events.jsonl")))


def find_client_run(root=ROOT):
    """Directory of the newest workload run that has client records."""
    found = newest(list(root.glob("results/workload/*/c1.jsonl")) +
                   list(root.glob("results/runs/*/c1.jsonl")))
    return found.parent if found else None


def read_links():
    """{edge: True if its fabric port is administratively up, False if down, None if unknown}."""
    links = {}
    for edge in EDGES:
        out = run_cmd(["ip", "-n", f"{NETNS_PREFIX}-fabric",
                       "-j", "link", "show", f"p{edge}"])
        try:
            links[edge] = "UP" in json.loads(out)[0].get("flags", []) if out else None
        except (ValueError, IndexError, AttributeError):
            links[edge] = None
    return links


def read_topology(runtime=RUNTIME):
    try:
        up = bool(json.loads((runtime / "state.json").read_text()).get("ready"))
    except (OSError, ValueError, AttributeError):
        return False, None
    try:
        profile = json.loads((runtime / "shaping.json").read_text()).get("profile")
    except (OSError, ValueError, AttributeError):
        profile = None
    return up, profile


def count_files(path):
    """Number of cached objects in an edge cache directory."""
    if path is None:
        return None
    files = 0
    for _, _, names in os.walk(path):
        files += len(names)
    return files


# ---------------------------------------------------------------------------
# Poller
# ---------------------------------------------------------------------------

class Poller:
    """Background thread that feeds LabState from the lab's files.

    Every 0.25 s: new log lines. Every 1 s: topology and links.
    Every 2 s: cache occupancy, and look again for newer files.
    """

    TICK = 0.25
    RESET_DEBOUNCE = 10.0  # one lab rebuild recreates all four logs within seconds

    def __init__(self, state, dns_events=None, from_start=True, root=ROOT):
        self.state = state
        self.root = root
        self.fixed_dns = Path(dns_events) if dns_events else None
        self.dns = LogTailer(None, from_start=True)  # health needs the whole history
        self.edge_logs = {e: LogTailer(None, from_start) for e in EDGES}
        self.origin_log = LogTailer(None, from_start)
        self.client_logs = {c: LogTailer(None, from_start=True) for c in CLIENTS}
        self.client_run = None
        self.cache_dirs = {e: None for e in EDGES}
        self._last_reset = 0.0
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name="dashboard-poller", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self):
        tick = 0
        while not self._stop.is_set():
            try:
                if tick % 8 == 0:
                    self.discover()
                    self.state.set_occupancy({e: count_files(d) for e, d in self.cache_dirs.items()})
                if tick % 4 == 0:
                    self.state.set_topology(*read_topology())
                    self.state.set_links(read_links())
                self.tail_all()
            except Exception as exc:  # keep the dashboard alive; show what broke
                self.state.add_event(time.time(), "warn", f"dashboard poller: {exc!r}")
            tick += 1
            self._stop.wait(self.TICK)

    def discover(self):
        """Find (or re-find) every file. Cheap; runs every 2 s."""
        dns = self.fixed_dns or find_dns_events(self.root)
        if dns != self.dns.path:
            self.dns.set_path(dns)
            with self.state.lock:
                self.state.reset_dns()
        for e in EDGES:
            if self.edge_logs[e].path is None or not self.edge_logs[e].path.exists():
                d = volume_dir(f"{e}-logs")
                self.edge_logs[e].path = d / "edge-access.json" if d else None
            if self.cache_dirs[e] is None or not self.cache_dirs[e].exists():
                self.cache_dirs[e] = volume_dir(f"{e}-cache")
        if self.origin_log.path is None or not self.origin_log.path.exists():
            d = volume_dir("origin-logs")
            self.origin_log.path = d / "origin-access.json" if d else None
        run = find_client_run(self.root)
        if run != self.client_run:
            self.client_run = run
            for c, tailer in self.client_logs.items():
                tailer.set_path(run / f"{c}.jsonl")
            with self.state.lock:
                self.state.reset_clients(run.name)
                self.state.add_event(time.time(), "info", f"Following workload run {run.name}")

    def tail_all(self):
        for ev in parse_json_lines(self.dns.read_new_lines()):
            self.state.apply_dns_event(ev)
        restarted = False
        edge_lines = {}
        for e, tailer in self.edge_logs.items():
            edge_lines[e] = tailer.read_new_lines()
            restarted |= tailer.restarted
        origin_lines = self.origin_log.read_new_lines()
        restarted |= self.origin_log.restarted
        if restarted and time.monotonic() - self._last_reset > self.RESET_DEBOUNCE:
            self._last_reset = time.monotonic()
            with self.state.lock:
                self.state.reset_traffic()
                self.state.add_event(time.time(), "info", "Lab rebuilt: counters reset")
        for e, lines in edge_lines.items():
            for rec in parse_json_lines(lines):
                self.state.apply_edge_log(e, rec)
        for rec in parse_json_lines(origin_lines):
            self.state.apply_origin_log(rec)
        for tailer in self.client_logs.values():
            for rec in parse_json_lines(tailer.read_new_lines()):
                self.state.apply_client_record(rec)
