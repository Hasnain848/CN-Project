#!/usr/bin/env python3
"""Tests for the live dashboard (src/dashboard).

Collector tests use only the standard library and fixtures cut from a real
E1 failure run (fail-z0.8-s42-c20-N2). App tests need FastAPI and httpx and
are skipped where those are not installed. No root, no lab.
"""

import json
import os
import sys
import tempfile
import unittest
from collections import Counter
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.dashboard.collector import (  # noqa: E402
    LabState, LogTailer, Poller, find_client_run, parse_json_lines, read_topology,
)

FIXTURES = ROOT / "tests" / "fixtures" / "dashboard"


def load(name):
    return parse_json_lines((FIXTURES / name).read_text(encoding="utf-8").splitlines())


class LogTailerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "log.json"

    def tearDown(self):
        self.dir.cleanup()

    def write(self, text, mode="a"):
        with open(self.path, mode, encoding="utf-8") as f:
            f.write(text)

    def test_missing_file_returns_nothing_then_reads_from_start(self):
        tailer = LogTailer(self.path, from_start=False)
        self.assertEqual(tailer.read_new_lines(), [])
        self.write("a\nb\n")
        self.assertEqual(tailer.read_new_lines(), ["a", "b"])
        self.assertFalse(tailer.restarted)

    def test_from_end_skips_existing_lines(self):
        self.write("old\n")
        tailer = LogTailer(self.path, from_start=False)
        self.assertEqual(tailer.read_new_lines(), [])
        self.write("new\n")
        self.assertEqual(tailer.read_new_lines(), ["new"])

    def test_partial_line_is_held_until_complete(self):
        tailer = LogTailer(self.path)
        self.write('{"a": 1}\n{"b":')
        self.assertEqual(tailer.read_new_lines(), ['{"a": 1}'])
        self.write(' 2}\n')
        self.assertEqual(tailer.read_new_lines(), ['{"b": 2}'])

    def test_truncated_file_restarts_from_zero(self):
        tailer = LogTailer(self.path)
        self.write("one\ntwo\nthree\n")
        tailer.read_new_lines()
        self.write("x\n", mode="w")
        self.assertEqual(tailer.read_new_lines(), ["x"])
        self.assertTrue(tailer.restarted)

    def test_replaced_file_restarts_from_zero(self):
        tailer = LogTailer(self.path)
        self.write("one\n")
        tailer.read_new_lines()
        other = Path(self.dir.name) / "new.json"
        other.write_text("fresh\n", encoding="utf-8")
        os.replace(other, self.path)
        self.assertEqual(tailer.read_new_lines(), ["fresh"])
        self.assertTrue(tailer.restarted)

    def test_deleted_then_recreated_counts_as_restart(self):
        # docker compose down -v removes the log volume; nginx then starts a new file.
        tailer = LogTailer(self.path)
        self.write("before\n")
        tailer.read_new_lines()
        self.path.unlink()
        self.assertEqual(tailer.read_new_lines(), [])
        self.write("after\n")
        self.assertEqual(tailer.read_new_lines(), ["after"])
        self.assertTrue(tailer.restarted)

    def test_set_path_follows_new_file_from_start(self):
        self.write("first\n")
        tailer = LogTailer(self.path, from_start=False)
        tailer.read_new_lines()
        other = Path(self.dir.name) / "other.json"
        other.write_text("x\ny\n", encoding="utf-8")
        tailer.set_path(other)
        self.assertEqual(tailer.read_new_lines(), ["x", "y"])

    def test_invalid_json_lines_are_skipped(self):
        self.assertEqual(parse_json_lines(['{"a": 1}', "not json", "[1]", ""]), [{"a": 1}])


