"""Phase 5 checks that need no lab: shaping plan, run matrix, failure injector, analysis."""

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lab = load("lab", "scripts/lab.py")
experiment = load("experiment", "scripts/experiment.py")

from src.dns_redirector import server  # noqa: E402


class ShapingTests(unittest.TestCase):
    def setUp(self):
        self.profiles = lab.load_profiles()

    def test_profiles_match_experiment_plan(self):
        self.assertEqual(self.profiles["profiles"], {
            "N1": {"e1": 1, "e2": 3, "e3": 5, "origin": 10},
            "N2": {"e1": 5, "e2": 10, "e3": 20, "origin": 50},
            "N3": {"e1": 10, "e2": 20, "e3": 40, "origin": 100},
        })

    def test_links_match_topology(self):
        config = lab.load_config()
        for service, link in self.profiles["links"].items():
            host = config["hosts"][service]
            self.assertEqual(link["device"], host["lan"])
            self.assertEqual(link["address"] + "/24", host["address"])
            self.assertEqual(config["lans"][host["lan"]]["router"], self.profiles["router"])

    def test_every_link_delayed_both_ways(self):
        commands = [" ".join(c) for c in lab.shaping_commands(self.profiles, "N2")]
        for service, delay in self.profiles["profiles"]["N2"].items():
            dev = self.profiles["links"][service]["device"]
            netem = [c for c in commands if f"netem delay {delay}ms" in c
                     and (f"dev {dev} " in c or f"dev ifb{dev} " in c)]
            self.assertEqual(len(netem), 2, service)  # egress band + ingress IFB

    def test_dns_not_matched_on_origin_lan(self):
        commands = [" ".join(c) for c in lab.shaping_commands(self.profiles, "N1")]
        s40 = [c for c in commands if "dev s40" in c and "filter" in c]
        self.assertEqual(len(s40), 2)
        for c in s40:
            self.assertIn("10.26.40.10/32", c)
            self.assertNotIn("10.26.40.53", c)
        # Unmatched traffic defaults to the undelayed band.
        prio = next(c for c in commands if "dev s40 root" in c)
        self.assertTrue(prio.endswith(" ".join(["1"] * 16)))

    def test_all_commands_run_on_r2(self):
        for command in lab.shaping_commands(self.profiles, "N3") + lab.unshaping_commands(self.profiles):
            self.assertEqual(command[:4], ["ip", "netns", "exec", "mcdn26-r2"])

    def test_unknown_profile(self):
        with self.assertRaises(lab.LabError):
            lab.shaping_commands(self.profiles, "N9")


class MatrixTests(unittest.TestCase):
    def test_counts(self):
        runs = experiment.matrix()
        self.assertEqual(len(runs), 117)
        modes = {}
        for r in runs:
            modes[r["mode"]] = modes.get(r["mode"], 0) + 1
        self.assertEqual(modes, {"direct": 27, "cdn": 81, "fail": 9})
        self.assertEqual(len({r["run_id"] for r in runs}), 117)

    def test_order_is_fixed(self):
        self.assertEqual([r["run_id"] for r in experiment.matrix()],
                         [r["run_id"] for r in experiment.matrix()])

    def test_failure_runs(self):
        fails = [r for r in experiment.matrix() if r["mode"] == "fail"]
        self.assertTrue(all(r["skew"] == 0.8 and r["capacity_pct"] == 20 and r["fail_at"] == 5000
                            for r in fails))

    def test_spec(self):
        s = experiment.spec("cdn", 0.8, 42, 20, "N1")
        self.assertEqual(s["run_id"], "cdn-z0.8-s42-c20-N1")
        self.assertEqual(s["schedule"], "data/schedules/s42-0.8.json")
        self.assertEqual(sum(s["expected_attempts"].values()), 10000)
        d = experiment.spec("direct", 1.0, 137, None, "N3")
        self.assertEqual(d["run_id"], "direct-z1.0-s137-N3")
        self.assertIsNone(d["capacity_pct"])
        small = experiment.spec("fail", 0.8, 42, 20, "N1", limit=100)
        self.assertEqual(small["expected_attempts"], {"c1": 100, "c2": 100, "c3": 100})
        self.assertEqual(small["fail_at"], 150)
        self.assertTrue(small["run_id"].endswith("-L100"))

    def test_spec_rejects_missing_capacity(self):
        with self.assertRaises(experiment.RunError):
            experiment.spec("cdn", 0.8, 42, None, "N1")

    def test_run_id_formats(self):
        """run_id omits capacity in direct mode and appends -L<limit> when set."""
        self.assertEqual(experiment.run_id("direct", 0.6, 42, None, "N2"), "direct-z0.6-s42-N2")
        self.assertEqual(experiment.run_id("cdn", 0.8, 42, 50, "N1"), "cdn-z0.8-s42-c50-N1")
        self.assertEqual(experiment.run_id("fail", 0.8, 42, 20, "N3", limit=50), "fail-z0.8-s42-c20-N3-L50")

    def test_spec_rejects_unknown_mode_and_profile(self):
        """spec raises RunError on unknown mode or delay profile."""
        with self.assertRaises(experiment.RunError):
            experiment.spec("invalid", 0.8, 42, 20, "N1")
        with self.assertRaises(experiment.RunError):
            experiment.spec("cdn", 0.8, 42, 20, "N99")


