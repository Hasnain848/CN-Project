#!/usr/bin/env python3
"""Generate and verify a reproducible static-object catalogue for the Mini-CDN lab.

Each object is exactly 64 KiB of deterministic random bytes.  The manifest
records ID, rank, path, size, and SHA-256 for every object so that workload
clients and analysis scripts can verify content integrity end-to-end.

Usage:
    python -m src.workload.catalogue generate --seed 42 --output-dir data
    python -m src.workload.catalogue verify  --manifest data/catalogue-manifest.json --data-dir data
"""

import argparse
import hashlib
import json
import os
import random
import sys
from pathlib import Path

OBJECT_COUNT = 1000
OBJECT_SIZE = 65536  # 64 KiB
OBJECTS_SUBDIR = "objects"
MANIFEST_NAME = "catalogue-manifest.json"


def object_id(rank):
    """Return the zero-padded object identifier for a 1-based rank."""
    return f"obj-{rank:04d}"


def object_path(rank):
    """Return the URL path an HTTP client would use to fetch this object."""
    return f"/{OBJECTS_SUBDIR}/{object_id(rank)}"


def generate_object_bytes(master_seed, rank):
    """Return exactly OBJECT_SIZE deterministic random bytes for *rank*.

    Each object derives its own sub-seed from the master seed and its rank so
    that adding or removing objects does not change existing content.
    """
    sub_seed = hashlib.sha256(f"{master_seed}:{rank}".encode()).digest()
    rng = random.Random(int.from_bytes(sub_seed[:8], "big"))
    return bytes(rng.getrandbits(8) for _ in range(OBJECT_SIZE))


def generate(seed, output_dir):
    """Create the catalogue on disk and return the manifest list."""
    output = Path(output_dir)
    objects_dir = output / OBJECTS_SUBDIR
    objects_dir.mkdir(parents=True, exist_ok=True)

    manifest = []
    total_bytes = 0

    for rank in range(1, OBJECT_COUNT + 1):
        data = generate_object_bytes(seed, rank)
        oid = object_id(rank)
        file_path = objects_dir / oid
        file_path.write_bytes(data)

        entry = {
            "id": oid,
            "rank": rank,
            "path": object_path(rank),
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        manifest.append(entry)
        total_bytes += len(data)

    manifest_path = output / MANIFEST_NAME
    manifest_doc = {
        "seed": seed,
        "object_count": OBJECT_COUNT,
        "object_size": OBJECT_SIZE,
        "total_bytes": total_bytes,
        "objects": manifest,
    }
    manifest_path.write_text(
        json.dumps(manifest_doc, indent=2) + "\n", encoding="utf-8"
    )

    manifest_hash = hashlib.sha256(
        manifest_path.read_bytes()
    ).hexdigest()

    print(f"Generated {OBJECT_COUNT} objects ({total_bytes:,} bytes)")
    print(f"Manifest:  {manifest_path}")
    print(f"Manifest SHA-256: {manifest_hash}")
    return manifest_doc


def verify(manifest_path, data_dir):
    """Check every file against its manifest SHA-256.  Return (ok, errors)."""
    manifest_path = Path(manifest_path)
    data_dir = Path(data_dir)

    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    objects = doc["objects"]
    errors = []

    for entry in objects:
        file_path = data_dir / OBJECTS_SUBDIR / entry["id"]
        if not file_path.exists():
            errors.append(f"MISSING  {entry['id']}")
            continue
        data = file_path.read_bytes()
        if len(data) != entry["size"]:
            errors.append(
                f"SIZE     {entry['id']}: expected {entry['size']}, got {len(data)}"
            )
            continue
        actual_hash = hashlib.sha256(data).hexdigest()
        if actual_hash != entry["sha256"]:
            errors.append(
                f"HASH     {entry['id']}: expected {entry['sha256'][:16]}…, "
                f"got {actual_hash[:16]}…"
            )

    ok = len(objects) - len(errors)
    print(f"Verified {ok}/{len(objects)} objects")
    if errors:
        for e in errors:
            print(f"  ERROR: {e}", file=sys.stderr)
    else:
        print("All objects match the manifest.")
    return ok, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="Create catalogue objects and manifest")
    gen.add_argument("--seed", type=int, required=True, help="Master RNG seed")
    gen.add_argument("--output-dir", type=Path, required=True, help="Output directory")

    ver = sub.add_parser("verify", help="Check objects against manifest hashes")
    ver.add_argument("--manifest", type=Path, required=True, help="Manifest JSON path")
    ver.add_argument("--data-dir", type=Path, required=True, help="Directory containing objects/")

    args = parser.parse_args()

    if args.command == "generate":
        generate(args.seed, args.output_dir)
    elif args.command == "verify":
        _, errors = verify(args.manifest, args.data_dir)
        return 1 if errors else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