class DnsStateTests(unittest.TestCase):
    """Replay the DNS events of a real E1 failure."""

    def setUp(self):
        self.state = LabState()
        self.events = load("dns-events.jsonl")
        self.answers = []
        for ev in self.events:
            self.state.apply_dns_event(ev)
            if ev["event"] == "query":
                self.answers.append(self.state.snapshot()["clients"]["c1"]["dns"]["edge"])

    def test_c1_moves_from_e1_to_e2_and_back(self):
        changes = [a for i, a in enumerate(self.answers) if i == 0 or a != self.answers[i - 1]]
        self.assertEqual(changes, ["e1", "e2", "e1"])

    def test_e1_excluded_then_restored(self):
        texts = [e["text"] for e in reversed(self.state.snapshot()["events"])]
        excluded = next(i for i, t in enumerate(texts) if t.startswith("E1 excluded"))
        moved = next(i for i, t in enumerate(texts) if t == "DNS now sends C1 to E2")
        restored = next(i for i, t in enumerate(texts) if t.startswith("E1 restored"))
        first_fail = next(i for i, t in enumerate(texts) if t.startswith("E1 health probe failed"))
        self.assertLess(first_fail, excluded)
        self.assertLess(excluded, moved)
        self.assertLess(moved, restored)

    def test_final_health_is_all_healthy(self):
        edges = self.state.snapshot()["edges"]
        self.assertTrue(edges["e1"]["healthy"])
        self.assertEqual(edges["e1"]["failures"], 0)

    def test_failures_count_up_while_unplugged(self):
        state = LabState()
        worst = 0
        for ev in self.events:
            state.apply_dns_event(ev)
            worst = max(worst, state.snapshot()["edges"]["e1"]["failures"])
        self.assertGreaterEqual(worst, 3)

    def test_servfail_is_reported(self):
        state = LabState()
        state.apply_dns_event({"t": 1, "event": "query", "client": "10.26.10.10",
                               "selected": "e1", "rcode": 0})
        state.apply_dns_event({"t": 2, "event": "query", "client": "10.26.10.10",
                               "selected": None, "rcode": 2})
        self.assertIn("C1 got SERVFAIL", state.snapshot()["events"][0]["text"])

    def test_unknown_client_is_ignored(self):
        state = LabState()
        state.apply_dns_event({"t": 1, "event": "query", "client": "192.0.2.1",
                               "selected": "e1", "rcode": 0})
        self.assertIsNone(state.snapshot()["dns_t"])


class TrafficStateTests(unittest.TestCase):
    def test_edge_counts_and_hit_ratio_match_the_log(self):
        state = LabState()
        records = load("e1-access.jsonl")
        for rec in records:
            state.apply_edge_log("e1", rec)
        e1 = state.snapshot()["edges"]["e1"]
        expected = Counter(r["upstream_cache_status"] for r in records)
        self.assertEqual(e1["status"], dict(expected))
        self.assertEqual(e1["requests"], len(records))
        ok = sum(1 for r in records if r["status"] == 200)
        hits = sum(1 for r in records if r["status"] == 200 and r["upstream_cache_status"] == "HIT")
        self.assertAlmostEqual(e1["hit_ratio"], hits / ok)

    def test_origin_counts_and_offload(self):
        state = LabState()
        edge_records = load("e1-access.jsonl")
        origin_records = load("origin-access.jsonl")
        for rec in edge_records:
            state.apply_edge_log("e1", rec)
        for rec in origin_records:
            state.apply_origin_log(rec)
        origin = state.snapshot()["origin"]
        self.assertEqual(origin["requests"], len(origin_records))
        self.assertEqual(origin["from_edges"], len(origin_records))  # all came from edges
        self.assertEqual(origin["direct"], 0)
        self.assertAlmostEqual(origin["offload"], 1 - len(origin_records) / len(edge_records))

    def test_empty_state_has_no_ratios(self):
        snap = LabState().snapshot()
        self.assertIsNone(snap["edges"]["e1"]["hit_ratio"])
        self.assertIsNone(snap["origin"]["offload"])
        self.assertIsNone(snap["clients"]["c1"]["p50_ms"])
        json.dumps(snap)  # must be JSON-serialisable

    def test_client_failures_appear_in_feed_and_latency_is_tracked(self):
        state = LabState()
        records = load("c1.jsonl")
        for rec in records:
            state.apply_client_record(rec)
        snap = state.snapshot()
        c1 = snap["clients"]["c1"]
        failed = sum(1 for r in records if not r["success"])
        self.assertEqual(c1["attempts"], len(records))
        self.assertEqual(c1["failed"], failed)
        self.assertEqual(len([f for f in snap["feed"] if f.get("error")]), failed)
        self.assertIsNotNone(c1["p50_ms"])

    def test_reset_traffic_zeroes_counters(self):
        state = LabState()
        for rec in load("e1-access.jsonl"):
            state.apply_edge_log("e1", rec)
        state.reset_traffic()
        snap = state.snapshot()
        self.assertEqual(snap["edges"]["e1"]["requests"], 0)
        self.assertEqual(snap["feed"], [])

    def test_link_change_makes_an_event(self):
        state = LabState()
        state.set_links({"e1": True, "e2": True, "e3": True})
        state.set_links({"e1": False, "e2": True, "e3": True})
        self.assertEqual(state.snapshot()["events"][0]["text"], "E1 cable unplugged")


