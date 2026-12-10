"""Evidence-backed network map and hop-by-hop explanations from lab materials."""
import ipaddress
import re

from .experiment_goals import (citation, evidence_blocks, is_config_block, route_table_observation,
                               runtime_evidence_blocks, submitted_pings)
from .runtime_parser import VRP_INTERFACE_BRIEF_ROW, select_route_records
from .operation_history import inspect_history

IP = r"(?:\d{1,3}\.){3}\d{1,3}"
DEVICE = r"[A-Za-z][A-Za-z0-9_.-]{0,39}"
TOPOLOGY_DEVICE = r"[^\W\d][\w.-]{0,39}"
LINUX_ADDRESS = re.compile(r"(\S+?)\s+(UP|DOWN|UNKNOWN|LOWERLAYERDOWN|DORMANT)\s+(.*)")

PATH_TOOL = {"type": "function", "function": {
    "name": "explain_network_path",
    "description": "从本轮材料重建网络地图，按源设备和目标IP逐步检查接口、网关、最长前缀路由和已提交的Ping。每一步附原文依据；可用于解释数据包在哪一步遇到问题。",
    "parameters": {"type": "object", "properties": {"source": {"type": "string"}, "target": {"type": "string"}},
                   "required": ["source", "target"], "additionalProperties": False}}}


