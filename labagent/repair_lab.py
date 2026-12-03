"""Evaluate actual routing lab observations against one shared set of experiment goals."""
import difflib
from datetime import datetime
import ipaddress
import json
import re

from .connectivity import parse_ping_records
from .parser import area_id
from .runtime_parser import parse_linux_routes, select_route_records

RUN_KIND = "labagent_repair_run"
REPAIR_TOOL = {"type":"function", "function": {"name":"compare_repair_candidates",
    "description":"读取实验运行记录，用共同目标核对故障基线与候选修复或同轮连续复测。连续复测逐步比较新增通过和回退，以最后一次复测判断当前状态。",
    "parameters":{"type":"object","properties":{"source_id":{"type":"string"}},"required":["source_id"],"additionalProperties":False}}}


def route_to(table, target):
    address = ipaddress.ip_interface(target).ip
    choices = [(ipaddress.ip_network(prefix), rows) for prefix, rows in table.items()
               if address in ipaddress.ip_network(prefix)]
    if not choices:
        return []
    return max(choices, key=lambda item: item[0].prefixlen)[1]


def interface_admin_up(output, name):
    pattern = rf"(?m)^\d+:\s+{re.escape(name)}(?:@[^:\s]+)?:\s+<([^>\n]+)>"
    matches = re.findall(pattern, output)
    if len(matches) != 1:
        raise ValueError(f"缺少唯一的 {name} 接口状态输出")
    return "UP" in matches[0].split(",")


def frr_interface_areas(config):
    """Return interface-scoped area bindings from a FRRouting configuration."""
    if not isinstance(config, str) or not re.search(r"^frr version \S+", config, re.M):
        return {}
    config = "\n".join(config.splitlines())
    areas = {}
    for block in re.finditer(r"^interface (\S+)[ \t]*\n((?:[ \t]+[^\n]+\n?)*)", config, re.M):
        lines = re.findall(r"^[ \t]*ip ospf area (\S+)[ \t]*$", block[2], re.M)
        if lines:
            areas.setdefault(block[1], []).extend(lines)
    result = {}
    for name, lines in areas.items():
        if len(lines) == 1:
            try:
                result[name] = area_id(lines[0])
            except ValueError:
                pass
    return result


def _route_protocol(goal, observed, *, require_captures=False):
    target = goal["target"]
    expected = goal["expected"].lower()
    has_linux_table = "kernel_route_output" in observed
    network = ipaddress.ip_network(target, strict=False) if "/" in target and has_linux_table else None
    routes = observed["routes"].get(str(network), []) if network is not None else route_to(observed["routes"], target)
    installed = [row for row in routes if row.get("selected") and row.get("installed")]
    protocols = {str(row.get("protocol", "")).lower() for row in installed}
    passed = protocols == {expected}
    source = "、".join(sorted(protocols)) or "目标路由尚未安装"
    evidence = observed.get("route_output") or json.dumps(routes, ensure_ascii=False)
    if not has_linux_table:
        return passed, "实际路由来源：" + source, evidence

    raw = observed["kernel_route_output"]
    if not isinstance(raw, str):
        raise ValueError("Linux 主路由表需要命令原文")
    try:
        kernel_rows = parse_linux_routes(raw)
    except ValueError:
        kernel_rows = None
    if require_captures and (kernel_rows is None or not raw.strip()):
        raise ValueError(f"{goal['device']} 缺少可核对的 Linux 主路由表。")
    lookup = network if network is not None else ipaddress.IPv4Address(target)
    chosen = select_route_records(kernel_rows, lookup, lowest_metric=True)
    kernel_protocols = {row["protocol"].lower() for row in chosen}
    link_down = any(row["link_down"] for row in chosen)
    if kernel_rows is None:
        kernel = "输出无法核验"
    elif link_down:
        kernel = "匹配项带 linkdown，链路状态待核对"
    else:
        kernel = "、".join(sorted(kernel_protocols)) or "目标路由未匹配"
    detail = f"FRRouting 路由来源：{source}。Linux 主路由表：{kernel}。"
    evidence = f"FRRouting\n{evidence.strip()}\n\nLinux 主路由表\n{raw.strip()}"
    return passed and not link_down and kernel_protocols == {expected}, detail, evidence


