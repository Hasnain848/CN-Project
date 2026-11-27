#!/usr/bin/env python3
"""Phase 1 Linux namespace lab. Standard library only; plan/tests work on Windows."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "configs" / "topology.json"
RUNTIME = Path("/run/minicdn26")
STATE = RUNTIME / "state.json"
SHAPING = RUNTIME / "shaping.json"
PROFILES = ROOT / "configs" / "delay_profiles.json"
DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]


class LabError(RuntimeError):
    pass


def run(args, *, check=True, timeout=30):
    result = subprocess.run([str(x) for x in args], capture_output=True,
                            text=True, timeout=timeout)
    if check and result.returncode:
        raise LabError(f"{shlex.join([str(x) for x in args])}\n{result.stderr or result.stdout}")
    return result


def load_config():
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    validate_config(config)
    return config


def validate_config(config):
    if config["project"] != "minicdn26" or config["prefix"] != "mcdn26":
        raise LabError("Project and namespace prefix must remain minicdn26 / mcdn26.")
    required = {"c1", "c2", "c3", "e1", "e2", "e3", "origin", "dns"}
    if set(config["hosts"]) != required:
        raise LabError("Expected exactly the eight proposal hosts.")
    networks = [ipaddress.ip_network(config["transit"]["network"])]
    addresses = set()
    for router in ("r1", "r2"):
        interface = ipaddress.ip_interface(config["transit"][router])
        if interface.network != networks[0] or interface.ip in addresses:
            raise LabError("Invalid or duplicate transit address.")
        addresses.add(interface.ip)
    for name, lan in config["lans"].items():
        if not re.fullmatch(r"[a-z][a-z0-9]{0,7}", name) or lan["router"] not in ("r1", "r2"):
            raise LabError("Invalid LAN name or router.")
        network = ipaddress.ip_network(lan["network"])
        if network.version != 4 or any(network.overlaps(other) for other in networks):
            raise LabError("LAN networks must be distinct, nonoverlapping IPv4 networks.")
        networks.append(network)
        gateway = ipaddress.ip_interface(lan["gateway"])
        if gateway.network != network or gateway.ip in (network.network_address, network.broadcast_address):
            raise LabError("Gateway does not belong to its LAN.")
        addresses.add(gateway.ip)
    for host in config["hosts"].values():
        lan = config["lans"][host["lan"]]
        interface = ipaddress.ip_interface(host["address"])
        network = ipaddress.ip_network(lan["network"])
        if (interface.network != network or interface.ip in addresses
                or interface.ip in (network.network_address, network.broadcast_address)):
            raise LabError("Host address is duplicated or outside its LAN.")
        addresses.add(interface.ip)


def ip_only(cidr):
    return str(ipaddress.ip_interface(cidr).ip)


def ns(name):
    return "mcdn26-" + name


def inside(name, *args):
    return ["ip", "netns", "exec", ns(name), *args]


def topology_commands(config):
    """Return ordered argv arrays; all new links originate in the isolated fabric."""
    commands = []
    for name in ["fabric", "r1", "r2", *config["hosts"]]:
        commands.append(inside(name, "ip", "link", "set", "lo", "up"))
        # Keep the proof-of-concept IPv4-only, including unnumbered bridge ports.
        for scope in ("all", "default"):
            commands.append(inside(name, "sysctl", "-qw", f"net.ipv6.conf.{scope}.disable_ipv6=1"))
    for router in ("r1", "r2"):
        commands.append(inside(router, "sysctl", "-qw", "net.ipv4.ip_forward=1"))
    commands.append(inside("fabric", "ip", "link", "add", "tr1", "type", "veth", "peer", "name", "tr2"))
    for router, temporary in (("r1", "tr1"), ("r2", "tr2")):
        commands.extend([
            inside("fabric", "ip", "link", "set", temporary, "netns", ns(router)),
            inside(router, "ip", "link", "set", temporary, "name", "t0"),
            inside(router, "ip", "addr", "add", config["transit"][router], "dev", "t0"),
            inside(router, "ip", "link", "set", "t0", "up"),
        ])
    for lan_name, lan in config["lans"].items():
        bridge, port, peer = "b" + lan_name, "p" + lan_name, "v" + lan_name
        router = lan["router"]
        commands.extend([
            inside("fabric", "ip", "link", "add", bridge, "type", "bridge"),
            inside("fabric", "ip", "link", "set", bridge, "up"),
            inside("fabric", "ip", "link", "add", port, "type", "veth", "peer", "name", peer),
            inside("fabric", "ip", "link", "set", port, "master", bridge),
            inside("fabric", "ip", "link", "set", port, "up"),
            inside("fabric", "ip", "link", "set", peer, "netns", ns(router)),
            inside(router, "ip", "link", "set", peer, "name", lan_name),
            inside(router, "ip", "addr", "add", lan["gateway"], "dev", lan_name),
            inside(router, "ip", "link", "set", lan_name, "up"),
        ])
    for name, host in config["hosts"].items():
        port, peer = "p" + name, "v" + name
        lan = config["lans"][host["lan"]]
        commands.extend([
            inside("fabric", "ip", "link", "add", port, "type", "veth", "peer", "name", peer),
            inside("fabric", "ip", "link", "set", port, "master", "b" + host["lan"]),
            inside("fabric", "ip", "link", "set", port, "up"),
            inside("fabric", "ip", "link", "set", peer, "netns", ns(name)),
            inside(name, "ip", "link", "set", peer, "name", "eth0"),
            inside(name, "ip", "addr", "add", host["address"], "dev", "eth0"),
            inside(name, "ip", "link", "set", "eth0", "up"),
            inside(name, "ip", "route", "add", "default", "via", ip_only(lan["gateway"])),
        ])
    for lan in config["lans"].values():
        other = "r2" if lan["router"] == "r1" else "r1"
        commands.append(inside(other, "ip", "route", "add", lan["network"],
                               "via", ip_only(config["transit"][lan["router"]])))
    return commands


def load_profiles():
    return json.loads(PROFILES.read_text(encoding="utf-8"))


def shaping_commands(profiles, name):
    """Return argv arrays that add one delay profile on R2.

    Each shaped link gets the same one-way delay in both directions:
    egress through a prio band holding netem, ingress redirected to an IFB
    device holding netem. Filters match the service address only, so on the
    s40 LAN the origin is delayed and the DNS server (10.26.40.53) is not.
    ARP and other non-IP traffic stays unshaped.
    """
    if name not in profiles["profiles"]:
        raise LabError(f"Unknown delay profile {name!r}; choose from {sorted(profiles['profiles'])}.")
    router = profiles["router"]
    commands = []
    for service, delay in profiles["profiles"][name].items():
        link = profiles["links"][service]
        dev, ifb, address = link["device"], "ifb" + link["device"], link["address"] + "/32"
        netem = ["netem", "delay", f"{delay}ms", "limit", "100000"]
        commands.extend([
            # Egress (R2 -> service): band 1:1 is delayed, everything else uses 1:2.
            inside(router, "tc", "qdisc", "add", "dev", dev, "root", "handle", "1:", "prio",
                   "bands", "2", "priomap", *["1"] * 16),
            inside(router, "tc", "qdisc", "add", "dev", dev, "parent", "1:1", "handle", "10:", *netem),
            inside(router, "tc", "filter", "add", "dev", dev, "parent", "1:", "protocol", "ip", "prio", "1",
                   "u32", "match", "ip", "dst", address, "flowid", "1:1"),
            # Ingress (service -> R2): redirect to an IFB device that delays it.
            inside(router, "ip", "link", "add", ifb, "type", "ifb"),
            inside(router, "ip", "link", "set", ifb, "up"),
            inside(router, "tc", "qdisc", "add", "dev", ifb, "root", "handle", "1:", *netem),
            inside(router, "tc", "qdisc", "add", "dev", dev, "handle", "ffff:", "ingress"),
            inside(router, "tc", "filter", "add", "dev", dev, "parent", "ffff:", "protocol", "ip", "prio", "1",
                   "u32", "match", "ip", "src", address,
                   "action", "mirred", "egress", "redirect", "dev", ifb),
        ])
    return commands


def unshaping_commands(profiles):
    """Return argv arrays that remove all lab shaping from R2 (errors are expected and ignored)."""
    router = profiles["router"]
    commands = []
    for link in profiles["links"].values():
        dev = link["device"]
        commands.extend([
            inside(router, "tc", "qdisc", "del", "dev", dev, "root"),
            inside(router, "tc", "qdisc", "del", "dev", dev, "ingress"),
            inside(router, "ip", "link", "del", "ifb" + dev),
        ])
    return commands


def shaping_snapshot(profiles):
    """Return the text of every qdisc, filter and counter on R2's shaped links."""
    router = profiles["router"]
    parts = []
    for link in profiles["links"].values():
        dev, ifb = link["device"], "ifb" + link["device"]
        for command in (inside(router, "tc", "-s", "qdisc", "show", "dev", dev),
                        inside(router, "tc", "filter", "show", "dev", dev, "parent", "1:"),
                        inside(router, "tc", "filter", "show", "dev", dev, "parent", "ffff:"),
                        inside(router, "tc", "-s", "qdisc", "show", "dev", ifb)):
            result = run(command, check=False)
            parts.append("$ " + shlex.join(command) + "\n" + result.stdout + result.stderr)
    return "\n".join(parts)