def build_map(sources, *, previous_materials=None, include_history=False):
    nodes, edges, arps = {}, {}, []
    native_topology = False

    def node(name):
        if name not in nodes:
            nodes[name] = {"id": name, "interfaces": [], "gateway": None, "routes": [],
                           "route_table": False, "evidence": []}
        return nodes[name]

    def evidence(n, ref):
        if ref not in n["evidence"]:
            n["evidence"].append(ref)

    def address(n, iface, value, mask, ref):
        try:
            parsed = ipaddress.IPv4Interface(value + "/" + mask)
        except ValueError:
            return
        entry = {"name": iface, "address": str(parsed.ip), "prefix": parsed.network.prefixlen,
                 "network": str(parsed.network), "shutdown": False, "evidence": [ref]}
        n["interfaces"] = [old for old in n["interfaces"] if old["name"] != iface] + [entry]
        evidence(n, ref)
        return entry

    runtime = runtime_evidence_blocks(sources, previous_materials, include_history=include_history)
    current_sections = {(block["source_id"], block["start"]) for block in runtime}
    topology = evidence_blocks(sources, include_history=include_history)
    # Carried address inventory can identify devices. Current output or
    # configuration lists take precedence when the same interface is described again.
    topology.sort(key=lambda block: (block["source_id"], block["start"]) in current_sections or is_config_block(block))
    for block in topology:
        name = block["device"]
        current_output = (block["source_id"], block["start"]) in current_sections
        if not current_output and block["kind"] == "user_message":
            continue
        # Configuration headings, prompts and ordinary device filenames establish ownership.
        known = bool(re.fullmatch(r"(?:R|SW|PC|AR|LSW|FW|SRV)\d+", name, re.I) or block["command"] or block["section"])
        current = node(name) if known else None
        iface = None
        host_ip = host_mask = None
        for number, raw in enumerate(block["lines"], 1):
            text = raw.strip()
            ref = citation(block, number)
            if match := re.fullmatch(r"(?:sysname|hostname)\s+(" + DEVICE + r")", text, re.I):
                current = node(match[1]); evidence(current, ref)
            if match := re.fullmatch(r"设备\s*[:：]\s*(" + TOPOLOGY_DEVICE + r")", text):
                evidence(node(match[1]), ref)
                native_topology |= block["material"].lower().endswith(".topo") and block["kind"] == "submitted_material"
            if re.search(r"\s(?:--+|→|<->)\s", text):
                clean = re.sub(r"[（(][^）)]*[）)]", "", text)
                parts = re.split(r"\s*(?:--+|→|<->)\s*", clean)
                names = [re.match(r"^(" + TOPOLOGY_DEVICE + r")(?:的|\s|$)", part.strip()) for part in parts]
                for left_match, right_match in zip(names, names[1:]):
                    if not left_match or not right_match or left_match[1] == right_match[1]:
                        continue
                    left, right = left_match[1], right_match[1]
                    evidence(node(left), ref)
                    evidence(node(right), ref)
                    key = tuple(sorted((left, right)))
                    edges[key] = {"source": left, "target": right, "kind": "declared", "label": "拓扑连线", "evidence": [ref]}
            if match := re.search(r"\b(" + DEVICE + r")地址(?:为|是|[:：])\s*(" + IP + r")/(\d+)", text):
                named = node(match[1]); address(named, "主机", match[2], match[3], ref)
                if gateway := re.search(r"默认网关(?:为|是|[:：])\s*(" + IP + r")", text):
                    named["gateway"] = {"address": gateway[1], "evidence": [ref]}
            if current_output and (match := re.search(r"\b(" + DEVICE + r")(?:的)?ARP.*?(" + IP + r").*?(?:Incomplete|不完整)", text, re.I)):
                # A row can mention several addresses; use the address immediately before Incomplete.
                before = re.split(r"Incomplete|不完整", text, flags=re.I)[0]
                ips = re.findall(IP, before)
                if ips:
                    arps.append({"device": match[1], "address": ips[-1], "state": "incomplete", "evidence": [ref]})
            if not current:
                continue
            if block["command"].startswith("ip -br address") and (brief := LINUX_ADDRESS.fullmatch(text)):
                link, _, values = brief.groups()
                if link.split("@", 1)[0] != "lo":
                    ipv4 = re.search(r"(?:^|\s)(" + IP + r")/(\d+)(?:\s|$)", values)
                    if ipv4:
                        address(current, link.split("@", 1)[0], ipv4[1], ipv4[2], ref)
            if current_output and block["command"] == "display ip interface brief" and (brief := VRP_INTERFACE_BRIEF_ROW.fullmatch(text)):
                name, value, prefix, physical, protocol = brief.groups()
                if entry := address(current, name, value, prefix, ref):
                    entry.update(physical=physical.lower(), protocol=protocol.lower(), shutdown=physical.lower() == "*down")
            if match := re.match(r"interface\s+(\S+)", text, re.I):
                iface = match[1]
            elif text in ("#", "!", "return", "quit", "exit"):
                iface = None
            elif iface and (match := re.fullmatch(r"ip address\s+(" + IP + r")(?:/(\d+)|\s+(" + IP + r"))", text, re.I)):
                address(current, iface, match[1], match[2] or match[3], ref)
            elif iface and text in ("shutdown", "undo shutdown", "no shutdown"):
                for entry in current["interfaces"]:
                    if entry["name"] == iface:
                        entry["shutdown"] = text == "shutdown"; entry["evidence"].append(ref)
            if match := re.search(r"(?:IPv4 Address|IP Address|IPv4地址|IP地址)\s*[:：.]?\s*(" + IP + r")", text, re.I):
                host_ip = (match[1], ref)
            if match := re.search(r"(?:Subnet Mask|子网掩码)\s*[:：.]?\s*(" + IP + r")", text, re.I):
                host_mask = match[1]
            if host_ip and host_mask:
                address(current, "主机", host_ip[0], host_mask, host_ip[1]); host_ip = None
            if match := re.search(r"(?:Default Gateway|默认网关)\s*[:：.]?\s*(" + IP + r")", text, re.I):
                current["gateway"] = {"address": match[1], "evidence": [ref]}
    for block in runtime:
        current = nodes.get(block["device"])
        if current is None or (table := route_table_observation(block)) is None:
            continue
        # Each new table replaces this device's earlier rows.
        current["route_table"] = table["rows"] is not None
        current["route_complete"] = bool(table["complete_lines"])
        current["route_evidence"] = [citation(block, number) for number in table["complete_lines"] or (table["header"],)]
        current["routes"] = [{**row, "evidence": [citation(block, row["line"])]} for row in table["rows"] or ()]
    pings, _, _ = submitted_pings(sources, previous_materials, include_history=include_history)
    # Keep the map's evidence budget in source order, independent of replay display.
    for event in inspect_history(sources, full=True)["events"][:400]:
        if re.fullmatch(DEVICE, event["device"]):
            current = node(event["device"])
            for ref in event["evidence"]:
                evidence(current, ref)
    for ping in pings:
        if re.fullmatch(DEVICE, ping["test_device"]):
            node(ping["test_device"])
    values = list(nodes.values())
    def declared_path(left, right):
        queue, visited = [(left, [left])], {left}
        while queue:
            name, path = queue.pop(0)
            if name == right:
                return path
            for edge in edges.values():
                if edge["kind"] != "declared":
                    continue
                other = edge["target"] if edge["source"] == name else edge["source"] if edge["target"] == name else None
                if other and other not in visited and (other == right or re.fullmatch(r"(?:SW|LSW|CLOUD|HUB)\d+", other, re.I)):
                    visited.add(other); queue.append((other, path + [other]))
        return []
    for index, left in enumerate(values if not native_topology else []):
        for right in values[index + 1:]:
            key = tuple(sorted((left["id"], right["id"])))
            for a in left["interfaces"]:
                for b in right["interfaces"]:
                    if a["address"] != b["address"] and a["network"] == b["network"] and a["prefix"] < 32 and key not in edges and not declared_path(left["id"], right["id"]):
                        edges[key] = {"source": left["id"], "target": right["id"], "kind": "subnet", "label": a["network"],
                                      "evidence": a["evidence"] + b["evidence"]}
    return {"nodes": values, "links": list(edges.values()), "pings": pings, "arps": arps,
            "targets": sorted({row["target"] for row in pings} | {i["address"] for n in values for i in n["interfaces"]})}