class InjectorTests(unittest.TestCase):
    def test_incremental_count_and_trigger(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / f"c{i}.jsonl" for i in (1, 2, 3)]
            injector = experiment.FailureInjector(paths, 5)
            self.assertEqual(injector.count(), 0)  # files not created yet
            paths[0].write_text("{}\n{}\n")
            paths[1].write_text("{}\n")
            self.assertEqual(injector.count(), 3)
            with open(paths[0], "a") as f:
                f.write("{}\n")
            self.assertEqual(injector.count(), 4)
            paths[2].write_text("{}\n")
            calls = []
            fake = type("R", (), {"returncode": 0, "stderr": ""})()
            with patch.object(experiment, "sh", side_effect=lambda c, **k: calls.append(c) or fake):
                injector.run()
            self.assertEqual(injector.trigger["observed_completions"], 5)
            self.assertEqual(calls, [["ip", "netns", "exec", "mcdn26-fabric",
                                      "ip", "link", "set", "pe1", "down"]])


def record(client, seq, t, *, dest, ok=True, cache="HIT", error=""):
    return {"run_id": "r", "client": client, "sequence": seq, "global_sequence": seq,
            "request_id": f"r-{client}-{seq:05d}", "destination_ip": dest, "start_unix": t - 0.01,
            "end_unix": t, "success": ok, "error": error, "http_status": 200 if ok else 0,
            "cache_status": cache if ok else "", "connection_reused": False,
            "http_duration_ms": 10.0, "dns_server": "", "dns_duration_ms": 0.0, "hash_ok": True if ok else None}


