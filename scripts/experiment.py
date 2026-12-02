#!/usr/bin/env python3
"""Mini-CDN 26 experiment runner (Phase 5). Standard library only; run with sudo.

One run = reset the lab cold, apply a delay profile, start DNS with an event
log, verify shaping by ping, replay a schedule from C1-C3 in parallel,
optionally unplug E1 after the Nth global completion, then collect every log
and check the artifacts. Each run gets results/runs/<run-id>/.

    sudo python3 scripts/experiment.py run --mode cdn --skew 0.8 --seed 42 --capacity 20 --profile N1
    sudo python3 scripts/experiment.py run --mode fail --skew 0.8 --seed 42 --capacity 20 --profile N1
    sudo python3 scripts/experiment.py run --mode direct --skew 0.8 --seed 42 --profile N1 --limit 300
    python3 scripts/experiment.py matrix --list      # the 117 runs in execution order
    sudo python3 scripts/experiment.py matrix        # run every matrix run that has no valid result yet
    python3 scripts/experiment.py check results/runs/<run-id>   # recompute summary/validation

Modes: direct (clients -> origin), cdn (DNS -> edges), fail (cdn + E1 unplugged
at the 5,000th global completion, replugged after the replay ends).
"""

import argparse
import json
import os
from pathlib import Path
import platform
import random
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
import hashlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.workload import scheduler  # noqa: E402

RUNS = ROOT / "results" / "runs"
CAPTURES = ROOT / "captures"
PROFILES = json.loads((ROOT / "configs" / "delay_profiles.json").read_text(encoding="utf-8"))
MANIFEST = ROOT / "data" / "catalogue-manifest.json"
DNS_IP = "10.26.40.53"
ORIGIN_IP = "10.26.40.10"
EDGES = {"e1": "10.26.110.10", "e2": "10.26.120.10", "e3": "10.26.130.10"}
CLIENT_EDGE = {"c1": "e1", "c2": "e2", "c3": "e3"}
CLIENT_IP = {"c1": "10.26.10.10", "c2": "10.26.20.10", "c3": "10.26.30.10"}
CAPACITIES = (5, 20, 50)
SEEDS = (42, 137, 2026)  # one seed per repetition
SKEWS = (0.6, 0.8, 1.0)
DELAYS = ("N1", "N2", "N3")
FAIL_AT = 5000
COMPOSE_PROJECT = "minicdn26"


class RunError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Run specification
# ---------------------------------------------------------------------------

def run_id(mode, skew, seed, capacity, profile, limit=None):
    """Build the canonical run identifier, e.g. ``cdn-z0.8-s42-c20-N1``."""
    cap = "" if mode == "direct" else f"-c{capacity}"
    suffix = f"-L{limit}" if limit else ""
    return f"{mode}-z{skew}-s{seed}{cap}-{profile}{suffix}"


def spec(mode, skew, seed, capacity, profile, limit=None, fail_at=None):
    """Validate run parameters and return a run specification dictionary.

    In ``fail`` mode, ``fail_at`` defaults to ``FAIL_AT`` (5,000 completions)
    for full runs or half of total expected attempts when ``limit`` is set.
    """
    if mode not in ("direct", "cdn", "fail"):
        raise RunError(f"unknown mode {mode!r}")
    if mode != "direct" and capacity not in CAPACITIES:
        raise RunError(f"{mode} mode needs --capacity from {CAPACITIES}")
    if profile != "none" and profile not in PROFILES["profiles"]:
        raise RunError(f"unknown profile {profile!r}")
    schedule = ROOT / "data" / "schedules" / f"s{seed}-{skew}.json"
    expected = {c: min(n, limit) if limit else n for c, n in scheduler.CLIENT_ALLOCATIONS.items()}
    if mode == "fail" and fail_at is None:
        fail_at = FAIL_AT if not limit else sum(expected.values()) // 2
    return {
        "run_id": run_id(mode, skew, seed, capacity, profile, limit),
        "mode": mode, "skew": skew, "seed": seed,
        "capacity_pct": None if mode == "direct" else capacity,
        "profile": profile, "limit": limit,
        "fail_at": fail_at if mode == "fail" else None,
        "schedule": str(schedule.relative_to(ROOT)),
        "expected_attempts": expected,
    }