def evaluate_phase(goals, phase, *, require_captures=False):
    checks = []
    observations = phase["observations"]
    for goal in goals:
        observed = observations[goal["device"]]
        kind = goal["kind"]
        if kind == "ping":
            output = observed["pings"][goal["id"]]
            records = [row for row in parse_ping_records(output.splitlines()) if row["target"] == goal["target"]]
            passed = bool(records) and all(row["passed"] and row["sent"] == goal.get("count", 3) for row in records)
            unreachable = re.search(r"\bnetwork (?:is )?unreachable\b", output, re.I)
            if require_captures and not records and not unreachable:
                raise ValueError(f"{goal['device']} 缺少到 {goal['target']} 的 Ping 收发统计。")
            failure = "内核返回Network unreachable，目标不可达" if unreachable else "测试未返回完整收发统计"
            detail = f"{goal['device']} → {goal['target']}：" + (f"{records[-1]['sent']}发{records[-1]['received']}收" if records else failure)
            evidence = output
        elif kind == "route_protocol":
            passed, detail, evidence = _route_protocol(goal, observed, require_captures=require_captures)
        elif kind == "ospf_neighbor":
            neighbors = observed["neighbors"]["neighbors"]
            rows = neighbors.get(goal["target"], [])
            passed = len(rows) == 1 and rows[0].get("converged") == "Full" and rows[0].get("ifaceAddress") == goal["peer_address"]
            detail = (f"{goal['device']}：对端 {goal['target']} 已达 Full。" if passed else
                      f"{goal['device']}：没有匹配对端地址 {goal['peer_address']} 的 Full 邻接。")
            raw = observed.get("neighbor_output")
            evidence = raw if isinstance(raw, str) and raw.strip() else json.dumps(observed["neighbors"], ensure_ascii=False, indent=2)
        elif kind == "interface_admin_up":
            evidence = observed["interfaces"][goal["target"]]
            passed = interface_admin_up(evidence, goal["target"])
            detail = f"{goal['device']} {goal['target']}：" + ("接口已启用" if passed else "接口被管理关闭")
        elif kind == "ospf_interface_area":
            evidence = observed.get("config", "")
            target = goal["target"]
            expected = area_id(str(goal["expected"]).strip())
            actual = frr_interface_areas(evidence).get(target)
            if actual is None and require_captures:
                raise ValueError(f"{goal['device']} 的 {target} 缺少可核对的 FRRouting 接口区域配置。")
            passed = actual == expected
            area = f"当前 Area {actual}" if actual is not None else "当前区域未知"
            detail = f"{goal['device']} {target} {area}，实验要求 Area {expected}。"
        elif kind in {"config_absent", "config_contains"}:
            if require_captures and not observed["config"].strip():
                raise ValueError(f"{goal['device']} 缺少当前配置原文。")
            matching = [line for line in observed["config"].splitlines() if line.strip().startswith(goal["target"])]
            passed = bool(matching) if kind == "config_contains" else not matching
            detail = ("配置包含：" + "；".join(matching)) if matching else "当前配置没有“" + goal["target"].strip() + "”"
            evidence = observed["config"]
        else:
            raise ValueError("实验目标类型无效")
        checks.append({"id": goal["id"], "title": goal["title"], "kind": kind, "device": goal["device"],
                       "passed": passed, "status": "passed" if passed else "failed", "detail": detail, "evidence": evidence})
    return checks


