"""Unit tests for the DNS redirector.  Cross-platform; no network required."""

import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.dns_redirector.server import (
    QTYPE_A,
    QTYPE_AAAA,
    QCLASS_IN,
    RCODE_OK,
    RCODE_SERVFAIL,
    RCODE_REFUSED,
    EdgeState,
    SubnetMapping,
    Policy,
    DNSServer,
    build_response,
    decode_name,
    encode_name,
    load_policy,
    parse_query,
)

POLICY_CONFIG = {
    "domain": "cdn.lab.test",
    "ttl": 5,
    "edges": {
        "e1": {"address": "10.26.110.10", "port": 80},
        "e2": {"address": "10.26.120.10", "port": 80},
        "e3": {"address": "10.26.130.10", "port": 80},
    },
    "mappings": [
        {"subnet": "10.26.10.0/24", "preferred": "e1",
         "fallback_order": ["e1", "e2", "e3"]},
        {"subnet": "10.26.20.0/24", "preferred": "e2",
         "fallback_order": ["e2", "e3", "e1"]},
        {"subnet": "10.26.30.0/24", "preferred": "e3",
         "fallback_order": ["e3", "e1", "e2"]},
    ],
}


def make_policy(config=None):
    """Create a Policy with EdgeState objects from config dict."""
    cfg = config or POLICY_CONFIG
    edges = {}
    for name, info in cfg["edges"].items():
        edges[name] = EdgeState(name=name, address=info["address"],
                                port=info.get("port", 80))
    mappings = []
    for m in cfg["mappings"]:
        sm = SubnetMapping(subnet=m["subnet"])
        sm.preferred = m["preferred"]
        sm.fallback_order = m["fallback_order"]
        mappings.append(sm)
    return Policy(mappings=mappings, edges=edges,
                  domain=cfg.get("domain", "cdn.lab.test"),
                  ttl=cfg.get("ttl", 5))


class SubnetMatchingTests(unittest.TestCase):
    def test_c1_matches_c10_subnet(self):
        sm = SubnetMapping(subnet="10.26.10.0/24")
        self.assertTrue(sm.matches("10.26.10.10"))
        self.assertTrue(sm.matches("10.26.10.1"))
        self.assertTrue(sm.matches("10.26.10.254"))

    def test_c1_does_not_match_c20(self):
        sm = SubnetMapping(subnet="10.26.10.0/24")
        self.assertFalse(sm.matches("10.26.20.10"))

    def test_transit_subnet(self):
        sm = SubnetMapping(subnet="10.26.254.0/30")
        self.assertTrue(sm.matches("10.26.254.1"))
        self.assertTrue(sm.matches("10.26.254.2"))
        self.assertFalse(sm.matches("10.26.254.4"))


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = make_policy()

    def test_c1_gets_e1(self):
        rcode, answers, info = self.policy.resolve(
            "10.26.10.10", "cdn.lab.test", QTYPE_A, QCLASS_IN)
        self.assertEqual(rcode, RCODE_OK)
        self.assertEqual(answers, ["10.26.110.10"])
        self.assertEqual(info["selected"], "e1")

    def test_c2_gets_e2(self):
        rcode, answers, info = self.policy.resolve(
            "10.26.20.10", "cdn.lab.test", QTYPE_A, QCLASS_IN)
        self.assertEqual(rcode, RCODE_OK)
        self.assertEqual(answers, ["10.26.120.10"])

    def test_c3_gets_e3(self):
        rcode, answers, info = self.policy.resolve(
            "10.26.30.10", "cdn.lab.test", QTYPE_A, QCLASS_IN)
        self.assertEqual(rcode, RCODE_OK)
        self.assertEqual(answers, ["10.26.130.10"])

    def test_c1_fallback_when_e1_down(self):
        self.policy.edges["e1"].healthy = False
        rcode, answers, info = self.policy.resolve(
            "10.26.10.10", "cdn.lab.test", QTYPE_A, QCLASS_IN)
        self.assertEqual(rcode, RCODE_OK)
        self.assertEqual(answers, ["10.26.120.10"])  # e2 is next
        self.assertEqual(info["selected"], "e2")

    def test_c1_second_fallback(self):
        self.policy.edges["e1"].healthy = False
        self.policy.edges["e2"].healthy = False
        rcode, answers, info = self.policy.resolve(
            "10.26.10.10", "cdn.lab.test", QTYPE_A, QCLASS_IN)
        self.assertEqual(rcode, RCODE_OK)
        self.assertEqual(answers, ["10.26.130.10"])  # e3

    def test_all_unhealthy_servfail(self):
        for e in self.policy.edges.values():
            e.healthy = False
        rcode, answers, info = self.policy.resolve(
            "10.26.10.10", "cdn.lab.test", QTYPE_A, QCLASS_IN)
        self.assertEqual(rcode, RCODE_SERVFAIL)
        self.assertEqual(answers, [])

    def test_c2_fallback_order(self):
        """C2 fallback: e2 → e3 → e1."""
        self.policy.edges["e2"].healthy = False
        rcode, answers, info = self.policy.resolve(
            "10.26.20.10", "cdn.lab.test", QTYPE_A, QCLASS_IN)
        self.assertEqual(answers, ["10.26.130.10"])  # e3

    def test_c3_fallback_order(self):
        """C3 fallback: e3 → e1 → e2."""
        self.policy.edges["e3"].healthy = False
        rcode, answers, info = self.policy.resolve(
            "10.26.30.10", "cdn.lab.test", QTYPE_A, QCLASS_IN)
        self.assertEqual(answers, ["10.26.110.10"])  # e1

    def test_unknown_subnet_refused(self):
        rcode, answers, info = self.policy.resolve(
            "192.168.1.1", "cdn.lab.test", QTYPE_A, QCLASS_IN)
        self.assertEqual(rcode, RCODE_REFUSED)

    def test_wrong_domain_refused(self):
        rcode, answers, info = self.policy.resolve(
            "10.26.10.10", "example.com", QTYPE_A, QCLASS_IN)
        self.assertEqual(rcode, RCODE_REFUSED)

    def test_aaaa_returns_empty(self):
        rcode, answers, info = self.policy.resolve(
            "10.26.10.10", "cdn.lab.test", QTYPE_AAAA, QCLASS_IN)
        self.assertEqual(rcode, RCODE_OK)
        self.assertEqual(answers, [])

    def test_domain_case_insensitive(self):
        rcode, answers, _ = self.policy.resolve(
            "10.26.10.10", "CDN.Lab.Test", QTYPE_A, QCLASS_IN)
        self.assertEqual(rcode, RCODE_OK)
        self.assertEqual(answers, ["10.26.110.10"])