def matrix():
    """Return the 117-run matrix in a fixed seeded shuffle order.

    Per (seed, profile): 3 direct runs + 9 CDN runs (3 skews x 3 capacities)
    + 1 failure run (skew 0.8, capacity 20) = 13 runs, across 3 seeds x 3
    profiles = 117 runs total.  Shuffled with seed 26 to spread host-load bias.
    """
    runs = []
    for seed in SEEDS:
        for profile in DELAYS:
            for skew in SKEWS:
                runs.append(spec("direct", skew, seed, None, profile))
                for cap in CAPACITIES:
                    runs.append(spec("cdn", skew, seed, cap, profile))
            runs.append(spec("fail", 0.8, seed, 20, profile))
    random.Random(26).shuffle(runs)
    return runs


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def sh(args, *, check=True, timeout=120, env=None):
    result = subprocess.run(args, cwd=ROOT, text=True, capture_output=True, timeout=timeout, env=env)
    if check and result.returncode:
        raise RunError(f"command failed ({result.returncode}): {shlex.join(args)}\n{result.stderr.strip()}")
    return result


def netns(name, *args):
    return ["ip", "netns", "exec", f"mcdn26-{name}", *args]


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_jsonl(path):
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def dig(client, timeout=2):
    out = sh(netns(client, "dig", f"@{DNS_IP}", "cdn.lab.test", "A", "+short",
                   f"+time={timeout}", "+tries=1"), check=False).stdout.split()
    return out[0] if out else ""


def volume_dir(edge):
    return Path(sh(["docker", "volume", "inspect", "-f", "{{.Mountpoint}}",
                    f"{COMPOSE_PROJECT}_{edge}-cache"]).stdout.strip())


def occupancy(path):
    """Files and bytes in one edge cache directory (st_size and allocated blocks)."""
    files = size = blocks = 0
    for dirpath, _, names in os.walk(path):
        for name in names:
            try:
                st = os.stat(os.path.join(dirpath, name))
            except FileNotFoundError:
                continue  # evicted while walking
            files += 1
            size += st.st_size
            blocks += st.st_blocks * 512
    return {"files": files, "bytes": size, "disk_bytes": blocks}


# ---------------------------------------------------------------------------
# Lab lifecycle steps
# ---------------------------------------------------------------------------

def stop_dns():
    sh(["pkill", "-f", "src.dns_redirector.server"], check=False)
    for _ in range(50):
        if sh(["pgrep", "-f", "src.dns_redirector.server"], check=False).returncode:
            return
        time.sleep(0.1)
    raise RunError("DNS redirector did not stop")


def reset_lab(capacity):
    """Cold lab: new containers and empty volumes with the requested cache budget."""
    env = {**os.environ, "EDGE_CACHE": str(capacity)}
    stop_dns()
    sh([sys.executable, "scripts/lab.py", "down"])
    sh(["docker", "compose", "down", "-v"], env=env, timeout=180)
    sh(["docker", "compose", "up", "-d"], env=env, timeout=180)
    sh([sys.executable, "scripts/lab.py", "up"], timeout=180)


def start_dns(out):
    log = open(out / "dns-server.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        netns("dns", sys.executable, "-m", "src.dns_redirector.server",
              "--config", "configs/dns/policy.json", "--port", "53",
              "--events", str(out / "dns-events.jsonl")),
        cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        start_new_session=True)
    log.close()
    return proc


