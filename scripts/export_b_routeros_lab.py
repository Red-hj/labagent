"""Validate an isolated RouterOS capture and export a LabAgent repair run."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys

from run_b_routeros_lab import CHECKS, ROUTERS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from labagent.repair_lab import RUN_KIND, compare_run, evaluate_phase


PC_TARGETS = {"PC1": "192.168.20.10", "PC2": "192.168.10.10"}
ROUTE_ROW = re.compile(
    r"(?m)^[ \t]*(?:\d+[ \t]+)?([A-Za-z+]+)[ \t]+dst-address=(\S+)[ \t]+routing-table=main[^\n]*?[ \t]gateway=(\S+)"
)
NEIGHBOR_ROW = re.compile(
    r'(?ms)^\s*\d+\s+D\s+instance=([^[]*?)(?=^\s*\d+\s+D\s+instance=|^\[admin@|\Z)'
)
REPAIR_COMMAND = "/routing/ospf/interface-template/set [find where comment=transit] area=backbone"


def read(path):
    return path.read_text(encoding="utf-8").strip()


def timestamp(path):
    value = datetime.fromisoformat(read(path))
    if value.utcoffset() is None:
        raise ValueError(f"{path}: 采集时间缺少时区")
    return value


def goals():
    checks = [
        {"id": f"ping_{pc}", "device": pc, "title": f"{pc} 端到端 Ping", "kind": "ping",
         "target": target, "count": 5}
        for pc, target in PC_TARGETS.items()
    ]
    checks.append({"id": "ping_direct", "device": "R1", "title": "R1 → R2 直连 Ping 对照",
                   "kind": "ping", "target": ROUTERS["R2"][0], "count": 5})
    for device, peer in (("R1", "R2"), ("R2", "R1")):
        target = ROUTERS[device][3]
        checks.extend([
            {"id": f"route_{device}", "device": device, "title": f"{device} 的远端 OSPF 路由",
             "kind": "route_protocol", "target": target, "expected": "ospf"},
            {"id": f"neighbor_{device}", "device": device, "title": f"{device} 的 Full 邻接",
             "kind": "ospf_neighbor", "target": ROUTERS[peer][2], "peer_address": ROUTERS[peer][0]},
        ])
    return checks


def capture(folder, device, key):
    value = read(folder / f"{device}-{key}.txt")
    if value.splitlines()[0] != CHECKS[key] or not value.endswith(f"[admin@{device}] >"):
        raise ValueError(f"{folder.name}/{device}-{key}: 缺少采集命令或完整设备输出")
    return value


def route_table(raw):
    protocols = {"c": "connected", "o": "ospf", "s": "static"}
    entries = {}
    for flags, target, gateway in ROUTE_ROW.findall(raw):
        source = next((protocol for flag, protocol in protocols.items() if flag in flags), "other")
        active = "A" in flags
        entries.setdefault(target, []).append({
            "protocol": source, "selected": active, "installed": active, "gateway": gateway.split("%")[0],
        })
    return entries


def neighbors(raw):
    result = {}
    for match in NEIGHBOR_ROW.finditer(raw):
        fields = dict(re.findall(r'(?<!\S)(address|router-id|state)="?([^"\s]+)"?', match[1]))
        if set(fields) != {"address", "router-id", "state"}:
            raise ValueError("未能读取 RouterOS 邻居条目的路由器 ID、地址与状态")
        result.setdefault(fields["router-id"], []).append(
            {"ifaceAddress": fields["address"], "converged": fields["state"]}
        )
    return {"neighbors": result}


def phase(folder, healthy):
    observations = {}
    for device, (_, lan, _, target, next_hop) in ROUTERS.items():
        config = capture(folder, device, "config")
        lines = config.splitlines()
        config = "\n".join(line for line in lines if line.startswith("/routing ospf "))
        expected_area = "backbone" if healthy or device == "R1" else "fault"
        transit = [line for line in config.splitlines() if "comment=transit" in line.split()]
        if len(transit) != 1 or not {f"area={expected_area}", "interfaces=ether1"}.issubset(transit[0].split()):
            raise ValueError(f"{folder.name}/{device}: 互联接口的区域配置不符")
        route_output = capture(folder, device, "routes")
        routes = route_table(route_output)
        for local in ("10.12.0.0/24", lan.removesuffix(".1") + ".0/24"):
            if not any(row["protocol"] == "connected" and row["installed"] for row in routes.get(local, [])):
                raise ValueError(f"{folder.name}/{device}: 缺少直连路由 {local}")
        installed = {row["gateway"] for row in routes.get(target, [])
                     if row["protocol"] == "ospf" and row["installed"]}
        if installed != ({next_hop} if healthy else set()):
            raise ValueError(f"{folder.name}/{device}: 远端 OSPF 下一跳与预期不符")
        neighbor_output = capture(folder, device, "neighbors")
        observations[device] = {
            "config": config, "routes": routes, "route_output": route_output,
            "neighbors": neighbors(neighbor_output), "neighbor_output": neighbor_output,
        }
    for pc in PC_TARGETS:
        expected = "0" if healthy else "1"
        if read(folder / f"{pc}-ping.exit") != expected:
            raise ValueError(f"{folder.name}/{pc}: Ping 退出状态与预期不符")
        observations[pc] = {"config": "", "pings": {f"ping_{pc}": read(folder / f"{pc}-ping.txt")}}
    direct = read(folder / "R1-direct-ping.txt")
    if direct.splitlines()[0] != f"/ping address={ROUTERS['R2'][0]} count=5":
        raise ValueError("直连 Ping 命令与对照目标不一致")
    observations["R1"]["pings"] = {"ping_direct": direct}
    return {"captured_at": timestamp(folder / "captured-at.txt").isoformat(), "observations": observations}


def export(folder):
    version_reports = [read(folder / f"{device}-version.txt") for device in ROUTERS]
    versions = {match for report in version_reports for match in re.findall(r"(?m)^\s*version:\s+(\S+)", report)}
    if len(versions) != 1 or any("board-name: CHR" not in report or "platform: MikroTik" not in report
                                 for report in version_reports):
        raise ValueError("缺少两台 MikroTik CHR 的一致版本记录")
    times = [timestamp(folder / name) for name in ("started-at.txt", "completed-at.txt")]
    healthy = phase(folder / "healthy", True)
    fault = phase(folder / "fault", False)
    repaired = phase(folder / "repaired", True)
    observed = [datetime.fromisoformat(item["captured_at"]) for item in (healthy, fault, repaired)]
    if not times[0] <= observed[0] < observed[1] < observed[2] <= times[1]:
        raise ValueError("实验采集时间顺序不符合正常、故障、修复")
    if read(folder / "repair-command.txt").splitlines()[0] != REPAIR_COMMAND:
        raise ValueError("未找到实际执行的 RouterOS 恢复命令")
    checks = goals()
    if not all(item["passed"] for item in evaluate_phase(checks, healthy, require_captures=True)):
        raise ValueError("正常基线未通过所有目标")
    run = {
        "kind": RUN_KIND, "schema_version": 1, "phase_mode": "sequence",
        "run_id": f"lab_02-routeros-{times[0]:%Y%m%dT%H%M%S}",
        "title": "RouterOS CHR 实测 · OSPF 区域错误与恢复",
        "started_at": times[0].isoformat(),
        "environment": {"engine": f"RouterOS CHR {versions.pop()}", "platform": "QEMU 隔离网络",
                        "source": "两台 MikroTik CHR 实测", "healthy_baseline_checked_at": healthy["captured_at"]},
        "goals": checks,
        "phases": [
            {**fault, "id": "baseline", "title": "故障：R2 互联接口位于 Area 1", "commands": {}},
            {**repaired, "id": "restore", "title": "复测：R2 互联接口恢复至 Area 0",
             "commands": {"R2": [REPAIR_COMMAND]}},
        ],
    }
    comparison = compare_run(run, require_captures=True)
    baseline, restored = comparison["phases"]
    if [item["id"] for item in baseline["checks"] if item["passed"]] != ["ping_direct"] or (
        restored["passed_count"] != len(checks) or [change["device"] for change in restored["changes"]] != ["R2"]
    ):
        raise ValueError("未复现路由与邻接故障，或修复阶段未达到全部目标")
    return run, comparison


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    run, comparison = export(args.capture)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(run, output, ensure_ascii=False, indent=2)
        output.write("\n")
    print(" → ".join(f"{row['passed_count']}/{row['total']}" for row in comparison["phases"]))


if __name__ == "__main__":
    main()
