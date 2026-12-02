#!/usr/bin/env python3
"""Mini-CDN 26 Phase 6 analysis. Reads results/runs/, writes results/analysis/.

    python3 scripts/analyze.py              # metrics, tables, report.md and plots (plots need matplotlib)
    python3 scripts/analyze.py --no-plots   # standard library only
    python3 scripts/analyze.py crosscheck   # compare captured runs with their logs (needs tshark)

Metric definitions follow docs/EXPERIMENTS.md. Every value is computed per run
from the raw artifacts, then summarized as mean and sample standard deviation
over the three repetitions (seeds 42, 137, 2026). Raw files are never changed.
"""

import argparse
import csv
import importlib.util
import json
import math
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
from datetime import datetime

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.workload.scheduler import percentile  # noqa: E402

_spec = importlib.util.spec_from_file_location("experiment", ROOT / "scripts" / "experiment.py")
experiment = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(experiment)

RUNS = experiment.RUNS
OUT = ROOT / "results" / "analysis"
POLICY = json.loads((ROOT / "configs" / "dns" / "policy.json").read_text(encoding="utf-8"))
CLIENTS = ("c1", "c2", "c3")
EDGE_IP = experiment.EDGES
OBJECTS = 1000

# Light-mode categorical slots, validated (all-pairs for the first three).
COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600"]
MARKERS = ["o", "s", "^", "D"]
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"


def read_jsonl(path):
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def key_of(request_id):
    """'<run-id>-c1-00042' -> ('c1', 42)."""
    _, client, seq = request_id.rsplit("-", 2)
    return client, int(seq)


def pct(values, p):
    return percentile(values, p) if values else None


def ratio(a, b):
    return a / b if b else None


# ---------------------------------------------------------------------------
# Per-run metrics
# ---------------------------------------------------------------------------

def origin_rows(run_dir, run_id):
    prefix = run_id + "-"
    return [r for r in read_jsonl(run_dir / "origin-access.jsonl")
            if r.get("http_x_request_id", "").startswith(prefix)]


def expected_answer(client_ip, healthy):
    """Policy answer for a query from client_ip given the healthy edges at query time."""
    for m in POLICY["mappings"]:
        net, bits = m["subnet"].split("/")
        mask = (0xFFFFFFFF << (32 - int(bits))) & 0xFFFFFFFF
        to_int = lambda ip: int.from_bytes(bytes(int(x) for x in ip.split(".")), "big")  # noqa: E731
        if to_int(client_ip) & mask == to_int(net) & mask:
            for edge in m["fallback_order"]:
                if edge in healthy:
                    return 0, [POLICY["edges"][edge]["address"]]
            return 2, []  # SERVFAIL
    return 5, []  # REFUSED


def dns_correctness(run_dir, start, end):
    correct = eligible = 0
    for e in read_jsonl(run_dir / "dns-events.jsonl"):
        if e["event"] != "query" or not start <= e["t"] <= end:
            continue
        if e["qname"].rstrip(".").lower() != POLICY["domain"] or e["qtype"] != 1:
            continue
        eligible += 1
        rcode, answers = expected_answer(e["client"], set(e["healthy"]))
        correct += e["rcode"] == rcode and e["answers"] == answers
    return correct, eligible