def wait_ready(out, timeout=20):
    """Every client gets its own edge from DNS, and each edge passed 2 health probes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events = read_jsonl(out / "dns-events.jsonl")
        probes = {e: sum(1 for ev in events if ev["event"] == "probe" and ev["edge"] == e and ev["ok"])
                  for e in EDGES}
        answers = {c: dig(c, timeout=1) for c in CLIENT_EDGE}
        if all(n >= 2 for n in probes.values()) and \
                all(answers[c] == EDGES[e] for c, e in CLIENT_EDGE.items()):
            return {"probes_ok": probes, "answers": answers}
        time.sleep(0.5)
    raise RunError(f"lab not ready after {timeout}s: probes={probes} answers={answers}")


def edge_cache_config():
    lines = {}
    for edge in EDGES:
        text = sh(["docker", "compose", "exec", "-T", edge, "nginx", "-T"]).stdout
        match = re.search(r"^\s*proxy_cache_path\s[^;]*;", text, re.M)
        lines[edge] = " ".join(match.group(0).split()) if match else None
    return lines


def snapshot(out, spec_):
    """Metadata, routes and shaping before replay."""
    schedule = ROOT / spec_["schedule"]
    doc = json.loads(schedule.read_text(encoding="utf-8"))
    git = sh(["git", "-c", f"safe.directory={ROOT}", "rev-parse", "HEAD"], check=False).stdout.strip()
    dirty = sh(["git", "-c", f"safe.directory={ROOT}", "status", "--porcelain"], check=False).stdout.strip()
    images = sh(["docker", "compose", "images", "--format", "json"], check=False).stdout
    try:
        images = json.loads(images)
    except json.JSONDecodeError:
        images = images.strip()
    meta = {
        **spec_,
        "started_utc": now_iso(),
        "git_revision": git or None,
        "git_dirty": bool(dirty),
        "schedule_hash": doc["schedule_hash"],
        "schedule_file_sha256": sha256_file(schedule),
        "manifest_sha256": sha256_file(MANIFEST),
        "timeouts_s": {"connect": scheduler.CONNECT_TIMEOUT, "total": scheduler.TOTAL_TIMEOUT},
        "delays_ms": PROFILES["profiles"].get(spec_["profile"]),
        "edge_cache_config": edge_cache_config(),
        "host": {"kernel": platform.release(), "python": platform.python_version(),
                 "loadavg": Path("/proc/loadavg").read_text().split()[:3],
                 "cpus": os.cpu_count(),
                 "docker": sh(["docker", "version", "--format", "{{.Server.Version}}"],
                              check=False).stdout.strip()},
        "images": images,
    }
    parts = []
    for name in ("r1", "r2"):
        for cmd in (["ip", "-br", "addr"], ["ip", "route"]):
            r = sh(netns(name, *cmd), check=False)
            parts.append(f"$ {name}: {' '.join(cmd)}\n{r.stdout}")
    (out / "routes.txt").write_text("\n".join(parts), encoding="utf-8")
    (out / "shaping-before.txt").write_text(
        sh([sys.executable, "scripts/lab.py", "shape", "show"], check=False).stdout, encoding="utf-8")
    return meta


def ping_median(client, target, count=6):
    r = sh(netns(client, "ping", "-n", "-c", str(count), "-i", "0.2", "-W", "1", target), check=False)
    times = [float(t) for t in re.findall(r"time=([\d.]+) ms", r.stdout)]
    if len(times) > 1:
        times = times[1:]  # the first may include ARP resolution
    return (statistics.median(times) if times else None), times


def check_rtts(profile):
    """Ping from C1: each service must show 2 x its one-way delay; DNS must be unshaped."""
    delays = PROFILES["profiles"].get(profile, {})
    targets = {**EDGES, "origin": ORIGIN_IP, "dns": DNS_IP}
    results = {}
    for name, ip in targets.items():
        expected = 2 * delays.get(name, 0)
        median, samples = ping_median("c1", ip)
        ok = median is not None and expected - 0.2 <= median <= expected + max(1.5, 0.05 * expected)
        results[name] = {"target": ip, "expected_added_rtt_ms": expected,
                         "median_rtt_ms": median, "samples_ms": samples, "ok": ok}
    return results


class Capture:
    """tcpdump on R1's transit link (client side) and R2's s40 link (origin/DNS side)."""

    POINTS = (("r1", "t0"), ("r2", "s40"))

    def __init__(self, directory, snaplen):
        self.directory = directory
        self.snaplen = snaplen
        self.procs = []

    def start(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        for router, dev in self.POINTS:
            path = self.directory / f"{router}-{dev}.pcap"
            # -Z root: Fedora's tcpdump otherwise drops to the tcpdump user, which
            # cannot write into the root-owned captures directory.
            proc = subprocess.Popen(netns(router, "tcpdump", "-i", dev, "-n", "-Z", "root",
                                          "-s", str(self.snaplen), "-w", str(path)),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            self.procs.append((proc, path))
            seen = []
            for line in proc.stderr:  # "listening on ..." once the capture is live
                seen.append(line.strip())
                if "listening on" in line:
                    break
            else:
                raise RunError(f"tcpdump on {router}/{dev} did not start: {' | '.join(seen)}")

    def stop(self):
        files = []
        for proc, path in self.procs:
            proc.send_signal(signal.SIGINT)
            stats = proc.communicate(timeout=30)[1]
            pcapng = path.with_suffix(".pcapng")
            if shutil.which("editcap") and sh(["editcap", "-F", "pcapng", str(path), str(pcapng)],
                                               check=False).returncode == 0:
                path.unlink()
                path = pcapng
            files.append({"file": str(path.relative_to(ROOT)), "tcpdump": stats.strip()})
        return files


class Sampler(threading.Thread):
    """Edge cache occupancy every `interval` seconds while the replay runs."""

    def __init__(self, out, interval=2.0):
        super().__init__(daemon=True)
        self.dirs = {e: volume_dir(e) for e in EDGES}
        self.file = open(out / "occupancy.jsonl", "w", encoding="utf-8")
        self.interval = interval
        self.stopped = threading.Event()

    def sample(self, label="during"):
        row = {"t": time.time(), "label": label, **{e: occupancy(d) for e, d in self.dirs.items()}}
        self.file.write(json.dumps(row) + "\n")
        self.file.flush()
        return row

    def run(self):
        while not self.stopped.wait(self.interval):
            self.sample()

    def stop(self):
        self.stopped.set()
        self.join()


class FailureInjector(threading.Thread):
    """Unplug E1 once the three clients' record files hold `threshold` completions."""

    def __init__(self, paths, threshold):
        super().__init__(daemon=True)
        self.paths = paths
        self.threshold = threshold
        self.stopped = threading.Event()
        self.trigger = None
        self.offsets = {p: 0 for p in paths}
        self.lines = {p: 0 for p in paths}

    def count(self):
        """Completed records so far; reads only bytes appended since the last call."""
        for path in self.paths:
            try:
                with open(path, "rb") as f:
                    f.seek(self.offsets[path])
                    chunk = f.read()
            except FileNotFoundError:
                continue
            self.offsets[path] += len(chunk)
            self.lines[path] += chunk.count(b"\n")
        return sum(self.lines.values())

    def run(self):
        while not self.stopped.is_set():
            seen = self.count()
            if seen >= self.threshold:
                detected = time.time()
                command = netns("fabric", "ip", "link", "set", "pe1", "down")
                result = sh(command, check=False)
                self.trigger = {
                    "threshold": self.threshold, "observed_completions": seen,
                    "detected_unix": detected, "unplugged_unix": time.time(),
                    "command": shlex.join(command), "returncode": result.returncode,
                    "stderr": result.stderr.strip(),
                }
                return
            self.stopped.wait(0.002)


