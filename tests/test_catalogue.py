"""Unit tests for the catalogue generator.  Cross-platform; no network required."""

import hashlib
import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.workload.catalogue import (
    MANIFEST_NAME,
    OBJECT_COUNT,
    OBJECT_SIZE,
    OBJECTS_SUBDIR,
    generate,
    generate_object_bytes,
    object_id,
    object_path,
    verify,
)

SEED_A = 42
SEED_B = 99


class GenerationTests(unittest.TestCase):
    """Core catalogue generation behaviour."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.output_dir = self._tmpdir.name

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_deterministic_same_seed(self):
        """Same seed must produce byte-identical manifests."""
        generate(SEED_A, self.output_dir)
        manifest_a = os.path.join(self.output_dir, MANIFEST_NAME)
        hash_a = hashlib.sha256(open(manifest_a, "rb").read()).hexdigest()

        with tempfile.TemporaryDirectory() as other:
            generate(SEED_A, other)
            manifest_b = os.path.join(other, MANIFEST_NAME)
            hash_b = hashlib.sha256(open(manifest_b, "rb").read()).hexdigest()

        self.assertEqual(hash_a, hash_b)

    def test_object_count(self):
        doc = generate(SEED_A, self.output_dir)
        files = os.listdir(os.path.join(self.output_dir, OBJECTS_SUBDIR))
        self.assertEqual(len(files), OBJECT_COUNT)
        self.assertEqual(len(doc["objects"]), OBJECT_COUNT)

    def test_object_size(self):
        generate(SEED_A, self.output_dir)
        for fname in os.listdir(os.path.join(self.output_dir, OBJECTS_SUBDIR)):
            fpath = os.path.join(self.output_dir, OBJECTS_SUBDIR, fname)
            self.assertEqual(os.path.getsize(fpath), OBJECT_SIZE)

    def test_total_bytes(self):
        doc = generate(SEED_A, self.output_dir)
        self.assertEqual(doc["total_bytes"], OBJECT_COUNT * OBJECT_SIZE)

    def test_different_seeds_differ(self):
        content_a = generate_object_bytes(SEED_A, 1)
        content_b = generate_object_bytes(SEED_B, 1)
        self.assertNotEqual(content_a, content_b)

    def test_object_ids_and_ranks(self):
        doc = generate(SEED_A, self.output_dir)
        for i, entry in enumerate(doc["objects"], 1):
            self.assertEqual(entry["id"], f"obj-{i:04d}")
            self.assertEqual(entry["rank"], i)
            self.assertEqual(entry["path"], f"/objects/obj-{i:04d}")
            self.assertEqual(entry["size"], OBJECT_SIZE)

    def test_manifest_structure(self):
        doc = generate(SEED_A, self.output_dir)
        self.assertEqual(doc["seed"], SEED_A)
        self.assertEqual(doc["object_count"], OBJECT_COUNT)
        self.assertEqual(doc["object_size"], OBJECT_SIZE)
        entry = doc["objects"][0]
        self.assertEqual(len(entry["sha256"]), 64)

    def test_manifest_valid_json(self):
        generate(SEED_A, self.output_dir)
        manifest_path = os.path.join(self.output_dir, MANIFEST_NAME)
        with open(manifest_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertIsInstance(data, dict)


class VerificationTests(unittest.TestCase):
    """Integrity checks pass and catch corruption."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.output_dir = self._tmpdir.name

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_verify_passes_on_fresh_catalogue(self):
        generate(SEED_A, self.output_dir)
        ok, errors = verify(os.path.join(self.output_dir, MANIFEST_NAME), self.output_dir)
        self.assertEqual(ok, OBJECT_COUNT)
        self.assertEqual(errors, [])

    def test_verify_catches_corruption(self):
        generate(SEED_A, self.output_dir)
        corrupted = os.path.join(self.output_dir, OBJECTS_SUBDIR, "obj-0001")
        with open(corrupted, "r+b") as fh:
            first_byte = fh.read(1)
            fh.seek(0)
            fh.write(bytes([(first_byte[0] ^ 0xFF)]))
        ok, errors = verify(os.path.join(self.output_dir, MANIFEST_NAME), self.output_dir)
        self.assertEqual(ok, OBJECT_COUNT - 1)
        self.assertEqual(len(errors), 1)

    def test_verify_catches_missing_file(self):
        generate(SEED_A, self.output_dir)
        os.unlink(os.path.join(self.output_dir, OBJECTS_SUBDIR, "obj-0001"))
        ok, errors = verify(os.path.join(self.output_dir, MANIFEST_NAME), self.output_dir)
        self.assertEqual(ok, OBJECT_COUNT - 1)
        self.assertIn("MISSING", errors[0])

    def test_verify_catches_wrong_size(self):
        generate(SEED_A, self.output_dir)
        target = os.path.join(self.output_dir, OBJECTS_SUBDIR, "obj-0100")
        with open(target, "wb") as fh:
            fh.write(b"\x00" * 100)
        ok, errors = verify(os.path.join(self.output_dir, MANIFEST_NAME), self.output_dir)
        self.assertEqual(len(errors), 1)
        self.assertIn("SIZE", errors[0])


class HelperTests(unittest.TestCase):
    def test_object_id_format(self):
        self.assertEqual(object_id(1), "obj-0001")
        self.assertEqual(object_id(1000), "obj-1000")

    def test_object_path_format(self):
        self.assertEqual(object_path(1), "/objects/obj-0001")

    def test_generate_object_bytes_deterministic(self):
        a = generate_object_bytes(42, 1)
        b = generate_object_bytes(42, 1)
        self.assertEqual(a, b)
        self.assertEqual(len(a), OBJECT_SIZE)

    def test_generate_object_bytes_differ_by_rank(self):
        a = generate_object_bytes(42, 1)
        b = generate_object_bytes(42, 2)
        self.assertNotEqual(a, b)


if __name__ == "__main__":
    unittest.main()
