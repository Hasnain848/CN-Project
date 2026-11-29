"""Phase 6 analysis helpers: DNS policy expectations, request-ID parsing, aggregation."""

import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("analyze", ROOT / "scripts" / "analyze.py")
analyze = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(analyze)


class DnsExpectationTests(unittest.TestCase):
    def test_preferred_edge_when_all_healthy(self):
        all_up = {"e1", "e2", "e3"}
        self.assertEqual(analyze.expected_answer("10.26.10.10", all_up), (0, ["10.26.110.10"]))
        self.assertEqual(analyze.expected_answer("10.26.20.10", all_up), (0, ["10.26.120.10"]))
        self.assertEqual(analyze.expected_answer("10.26.30.10", all_up), (0, ["10.26.130.10"]))

    def test_cyclic_fallback(self):
        self.assertEqual(analyze.expected_answer("10.26.10.10", {"e2", "e3"}), (0, ["10.26.120.10"]))
        self.assertEqual(analyze.expected_answer("10.26.30.10", {"e1", "e2"}), (0, ["10.26.110.10"]))
        self.assertEqual(analyze.expected_answer("10.26.20.10", {"e1"}), (0, ["10.26.110.10"]))

    def test_servfail_and_refused(self):
        self.assertEqual(analyze.expected_answer("10.26.10.10", set()), (2, []))
        self.assertEqual(analyze.expected_answer("10.26.99.10", {"e1"}), (5, []))


class HelperTests(unittest.TestCase):
    def test_key_of_request_id(self):
        self.assertEqual(analyze.key_of("cdn-z0.8-s42-c20-N1-c2-00042"), ("c2", 42))
        self.assertEqual(analyze.key_of("direct-z1.0-s2026-N3-c1-09999"), ("c1", 9999))

    def test_aggregate_mean_and_sample_sd(self):
        rows = [{"run_id": f"r{i}", "mode": "cdn", "skew": 0.8, "capacity_pct": 20, "profile": "N1",
                 "seed": seed, "git_revision": "x", "git_dirty": False, "hit_ratio": v, "note": None}
                for i, (seed, v) in enumerate([(42, 0.5), (137, 0.6), (2026, 0.7)])]
        (agg,) = analyze.aggregate(rows)
        self.assertEqual(agg["n"], 3)
        self.assertEqual(agg["seeds"], "42 137 2026")
        self.assertAlmostEqual(agg["hit_ratio_mean"], 0.6)
        self.assertAlmostEqual(agg["hit_ratio_sd"], 0.1)
        self.assertNotIn("note_mean", agg)
        self.assertNotIn("seed_mean", agg)


if __name__ == "__main__":
    unittest.main()