def explain_path(network, source, target):
    try:
        destination = ipaddress.IPv4Address(target)
    except (ValueError, TypeError):
        raise ValueError("请输入目标IPv4地址") from None
    nodes = {n["id"]: n for n in network["nodes"]}
    if source not in nodes:
        raise ValueError("请选择地图中的源设备")
    steps, path = [], [source]

    def step(device, title, status, detail, refs=()):
        steps.append({"device": device, "title": title, "status": status, "detail": detail, "evidence": list(refs)})

    observed = [p for p in network["pings"] if p["test_device"].casefold() == source.casefold() and p["target"] == target]
    ping_passed = bool(observed) and all(row["passed"] for row in observed)

    def add_ping_steps(passed):
        for row in observed:
            if row["passed"] != passed:
                continue
            origin = source + (f"（源 {row['source_address']}）" if row.get("source_address") else "")
            step(source, "端到端测试通过" if passed else "端到端测试失败",
                 "passed" if passed else "failed",
                 f"{origin} → {target}：{row['sent']}发{row['received']}收。", row["evidence"])

    add_ping_steps(True)
    current = nodes[source]
    for _ in range(len(nodes) + 1):
        name = current["id"]
        if any(i["address"] == target for i in current["interfaces"]):
            step(name, "到达目标设备", "configured", f"目标地址{target}属于{name}。", next(i["evidence"] for i in current["interfaces"] if i["address"] == target))
            break
        direct = [i for i in current["interfaces"] if destination in ipaddress.IPv4Network(i["network"])]
        if direct:
            entry = max(direct, key=lambda i: i["prefix"])
            step(name, "目标位于直连网段", "failed" if entry["shutdown"] else "configured",
                 f"{entry['name']}连接{entry['network']}。" + ("接口配置为shutdown。" if entry["shutdown"] else ""), entry["evidence"])
            if entry["shutdown"]:
                break
            hop = target
        elif current["gateway"]:
            gateway = current["gateway"]
            hop = gateway["address"]
            step(name, "选择默认网关", "configured", f"跨网段访问交给{hop}。", gateway["evidence"])
            on_link = [i for i in current["interfaces"] if ipaddress.IPv4Address(hop) in ipaddress.IPv4Network(i["network"])]
            if current["interfaces"] and not on_link:
                step(name, "网关不在本地网段", "failed", f"{hop}不属于已提交的本机接口网段。", gateway["evidence"])
                break
        else:
            routes = current["routes"]
            selected = select_route_records(routes, destination, lowest_metric=all("metric" in row for row in routes))
            if not selected:
                if ping_passed:
                    step(name, "路径细节", "unmapped", f"端到端Ping已通过；当前材料尚未展开{name}的具体下一跳。")
                else:
                    complete = current.get("route_complete", False)
                    detail = (f"当前路由表中没有到{target}的已安装匹配路由。" if complete
                              else f"补充{name}的完整路由表，继续确定到{target}的下一跳。")
                    step(name, "检查目标路由", "failed" if complete else "needs_evidence",
                         detail, current.get("route_evidence", []))
                break
            references = [ref for row in selected for ref in row["evidence"]]
            if any(row.get("link_down") for row in selected):
                step(name, "检查出接口", "unmapped" if ping_passed else "needs_evidence",
                     "匹配路由带有 linkdown，请核对出接口状态和实际选路。", references)
                break
            hops = {row["next_hop"] if row["next_hop"] not in (None, "0.0.0.0") else target for row in selected}
            if len(hops) > 1:
                step(name, "核对实际下一跳", "unmapped" if ping_passed else "needs_evidence",
                     "路由表列出多个下一跳：" + "、".join(sorted(hops)) + "。", references)
                break
            hop = next(iter(hops))
            route = selected[0]
            protocols = "、".join(dict.fromkeys(row["protocol"] for row in selected))
            step(name, "最长前缀路由匹配", "observed", f"{route['network']} · {protocols} · 下一跳{hop}", references)
        incomplete = next((a for a in reversed(network["arps"]) if a["device"] == name and a["address"] == hop), None)
        if incomplete and not ping_passed:
            step(name, "下一跳地址解析失败", "failed", f"{hop}的ARP状态为Incomplete，数据包停在下一跳解析。", incomplete["evidence"])
            break
        peers = [n for n in nodes.values() if n["id"] != name and any(i["address"] == hop for i in n["interfaces"])]
        if len(peers) != 1:
            step(name, "定位下一跳设备", "unmapped" if ping_passed else "needs_evidence",
                 f"端到端Ping已通过；材料中尚未对应下一跳{hop}的设备信息。" if ping_passed else f"补充地址{hop}所属设备的接口或ARP输出。")
            break
        peer = peers[0]
        if peer["id"] in path:
            step(name, "下一跳重复", "failed", f"下一跳回到{peer['id']}，路由形成循环。")
            break
        # Keep explicitly documented layer-2 switches visible between IP hops.
        queue, visited, physical = [(name, [name])], {name}, []
        while queue:
            device, chain = queue.pop(0)
            if device == peer["id"]:
                physical = chain; break
            for edge in network["links"]:
                if edge["kind"] != "declared":
                    continue
                other = edge["target"] if edge["source"] == device else edge["source"] if edge["target"] == device else None
                if other and other not in visited and (other == peer["id"] or re.match(r"(?:SW|LSW)\d", other, re.I)):
                    visited.add(other); queue.append((other, chain + [other]))
        path.extend(physical[1:] if physical else [peer["id"]]); current = peer
    add_ping_steps(False)
    status = "passed" if ping_passed else "failed" if any(s["status"] == "failed" for s in steps) else "needs_evidence"
    return {"source": source, "target": target, "status": status, "path": path, "steps": steps}
