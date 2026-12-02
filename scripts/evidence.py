#!/usr/bin/env python3
"""Small .pcapng excerpts for the report's packet evidence, written to evidence/.

    python3 scripts/evidence.py extract     # from a saved experiment capture, no root needed
    sudo python3 scripts/evidence.py live   # with the lab running: records the 304 revalidation

extract cuts two excerpts from captures/<run>/ (default cdn-z0.8-s42-c20-N2, captured on
R1's transit link t0 and R2's service link s40):
    01-dns-routing.pcapng    first A query and answer for cdn.lab.test from each client subnet
    02-http-miss-hit.pcapng  C1's first request (DNS, TCP handshake, GET -> MISS), the edge's
                             fetch from the origin with the same X-Request-ID, and a later GET
                             for the same object -> HIT (with no origin traffic)
live captures t0 and s40 while C1 resolves cdn.lab.test and fetches one /short/objects/ object
(max-age=5) three times: first fetch, a fresh HIT, then after expiry a REVALIDATED response,
for which the edge sends If-None-Match and the origin answers 304:
    03-revalidation.pcapng

Needs tshark, editcap and mergecap (Wireshark CLI tools). Each run also writes
evidence/README.md, listing the frames to show in each file.
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "evidence"
DNS_IP = "10.26.40.53"
NAME = "cdn.lab.test"
CLIENTS = {"c1": "10.26.10.10", "c2": "10.26.20.10", "c3": "10.26.30.10"}


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw).stdout


def tshark(pcap, display_filter, fields, count=None, raw_headers=False):
    """Rows of the requested fields for packets matching display_filter."""
    cmd = ["tshark", "-r", str(pcap), "-Y", display_filter, "-T", "fields", "-E", "separator=\t"]
    if raw_headers:
        # Header lines of truncated (snaplen) responses are only decoded without reassembly.
        cmd += ["-o", "tcp.desegment_tcp_streams:FALSE"]
    if count:
        cmd += ["-c", str(count)]
    for f in fields:
        cmd += ["-e", f]
    return [line.split("\t") for line in run(cmd).splitlines() if line.strip()]


def keep_frames(src, frames, dst):
    """Write the given frame numbers of src to dst (pcapng)."""
    frames = sorted(set(frames))
    run(["editcap", "-F", "pcapng", "-r", str(src), str(dst), *map(str, frames)])


def merge(parts, dst):
    run(["mergecap", "-F", "pcapng", "-w", str(dst), *map(str, parts)])


def exchange_frames(pcap, stream, request_frame, with_handshake=False):
    """Frames of one TCP stream from a request up to (not including) the next request on it."""
    rows = tshark(pcap, f"tcp.stream == {stream}", ["frame.number", "http.request"], raw_headers=True)
    frames = [int(r[0]) for r in rows]
    requests = [int(r[0]) for r in rows if len(r) > 1 and r[1]]
    later = [f for f in requests if f > request_frame]
    end = later[0] if later else frames[-1] + 1
    start = frames[0] if with_handshake else request_frame
    return [f for f in frames if start <= f < end]


def dns_frames(pcap, clients, scan=5000):
    """First query for NAME from each client and the response to it."""
    rows = tshark(pcap, f'dns.qry.name == "{NAME}"', ["frame.number", "ip.src", "ip.dst", "dns.id",
                                                     "dns.flags.response"], count=scan)
    keep = []
    for ip in clients:
        query = next((r for r in rows if r[1] == ip and r[4] in ("0", "False")), None)
        if query is None:
            raise SystemExit(f"no DNS query from {ip} in the first {scan} packets of {pcap}")
        answer = next((r for r in rows if r[2] == ip and r[3] == query[3] and r[4] in ("1", "True")), None)
        keep += [int(query[0])] + ([int(answer[0])] if answer else [])
    return keep


def describe(pcap):
    """One line per interesting frame of an excerpt, for evidence/README.md."""
    rows = tshark(pcap, "dns || http", ["frame.number", "ip.src", "ip.dst", "_ws.col.Info",
                                        "http.response.line"], raw_headers=True)
    lines = []
    for r in rows:
        info = r[3].replace("[Packet size limited during capture]", "").strip()
        if info.startswith("Continuation"):
            continue
        headers = r[4] if len(r) > 4 else ""
        extra = [h.replace("\\r\\n", "").lstrip(",") for h in headers.split("\\r\\n,")
                 if h.startswith(("X-Cache-Status", "ETag", "Cache-Control"))]
        lines.append(f"| {r[0]} | {r[1]} → {r[2]} | {info}{' — ' + ', '.join(extra) if extra else ''} |")
    return lines


def extract(args):
    cap = ROOT / "captures" / args.run
    t0, s40 = cap / "r1-t0.pcapng", cap / "r2-s40.pcapng"
    for f in (t0, s40):
        if not f.exists():
            raise SystemExit(f"missing {f}; run the experiment with --capture first")
    records = [json.loads(line) for line in open(ROOT / "results" / "runs" / args.run / "c1.jsonl")]

    # A MISS on a new connection (so the handshake is in the trace) whose object C1 later gets as a HIT.
    miss = hit = None
    for i, r in enumerate(records):
        if r["cache_status"] == "MISS" and not r["connection_reused"]:
            hit = next((x for x in records[i + 1:]
                        if x["object_id"] == r["object_id"] and x["cache_status"] == "HIT"), None)
            if hit:
                miss = r
                break
    if not miss:
        raise SystemExit("no MISS followed by a HIT for the same object in c1.jsonl")
    print(f"MISS {miss['request_id']} {miss['object_path']}  HIT {hit['request_id']}")

    OUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        keep_frames(t0, dns_frames(t0, CLIENTS.values()), OUT / "01-dns-routing.pcapng")

        def find(pcap, request_id):
            rows = tshark(pcap, f'http.request.line contains "{request_id}"',
                          ["frame.number", "tcp.stream"], raw_headers=True)
            return (int(rows[0][0]), int(rows[0][1])) if rows else (None, None)

        miss_frame, miss_stream = find(t0, miss["request_id"])
        hit_frame, hit_stream = find(t0, hit["request_id"])
        fetch_frame, fetch_stream = find(s40, miss["request_id"])
        if None in (miss_frame, hit_frame, fetch_frame):
            raise SystemExit("request IDs not found in the capture")
        if find(s40, hit["request_id"])[0] is not None:
            raise SystemExit("the HIT reached the origin; pick another pair")
        client_frames = dns_frames(t0, [CLIENTS["c1"]])
        client_frames += exchange_frames(t0, miss_stream, miss_frame, with_handshake=True)
        client_frames += exchange_frames(t0, hit_stream, hit_frame)
        keep_frames(t0, client_frames, tmp / "t0.pcapng")
        keep_frames(s40, exchange_frames(s40, fetch_stream, fetch_frame), tmp / "s40.pcapng")
        merge([tmp / "t0.pcapng", tmp / "s40.pcapng"], OUT / "02-http-miss-hit.pcapng")
    write_readme(source=args.run, miss=miss, hit=hit)


def live(args):
    if os.geteuid() != 0:
        raise SystemExit("run with sudo (tcpdump and ip netns need root)")
    path = f"/short/objects/{args.object}"
    OUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        os.chmod(tmp, 0o777)
        procs = []
        # t0: everything C1 sends or receives (DNS and HTTP). s40: only the edge's fetches from the
        # origin, so health probes and a second copy of the DNS packets stay out of the trace.
        points = (("r1", "t0", f"host {CLIENTS['c1']}"),
                  ("r2", "s40", "host 10.26.40.10 and tcp port 80"))
        for router, dev, capture_filter in points:
            pcap = tmp / f"{router}-{dev}.pcap"
            # -U writes each packet at once, so nothing is lost when the capture is stopped.
            p = subprocess.Popen(["ip", "netns", "exec", f"mcdn26-{router}", "tcpdump", "-i", dev, "-n",
                                  "-U", "-Z", "root", "-s", "0", "-w", str(pcap), capture_filter],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            for line in p.stderr:
                if "listening on" in line:
                    break
            procs.append((p, pcap))
        try:
            answer = run(["ip", "netns", "exec", "mcdn26-c1", "dig", f"@{DNS_IP}", NAME, "A", "+short",
                          "+time=2", "+tries=1"]).strip()
            print(f"DNS answer for C1: {answer}")
            if not answer:
                raise SystemExit("no DNS answer; is the lab running (sudo bash scripts/reset_lab.sh)?")
            for i, pause in enumerate((0, 1, 7), 1):
                time.sleep(pause)
                out = run(["ip", "netns", "exec", "mcdn26-c1", "curl", "-s", "-o", "/dev/null", "-D", "-",
                           "-H", f"X-Request-ID: evidence-reval-{i}", f"http://{answer}{path}"])
                status = next((h.split(":", 1)[1].strip() for h in out.splitlines()
                               if h.lower().startswith("x-cache-status")), "?")
                print(f"request {i} (after {pause} s): X-Cache-Status {status}")
        finally:
            time.sleep(0.5)
            for p, _ in procs:
                p.send_signal(signal.SIGINT)  # tcpdump flushes and closes its file on SIGINT
                p.communicate(timeout=10)
        merge([pcap for _, pcap in procs], OUT / "03-revalidation.pcapng")
    n304 = tshark(OUT / "03-revalidation.pcapng", "http.response.code == 304", ["frame.number"])
    print(f"304 responses in the trace: {len(n304)}")
    write_readme()
    uid, gid = int(os.environ.get("SUDO_UID", 0)), int(os.environ.get("SUDO_GID", 0))
    if uid:
        for f in [OUT, *OUT.iterdir()]:
            os.chown(f, uid, gid)


def write_readme(source=None, miss=None, hit=None):
    """Regenerate evidence/README.md from whichever excerpts exist."""
    notes = OUT / ".source.json"
    meta = json.loads(notes.read_text()) if notes.exists() else {}
    if source:
        meta = {"run": source, "miss": miss["request_id"], "hit": hit["request_id"],
                "object": miss["object_path"]}
        notes.write_text(json.dumps(meta))
    text = ["# Packet evidence", "",
            "Small excerpts, one per protocol exchange, made by `scripts/evidence.py`. Open them in Wireshark.",
            "Captured on R1's transit link `t0` (all client-server traffic) and R2's service link `s40`",
            "(edge-origin fetches and DNS). Experiment captures keep 512 bytes per packet, so bodies are cut:",
            "to see HTTP headers on every response, turn off *Edit > Preferences > Protocols > TCP >",
            "Allow subdissector to reassemble TCP streams*.", ""]
    sections = [
        ("01-dns-routing.pcapng", "DNS routing: the same name gets a different A record per client subnet "
         "(authoritative answer, TTL 5). Filter: `dns`."),
        ("02-http-miss-hit.pcapng", "C1's DNS lookup, TCP handshake to E1, `GET` answered with "
         "`X-Cache-Status: MISS` after the edge fetches the object from 10.26.40.10 with the same "
         "`X-Request-ID`, then a later `GET` for the same object answered with `HIT` and no origin traffic. "
         "Filter: `http || tcp.flags.syn == 1 || dns`."),
        ("03-revalidation.pcapng", "`/short/objects/` (max-age=5): first fetch, a fresh `HIT`, then after expiry "
         "the edge's conditional `GET` with `If-None-Match`, the origin's `304 Not Modified`, and the edge's "
         "`200` with `X-Cache-Status: REVALIDATED`. Filter: `http`."),
    ]
    for name, what in sections:
        f = OUT / name
        if not f.exists():
            continue
        text += [f"## {name}", "", what, ""]
        if name.startswith("02") and meta:
            text += [f"From run `{meta['run']}`: MISS `{meta['miss']}`, HIT `{meta['hit']}` "
                     f"for `{meta['object']}`.", ""]
        text += ["| Frame | From → to | Info |", "|---|---|---|", *describe(f), ""]
    (OUT / "README.md").write_text("\n".join(text))
    print(f"wrote {OUT.relative_to(ROOT)}/README.md")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("extract", help="excerpts from a saved experiment capture (no root)")
    p.add_argument("--run", default="cdn-z0.8-s42-c20-N2")
    p = sub.add_parser("live", help="record the 304 revalidation on the running lab (root)")
    p.add_argument("--object", default="obj-0777", help="object id under /short/objects/")
    args = parser.parse_args()
    for tool in ("tshark", "editcap", "mergecap"):
        if not shutil.which(tool):
            raise SystemExit(f"{tool} not found (install wireshark-cli)")
    {"extract": extract, "live": live}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