def shape(name):
    """Replace R2's shaping with profile `name` ('none' removes it)."""
    profiles = load_profiles()
    with locked():
        if not STATE.exists() or not read_state().get("ready"):
            raise LabError("No ready topology. Run up first.")
        for command in unshaping_commands(profiles):
            run(command, check=False)
        SHAPING.unlink(missing_ok=True)
        if name != "none":
            for command in shaping_commands(profiles, name):
                run(command)
            SHAPING.write_text(json.dumps({"profile": name, "delays_ms": profiles["profiles"][name],
                                           "applied_utc": datetime.now(timezone.utc).isoformat()}) + "\n",
                               encoding="utf-8")
    print(f"R2 shaping set to {name}.")


def require_linux_root():
    if platform.system() != "Linux":
        raise LabError("Run this command inside the Ubuntu VM. Windows supports plan and unit tests only.")
    if os.geteuid() != 0:
        raise LabError("Run with sudo inside the Ubuntu VM.")


@contextmanager
def locked():
    require_linux_root()
    import fcntl
    if RUNTIME.is_symlink():
        raise LabError("Refusing symlinked runtime directory.")
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    if RUNTIME.stat().st_uid != 0 or RUNTIME.stat().st_mode & 0o022:
        raise LabError("Runtime directory must be root-owned and not writable by group/others.")
    with (RUNTIME / "lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def save_state(state):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    temporary.replace(STATE)


def read_state():
    if not STATE.exists():
        raise LabError("No saved topology. Run up first.")
    state = json.loads(STATE.read_text(encoding="utf-8"))
    if state["root"] != str(ROOT):
        raise LabError("This lab belongs to another checkout: " + state["root"])
    return state


def namespace_identity(name):
    path = Path("/run/netns") / name
    if not path.exists():
        return None
    stat = path.stat()
    return [stat.st_dev, stat.st_ino]


def container_info(config):
    """Require local rootful Docker and verify its namespaces exist on this host."""
    services = {}
    for name in config["hosts"]:
        result = run([*DOCKER, "ps", "-q", "--filter", "label=com.docker.compose.project=minicdn26",
                      "--filter", f"label=com.docker.compose.service={name}"])
        ids = result.stdout.split()
        if len(ids) != 1:
            raise LabError(f"Expected one running {name} container. Start the supplied Compose file first.")
        info = json.loads(run([*DOCKER, "inspect", ids[0]]).stdout)[0]
        labels = info["Config"].get("Labels") or {}
        directory = labels.get("com.docker.compose.project.working_dir", "")
        if Path(directory).resolve() != ROOT:
            raise LabError(f"{name} belongs to a different Compose checkout.")
        if info["HostConfig"]["NetworkMode"] != "none" or not info["State"]["Running"]:
            raise LabError(f"{name} must be running with network_mode: none.")
        pid = info["State"]["Pid"]
        process_ns = Path(f"/proc/{pid}/ns/net")
        sandbox = Path(info["NetworkSettings"].get("SandboxKey") or "/nonexistent")
        if not process_ns.exists() or not sandbox.exists() or not os.path.samefile(process_ns, sandbox):
            raise LabError("Docker must run locally inside this VM, not in Docker Desktop or on a remote host.")
        stat = process_ns.stat()
        services[name] = {"id": info["Id"], "pid": pid, "image": info["Image"],
                          "netns": [stat.st_dev, stat.st_ino]}
    if len({tuple(v["netns"]) for v in services.values()}) != len(services):
        raise LabError("Containers must have distinct network namespaces.")
    return services


def cleanup(state):
    # Validate every existing handle before deleting anything. Never adopt by prefix.
    for name, identity in state["namespaces"].items():
        actual = namespace_identity(name)
        if actual is not None and actual != identity:
            raise LabError(f"Namespace ownership changed: {name}; refusing cleanup.")
    # Remove all fabric links explicitly, so lingering namespace users cannot retain the lab links.
    fabric = ns("fabric")
    if namespace_identity(fabric):
        links = json.loads(run(inside("fabric", "ip", "-j", "link", "show")).stdout)
        for link in links:
            if link["ifname"] != "lo":
                run(inside("fabric", "ip", "link", "delete", link["ifname"]))
    # Transit endpoints moved out of fabric. Their deletion also removes the peer.
    if namespace_identity(ns("r1")):
        links = json.loads(run(inside("r1", "ip", "-j", "link", "show")).stdout)
        for link in links:
            if link["ifname"] != "lo":
                run(inside("r1", "ip", "link", "delete", link["ifname"]))
    if namespace_identity(ns("r2")):
        links = json.loads(run(inside("r2", "ip", "-j", "link", "show")).stdout)
        for link in links:
            if link["ifname"] != "lo":
                run(inside("r2", "ip", "link", "delete", link["ifname"]))
    for name in reversed(list(state["namespaces"])):
        if namespace_identity(name):
            run(["ip", "netns", "delete", name])
    STATE.unlink(missing_ok=True)


def up(config):
    with locked():
        if STATE.exists():
            raise LabError("Saved topology exists. Use verify, or down then up to rebuild after container changes.")
        containers = container_info(config)
        names = ["fabric", "r1", "r2", *config["hosts"]]
        for name in names:
            if namespace_identity(ns(name)) is not None:
                raise LabError(f"Namespace collision: {ns(name)}. No existing resources were changed.")
        for name, item in containers.items():
            links = json.loads(run(["nsenter", "-t", str(item["pid"]), "-n", "ip", "-j", "link"]).stdout)
            if {link["ifname"] for link in links} != {"lo"}:
                raise LabError(f"{name} already has interfaces. Recreate the placeholder containers first.")
        state = {"root": str(ROOT), "config_hash": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
                 "created_utc": datetime.now(timezone.utc).isoformat(), "containers": containers,
                 "namespaces": {}, "ready": False}
        save_state(state)
        try:
            for name in names:
                if name in containers:
                    run(["ip", "netns", "attach", ns(name), str(containers[name]["pid"])])
                else:
                    run(["ip", "netns", "add", ns(name)])
                state["namespaces"][ns(name)] = namespace_identity(ns(name))
                save_state(state)
            for command in topology_commands(config):
                run(command)
            state["ready"] = True
            save_state(state)
        except (Exception, KeyboardInterrupt):
            try:
                cleanup(state)
            except Exception as error:
                print(f"Cleanup incomplete; state retained for down: {error}", file=sys.stderr)
            raise
    print("Topology configured. Run verify to collect routing evidence.")


def down():
    with locked():
        if not STATE.exists():
            print("No saved topology; nothing changed.")
            return
        cleanup(read_state())
        SHAPING.unlink(missing_ok=True)  # the IFB devices and qdiscs went with mcdn26-r2
    print("Lab topology removed. Containers are still running; Compose manages their lifecycle.")


def probe(output):
    """Exercise kernel features in a disposable, isolated namespace."""
    with locked():
        name = ns("probe")
        if namespace_identity(name):
            raise LabError("Probe namespace already exists; refusing to reuse it.")
        records = []
        identity = None
        passed = False
        try:
            run(["ip", "netns", "add", name])
            identity = namespace_identity(name)
            commands = [
                inside("probe", "ip", "link", "add", "br0", "type", "bridge"),
                inside("probe", "ip", "link", "add", "v0", "type", "veth", "peer", "name", "v1"),
                inside("probe", "ip", "link", "set", "v0", "master", "br0"),
                inside("probe", "ip", "link", "set", "v0", "up"),
                inside("probe", "ip", "link", "add", "ifb0", "type", "ifb"),
                inside("probe", "ip", "link", "set", "ifb0", "up"),
                inside("probe", "tc", "qdisc", "add", "dev", "v0", "root", "netem", "delay", "1ms"),
                inside("probe", "tc", "qdisc", "add", "dev", "v0", "handle", "ffff:", "ingress"),
                inside("probe", "tc", "filter", "add", "dev", "v0", "parent", "ffff:", "protocol", "ip",
                       "u32", "match", "u32", "0", "0", "action", "mirred", "egress", "redirect", "dev", "ifb0"),
                inside("probe", "tc", "qdisc", "add", "dev", "ifb0", "root", "netem", "delay", "1ms"),
                inside("probe", "sysctl", "-qw", "net.ipv4.ip_forward=1"),
                inside("probe", "tc", "-s", "qdisc", "show"),
                inside("probe", "tc", "filter", "show", "dev", "v0", "parent", "ffff:"),
            ]
            for command in commands:
                result = run(command, check=False)
                records.append({"command": command, "returncode": result.returncode,
                                "stdout": result.stdout, "stderr": result.stderr})
                if result.returncode:
                    raise LabError("Kernel capability probe failed: " + shlex.join(command))
            passed = True
        finally:
            if identity is not None and namespace_identity(name) == identity:
                run(["ip", "netns", "delete", name])
            if output:
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(json.dumps({"passed": passed, "checks": records}, indent=2) + "\n", encoding="utf-8")
    print("Namespace, bridge, veth, forwarding, netem, and ingress IFB probe passed.")


def verify(config, output):
    with locked():
        state = read_state()
        if not state["ready"] or state["config_hash"] != hashlib.sha256(CONFIG.read_bytes()).hexdigest():
            raise LabError("Incomplete or changed topology: run down then up.")
        current = container_info(config)
        if current != state["containers"]:
            raise LabError("Containers restarted/recreated. Run down then up to attach their current namespaces.")
        for name, identity in state["namespaces"].items():
            if namespace_identity(name) != identity:
                raise LabError(f"Namespace missing or replaced: {name}")
        output.mkdir(parents=True, exist_ok=False)
        records, failures = [], []

        def capture(label, command):
            result = run(command, check=False)
            records.append({"label": label, "command": command, "returncode": result.returncode,
                            "stdout": result.stdout, "stderr": result.stderr})
            if result.returncode:
                failures.append(label)
            return result

        try:
            for name in ["fabric", "r1", "r2", *config["hosts"]]:
                capture(name + "-addresses", inside(name, "ip", "-j", "addr", "show"))
                capture(name + "-routes", inside(name, "ip", "-j", "route", "show"))
                if name in config["hosts"]:
                    result = capture(name + "-interfaces", inside(name, "ip", "-j", "link", "show"))
                    if result.returncode == 0 and {x["ifname"] for x in json.loads(result.stdout)} != {"lo", "eth0"}:
                        failures.append(name + "-unexpected-interface")
            for client in ("c1", "c2", "c3"):
                for server in ("e1", "e2", "e3", "origin", "dns"):
                    address = ip_only(config["hosts"][server]["address"])
                    capture(f"{client}-to-{server}", inside(client, "ping", "-n", "-c", "2", "-W", "2", address))
            address = ip_only(config["hosts"]["origin"]["address"])
            result = capture("c1-origin-traceroute", inside("c1", "traceroute", "-n", "-I", "-q", "1", "-w", "2", "-m", "6", address))
            hops = [line.split()[1] for line in result.stdout.splitlines()
                    if re.match(r"^\s*\d+\s+\S+", line)]
            expected = [ip_only(config["lans"]["c10"]["gateway"]), ip_only(config["transit"]["r2"]), address]
            if hops != expected:
                failures.append("expected-two-router-traceroute")
            # Negative checks demonstrate that neither router has a working bypass.
            for router in ("r1", "r2"):
                run(inside(router, "sysctl", "-qw", "net.ipv4.ip_forward=0"))
                try:
                    for client in ("c1", "c2", "c3"):
                        command = inside(client, "ping", "-n", "-c", "1", "-W", "1", address)
                        result = run(command, check=False)
                        records.append({"label": router + "-disabled-" + client, "command": command,
                                        "returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr})
                        if result.returncode != 1:
                            failures.append(router + "-bypass-" + client)
                finally:
                    run(inside(router, "sysctl", "-qw", "net.ipv4.ip_forward=1"))
            capture("restored-reachability", inside("c1", "ping", "-n", "-c", "2", "-W", "2", address))
        except (Exception, KeyboardInterrupt) as error:
            failures.append(str(error))
            raise
        finally:
            evidence = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), "state": state,
                        "checks": records, "failures": failures, "passed": not failures}
            (output / "verification.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
            (output / "transcript.txt").write_text("\n\n".join(
                f"{r['label']}\n$ {shlex.join(r['command'])}\n{r['stdout']}{r['stderr']}" for r in records), encoding="utf-8")
        if failures:
            raise LabError("Verification failed: " + ", ".join(failures))
    print(f"Routing checks passed; evidence saved to {output}")


def doctor(output):
    checks = []
    def record(name, passed, detail):
        checks.append({"name": name, "passed": passed, "detail": detail})
    linux = platform.system() == "Linux"
    record("linux", linux, platform.platform())
    record("python", sys.version_info >= (3, 10), sys.version)
    for tool in ("docker", "ip", "tc", "nsenter", "sysctl", "ping", "traceroute",
                 "tcpdump", "curl", "dig", "iperf3", "editcap", "modprobe"):
        record(tool, shutil.which(tool) is not None, shutil.which(tool))
    if linux:
        record("root", os.geteuid() == 0, "Use sudo for complete capability checks.")
        for name, command in [
            ("os", ["cat", "/etc/os-release"]),
            ("docker-daemon", [*DOCKER, "info", "--format", "{{json .}}"]),
            ("compose", [*DOCKER, "compose", "version"]),
            ("ip-version", ["ip", "-V"]), ("tc-version", ["tc", "-V"]),
            ("tcpdump-version", ["tcpdump", "--version"]),
            ("ifb-module", ["modprobe", "--dry-run", "ifb"]),
        ]:
            if shutil.which(command[0]):
                result = run(command, check=False)
                record(name, result.returncode == 0, result.stdout + result.stderr)
    report = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), "checks": checks,
              "passed": all(item["passed"] for item in checks),
              "note": "Read-only inventory; up/verify and an actual IFB/netem probe are still required."}
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["plan", "doctor", "probe", "up", "down", "verify", "shape"])
    parser.add_argument("profile", nargs="?",
                        help="shape only: N1, N2, N3, none (remove), show (print), or plan (print commands)")
    parser.add_argument("--output", type=Path, help="doctor/probe JSON file or new verify evidence directory")
    args = parser.parse_args()
    config = load_config()
    if args.command == "plan":
        print("# Review only: namespace creation/attachment and ownership checks are performed by up.")
        for command in topology_commands(config):
            print(shlex.join(command))
    elif args.command == "doctor":
        return doctor(args.output)
    elif args.command == "probe":
        probe(args.output)
    elif args.command == "up":
        up(config)
    elif args.command == "down":
        down()
    elif args.command == "shape":
        if args.profile is None:
            raise LabError("shape needs a profile: N1, N2, N3, none, show or plan.")
        profiles = load_profiles()
        if args.profile == "plan":
            for name in sorted(profiles["profiles"]):
                print(f"# {name}")
                for command in shaping_commands(profiles, name):
                    print(shlex.join(command))
        elif args.profile == "show":
            print(SHAPING.read_text(encoding="utf-8") if SHAPING.exists() else "No lab shaping recorded.")
            print(shaping_snapshot(profiles))
        else:
            shape(args.profile)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        verify(config, args.output or ROOT / "results" / ("phase1-" + stamp))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (LabError, OSError, subprocess.TimeoutExpired, ValueError, KeyError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