def restore_e1(out, timeout=30):
    """Replug E1 and time how long DNS takes to restore it."""
    replugged = time.time()
    sh(netns("fabric", "ip", "link", "set", "pe1", "up"))
    deadline = time.monotonic() + timeout
    restored = None
    while time.monotonic() < deadline and restored is None:
        for ev in read_jsonl(out / "dns-events.jsonl"):
            if ev["event"] == "health" and ev["edge"] == "e1" and ev["state"] == "restored" \
                    and ev["t"] >= replugged:
                restored = ev["t"]
                break
        else:
            time.sleep(0.2)
    answer = dig("c1")
    return {"replugged_unix": replugged, "restored_unix": restored,
            "restore_ms": round((restored - replugged) * 1000, 1) if restored else None,
            "c1_answer_after_restore": answer}


def collect_logs(out):
    for service, path in [("origin", "/var/log/nginx/origin-access.json"),
                          *[(e, "/var/log/nginx/edge-access.json") for e in EDGES]]:
        r = sh(["docker", "compose", "exec", "-T", service, "cat", path], check=False)
        (out / f"{service}-access.jsonl").write_text(r.stdout, encoding="utf-8")
    for e in EDGES:
        r = sh(["docker", "compose", "exec", "-T", e, "cat", "/var/log/nginx/edge-error.log"], check=False)
        (out / f"{e}-error.log").write_text(r.stdout, encoding="utf-8")


# ---------------------------------------------------------------------------
# Analysis of one run directory
# ---------------------------------------------------------------------------