def _compare_run(run, *, require_captures=False):
    if not isinstance(run, dict) or run.get("kind") != RUN_KIND or run.get("schema_version") != 1:
        raise ValueError("请选择LabAgent实验运行记录JSON")
    mode = run.get("phase_mode", "candidates")
    if mode not in ("candidates", "sequence"):
        raise ValueError("实验阶段关系无效")
    sequential = mode == "sequence"
    minimum = 1 if sequential else 2
    goals, phases = run.get("goals"), run.get("phases")
    if not isinstance(goals, list) or not 1 <= len(goals) <= 8 or not isinstance(phases, list) or not minimum <= len(phases) <= 7:
        raise ValueError(f"运行记录需要1～8个共同目标与{minimum}～7个实验阶段")
    if phases[0].get("id") != "baseline":
        raise ValueError("第一阶段须为baseline故障基线")
    if sequential:
        if len({phase["id"] for phase in phases}) != len(phases) or len({goal["id"] for goal in goals}) != len(goals):
            raise ValueError("连续复测的阶段编号和目标编号须各自唯一")
        captured = [datetime.fromisoformat(phase["captured_at"]) for phase in phases]
        if any(stamp.utcoffset() is None for stamp in captured) or any(a >= b for a, b in zip(captured, captured[1:])):
            raise ValueError("连续复测须按带时区的采集时间依次提交")
    results = []
    reference_observations = phases[0]["observations"]
    for phase in phases:
        checks = evaluate_phase(goals, phase, require_captures=require_captures)
        changes = []
        for device, observed in phase["observations"].items():
            before = reference_observations[device]["config"].splitlines()
            after = observed["config"].splitlines()
            difference = "\n".join(difflib.unified_diff(before, after, fromfile=device + "修改前", tofile=device + "修改后", lineterm=""))
            if difference:
                changes.append({"device": device, "diff": difference})
        result = {"id": phase["id"], "title": phase["title"], "checks": checks,
                  "passed_count": sum(item["passed"] for item in checks), "total": len(checks),
                  "status": "passed" if all(item["passed"] for item in checks) else "incomplete",
                  "commands": phase.get("commands", {}), "changes": changes}
        if sequential and results:
            previous = results[-1]["checks"]
            result["goal_changes"] = {
                "gained": [check["id"] for old, check in zip(previous, checks) if check["passed"] and not old["passed"]],
                "lost": [check["id"] for old, check in zip(previous, checks) if old["passed"] and not check["passed"]],
            }
        results.append(result)
        if sequential:
            reference_observations = phase["observations"]
    eligible = results[-1:] if sequential and len(results) > 1 else results[1:]
    successful = [row for row in eligible if row["status"] == "passed"]
    recommended = min(successful, key=lambda row: sum(len(lines) for lines in row["commands"].values())) if successful else None
    environment = run["environment"]
    engine = environment.get("engine") if isinstance(environment, dict) else None
    routeros = isinstance(engine, str) and engine.startswith("RouterOS CHR ")
    comparison = {"title": run["title"], "source": "RouterOS 实验运行记录" if routeros else "FRR实验运行记录",
                  "run_id": run["run_id"],
                  "environment": environment, "phases": results,
                  "recommended": recommended["id"] if recommended else None}
    if sequential:
        comparison["phase_mode"] = mode
    return comparison


def compare_run(run, *, require_captures=False):
    try:
        return _compare_run(run, require_captures=require_captures)
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("运行记录字段不完整，请提供实验工具导出的run.json") from error


def discover_runs(sources):
    output = []
    for source_id, source in sources.items():
        if not source["text"].lstrip().startswith("{"):
            continue
        try:
            run = json.loads(source["text"])
        except ValueError:
            continue
        if not isinstance(run, dict) or run.get("kind") != RUN_KIND:
            continue
        try:
            output.append({"source_id":source_id,"material":source["device"],**compare_run(run)})
        except ValueError as error:
            output.append({"source_id":source_id,"material":source["device"],"error":str(error)})
    return output