class EdgeStateTests(unittest.TestCase):
    def test_exclude_after_three_failures(self):
        edge = EdgeState(name="e1", address="10.26.110.10")
        self.assertTrue(edge.healthy)
        edge.record_failure(1.0)
        self.assertTrue(edge.healthy)
        edge.record_failure(2.0)
        self.assertTrue(edge.healthy)
        edge.record_failure(3.0)
        self.assertFalse(edge.healthy)

    def test_restore_after_two_successes(self):
        edge = EdgeState(name="e1", address="10.26.110.10", healthy=False)
        edge.record_success(1.0)
        self.assertFalse(edge.healthy)
        edge.record_success(2.0)
        self.assertTrue(edge.healthy)

    def test_success_resets_failure_count(self):
        edge = EdgeState(name="e1", address="10.26.110.10")
        edge.record_failure(1.0)
        edge.record_failure(2.0)
        edge.record_success(3.0)  # Reset
        edge.record_failure(4.0)
        edge.record_failure(5.0)
        self.assertTrue(edge.healthy)  # Only 2 consecutive failures

    def test_failure_resets_success_count(self):
        edge = EdgeState(name="e1", address="10.26.110.10", healthy=False)
        edge.record_success(1.0)
        edge.record_failure(2.0)  # Reset
        edge.record_success(3.0)
        self.assertFalse(edge.healthy)  # Only 1 consecutive success

    def test_transition_return_values_and_timestamps(self):
        """record_failure/record_success return transition states and update last_transition."""
        edge = EdgeState(name="e1", address="10.26.110.10")
        self.assertEqual(edge.record_failure(1.0), "failing")
        self.assertEqual(edge.record_failure(2.0), "failing")
        self.assertEqual(edge.record_failure(3.0), "excluded")
        self.assertEqual(edge.last_transition, 3.0)
        self.assertEqual(edge.record_success(4.0), "healthy")
        self.assertEqual(edge.record_success(5.0), "restored")
        self.assertEqual(edge.last_transition, 5.0)