def origin_stats(out, rid):
    rows = [r for r in read_jsonl(out / "origin-access.jsonl")
            if r.get("http_x_request_id", "").startswith(rid + "-")]
    statuses = {}
    for r in rows:
        statuses[str(r["status"])] = statuses.get(str(r["status"]), 0) + 1
    return {"requests": len(rows), "body_bytes": sum(r["body_bytes_sent"] for r in rows),
            "statuses": statuses,
            "conditional": sum(1 for r in rows if r.get("http_if_none_match"))}


def failure_timeline(out, records):
    """Compute E1 failover timing metrics relative to ``unplugged_unix``.

    Correlates ``failure-trigger.json``, ``dns-events.jsonl`` (probes, health
    exclusion, C1 queries), and client attempt records to report millisecond
    offsets for first failed probe, DNS exclusion, first fallback DNS answer,
    and first C1 fallback HTTP success.
    """
    trigger = json.loads((out / "failure-trigger.json").read_text()) \
        if (out / "failure-trigger.json").exists() else None
    if not trigger or trigger.get("returncode"):
        return {"error": "no successful E1 unplug recorded", "trigger": trigger}
    t0 = trigger["unplugged_unix"]
    events = read_jsonl(out / "dns-events.jsonl")

    def first(items, key):
        return min((key(i) for i in items), default=None)

    excluded = first([e for e in events if e["event"] == "health" and e["edge"] == "e1"
                      and e["state"] == "excluded" and e["t"] >= t0], lambda e: e["t"])
    first_failed_probe = first([e for e in events if e["event"] == "probe" and e["edge"] == "e1"
                                and not e["ok"] and e["t"] >= t0], lambda e: e["t"])
    c1_queries = [e for e in events if e["event"] == "query" and e["client"] == CLIENT_IP["c1"]
                  and e["t"] >= t0]
    fallback_dns = first([e for e in c1_queries if e["rcode"] == 0 and e["answers"]
                          and EDGES["e1"] not in e["answers"]], lambda e: e["t"])
    e1_answers = [e for e in events if e["event"] == "query" and e["t"] >= t0
                  and EDGES["e1"] in e.get("answers", [])]
    c1 = [r for r in records if r["client"] == "c1"]
    after = [r for r in c1 if r["end_unix"] >= t0]
    fallback_ok = first([r for r in after if r["success"] and r["destination_ip"] != EDGES["e1"]],
                        lambda r: r["end_unix"])
    errors = {}
    for r in after:
        if not r["success"]:
            kind = r["error"].split(":")[0] or f"HTTP {r['http_status']}"
            errors[kind] = errors.get(kind, 0) + 1

    def rel(t):
        return round((t - t0) * 1000, 1) if t is not None else None

    return {
        "trigger": trigger,
        "e1_stop_unix": t0,
        "first_failed_probe_ms": rel(first_failed_probe),
        "exclusion_ms": rel(excluded),
        "first_fallback_dns_answer_ms": rel(fallback_dns),
        "first_c1_fallback_success_ms": rel(fallback_ok),
        "e1_answers_after_stop": len(e1_answers),
        "e1_answers_after_stop_before_exclusion": sum(1 for e in e1_answers
                                                      if excluded is None or e["t"] < excluded),
        "c1_attempts_after_stop": len(after),
        "c1_failures_after_stop": sum(1 for r in after if not r["success"]),
        "c1_failure_kinds_after_stop": errors,
        "c1_last_e1_success_unix": max((r["end_unix"] for r in c1 if r["success"]
                                        and r["destination_ip"] == EDGES["e1"]), default=None),
    }


