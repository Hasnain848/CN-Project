#!/usr/bin/env python3
"""Tests for the workload client: keep-alive, timeouts, failure accounting."""

import hashlib
import socket
import struct
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.workload import scheduler  # noqa: E402

BODY = b"x" * 65536
SHA = hashlib.sha256(BODY).hexdigest()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive

    def do_GET(self):
        if self.path == "/slow":
            time.sleep(1.0)
        if self.path == "/missing":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.server.peers.add(self.client_address)
        self.send_response(200)
        if self.path == "/close":
            self.send_header("Connection", "close")  # like nginx keepalive_requests
        self.send_header("Content-Length", str(len(BODY)))
        self.send_header("X-Cache-Status", "HIT")
        self.send_header("X-Edge-ID", "test")
        self.end_headers()
        try:
            self.wfile.write(BODY)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client gave up (timeout test)

    def log_message(self, *args):
        pass


def requests_for(paths):
    return [{"id": "obj-0001", "path": p, "sequence": i, "global_sequence": i}
            for i, p in enumerate(paths)]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.server.peers = set()
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def run_direct(self, paths, port=None, manifest=None):
        return scheduler.run_client_schedule(
            "c1", requests_for(paths), "direct", None, "127.0.0.1",
            run_id="t", port=port or self.port, manifest=manifest)

    def test_success_and_hash(self):
        records = self.run_direct(["/objects/obj-0001"] * 3, manifest={"obj-0001": SHA})
        self.assertEqual(len(records), 3)
        for r in records:
            self.assertTrue(r["success"])
            self.assertEqual(r["body_bytes"], 65536)
            self.assertTrue(r["hash_ok"])
            self.assertEqual(r["cache_status"], "HIT")

    def test_keep_alive_reuses_one_connection(self):
        self.server.peers.clear()
        records = self.run_direct(["/objects/obj-0001"] * 4)
        self.assertEqual([r["connection_reused"] for r in records],
                         [False, True, True, True])
        self.assertEqual(len(self.server.peers), 1)

    def test_server_closing_connection_is_not_a_failure(self):
        records = self.run_direct(["/objects/obj-0001", "/close", "/objects/obj-0001"],
                                  manifest={"obj-0001": SHA})
        self.assertEqual([r["success"] for r in records], [True, True, True])
        self.assertEqual([r["error"] for r in records], ["", "", ""])
        # The server closed after the second response; the third opens a new connection.
        self.assertEqual([r["connection_reused"] for r in records], [False, True, False])

    def test_hash_mismatch_is_failure(self):
        records = self.run_direct(["/objects/obj-0001"], manifest={"obj-0001": "0" * 64})
        self.assertFalse(records[0]["success"])
        self.assertFalse(records[0]["hash_ok"])

    def test_http_error_recorded_and_not_retried(self):
        records = self.run_direct(["/missing", "/objects/obj-0001"])
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["http_status"], 404)
        self.assertFalse(records[0]["success"])
        self.assertTrue(records[1]["success"])

    def test_connection_refused_counts_as_attempt(self):
        records = self.run_direct(["/objects/obj-0001"] * 2, port=free_port())
        self.assertEqual(len(records), 2)
        for r in records:
            self.assertFalse(r["success"])
            self.assertIn("ConnectionRefused", r["error"])

    def test_total_timeout_bounds_attempt(self):
        with mock.patch.object(scheduler, "TOTAL_TIMEOUT", 0.3):
            records = self.run_direct(["/slow", "/objects/obj-0001"])
        self.assertFalse(records[0]["success"])
        self.assertLess(records[0]["http_duration_ms"], 600)
        # The timed-out connection is discarded; the next attempt opens a new one.
        self.assertTrue(records[1]["success"])
        self.assertFalse(records[1]["connection_reused"])

    def test_dns_failure_recorded_without_http(self):
        records = scheduler.run_client_schedule(
            "c1", requests_for(["/objects/obj-0001"]), "cdn", "127.0.0.1", None,
            run_id="t", port=self.port)
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["error"].startswith("DNS:"))
        self.assertEqual(records[0]["http_start"], 0.0)

    def test_on_record_called_per_attempt(self):
        seen = []
        scheduler.run_client_schedule(
            "c1", requests_for(["/objects/obj-0001"] * 3), "direct", None,
            "127.0.0.1", port=self.port, on_record=seen.append)
        self.assertEqual([r["sequence"] for r in seen], [0, 1, 2])

    def test_unknown_mode_raises(self):
        """run_client_schedule rejects unsupported modes before issuing HTTP."""
        with self.assertRaises(ValueError):
            scheduler.run_client_schedule(
                "c1", requests_for(["/objects/obj-0001"]), "bogus", None, "127.0.0.1", port=self.port)

    def test_dns_resolve_validation_errors(self):
        """dns_resolve rejects truncated packets, ID mismatches, and SERVFAIL."""
        for payload, expected in [
            (b"\x00" * 5, "too short"),
            (struct.pack("!HHHHHH", 0x9999, 0x8180, 1, 1, 0, 0), "does not match"),
            (struct.pack("!HHHHHH", 0x1234, 0x8182, 1, 0, 0, 0), "SERVFAIL"),
        ]:
            fake_sock = mock.MagicMock()
            fake_sock.recvfrom.return_value = (payload, ("127.0.0.1", 53))
            with mock.patch.object(scheduler.socket, "socket", return_value=fake_sock), \
                    mock.patch.object(scheduler.random, "randint", return_value=0x1234):
                with self.assertRaisesRegex(ValueError, expected):
                    scheduler.dns_resolve("127.0.0.1", "cdn.lab.test")


