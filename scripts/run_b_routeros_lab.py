import argparse
from datetime import datetime
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import time


PROMPT = re.compile(r"\[admin@[^]\n]+\]\s*>\s*$")
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-Z\\-_])")
ROUTERS = {
    "R1": ("10.12.0.1", "192.168.10.1", "1.1.1.1", "192.168.20.0/24", "10.12.0.2"),
    "R2": ("10.12.0.2", "192.168.20.1", "2.2.2.2", "192.168.10.0/24", "10.12.0.1"),
}
CHECKS = {
    "routes": "/ip/route/print detail without-paging",
    "neighbors": "/routing/ospf/neighbor/print detail without-paging",
    "interface": "/routing/ospf/interface/print detail without-paging",
    "config": "/routing/ospf/export terse",
    "addresses": "/ip/address/print detail without-paging",
}


def run(*argv, check=True):
    return subprocess.run(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=check)


def save(path, value):
    path.write_text(value.strip() + "\n", encoding="utf-8")


def clean(raw):
    return ANSI.sub("", raw.decode("utf-8", "replace")).replace("\r", "").replace("\x08", "")


class Router:
    def __init__(self, name, endpoint):
        self.name = name
        self.endpoint = endpoint
        self.serial = socket.socket(socket.AF_UNIX)
        self.serial.settimeout(0.4)

    def send(self, line):
        self.serial.sendall(line.encode("ascii") + b"\r")

    def receive(self, timeout):
        end = time.monotonic() + timeout
        raw = b""
        while time.monotonic() < end:
            try:
                chunk = self.serial.recv(65536)
            except TimeoutError:
                continue
            if not chunk:
                raise RuntimeError(f"{self.name}: console closed")
            raw += chunk
            output = clean(raw)
            if PROMPT.search(output):
                return output
        return clean(raw)

    def login(self):
        end = time.monotonic() + 100
        while True:
            try:
                self.serial.connect(str(self.endpoint))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() >= end:
                    raise
                time.sleep(0.25)
        password = secrets.token_hex(12) + "Aa1!"
        self.send("")
        output = ""
        while time.monotonic() < end:
            value = self.receive(2)
            if value:
                output = (output + value)[-4000:]
            if PROMPT.search(output):
                return
            tail = output.strip().splitlines()[-1].lower() if output.strip() else ""
            if re.search(r"login:\s*$", tail):
                self.send("admin+ct160w200h")
            elif re.search(r"password[:>]\s*$", tail):
                if any(word in tail for word in ("new", "repeat", "confirm", "retype")):
                    self.send(password)
                else:
                    self.send("")
            elif "software license" in tail and ("?" in tail or "[y/n]" in tail):
                self.send("n")
            elif not value and not output:
                self.send("")
            else:
                continue
            output = ""
        raise RuntimeError(f"{self.name}: login timed out near {output.replace(password, '[hidden]')[-500:]!r}")

    def command(self, cmd, timeout=20):
        self.send(cmd)
        output = self.receive(timeout)
        if not PROMPT.search(output):
            raise RuntimeError(f"{self.name}: console timed out on {cmd}\n{output}")
        if re.search(r"(?im)^(failure:|bad command name|expected end of command|syntax error|no such item|invalid value|input does not match)", output):
            raise RuntimeError(f"{self.name}: {cmd}\n{output}")
        return output

    def configure(self):
        transit, lan, router_id, _, _ = ROUTERS[self.name]
        for cmd in (
            f"/system/identity/set name={self.name}",
            f"/ip/address/add address={transit}/24 interface=ether1",
            f"/ip/address/add address={lan}/24 interface=ether2",
            f"/routing/ospf/instance/add name=lab version=2 router-id={router_id}",
            "/routing/ospf/area/add name=backbone area-id=0.0.0.0 instance=lab",
            "/routing/ospf/interface-template/add interfaces=ether1 type=ptp area=backbone comment=transit",
            "/routing/ospf/interface-template/add interfaces=ether2 area=backbone passive",
        ):
            self.command(cmd)


def change_area(router, area):
    cmd = f"/routing/ospf/interface-template/set [find where comment=transit] area={area}"
    return cmd, router.command(cmd)


def wait_state(routers, full):
    end = time.monotonic() + 55
    results = {}
    while time.monotonic() < end:
        for name, router in routers.items():
            neighbors = router.command(CHECKS["neighbors"])
            routes = router.command(CHECKS["routes"])
            _, _, _, prefix, next_hop = ROUTERS[name]
            adjacency = bool(re.search(r'\bstate="?full\b', neighbors, re.I))
            route = any("A" in flags and "o" in flags and destination == prefix
                        and gateway.split("%")[0] == next_hop
                        for flags, destination, gateway in re.findall(
                            r"(?m)^[ \t]*(?:\d+[ \t]+)?([A-Za-z+]+)[ \t]+dst-address=(\S+)[^\n]*?[ \t]gateway=(\S+)",
                            routes,
                        ))
            results[name] = (adjacency, route)
        if all(state == (full, full) for state in results.values()):
            return
        time.sleep(1)
    raise RuntimeError(f"Expected full={full}, observed {results}")