def analyse(out):
    """Recompute summary.json and validation.json from the raw artifacts in `out`.

    Hard failures (record counts, duplicate request IDs, non-zero client exit
    codes, failed RTT checks, hash mismatches, missing fail-mode events, or
    missing/empty artifacts) populate ``reasons`` and mark ``valid=False``.
    Non-fatal discrepancies (healthy-run errors or origin/edge count mismatch)
    are recorded in ``warnings``.
    """
    meta = json.loads((out / "metadata.json").read_text())
    rid, mode = meta["run_id"], meta["mode"]
    reasons, warnings = [], []
    paths = [out / f"{c}.jsonl" for c in CLIENT_EDGE]
    records = scheduler.read_records([p for p in paths if p.exists()])
    by_client = {}
    for r in records:
        by_client.setdefault(r["client"], []).append(r)

    for client, expected in meta["expected_attempts"].items():
        got = len(by_client.get(client, []))
        if got != expected:
            reasons.append(f"{client}: {got} attempt records, expected {expected}")
    ids = [r["request_id"] for r in records]
    if len(ids) != len(set(ids)):
        reasons.append("duplicate request IDs")
    for client, code in meta.get("client_exit_codes", {}).items():
        if code != 0:
            reasons.append(f"{client} exited with {code}")
    if not all(meta.get("rtt", {}).get(k, {}).get("ok") for k in ("e1", "e2", "e3", "origin", "dns")):
        reasons.append("RTT check failed before replay")

    total = scheduler.summarize(records)
    if total["hash_mismatches"]:
        reasons.append(f"{total['hash_mismatches']} body hash mismatches")
    origin = origin_stats(out, rid)
    if mode in ("direct", "cdn") and total["failed"]:
        warnings.append(f"{total['failed']} failed attempts in a healthy run: {total['errors']}")
    if mode == "direct":
        reached = sum(1 for r in records if r["http_status"])
        if origin["requests"] != reached:
            warnings.append(f"origin logged {origin['requests']} requests, clients got {reached} responses")
    else:
        not_hit = sum(n for s, n in total["cache_status"].items() if s != "HIT")
        if origin["requests"] != not_hit:
            warnings.append(f"origin logged {origin['requests']} requests, edges reported "
                            f"{not_hit} non-HIT responses")

    report = {"run_id": rid, "mode": mode, "total": total, "origin": origin,
              "clients": {c: scheduler.summarize(rs) for c, rs in sorted(by_client.items())}}
    edge_logs = {e: read_jsonl(out / f"{e}-access.jsonl") for e in EDGES}
    report["edge_requests"] = {e: sum(1 for r in rows if r.get("http_x_request_id", "").startswith(rid + "-"))
                               for e, rows in edge_logs.items()}
    occ = read_jsonl(out / "occupancy.jsonl")
    if occ:
        report["occupancy"] = {
            e: {"mean_files_during": round(statistics.mean(
                    [row[e]["files"] for row in occ if row["label"] == "during"] or [0]), 1),
                "max_files": max(row[e]["files"] for row in occ),
                "max_disk_bytes": max(row[e]["disk_bytes"] for row in occ),
                "end_files": next((row[e]["files"] for row in occ if row["label"] == "end"), None),
                "settled_files": next((row[e]["files"] for row in occ if row["label"] == "settled"), None)}
            for e in EDGES}
    if mode == "fail":
        report["failure"] = failure_timeline(out, records)
        if "error" in report["failure"]:
            reasons.append(report["failure"]["error"])
        elif report["failure"]["exclusion_ms"] is None:
            reasons.append("E1 exclusion never logged after the unplug")
        restore = meta.get("restore", {})
        report["restore"] = restore
        if not restore.get("restored_unix"):
            reasons.append("E1 was not restored after replug")
    needed = ["dns-events.jsonl", "origin-access.jsonl"] if mode != "direct" else ["origin-access.jsonl"]
    for name in needed:
        if not (out / name).exists() or not (out / name).stat().st_size:
            reasons.append(f"missing or empty artifact {name}")

    write_json(out / "summary.json", report)
    validation = {"run_id": rid, "valid": not reasons, "reasons": reasons, "warnings": warnings,
                  "checked_utc": now_iso()}
    write_json(out / "validation.json", validation)
    return report, validation


# ---------------------------------------------------------------------------
# One run
# ---------------------------------------------------------------------------