def run_metrics(run_dir, baselines):
    meta = json.loads((run_dir / "metadata.json").read_text())
    summary = json.loads((run_dir / "summary.json").read_text())
    rid, mode = meta["run_id"], meta["mode"]
    records = [r for c in CLIENTS for r in read_jsonl(run_dir / f"{c}.jsonl")]
    ok = [r for r in records if r["success"]]
    lat = lambda rows: [r["http_duration_ms"] for r in rows]  # noqa: E731
    m = {
        "run_id": rid, "mode": mode, "skew": meta["skew"], "seed": meta["seed"],
        "capacity_pct": meta["capacity_pct"], "profile": meta["profile"],
        "git_revision": (meta.get("git_revision") or "")[:7], "git_dirty": meta.get("git_dirty"),
        "replay_s": round((datetime.fromisoformat(meta["replay_end_utc"])
                           - datetime.fromisoformat(meta["replay_start_utc"])).total_seconds(), 1),
        "attempts": len(records), "succeeded": len(ok), "failed": len(records) - len(ok),
        "hash_mismatches": sum(1 for r in records if r.get("hash_ok") is False),
        "p50_ms": pct(lat(ok), 50), "p95_ms": pct(lat(ok), 95),
        "mean_ms": statistics.mean(lat(ok)) if ok else None,
        "failed_p50_ms": pct(lat([r for r in records if not r["success"]]), 50),
    }
    for c in CLIENTS:
        rows = [r for r in ok if r["client"] == c]
        m[f"{c}_p50_ms"], m[f"{c}_p95_ms"] = pct(lat(rows), 50), pct(lat(rows), 95)
        m[f"{c}_mean_ms"] = statistics.mean(lat(rows)) if rows else None

    origin = origin_rows(run_dir, rid)
    m["origin_requests"] = len(origin)
    m["origin_bytes"] = sum(r["body_bytes_sent"] for r in origin)

    if mode == "direct":
        return m, records
    cache = {}
    for r in ok:
        if r["cache_status"]:
            cache[r["cache_status"]] = cache.get(r["cache_status"], 0) + 1
    edge_ok = sum(cache.values())
    m.update({
        "hits": cache.get("HIT", 0), "misses": cache.get("MISS", 0),
        "other_cache_status": edge_ok - cache.get("HIT", 0) - cache.get("MISS", 0),
        "hit_ratio": ratio(cache.get("HIT", 0), edge_ok),
        "hit_p50_ms": pct(lat([r for r in ok if r["cache_status"] == "HIT"]), 50),
        "hit_p95_ms": pct(lat([r for r in ok if r["cache_status"] == "HIT"]), 95),
        "miss_p50_ms": pct(lat([r for r in ok if r["cache_status"] == "MISS"]), 50),
        "miss_p95_ms": pct(lat([r for r in ok if r["cache_status"] == "MISS"]), 95),
    })
    for c in CLIENTS:
        rows = [r for r in ok if r["client"] == c and r["cache_status"]]
        m[f"{c}_hit_ratio"] = ratio(sum(1 for r in rows if r["cache_status"] == "HIT"), len(rows))
    lookups = [r for r in records if r["dns_server"]]
    m["dns_lookups"] = len(lookups)
    m["dns_p50_ms"] = pct([r["dns_duration_ms"] for r in lookups], 50)
    m["dns_p95_ms"] = pct([r["dns_duration_ms"] for r in lookups], 95)
    m["dns_to_body_p50_ms"] = pct([r["dns_duration_ms"] + r["http_duration_ms"]
                                   for r in lookups if r["success"]], 50)

    # Offload against the matched direct run (same skew, seed and delay profile).
    base = baselines.get((meta["skew"], meta["seed"], meta["profile"]))
    if base:
        m["baseline_origin_requests"] = base["requests"]
        m["request_offload"] = base["requests"] - m["origin_requests"]
        m["request_offload_pct"] = 100 * ratio(m["request_offload"], base["requests"])
        delivered = sum(base["bytes"].get((r["client"], r["global_sequence"]), 0) for r in ok)
        m["delivered_baseline_bytes"] = delivered
        m["bytes_offload"] = delivered - m["origin_bytes"]
        m["bytes_offload_pct"] = 100 * ratio(m["bytes_offload"], delivered) if delivered else None
        m["undelivered_attempts"] = m["failed"]

    start = datetime.fromisoformat(meta["replay_start_utc"]).timestamp()
    end = datetime.fromisoformat(meta["replay_end_utc"]).timestamp()
    m["dns_correct"], m["dns_eligible"] = dns_correctness(run_dir, start, end)
    m["dns_correctness"] = ratio(m["dns_correct"], m["dns_eligible"])

    nominal = meta["capacity_pct"] * OBJECTS // 100
    occ = summary.get("occupancy", {})
    if occ:
        m["nominal_objects"] = nominal
        m["occupancy_mean_files"] = statistics.mean(o["mean_files_during"] for o in occ.values())
        m["occupancy_peak_files"] = max(o["max_files"] for o in occ.values())
        m["occupancy_settled_files"] = max(o["settled_files"] or 0 for o in occ.values())
        m["occupancy_mean_over_nominal"] = m["occupancy_mean_files"] / nominal

    if mode == "fail":
        f = summary["failure"]
        for k in ("first_failed_probe_ms", "exclusion_ms", "first_fallback_dns_answer_ms",
                  "first_c1_fallback_success_ms", "e1_answers_after_stop_before_exclusion",
                  "c1_failures_after_stop"):
            m[k] = f.get(k)
        m["trigger_completions"] = f["trigger"]["observed_completions"]
        m["restore_ms"] = summary.get("restore", {}).get("restore_ms")
        # A fetch E1 made for a request it could not deliver counts against offload.
        delivered_ids = {r["request_id"] for r in ok}
        m["origin_fetches_for_failed_attempts"] = sum(
            1 for r in origin if r["http_x_request_id"] not in delivered_ids)
    return m, records