class SummaryTests(unittest.TestCase):
    def record(self, **kw):
        base = {"success": True, "error": "", "http_status": 200, "cache_status": "HIT",
                "http_duration_ms": 10.0, "dns_server": "", "dns_duration_ms": 0.0,
                "connection_reused": True, "hash_ok": True}
        base.update(kw)
        return base

    def test_percentile_nearest_rank(self):
        values = list(range(1, 101))
        self.assertEqual(scheduler.percentile(values, 50), 50)
        self.assertEqual(scheduler.percentile(values, 95), 95)
        self.assertEqual(scheduler.percentile([7], 95), 7)

    def test_hit_ratio_and_failures(self):
        records = [self.record(), self.record(), self.record(cache_status="MISS"),
                   self.record(success=False, error="DNS: timed out", cache_status="")]
        s = scheduler.summarize(records)
        self.assertEqual(s["attempts"], 4)
        self.assertEqual(s["failed"], 1)
        self.assertEqual(s["errors"], {"DNS": 1})
        self.assertAlmostEqual(s["hit_ratio"], 2 / 3)

    def test_direct_mode_has_no_hit_ratio(self):
        s = scheduler.summarize([self.record(cache_status="")])
        self.assertIsNone(s["hit_ratio"])

    def test_empty_records_summary(self):
        """Summarizing zero attempts returns zero counts and None latency fields."""
        s = scheduler.summarize([])
        self.assertEqual(s["attempts"], 0)
        self.assertEqual(s["succeeded"], 0)
        self.assertEqual(s["failed"], 0)
        self.assertIsNone(s["hit_ratio"])
        self.assertIsNone(s["p50_ms"])
        self.assertIsNone(s["p95_ms"])
        self.assertEqual(s["dns_lookups"], 0)

    def test_hash_mismatch_counted_as_error(self):
        """HTTP 200 with hash_ok=False is classified as a hash mismatch error."""
        s = scheduler.summarize([self.record(success=False, hash_ok=False)])
        self.assertEqual(s["failed"], 1)
        self.assertEqual(s["hash_mismatches"], 1)
        self.assertEqual(s["errors"], {"hash mismatch": 1})

    def test_latency_and_dns_percentiles(self):
        """Summary computes hit/miss/DNS medians and connection reuse count."""
        records = [
            self.record(cache_status="HIT", http_duration_ms=5.0, dns_server="10.26.40.53",
                        dns_duration_ms=1.5, connection_reused=False),
            self.record(cache_status="HIT", http_duration_ms=15.0),
            self.record(cache_status="MISS", http_duration_ms=40.0),
        ]
        s = scheduler.summarize(records)
        self.assertEqual(s["hit_p50_ms"], 5.0)
        self.assertEqual(s["miss_p50_ms"], 40.0)
        self.assertEqual(s["dns_lookups"], 1)
        self.assertEqual(s["dns_p50_ms"], 1.5)
        self.assertEqual(s["reused_connections"], 2)


if __name__ == "__main__":
    unittest.main()