class DNSWireFormatTests(unittest.TestCase):
    def test_encode_decode_name(self):
        name = "cdn.lab.test"
        encoded = encode_name(name)
        decoded, _ = decode_name(encoded, 0)
        self.assertEqual(decoded, name)

    def test_parse_valid_query(self):
        # Build a minimal A query for cdn.lab.test
        txn_id = 0x1234
        flags = 0x0100  # RD set
        qdcount = 1
        header = struct.pack("!HHHHHH", txn_id, flags, qdcount, 0, 0, 0)
        question = encode_name("cdn.lab.test") + struct.pack("!HH", QTYPE_A, QCLASS_IN)
        result = parse_query(header + question)
        self.assertIsNotNone(result)
        tid, flg, questions = result
        self.assertEqual(tid, 0x1234)
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0][0], "cdn.lab.test")
        self.assertEqual(questions[0][1], QTYPE_A)

    def test_parse_too_short(self):
        self.assertIsNone(parse_query(b"\x00" * 5))

    def test_build_response_has_answer(self):
        resp = build_response(0x1234, 0x0100, "cdn.lab.test", RCODE_OK,
                              answers=["10.26.110.10"], ttl=5)
        # Basic check: response has QR bit set and one answer
        flags = struct.unpack("!H", resp[2:4])[0]
        self.assertTrue(flags & 0x8000)
        ancount = struct.unpack("!H", resp[6:8])[0]
        self.assertEqual(ancount, 1)

    def test_decode_name_compression_pointer(self):
        """Compression pointer (0xC0) resolves target label and advances past pointer."""
        # Header padding (12 bytes) + "cdn.lab.test" at offset 12 + pointer at end
        prefix = b"\x00" * 12 + encode_name("cdn.lab.test")
        ptr_offset = len(prefix)
        packet = prefix + struct.pack("!H", 0xC000 | 12)
        name, next_offset = decode_name(packet, ptr_offset)
        self.assertEqual(name, "cdn.lab.test")
        self.assertEqual(next_offset, ptr_offset + 2)

    def test_decode_name_cyclic_pointer_terminates(self):
        """Self-referential compression pointer stops at max_jumps without looping."""
        packet = struct.pack("!H", 0xC000)  # Points to offset 0
        name, next_offset = decode_name(packet, 0)
        self.assertEqual(name, "")
        self.assertEqual(next_offset, 2)

    def test_parse_rejects_response_and_truncated_question(self):
        """parse_query returns None when QR=1 or when QTYPE/QCLASS bytes are missing."""
        resp_header = struct.pack("!HHHHHH", 0x1234, 0x8100, 1, 0, 0, 0)
        self.assertIsNone(parse_query(resp_header + encode_name("cdn.lab.test") + b"\x00\x01\x00\x01"))
        trunc_header = struct.pack("!HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
        self.assertIsNone(parse_query(trunc_header + encode_name("cdn.lab.test") + b"\x00\x01"))

    def test_build_response_servfail_and_rd_flag(self):
        """SERVFAIL response has zero answers and clears RD when query RD=0."""
        resp = build_response(0xABCD, 0x0000, "cdn.lab.test", RCODE_SERVFAIL)
        tid, flags, qdcount, ancount = struct.unpack("!HHHH", resp[:8])
        self.assertEqual(tid, 0xABCD)
        self.assertEqual(flags & 0x0F, RCODE_SERVFAIL)
        self.assertFalse(flags & 0x0100)  # RD not set
        self.assertTrue(flags & 0x0400)   # AA set
        self.assertEqual(qdcount, 1)
        self.assertEqual(ancount, 0)


class ConfigLoadTests(unittest.TestCase):
    def test_load_policy_from_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json",
                                         delete=False, encoding="utf-8") as f:
            json.dump(POLICY_CONFIG, f)
            f.flush()
            path = f.name
        try:
            policy, edges = load_policy(path)
            self.assertEqual(policy.domain, "cdn.lab.test")
            self.assertEqual(policy.ttl, 5)
            self.assertEqual(len(edges), 3)
            self.assertIn("e1", edges)
        finally:
            os.unlink(path)

    def test_load_project_policy(self):
        """Load the actual project policy file."""
        config_path = os.path.join(PROJECT_ROOT, "configs", "dns", "policy.json")
        if os.path.exists(config_path):
            policy, edges = load_policy(config_path)
            self.assertEqual(len(edges), 3)
            self.assertEqual(policy.domain, "cdn.lab.test")

    def test_load_policy_respects_initial_healthy_false(self):
        """Edges configured with initial_healthy=False start excluded."""
        cfg = json.loads(json.dumps(POLICY_CONFIG))
        cfg["edges"]["e1"]["initial_healthy"] = False
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json",
                                         delete=False, encoding="utf-8") as f:
            json.dump(cfg, f)
            path = f.name
        try:
            policy, edges = load_policy(path)
            self.assertFalse(edges["e1"].healthy)
            rcode, answers, info = policy.resolve("10.26.10.10", "cdn.lab.test", QTYPE_A, QCLASS_IN)
            self.assertEqual(rcode, RCODE_OK)
            self.assertEqual(info["selected"], "e2")
            self.assertEqual(answers, ["10.26.120.10"])
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