def execute(spec_, *, capture=False, snaplen=512, replace=False):
    rid = spec_["run_id"]
    out = RUNS / rid
    if out.exists():
        if not replace:
            raise RunError(f"{out} exists; pass --replace to move it to results/runs/_superseded/")
        dest = RUNS / "_superseded" / f"{rid}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        out.rename(dest)
        cap_dir = CAPTURES / rid
        if cap_dir.exists():
            cap_dir.rename(CAPTURES / f"{rid}-superseded-{dest.name[-16:]}")
    out.mkdir(parents=True)
    if not (ROOT / spec_["schedule"]).exists():
        raise RunError(f"missing schedule {spec_['schedule']}; generate it first")
    step = lambda text: print(f"[{rid}] {text}", flush=True)  # noqa: E731
    dns = None
    procs = {}
    cap = None
    meta = dict(spec_)
    try:
        step(f"reset lab (cache {spec_['capacity_pct'] or 50}%)")
        reset_lab(spec_["capacity_pct"] or 50)
        step(f"shape {spec_['profile']}")
        sh([sys.executable, "scripts/lab.py", "shape", spec_["profile"]])
        step("start DNS and wait for health")
        dns = start_dns(out)
        meta["ready"] = wait_ready(out)
        meta.update(snapshot(out, spec_))
        step("check RTTs")
        meta["rtt"] = check_rtts(spec_["profile"])
        write_json(out / "metadata.json", meta)
        bad = [k for k, v in meta["rtt"].items() if not v["ok"]]
        if bad:
            raise RunError(f"RTT check failed for {bad}: " +
                           ", ".join(f"{k}={meta['rtt'][k]['median_rtt_ms']}ms" for k in bad))

        cap = Capture(CAPTURES / rid, snaplen) if capture else None
        if cap:
            cap.start()
        sampler = Sampler(out) if spec_["mode"] != "direct" else None
        if sampler:
            sampler.sample("start")
            sampler.start()
        paths = [out / f"{c}.jsonl" for c in CLIENT_EDGE]
        injector = FailureInjector(paths, spec_["fail_at"]) if spec_["mode"] == "fail" else None
        if injector:
            injector.start()

        step("replay " + spec_["schedule"])
        meta["replay_start_utc"] = now_iso()
        for c in CLIENT_EDGE:
            cmd = netns(c, sys.executable, "-m", "src.workload.scheduler", "run",
                        "--schedule", spec_["schedule"], "--client", c,
                        "--mode", "direct" if spec_["mode"] == "direct" else "cdn",
                        "--run-id", rid, "--output", str(out / f"{c}.jsonl"))
            if spec_["limit"]:
                cmd += ["--limit", str(spec_["limit"])]
            procs[c] = subprocess.Popen(cmd, cwd=ROOT, stdout=open(out / f"{c}.summary.json", "w"),
                                        stderr=open(out / f"{c}.log", "w"))
        meta["client_exit_codes"] = {c: p.wait() for c, p in procs.items()}
        meta["replay_end_utc"] = now_iso()

        if injector:
            injector.stopped.set()
            injector.join()
            if injector.trigger:
                write_json(out / "failure-trigger.json", injector.trigger)
                step("replug E1 and wait for restoration")
                meta["restore"] = restore_e1(out)
            else:
                step("WARNING: failure threshold never reached")
        if sampler:
            sampler.stop()
            sampler.sample("end")
            time.sleep(11)  # one full cache-manager period (<=10 s) to see eviction catch up
            sampler.sample("settled")
        if cap:
            meta["captures"] = cap.stop()
        (out / "shaping-after.txt").write_text(
            sh([sys.executable, "scripts/lab.py", "shape", "show"], check=False).stdout, encoding="utf-8")
        collect_logs(out)
        meta["finished_utc"] = now_iso()
    except BaseException as error:
        meta["aborted"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        if cap and cap.procs and "captures" not in meta:
            for proc, _ in cap.procs:
                proc.kill()
        for p in procs.values():
            if p.poll() is None:
                p.kill()
        if dns is not None:
            dns.terminate()
            try:
                dns.wait(timeout=10)
            except subprocess.TimeoutExpired:
                dns.kill()
        sh(netns("fabric", "ip", "link", "set", "pe1", "up"), check=False)
        write_json(out / "metadata.json", meta)
        if meta.get("aborted"):
            write_json(out / "validation.json", {"run_id": rid, "valid": False,
                                                 "reasons": [meta["aborted"]], "warnings": [],
                                                 "checked_utc": now_iso()})
        give_back(out, CAPTURES / rid)

    report, validation = analyse(out)
    give_back(out)
    t = report["total"]
    step(f"{'VALID' if validation['valid'] else 'INVALID'}: {t['succeeded']}/{t['attempts']} ok, "
         f"hit ratio {t['hit_ratio']}, origin requests {report['origin']['requests']}, "
         f"p50 {t['p50_ms']} ms, p95 {t['p95_ms']} ms")
    for reason in validation["reasons"]:
        step(f"  reason: {reason}")
    for warning in validation["warnings"]:
        step(f"  warning: {warning}")
    if spec_["mode"] == "fail":
        f = report["failure"]
        step(f"  E1 unplugged at completion {f.get('trigger', {}).get('observed_completions')}; "
             f"excluded +{f.get('exclusion_ms')} ms, C1 fallback DNS +{f.get('first_fallback_dns_answer_ms')} ms, "
             f"first C1 fallback success +{f.get('first_c1_fallback_success_ms')} ms; "
             f"restored {report['restore'].get('restore_ms')} ms after replug")
    return validation


def give_back(*paths):
    """Hand result files to the user who ran sudo, so analysis does not need root."""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if not uid:
        return
    for top in paths:
        for parent in (top.parent, top):
            if parent.exists():
                os.chown(parent, int(uid), int(gid))
        if top.exists():
            for dirpath, dirnames, filenames in os.walk(top):
                for name in dirnames + filenames:
                    os.chown(os.path.join(dirpath, name), int(uid), int(gid))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def require_root():
    if os.geteuid() != 0:
        raise RunError("run with sudo")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("run", help="execute one run")
    one.add_argument("--mode", required=True, choices=["direct", "cdn", "fail"])
    one.add_argument("--skew", required=True, type=float, choices=SKEWS)
    one.add_argument("--seed", required=True, type=int)
    one.add_argument("--capacity", type=int, choices=CAPACITIES, help="edge cache %% (cdn/fail)")
    one.add_argument("--profile", required=True, choices=[*DELAYS, "none"])
    one.add_argument("--limit", type=int, help="first N requests per client (smoke runs)")
    one.add_argument("--fail-at", type=int, help="global completions before E1 is unplugged "
                                                 "(default 5000, or half the attempts with --limit)")
    one.add_argument("--capture", action="store_true", help="save packet traces in captures/<run-id>/")
    one.add_argument("--snaplen", type=int, default=512)
    one.add_argument("--replace", action="store_true", help="move an existing result aside first")
    mat = sub.add_parser("matrix", help="the 117-run matrix")
    mat.add_argument("--list", action="store_true", help="print the runs and their status only")
    mat.add_argument("--mode", choices=["direct", "cdn", "fail"], help="only runs of this mode")
    mat.add_argument("--max-runs", type=int, help="stop after this many runs")
    chk = sub.add_parser("check", help="recompute summary.json/validation.json for run directories")
    chk.add_argument("dirs", nargs="+", type=Path)
    args = parser.parse_args()

    if args.command == "run":
        require_root()
        s = spec(args.mode, args.skew, args.seed, args.capacity, args.profile, args.limit, args.fail_at)
        return 0 if execute(s, capture=args.capture, snaplen=args.snaplen, replace=args.replace)["valid"] else 1

    if args.command == "check":
        status = 0
        for d in args.dirs:
            _, v = analyse(d)
            print(json.dumps(v))
            status |= not v["valid"]
        return status

    runs = [r for r in matrix() if not args.mode or r["mode"] == args.mode]

    def state(r):
        path = RUNS / r["run_id"] / "validation.json"
        if not path.exists():
            return "todo"
        return "valid" if json.loads(path.read_text())["valid"] else "invalid"

    if args.list:
        for i, r in enumerate(runs, 1):
            print(f"{i:3d}  {state(r):7s}  {r['run_id']}")
        counts = {}
        for r in runs:
            counts[state(r)] = counts.get(state(r), 0) + 1
        print(f"{len(runs)} runs: {counts}")
        return 0
    require_root()
    done = 0
    log = RUNS / "matrix-log.jsonl"
    RUNS.mkdir(parents=True, exist_ok=True)
    for r in runs:
        st = state(r)
        if st == "valid":
            continue
        if args.max_runs is not None and done >= args.max_runs:
            break
        started = now_iso()
        try:
            v = execute(r, replace=st == "invalid")
            outcome = "valid" if v["valid"] else "invalid"
        except (RunError, subprocess.SubprocessError, OSError) as error:
            outcome = f"error: {error}"
            print(f"[{r['run_id']}] ERROR {error}", file=sys.stderr)
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"run_id": r["run_id"], "started_utc": started,
                                "finished_utc": now_iso(), "outcome": outcome}) + "\n")
        give_back(log)
        done += 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RunError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