def load_baselines(runs):
    baselines = {}
    for r in runs:
        if r["mode"] != "direct":
            continue
        rows = origin_rows(RUNS / r["run_id"], r["run_id"])
        baselines[(r["skew"], r["seed"], r["profile"])] = {
            "requests": len(rows),
            "bytes": {key_of(x["http_x_request_id"]): x["body_bytes_sent"] for x in rows}}
    return baselines


# ---------------------------------------------------------------------------
# Aggregation and output
# ---------------------------------------------------------------------------

GROUP = ("mode", "skew", "capacity_pct", "profile")
SKIP = {"run_id", "seed", "git_revision", "git_dirty", *GROUP}


def aggregate(rows):
    groups = {}
    for r in rows:
        groups.setdefault(tuple(r[k] for k in GROUP), []).append(r)
    out = []
    for key, members in sorted(groups.items(), key=lambda kv: [str(x) for x in kv[0]]):
        agg = dict(zip(GROUP, key))
        agg["n"] = len(members)
        agg["seeds"] = " ".join(str(m["seed"]) for m in sorted(members, key=lambda m: m["seed"]))
        names = [k for k in members[0] if k not in SKIP]
        for k in names:
            vals = [m.get(k) for m in members]
            if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
                agg[f"{k}_mean"] = statistics.mean(vals)
                agg[f"{k}_sd"] = statistics.stdev(vals) if len(vals) > 1 else None
        out.append(agg)
    return out


def write_csv(path, rows):
    fields = []
    for r in rows:
        fields += [k for k in r if k not in fields]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: round(v, 4) if isinstance(v, float) else v for k, v in r.items()})


def find(aggs, **kw):
    for a in aggs:
        if all(a[k] == v for k, v in kw.items()):
            return a
    return None


def ms(a, k, digits=1):
    if not a or a.get(f"{k}_mean") is None:
        return "n/a"
    sd = a.get(f"{k}_sd")
    return f"{a[f'{k}_mean']:.{digits}f} ± {sd:.{digits}f}" if sd is not None else f"{a[f'{k}_mean']:.{digits}f}"


