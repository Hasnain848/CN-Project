"""Unit tests for the workload scheduler.  Cross-platform; no network required."""

import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.workload.scheduler import (
    TOTAL_ATTEMPTS,
    CLIENT_ALLOCATIONS,
    OBJECT_COUNT,
    generate_schedule,
    zipf_probabilities,
    zipf_cdf,
    sample_zipf,
)

import random


class ZipfDistributionTests(unittest.TestCase):
    def test_probabilities_sum_to_one(self):
        for skew in (0.6, 0.8, 1.0):
            probs = zipf_probabilities(skew)
            self.assertAlmostEqual(sum(probs), 1.0, places=10)

    def test_probabilities_decreasing(self):
        probs = zipf_probabilities(0.8)
        for i in range(len(probs) - 1):
            self.assertGreaterEqual(probs[i], probs[i + 1])

    def test_cdf_ends_at_one(self):
        probs = zipf_probabilities(0.8)
        cdf = zipf_cdf(probs)
        self.assertEqual(cdf[-1], 1.0)

    def test_sample_returns_valid_rank(self):
        probs = zipf_probabilities(0.8)
        cdf = zipf_cdf(probs)
        rng = random.Random(42)
        for _ in range(1000):
            rank = sample_zipf(cdf, rng)
            self.assertGreaterEqual(rank, 1)
            self.assertLessEqual(rank, OBJECT_COUNT)

    def test_higher_skew_more_concentrated(self):
        """Higher skew should concentrate more requests on top-ranked objects."""
        rng_low = random.Random(42)
        rng_high = random.Random(42)
        cdf_low = zipf_cdf(zipf_probabilities(0.6))
        cdf_high = zipf_cdf(zipf_probabilities(1.0))

        top10_low = sum(1 for _ in range(10000) if sample_zipf(cdf_low, rng_low) <= 10)
        top10_high = sum(1 for _ in range(10000) if sample_zipf(cdf_high, rng_high) <= 10)
        self.assertGreater(top10_high, top10_low)

    def test_zero_skew_is_uniform(self):
        """Zero skew produces equal probability 1/n for every rank."""
        probs = zipf_probabilities(0.0, n=4)
        self.assertEqual(probs, [0.25, 0.25, 0.25, 0.25])

    def test_sample_zipf_boundary_values(self):
        """Inverse transform maps u=0.0 to rank 1 and u=1.0 to the last rank."""
        cdf = zipf_cdf(zipf_probabilities(0.8, n=10))
        fixed_zero = type("R", (), {"random": staticmethod(lambda: 0.0)})()
        fixed_one = type("R", (), {"random": staticmethod(lambda: 1.0)})()
        self.assertEqual(sample_zipf(cdf, fixed_zero), 1)
        self.assertEqual(sample_zipf(cdf, fixed_one), 10)


class ScheduleGenerationTests(unittest.TestCase):
    def test_total_attempts(self):
        schedule = generate_schedule(42, 0.8)
        total = sum(len(reqs) for reqs in schedule["clients"].values())
        self.assertEqual(total, TOTAL_ATTEMPTS)

    def test_client_allocations(self):
        schedule = generate_schedule(42, 0.8)
        for client, expected_count in CLIENT_ALLOCATIONS.items():
            self.assertEqual(len(schedule["clients"][client]), expected_count)

    def test_deterministic(self):
        s1 = generate_schedule(42, 0.8)
        s2 = generate_schedule(42, 0.8)
        for client in CLIENT_ALLOCATIONS:
            for i in range(len(s1["clients"][client])):
                self.assertEqual(s1["clients"][client][i]["id"],
                                 s2["clients"][client][i]["id"])

    def test_different_seeds_differ(self):
        s1 = generate_schedule(42, 0.8)
        s2 = generate_schedule(99, 0.8)
        # At least some requests should differ
        different = False
        for client in CLIENT_ALLOCATIONS:
            for i in range(min(100, len(s1["clients"][client]))):
                if s1["clients"][client][i]["id"] != s2["clients"][client][i]["id"]:
                    different = True
                    break
            if different:
                break
        self.assertTrue(different)

    def test_different_skews_differ(self):
        s1 = generate_schedule(42, 0.6)
        s2 = generate_schedule(42, 1.0)
        # Distribution should differ even with same seed
        ids1 = [r["id"] for r in s1["clients"]["c1"]]
        ids2 = [r["id"] for r in s2["clients"]["c1"]]
        self.assertNotEqual(ids1, ids2)

    def test_all_object_ids_valid(self):
        schedule = generate_schedule(42, 0.8)
        for client, reqs in schedule["clients"].items():
            for req in reqs:
                rank = req["rank"]
                self.assertGreaterEqual(rank, 1)
                self.assertLessEqual(rank, OBJECT_COUNT)
                self.assertEqual(req["id"], f"obj-{rank:04d}")
                self.assertEqual(req["path"], f"/objects/obj-{rank:04d}")

    def test_global_sequence_unique(self):
        schedule = generate_schedule(42, 0.8)
        global_seqs = set()
        for client, reqs in schedule["clients"].items():
            for req in reqs:
                self.assertNotIn(req["global_sequence"], global_seqs)
                global_seqs.add(req["global_sequence"])
        self.assertEqual(len(global_seqs), TOTAL_ATTEMPTS)

    def test_write_to_disk(self):
        with tempfile.TemporaryDirectory() as d:
            schedule = generate_schedule(42, 0.8, output_dir=d)
            path = os.path.join(d, "s42-0.8.json")
            self.assertTrue(os.path.exists(path))
            loaded = json.loads(open(path, encoding="utf-8").read())
            self.assertEqual(loaded["seed"], 42)
            self.assertEqual(loaded["skew"], 0.8)

    def test_schedule_has_hash(self):
        schedule = generate_schedule(42, 0.8)
        self.assertIn("schedule_hash", schedule)
        self.assertEqual(len(schedule["schedule_hash"]), 64)

    def test_manifest_fields(self):
        schedule = generate_schedule(42, 0.8)
        self.assertEqual(schedule["seed"], 42)
        self.assertEqual(schedule["skew"], 0.8)
        self.assertEqual(schedule["object_count"], OBJECT_COUNT)
        self.assertEqual(schedule["total_attempts"], TOTAL_ATTEMPTS)

    def test_schedule_hash_determinism_and_uniqueness(self):
        """Identical inputs yield identical schedule_hash; different seeds differ."""
        s1 = generate_schedule(42, 0.8)
        s2 = generate_schedule(42, 0.8)
        s3 = generate_schedule(137, 0.8)
        self.assertEqual(s1["schedule_hash"], s2["schedule_hash"])
        self.assertNotEqual(s1["schedule_hash"], s3["schedule_hash"])

    def test_client_sequences_contiguous(self):
        """Each client's local sequence is 0..N-1 and global_sequence covers 0..9999."""
        schedule = generate_schedule(42, 0.8)
        seen_global = []
        for client, expected_count in CLIENT_ALLOCATIONS.items():
            reqs = schedule["clients"][client]
            self.assertEqual([r["sequence"] for r in reqs], list(range(expected_count)))
            seen_global.extend(r["global_sequence"] for r in reqs)
        self.assertEqual(seen_global, list(range(TOTAL_ATTEMPTS)))


if __name__ == "__main__":
    unittest.main()