class DiscoveryTests(unittest.TestCase):
    def test_read_topology_and_newest_run(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(read_topology(root), (False, None))
            (root / "state.json").write_text('{"ready": true}')
            (root / "shaping.json").write_text('{"profile": "N2"}')
            self.assertEqual(read_topology(root), (True, "N2"))
            old = root / "results" / "workload" / "old"
            new = root / "results" / "runs" / "new"
            for run, mtime in ((old, 1000), (new, 2000)):
                run.mkdir(parents=True)
                (run / "c1.jsonl").write_text("")
                os.utime(run / "c1.jsonl", (mtime, mtime))
            self.assertEqual(find_client_run(root), new)

    def test_poller_replays_a_run_directory(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run = root / "results" / "runs" / "fail-demo"
            run.mkdir(parents=True)
            for name in ("dns-events.jsonl", "c1.jsonl"):
                (run / name).write_text((FIXTURES / name).read_text())
            state = LabState()
            poller = Poller(state, root=root)
            with mock.patch("src.dashboard.collector.volume_dir", return_value=None):
                poller.discover()
            poller.tail_all()
            snap = state.snapshot()
            self.assertEqual(snap["run"], "fail-demo")
            self.assertEqual(snap["clients"]["c1"]["dns"]["edge"], "e1")
            self.assertGreater(snap["clients"]["c1"]["attempts"], 0)


try:
    from fastapi.testclient import TestClient
    from src.dashboard.app import create_app
    HAVE_FASTAPI = True
except ImportError:
    HAVE_FASTAPI = False


@unittest.skipUnless(HAVE_FASTAPI, "FastAPI/httpx not installed (dashboard only)")
class AppTests(unittest.TestCase):
    def setUp(self):
        self.state = LabState()
        for ev in load("dns-events.jsonl"):
            self.state.apply_dns_event(ev)
        self.client = TestClient(create_app(self.state))

    def test_page_is_served(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Mini-CDN", r.text)

    def test_state_is_json_snapshot(self):
        r = self.client.get("/api/state")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["clients"]["c1"]["dns"]["edge"], "e1")

    def test_only_get_is_allowed(self):
        self.assertEqual(self.client.post("/api/state").status_code, 405)

    def test_only_known_plots(self):
        self.assertEqual(self.client.get("/plots/passwd.png").status_code, 422)
        self.assertEqual(self.client.get("/plots/../../etc/passwd").status_code, 404)

    def test_api_docs_are_off(self):
        for url in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(self.client.get(url).status_code, 404, url)


if __name__ == "__main__":
    unittest.main()