def report(rows, aggs, problems):
    P, S, C = experiment.DELAYS, experiment.SKEWS, experiment.CAPACITIES
    lines = ["# Mini-CDN 26 results", "",
             f"Generated {datetime.now():%Y-%m-%d %H:%M} by `scripts/analyze.py` from {len(rows)} runs in "
             "`results/runs/`. Values are mean ± sample standard deviation over the three seeds "
             "(42, 137, 2026). Latencies are HTTP attempt durations of successful attempts, in ms. "
             "Per-run values are in `runs.csv`, grouped values in `aggregate.csv`.", ""]
    lines += ["## Run accounting", "",
              f"- Runs: {len(rows)} ({sum(r['mode'] == 'direct' for r in rows)} direct, "
              f"{sum(r['mode'] == 'cdn' for r in rows)} healthy CDN, {sum(r['mode'] == 'fail' for r in rows)} failure).",
              f"- Attempts: {sum(r['attempts'] for r in rows):,}; failed: {sum(r['failed'] for r in rows)}; "
              f"hash mismatches: {sum(r['hash_mismatches'] for r in rows)}.",
              f"- Healthy runs with failures: {sum(1 for r in rows if r['mode'] != 'fail' and r['failed'])}."]
    lines += [f"- {p}" for p in problems] or []
    lines += [""]

    lines += ["## Cache hit ratio (%)", "", "Fresh HITs / successful edge responses, all three edges.", ""]
    for p in P:
        lines += [f"**{p}**", "", "| Skew | " + " | ".join(f"{c}% cache" for c in C) + " |",
                  "|---|" + "---|" * len(C)]
        for s in S:
            cells = []
            for c in C:
                a = find(aggs, mode="cdn", skew=s, capacity_pct=c, profile=p)
                cells.append(f"{100 * a['hit_ratio_mean']:.1f} ± {100 * a['hit_ratio_sd']:.1f}" if a else "n/a")
            lines.append(f"| {s} | " + " | ".join(cells) + " |")
        lines.append("")

    lines += ["## Origin offload", "",
              "Requests: matched direct-run origin requests minus CDN origin requests, as % of the direct count. "
              "Bytes: direct-run bytes for the objects the CDN delivered, minus all CDN origin bytes, "
              "as % of the former. Every direct run sends all 10,000 requests to the origin and every object "
              "is 64 KiB, so both percentages equal the hit ratio in healthy runs; they differ only when "
              "attempts fail.", "",
              "| Profile | Skew | " + " | ".join(f"{c}% requests | {c}% bytes" for c in C) + " |",
              "|---|---|" + "---|---|" * len(C)]
    for p in P:
        for s in S:
            cells = []
            for c in C:
                a = find(aggs, mode="cdn", skew=s, capacity_pct=c, profile=p)
                cells += [ms(a, "request_offload_pct"), ms(a, "bytes_offload_pct")]
            lines.append(f"| {p} | {s} | " + " | ".join(cells) + " |")
    lines.append("")

    lines += ["## Response time (ms)", "",
              "All clients, successful attempts. CDN response times have two peaks, HITs (one client-edge "
              "round trip) and MISSes (plus the edge-origin round trip), so p50 jumps between them when about "
              "half the requests hit, and can differ a lot between seeds (see the per-client table). "
              "The mean moves smoothly and is given alongside.", "",
              "| Profile | Skew | Direct p50 | Direct p95 | " +
              " | ".join(f"CDN {c}% p50 | CDN {c}% p95" for c in C) + " |",
              "|---|---|---|---|" + "---|---|" * len(C)]
    for p in P:
        for s in S:
            d = find(aggs, mode="direct", skew=s, profile=p)
            cells = [ms(d, "p50_ms"), ms(d, "p95_ms")]
            for c in C:
                a = find(aggs, mode="cdn", skew=s, capacity_pct=c, profile=p)
                cells += [ms(a, "p50_ms"), ms(a, "p95_ms")]
            lines.append(f"| {p} | {s} | " + " | ".join(cells) + " |")
    lines += ["", "Mean response time (ms):", "",
              "| Profile | Skew | Direct | " + " | ".join(f"CDN {c}%" for c in C) + " |",
              "|---|---|---|" + "---|" * len(C)]
    for p in P:
        for s in S:
            cells = [ms(find(aggs, mode="direct", skew=s, profile=p), "mean_ms")]
            cells += [ms(find(aggs, mode="cdn", skew=s, capacity_pct=c, profile=p), "mean_ms") for c in C]
            lines.append(f"| {p} | {s} | " + " | ".join(cells) + " |")
    lines += ["", "HIT and MISS response times (skew 0.8, 20% cache):", "",
              "| Profile | HIT p50 | HIT p95 | MISS p50 | MISS p95 | C1 p50 | C2 p50 | C3 p50 | C1 mean | C2 mean | C3 mean |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for p in P:
        a = find(aggs, mode="cdn", skew=0.8, capacity_pct=20, profile=p)
        lines.append(f"| {p} | " + " | ".join(ms(a, k) for k in (
            "hit_p50_ms", "hit_p95_ms", "miss_p50_ms", "miss_p95_ms", "c1_p50_ms", "c2_p50_ms", "c3_p50_ms",
            "c1_mean_ms", "c2_mean_ms", "c3_mean_ms")) + " |")
    lines += ["", "A MISS costs more than going straight to the origin: the edge-origin path crosses the edge's "
              "delayed link as well as the origin's, so C3's MISS round trip at N1 is 2 x (5 + 5 + 10) = 40 ms "
              "against 20 ms direct.", ""]

    lines += ["## Cache occupancy", "",
              "nginx enforces `max_size` only every <=10 s, so caches hold more than their budget during a run. "
              "Mean = average over the 2 s samples, mean of the three edges; peak = largest edge sample; "
              "settled = after the post-run clean-up. The budgets settle at 50, 203 and 508 objects "
              "(`max_size` / 68 KiB per object), so the 20% and 50% budgets are 1.5% above nominal.", "",
              "| Budget | Profile | Mean files | Peak files | Settled | Mean / budget |", "|---|---|---|---|---|---|"]
    for c in C:
        for p in P:
            members = [r for r in rows if r["mode"] == "cdn" and r["capacity_pct"] == c and r["profile"] == p]
            if not members:
                continue
            mean = statistics.mean(r["occupancy_mean_files"] for r in members)
            lines.append(f"| {c}% ({c * 10}) | {p} | {mean:.0f} | {max(r['occupancy_peak_files'] for r in members)} | "
                         f"{max(r['occupancy_settled_files'] for r in members)} | {mean / (c * 10):.2f} |")
    lines.append("")

    lines += ["## DNS", "",
              "Policy-correct answers / cdn.lab.test A queries during replay, using each query's health state.", ""]
    corr = [r for r in rows if r["mode"] != "direct"]
    lines += [f"- Correct: {sum(r['dns_correct'] for r in corr):,} of {sum(r['dns_eligible'] for r in corr):,} queries "
              f"in {len(corr)} CDN and failure runs.",
              f"- DNS lookup p50 (mean over runs): {statistics.mean(r['dns_p50_ms'] for r in corr):.2f} ms; "
              f"p95: {statistics.mean(r['dns_p95_ms'] for r in corr):.2f} ms.", ""]

    lines += ["## E1 failure (skew 0.8, 20% cache)", "",
              "Milliseconds after E1 was unplugged at the 5,000th global completion.", "",
              "| Profile | First failed probe | Excluded | First fallback DNS answer (C1) | "
              "First C1 success via fallback | C1 failures | E1 answers before exclusion | Restore after replug |",
              "|---|---|---|---|---|---|---|---|"]
    for p in P:
        a = find(aggs, mode="fail", profile=p)
        lines.append(f"| {p} | " + " | ".join(ms(a, k, 0) for k in (
            "first_failed_probe_ms", "exclusion_ms", "first_fallback_dns_answer_ms",
            "first_c1_fallback_success_ms", "c1_failures_after_stop",
            "e1_answers_after_stop_before_exclusion", "restore_ms")) + " |")
    lines += ["", "Per run:", "", "| Run | Excluded | Fallback DNS | Fallback success | C1 failures | "
              "Origin fetches for failed attempts |", "|---|---|---|---|---|---|"]
    for r in sorted((r for r in rows if r["mode"] == "fail"), key=lambda r: (r["profile"], r["seed"])):
        lines.append(f"| {r['run_id']} | {r['exclusion_ms']:.0f} | {r['first_fallback_dns_answer_ms']:.0f} | "
                     f"{r['first_c1_fallback_success_ms']:.0f} | {r['c1_failures_after_stop']} | "
                     f"{r['origin_fetches_for_failed_attempts']} |")
    lines.append("")
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Plots
# ---------------------------------------------------------------------------

def plots(rows, aggs):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({
        "font.size": 9, "axes.edgecolor": GRID, "axes.labelcolor": TEXT2, "xtick.color": TEXT2,
        "ytick.color": TEXT2, "text.color": TEXT, "axes.grid": True, "grid.color": GRID,
        "grid.linewidth": 0.6, "axes.spines.top": False, "axes.spines.right": False,
        "axes.titlesize": 10, "axes.titlecolor": TEXT, "legend.frameon": False, "savefig.dpi": 160,
    })
    P, S, C = experiment.DELAYS, experiment.SKEWS, experiment.CAPACITIES
    out = OUT / "plots"
    out.mkdir(exist_ok=True)

    def save(fig, name):
        # PNG for Markdown and screens, PDF (vector) for the LaTeX report.
        fig.savefig(out / name)
        fig.savefig((out / name).with_suffix(".pdf"))

    def line_panels(metric, scale, ylabel, title, name, ylim=None):
        fig, axes = plt.subplots(1, 3, figsize=(9.5, 3.2), sharey=True)
        for ax, p in zip(axes, P):
            for i, s in enumerate(S):
                pts = [find(aggs, mode="cdn", skew=s, capacity_pct=c, profile=p) for c in C]
                y = [scale * a[f"{metric}_mean"] for a in pts]
                e = [scale * (a[f"{metric}_sd"] or 0) for a in pts]
                ax.errorbar(range(3), y, yerr=e, color=COLORS[i], marker=MARKERS[i], ms=5, lw=1.5,
                            capsize=2, elinewidth=0.8, label=f"skew {s}")
                ax.annotate(f"s={s}", (2, y[-1]), xytext=(6, 0), textcoords="offset points",
                            va="center", fontsize=8, color=TEXT2)
            ax.set_xticks(range(3), [f"{c}%" for c in C])
            ax.set_xlim(-0.3, 2.6)
            ax.set_title(f"{p}")
            ax.set_xlabel("edge cache budget")
            if ylim:
                ax.set_ylim(*ylim)
        axes[0].set_ylabel(ylabel)
        axes[0].legend(loc="upper left", fontsize=8)
        fig.suptitle(title, x=0.01, ha="left", fontsize=11)
        fig.tight_layout()
        save(fig, name)
        plt.close(fig)

    line_panels("hit_ratio", 100, "hit ratio (%)", "Cache hit ratio by cache budget and skew (mean ± sd, 3 seeds)",
                "hit_ratio.png", (0, 100))
    # Request offload equals the hit ratio in healthy runs (see report.md), so it gets no separate plot.
    (out / "offload.png").unlink(missing_ok=True)
    (out / "offload.pdf").unlink(missing_ok=True)

    # Latency: direct vs CDN by profile at skew 0.8, p50 and p95 as two panels (never two y-axes).
    fig, axes = plt.subplots(1, 2, figsize=(9.5, 3.4))
    series = [("direct", None, "direct to origin")] + [("cdn", c, f"CDN {c}%") for c in C]
    width = 0.2
    for ax, stat in zip(axes, ("p50_ms", "p95_ms")):
        for i, (mode, cap, label) in enumerate(series):
            vals, errs = [], []
            for p in P:
                a = find(aggs, mode=mode, skew=0.8, profile=p, **({"capacity_pct": cap} if cap else {}))
                vals.append(a[f"{stat}_mean"])
                errs.append(a[f"{stat}_sd"] or 0)
            xs = [j + (i - 1.5) * width for j in range(3)]
            ax.bar(xs, vals, width - 0.03, yerr=errs, color=COLORS[i], label=label,
                   error_kw={"elinewidth": 0.8, "capsize": 2, "ecolor": TEXT2})
            if stat == "p50_ms":
                for x, v in zip(xs, vals):
                    ax.annotate(f"{v:.0f}", (x, v), xytext=(0, 2), textcoords="offset points",
                                ha="center", fontsize=7, color=TEXT2)
        ax.set_xticks(range(3), P)
        ax.set_title("median (p50)" if stat == "p50_ms" else "95th percentile (p95)")
        ax.set_ylabel("response time (ms)")
        ax.grid(axis="x", visible=False)
    axes[0].legend(fontsize=8, loc="upper left")
    fig.suptitle("Response time, skew 0.8 (mean ± sd, 3 seeds)", x=0.01, ha="left", fontsize=11)
    fig.tight_layout()
    save(fig, "latency.png")
    plt.close(fig)

    # Occupancy relative to budget.
    fig, ax = plt.subplots(figsize=(4.8, 3.0))
    for i, p in enumerate(P):
        vals = []
        for c in C:
            members = [r["occupancy_mean_over_nominal"] for r in rows
                       if r["mode"] == "cdn" and r["capacity_pct"] == c and r["profile"] == p]
            vals.append(statistics.mean(members))
        xs = [j + (i - 1) * 0.25 for j in range(3)]
        ax.bar(xs, vals, 0.22, color=COLORS[i], label=p)
        for x, v in zip(xs, vals):
            # Below the budget line the label sits above the line, clear of it.
            ax.annotate(f"{v:.1f}×", (x, max(v, 1.0)), xytext=(0, 3 if v >= 1.04 else 6),
                        textcoords="offset points", ha="center", fontsize=7, color=TEXT2)
    ax.axhline(1, color=TEXT2, lw=1, ls="--", zorder=0)
    ax.set_xlim(-0.5, 2.85)
    ax.annotate("budget", (2.42, 1), xytext=(0, -10), textcoords="offset points", fontsize=8, color=TEXT2)
    ax.set_xticks(range(3), [f"{c}% ({c * 10} objects)" for c in C])
    ax.set_ylabel("mean files held / budget")
    ax.grid(axis="x", visible=False)
    ax.legend(fontsize=8, loc="upper center")
    ax.set_title("Cache occupancy vs. budget (all skews)", loc="left")
    fig.tight_layout()
    save(fig, "occupancy.png")
    plt.close(fig)

    # Failure timeline: milestones per profile.
    fig, ax = plt.subplots(figsize=(5.2, 3.2))
    steps = [("first_failed_probe_ms", "first failed probe"), ("exclusion_ms", "E1 excluded"),
             ("first_fallback_dns_answer_ms", "C1 gets fallback answer"),
             ("first_c1_fallback_success_ms", "C1 first success via E2")]
    for row, p in enumerate(P):
        a = find(aggs, mode="fail", profile=p)
        ax.plot([0, a["first_c1_fallback_success_ms_mean"] / 1000], [row, row], color=GRID, lw=1.5, zorder=1)
        for i, (k, label) in enumerate(steps):
            ax.errorbar(a[f"{k}_mean"] / 1000, row + (i - 1.5) * 0.11, xerr=(a[f"{k}_sd"] or 0) / 1000, fmt=MARKERS[i],
                        color=COLORS[i], ms=7, mec="white", mew=1, ecolor=TEXT2, elinewidth=0.8,
                        capsize=2, label=label if row == 0 else None, zorder=3)
    ax.set_yticks(range(3), P)
    ax.invert_yaxis()
    ax.set_xlabel("seconds after E1 was unplugged")
    ax.set_xlim(left=0)
    ax.grid(axis="y", visible=False)
    ax.legend(fontsize=8, loc="upper center", bbox_to_anchor=(0.5, -0.27), ncol=2)
    ax.set_title("E1 failover milestones (mean ± sd, 3 seeds)", loc="left")
    fig.tight_layout()
    save(fig, "failover.png")
    plt.close(fig)
    return sorted(p.name for p in out.glob("*.png"))


# ---------------------------------------------------------------------------
# Packet-trace cross-check
# ---------------------------------------------------------------------------

def tshark(pcap, display_filter, fields):
    cmd = ["tshark", "-r", str(pcap), "-Y", display_filter, "-T", "fields", *sum((["-e", f] for f in fields), [])]
    return [line.split("\t") for line in subprocess.run(cmd, capture_output=True, text=True,
                                                        check=True).stdout.splitlines() if line]


def crosscheck():
    if not shutil.which("tshark"):
        raise SystemExit("tshark not found (dnf install wireshark-cli)")
    results = []
    for cap_dir in sorted(experiment.CAPTURES.iterdir()):
        run_dir = RUNS / cap_dir.name
        t0, s40 = cap_dir / "r1-t0.pcapng", cap_dir / "r2-s40.pcapng"
        if not (run_dir / "summary.json").exists() or not t0.exists() or not s40.exists():
            continue
        s = json.loads((run_dir / "summary.json").read_text())
        mode = s["mode"]
        rid = cap_dir.name
        statuses = {}
        for (line,) in tshark(t0, "http.response", ["http.response.line"]):
            for part in line.split(","):
                if part.lower().startswith("x-cache-status:"):
                    v = part.split(":", 1)[1].replace("\\r\\n", "").strip()  # tshark escapes CRLF
                    statuses[v] = statuses.get(v, 0) + 1
        # Workload GETs to the origin (health checks and probes carry no X-Request-ID of this run).
        origin_gets = sum(1 for (rq,) in tshark(s40, f'http.request && ip.dst=={experiment.ORIGIN_IP}',
                                                ["http.request.line"]) if rid in rq) if mode != "direct" else \
            sum(1 for (rq,) in tshark(t0, f'http.request && ip.dst=={experiment.ORIGIN_IP}',
                                      ["http.request.line"]) if rid in rq)
        dns = {}
        for ip, answer in (row[:2] for row in tshark(t0, "dns.flags.response==1 && dns.a", ["ip.dst", "dns.a"])):
            dns.setdefault(ip, set()).add(answer)
        logged = s["total"]["cache_status"]
        check = {
            "run_id": rid,
            "trace_cache_status": statuses, "logged_cache_status": logged,
            "trace_origin_requests": origin_gets, "logged_origin_requests": s["origin"]["requests"],
            "trace_dns_answers": {k: sorted(v) for k, v in sorted(dns.items())},
        }
        check["agree"] = (origin_gets == s["origin"]["requests"]
                          and (mode == "direct" or statuses == logged))
        results.append(check)
        print(json.dumps(check))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "crosscheck.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    if not results:
        print("No captured runs found in captures/.")
    return 0 if all(r["agree"] for r in results) else 1


# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="all", choices=["all", "crosscheck"])
    parser.add_argument("--no-plots", action="store_true")
    args = parser.parse_args()
    if args.command == "crosscheck":
        return crosscheck()

    runs = experiment.matrix()
    problems, present = [], []
    for r in runs:
        v = RUNS / r["run_id"] / "validation.json"
        if not v.exists():
            problems.append(f"missing run {r['run_id']}")
        elif not json.loads(v.read_text())["valid"]:
            problems.append(f"invalid run {r['run_id']}")
        else:
            present.append(r)
    baselines = load_baselines(present)
    rows = []
    for i, r in enumerate(present, 1):
        m, _ = run_metrics(RUNS / r["run_id"], baselines)
        rows.append(m)
        if i % 20 == 0 or i == len(present):
            print(f"{i}/{len(present)} runs read", file=sys.stderr, flush=True)
    dirty = [r["run_id"] for r in rows if r["git_dirty"]]
    if dirty:
        problems.append(f"{len(dirty)} runs used uncommitted code: {', '.join(dirty)}")
    rows.sort(key=lambda r: (r["mode"], r["profile"], r["skew"], r["capacity_pct"] or 0, r["seed"]))
    OUT.mkdir(parents=True, exist_ok=True)
    write_csv(OUT / "runs.csv", rows)
    aggs = aggregate(rows)
    write_csv(OUT / "aggregate.csv", aggs)
    report(rows, aggs, problems)
    made = []
    if not args.no_plots:
        try:
            made = plots(rows, aggs)
        except ImportError:
            print("matplotlib not installed; skipped plots (use --no-plots to silence)", file=sys.stderr)
    print(f"{len(rows)} runs analysed -> {OUT.relative_to(ROOT)}/ (runs.csv, aggregate.csv, report.md"
          + (", plots/" + ", ".join(made) if made else "") + ")")
    for p in problems:
        print("note:", p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
