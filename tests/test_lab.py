"""Cross-platform checks. These do not substitute for Ubuntu integration evidence."""

import copy
from contextlib import nullcontext
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("lab", Path(__file__).resolve().parents[1] / "scripts" / "lab.py")
lab = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lab)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.config = lab.load_config()

    def test_proposal_addresses(self):
        expected = {"c1": "10.26.10.10/24", "c2": "10.26.20.10/24", "c3": "10.26.30.10/24",
                    "e1": "10.26.110.10/24", "e2": "10.26.120.10/24", "e3": "10.26.130.10/24",
                    "origin": "10.26.40.10/24", "dns": "10.26.40.53/24"}
        self.assertEqual({k: v["address"] for k, v in self.config["hosts"].items()}, expected)

    def test_reject_duplicate_service_address(self):
        self.config["hosts"]["dns"]["address"] = self.config["hosts"]["origin"]["address"]
        with self.assertRaises(lab.LabError):
            lab.validate_config(self.config)

    def test_reject_host_outside_lan(self):
        self.config["hosts"]["c1"]["address"] = "10.26.20.12/24"
        with self.assertRaises(lab.LabError):
            lab.validate_config(self.config)

    def test_reject_gateway_as_host(self):
        self.config["hosts"]["c1"]["address"] = "10.26.10.1/24"
        with self.assertRaises(lab.LabError):
            lab.validate_config(self.config)

    def test_reject_overlapping_lans(self):
        self.config["lans"]["c20"]["network"] = "10.26.10.0/25"
        with self.assertRaises(lab.LabError):
            lab.validate_config(self.config)

    def test_reject_unsafe_interface_name(self):
        self.config["lans"]["bad;name"] = self.config["lans"].pop("c10")
        with self.assertRaises(lab.LabError):
            lab.validate_config(self.config)

    def test_mutations_stay_inside_lab_namespaces(self):
        for command in lab.topology_commands(self.config):
            self.assertEqual(command[:3], ["ip", "netns", "exec"])
            self.assertTrue(command[3].startswith("mcdn26-"))
            self.assertNotIn("iptables", command)
            self.assertNotIn("nft", command)

    def test_remote_routes_have_correct_next_hops(self):
        commands = lab.topology_commands(self.config)
        for network in ("10.26.40.0/24", "10.26.110.0/24", "10.26.120.0/24", "10.26.130.0/24"):
            self.assertIn(lab.inside("r1", "ip", "route", "add", network, "via", "10.26.254.2"), commands)
        for network in ("10.26.10.0/24", "10.26.20.0/24", "10.26.30.0/24"):
            self.assertIn(lab.inside("r2", "ip", "route", "add", network, "via", "10.26.254.1"), commands)


class LifecycleTests(unittest.TestCase):
    def test_cleanup_refuses_replaced_namespace_before_any_mutation(self):
        state = {"namespaces": {"mcdn26-fabric": [1, 10], "mcdn26-r1": [1, 11]}}
        with patch.object(lab, "namespace_identity", side_effect=[[1, 10], [1, 99]]), patch.object(lab, "run") as runner:
            with self.assertRaises(lab.LabError):
                lab.cleanup(state)
            runner.assert_not_called()

    def test_collision_does_not_create_or_delete_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(lab, "STATE", Path(directory) / "state.json"), \
                 patch.object(lab, "locked", return_value=nullcontext()), \
                 patch.object(lab, "container_info", return_value={}), \
                 patch.object(lab, "namespace_identity", return_value=[1, 1]), \
                 patch.object(lab, "run") as runner:
                with self.assertRaises(lab.LabError):
                    lab.up(lab.load_config())
                runner.assert_not_called()

    def test_partial_setup_invokes_scoped_cleanup(self):
        calls = []
        def runner(command, **kwargs):
            calls.append(command)
            if command == ["ip", "netns", "add", "mcdn26-r1"]:
                raise lab.LabError("simulated kernel failure")
            return subprocess.CompletedProcess(command, 0, "", "")
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(lab, "STATE", Path(directory) / "state.json"), \
                 patch.object(lab, "locked", return_value=nullcontext()), \
                 patch.object(lab, "container_info", return_value={}), \
                 patch.object(lab, "namespace_identity", side_effect=[None] * 11 + [[1, 10]]), \
                 patch.object(lab, "run", side_effect=runner), \
                 patch.object(lab, "cleanup") as cleanup:
                with self.assertRaises(lab.LabError):
                    lab.up(lab.load_config())
                state = cleanup.call_args.args[0]
                self.assertEqual(state["namespaces"], {"mcdn26-fabric": [1, 10]})
                self.assertFalse(state["ready"])

    def test_verify_rejects_recreated_container(self):
        state = {"ready": True, "config_hash": lab.hashlib.sha256(lab.CONFIG.read_bytes()).hexdigest(),
                 "containers": {"c1": {"id": "old", "pid": 1}}}
        with patch.object(lab, "locked", return_value=nullcontext()), \
             patch.object(lab, "read_state", return_value=state), \
             patch.object(lab, "container_info", return_value={"c1": {"id": "new", "pid": 2}}), \
             patch.object(lab, "run") as runner:
            with self.assertRaisesRegex(lab.LabError, "restarted/recreated"):
                lab.verify(lab.load_config(), Path("unused"))
            runner.assert_not_called()

    def test_down_without_state_is_noop(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(lab, "STATE", Path(directory) / "state.json"), \
                 patch.object(lab, "locked", return_value=nullcontext()), \
                 patch.object(lab, "run") as runner:
                lab.down()
                runner.assert_not_called()

    def test_subprocess_receives_literal_arguments(self):
        result = subprocess.CompletedProcess([], 0, "", "")
        with patch.object(lab.subprocess, "run", return_value=result) as runner:
            lab.run(["ip", "example;not-a-shell-command"])
        self.assertEqual(runner.call_args.args[0], ["ip", "example;not-a-shell-command"])
        self.assertNotIn("shell", runner.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