class AnalysisTests(unittest.TestCase):
    def test_failure_timeline(self):
        e1, e2 = experiment.EDGES["e1"], experiment.EDGES["e2"]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "failure-trigger.json").write_text(json.dumps(
                {"unplugged_unix": 100.0, "returncode": 0, "observed_completions": 5000}))
            events = [
                {"t": 99.0, "event": "query", "client": "10.26.10.10", "rcode": 0, "answers": [e1]},
                {"t": 100.5, "event": "probe", "edge": "e1", "ok": False},
                {"t": 101.0, "event": "query", "client": "10.26.10.10", "rcode": 0, "answers": [e1]},
                {"t": 103.5, "event": "health", "edge": "e1", "state": "excluded"},
                {"t": 105.0, "event": "query", "client": "10.26.10.10", "rcode": 0, "answers": [e2]},
            ]
            (out / "dns-events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
            records = [record("c1", 0, 99.5, dest=e1),
                       record("c1", 1, 103.0, dest=e1, ok=False, error="TimeoutError: timed out"),
                       record("c1", 2, 105.2, dest=e2, cache="MISS")]
            t = experiment.failure_timeline(out, records)
            self.assertEqual(t["first_failed_probe_ms"], 500.0)
            self.assertEqual(t["exclusion_ms"], 3500.0)
            self.assertEqual(t["first_fallback_dns_answer_ms"], 5000.0)
            self.assertAlmostEqual(t["first_c1_fallback_success_ms"], 5200.0, places=1)
            self.assertEqual(t["e1_answers_after_stop_before_exclusion"], 1)
            self.assertEqual(t["c1_failures_after_stop"], 1)
            self.assertEqual(t["c1_failure_kinds_after_stop"], {"TimeoutError": 1})

    def test_analyse_flags_missing_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            meta = {"run_id": "r", "mode": "cdn", "expected_attempts": {"c1": 2, "c2": 1, "c3": 1},
                    "client_exit_codes": {"c1": 0, "c2": 0, "c3": 0},
                    "rtt": {k: {"ok": True} for k in ("e1", "e2", "e3", "origin", "dns")}}
            (out / "metadata.json").write_text(json.dumps(meta))
            e = experiment.EDGES
            (out / "c1.jsonl").write_text(json.dumps(record("c1", 0, 1.0, dest=e["e1"], cache="MISS")) + "\n")
            (out / "c2.jsonl").write_text(json.dumps(record("c2", 0, 1.0, dest=e["e2"], cache="MISS")) + "\n")
            (out / "c3.jsonl").write_text(json.dumps(record("c3", 0, 1.0, dest=e["e3"])) + "\n")
            (out / "dns-events.jsonl").write_text('{"event": "start"}\n')
            origin = [{"http_x_request_id": f"r-c{i}-00000", "status": 200, "body_bytes_sent": 65536,
                       "http_if_none_match": ""} for i in (1, 2)]
            (out / "origin-access.jsonl").write_text("".join(json.dumps(o) + "\n" for o in origin))
            report, validation = experiment.analyse(out)
            self.assertFalse(validation["valid"])
            self.assertEqual(validation["reasons"], ["c1: 1 attempt records, expected 2"])
            self.assertEqual(report["origin"]["requests"], 2)
            self.assertEqual(validation["warnings"], [])  # 2 origin requests = 2 MISSes
            self.assertTrue((out / "summary.json").exists())

    def test_failure_timeline_missing_or_failed_trigger(self):
        """failure_timeline returns an error dict if trigger is missing or failed."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            self.assertIn("error", experiment.failure_timeline(out, []))
            (out / "failure-trigger.json").write_text(json.dumps({"returncode": 1, "unplugged_unix": 10.0}))
            self.assertIn("error", experiment.failure_timeline(out, []))

    def test_analyse_flags_duplicate_ids_exit_code_and_rtt(self):
        """analyse rejects duplicate request IDs, non-zero exit codes, and failed RTTs."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            meta = {"run_id": "r", "mode": "direct", "expected_attempts": {"c1": 2, "c2": 0, "c3": 0},
                    "client_exit_codes": {"c1": 1, "c2": 0, "c3": 0},
                    "rtt": {k: {"ok": k != "origin"} for k in ("e1", "e2", "e3", "origin", "dns")}}
            (out / "metadata.json").write_text(json.dumps(meta))
            dup = record("c1", 0, 1.0, dest=experiment.ORIGIN_IP, cache="")
            (out / "c1.jsonl").write_text(json.dumps(dup) + "\n" + json.dumps(dup) + "\n")
            (out / "origin-access.jsonl").write_text(json.dumps(
                {"http_x_request_id": "r-c1-00000", "status": 200, "body_bytes_sent": 65536}) + "\n")
            _, validation = experiment.analyse(out)
            self.assertFalse(validation["valid"])
            self.assertIn("duplicate request IDs", validation["reasons"])
            self.assertIn("c1 exited with 1", validation["reasons"])
            self.assertIn("RTT check failed before replay", validation["reasons"])


class EventLogTests(unittest.TestCase):
    def test_query_and_health_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            events = server.EventLog(path)
            policy, edges = server.load_policy(ROOT / "configs" / "dns" / "policy.json")
            dns = server.DNSServer(policy, events=events)
            query = (b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
                     + server.encode_name("cdn.lab.test") + b"\x00\x01\x00\x01")
            self.assertIsNotNone(dns.handle_query(query, ("10.26.10.10", 5353)))
            monitor = server.HealthMonitor(edges, timeout=0.05, events=events)
            edges["e1"].address = "127.0.0.1"
            edges["e1"].port = 9  # nothing listens: every probe fails
            for _ in range(3):
                monitor._probe(edges["e1"])
            events.close()
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(rows[0]["event"], "query")
            self.assertEqual(rows[0]["answers"], ["10.26.110.10"])
            self.assertEqual(rows[0]["healthy"], ["e1", "e2", "e3"])
            self.assertEqual([r["event"] for r in rows[1:]], ["probe", "probe", "probe", "health"])
            self.assertEqual(rows[-1], {**rows[-1], "edge": "e1", "state": "excluded"})
            self.assertTrue(all("t" in r and "mono" in r for r in rows))


if __name__ == "__main__":
    unittest.main()