def make_network(lab, pc1, pc2, created):
    for name in (lab, pc1, pc2):
        run("ip", "netns", "add", name)
        created.append(name)
        run("ip", "-n", name, "link", "set", "lo", "up")
    for bridge in ("br1", "br12", "br2"):
        run("ip", "-n", lab, "link", "add", bridge, "type", "bridge")
        run("ip", "-n", lab, "link", "set", bridge, "up")
    for nic, bridge in (("r1wan", "br12"), ("r1lan", "br1"), ("r2wan", "br12"), ("r2lan", "br2")):
        run("ip", "netns", "exec", lab, "ip", "tuntap", "add", "dev", nic, "mode", "tap")
        run("ip", "-n", lab, "link", "set", nic, "master", bridge)
        run("ip", "-n", lab, "link", "set", nic, "up")
    for index, pc in enumerate((pc1, pc2), 1):
        veth = f"vpc{index}"
        run("ip", "-n", lab, "link", "add", veth, "type", "veth", "peer", "name", "eth0", "netns", pc)
        run("ip", "-n", lab, "link", "set", veth, "master", f"br{index}")
        run("ip", "-n", lab, "link", "set", veth, "up")
        run("ip", "-n", pc, "addr", "add", f"192.168.{index}0.10/24", "dev", "eth0")
        run("ip", "-n", pc, "link", "set", "eth0", "up")
        run("ip", "-n", pc, "route", "add", "default", "via", f"192.168.{index}0.1")


def boot(lab, name, endpoint, image, stderr):
    index = name[-1]
    nic = name.lower()
    args = ["ip", "netns", "exec", lab, "qemu-system-x86_64", "-accel", "tcg", "-m", "512", "-smp", "1",
            "-display", "none", "-monitor", "none", "-serial", f"unix:{endpoint},server=on,wait=off",
            "-drive", f"file={image},format=raw,if=ide,snapshot=on"]
    for offset, suffix in enumerate(("wan", "lan"), 1):
        args += ["-netdev", f"tap,id={suffix},ifname={nic}{suffix},script=no,downscript=no",
                 "-device", f"virtio-net-pci,netdev={suffix},mac=52:54:00:12:0{index}:0{offset},addr=0x{4+offset:x}"]
    return subprocess.Popen(args, stdout=stderr, stderr=stderr)


def ping(namespace, target, count):
    return run("ip", "netns", "exec", namespace, "ping", "-c", str(count), "-W", "2", target, check=False)


def capture(directory, routers, pc1, pc2, healthy):
    directory.mkdir()
    save(directory / "captured-at.txt", datetime.now().astimezone().isoformat())
    for name, router in routers.items():
        for key, cmd in CHECKS.items():
            value = router.command(cmd)
            save(directory / f"{name}-{key}.txt", value)
    direct = routers["R1"].command("/ping address=10.12.0.2 count=5", timeout=20)
    save(directory / "R1-direct-ping.txt", direct)
    actual = re.search(r"sent=(\d+)\s+received=(\d+)", direct)
    if not actual or actual.groups() != ("5", "5"):
        raise RuntimeError(f"{directory.name}: direct ping control failed")
    for namespace, label, target in ((pc1, "PC1", "192.168.20.10"), (pc2, "PC2", "192.168.10.10")):
        if healthy:
            ping(namespace, target, 1)
        result = ping(namespace, target, 5)
        save(directory / f"{label}-ping.txt", result.stdout)
        save(directory / f"{label}-ping.exit", str(result.returncode))
        match = re.search(r"(\d+) packets transmitted, (\d+)(?: packets)? received", result.stdout)
        expected = (("5", "5"), 0) if healthy else (("5", "0"), 1)
        if not match or (match.groups(), result.returncode) != expected:
            raise RuntimeError(f"{directory.name}/{label}: unexpected ping\n{result.stdout}")
    print(f"Captured {directory.name}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("image", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir()
    names = [f"chr-{secrets.token_hex(3)}-{key}" for key in ("lab", "pc1", "pc2")]
    lab, pc1, pc2 = names
    created = []
    processes = []
    routers = {}
    try:
        save(args.output / "started-at.txt", datetime.now().astimezone().isoformat())
        make_network(lab, pc1, pc2, created)
        with TemporaryDirectory(prefix="chr-") as folder:
            local = Path(folder)
            image = local / "chr.img"
            shutil.copyfile(args.image, image)
            for name in ROUTERS:
                endpoint = local / f"{name}.sock"
                with (args.output / f"{name}-boot.txt").open("wb") as bootlog:
                    processes.append(boot(lab, name, endpoint, image, bootlog))
                routers[name] = Router(name, endpoint)
            for name, router in routers.items():
                router.login()
                save(args.output / f"{name}-version.txt", router.command("/system/resource/print"))
                router.configure()
                print(f"{name}: RouterOS booted and OSPF configured", flush=True)
            r2 = routers["R2"]
            r2.command("/routing/ospf/area/add name=fault area-id=0.0.0.1 instance=lab")
            wait_state(routers, full=True)
            capture(args.output / "healthy", routers, pc1, pc2, healthy=True)
            _, result = change_area(r2, "fault")
            save(args.output / "fault-command.txt", result)
            wait_state(routers, full=False)
            capture(args.output / "fault", routers, pc1, pc2, healthy=False)
            _, result = change_area(r2, "backbone")
            save(args.output / "repair-command.txt", result)
            wait_state(routers, full=True)
            capture(args.output / "repaired", routers, pc1, pc2, healthy=True)
            save(args.output / "completed-at.txt", datetime.now().astimezone().isoformat())
    finally:
        for router in routers.values():
            router.serial.close()
        for proc in processes:
            proc.terminate()
        for proc in processes:
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for name in reversed(created):
            run("ip", "netns", "delete", name, check=False)


if __name__ == "__main__":
    main()
