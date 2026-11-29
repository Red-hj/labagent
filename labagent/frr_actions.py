"""Options supported by the captured state of a FRRouting repair exercise."""
from ipaddress import IPv4Address
import re

from .parser import area_id
from .repair_lab import frr_interface_areas, interface_admin_up
from .runtime_parser import parse_linux_routes, select_route_records

INTERFACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}")


def _router_facts(observed):
    config = observed.get("config", "")
    if not isinstance(config, str) or not re.search(r"^frr version \S+", config, re.M):
        return {}, None
    areas = frr_interface_areas(config)
    interfaces = observed.get("interfaces") or {}
    if not isinstance(interfaces, dict):
        interfaces = {}
    facts = {}
    for name in sorted(areas.keys() | interfaces.keys()):
        if not INTERFACE.fullmatch(name):
            continue
        fact = {"ospf_area": areas[name]} if name in areas else {}
        try:
            if name in interfaces:
                fact["management_up"] = interface_admin_up(interfaces[name], name)
        except (TypeError, ValueError):
            pass
        if fact:
            facts[name] = fact
    ids = re.findall(r"^[ \t]*ospf router-id ([\d.]+)[ \t]*$", config, re.M)
    return facts, ids[0] if len(ids) == 1 else None


def _direct_route(observed, address):
    text = observed.get("kernel_route_output")
    if not isinstance(text, str):
        return None
    try:
        rows = parse_linux_routes(text)
        selected = select_route_records(rows, IPv4Address(address), lowest_metric=True)
    except ValueError:
        return None
    if len(selected) != 1:
        return None
    route, = selected
    source = re.search(r"\bsrc (\S+)", route["text"])
    if source and route["protocol"] == "Direct" and route["next_hop"] is None and not route["link_down"]:
        return {**route, "source": source[1]}
    return None


def _area_option(goal, neighbors, facts, router_ids, observations, requirements):
    device = goal["device"]
    peers = [other for other, router_id in router_ids.items() if other != device and router_id == goal["target"]]
    if len(peers) != 1 or not router_ids.get(device):
        return None
    peer, = peers
    reverse = [item for item in neighbors if item["device"] == peer and item["target"] == router_ids[device]]
    if len(reverse) != 1:
        return None
    route = _direct_route(observations[device], goal.get("peer_address", ""))
    back = _direct_route(observations[peer], reverse[0].get("peer_address", ""))
    if (not route or not back or route["network"] != back["network"]
            or route["source"] != reverse[0].get("peer_address") or back["source"] != goal.get("peer_address")):
        return None
    name = route["interface"]
    current = facts[device].get(name, {})
    remote = facts[peer].get(back["interface"], {})
    old, new = current.get("ospf_area"), remote.get("ospf_area")
    expected = requirements.get((device, name), set()) | requirements.get((peer, back["interface"]), set())
    if (current.get("management_up") is True and remote.get("management_up") is True
            and old and new and old != new and expected == {new}):
        return {"kind": "match_peer_area", "device": device, "interface": name, "current_area": old,
                "target_area": new, "peer": peer, "peer_interface": back["interface"]}
    return None


def action_context(payload):
    observations = payload["observations"]
    facts, router_ids = {}, {}
    for device, observed in observations.items():
        interfaces, router_id = _router_facts(observed)
        if interfaces:
            facts[device], router_ids[device] = interfaces, router_id
    requirements = {}
    for goal in payload["goals"]:
        if goal["kind"] == "ospf_interface_area":
            endpoint = (goal["device"], goal["target"])
            requirements.setdefault(endpoint, set()).add(area_id(str(goal["expected"]).strip()))
    failed = {item["id"] for item in payload["goal_checks"] if item["status"] == "failed"}
    goals = [goal for goal in payload["goals"] if goal["id"] in failed and goal["device"] in facts]
    neighbors = [goal for goal in goals if goal["kind"] == "ospf_neighbor"]
    options = []
    for goal in goals:
        device, name = goal["device"], goal["target"]
        option = None
        if goal["kind"] == "interface_admin_up" and facts[device].get(name, {}).get("management_up") is False:
            option = {"kind": "enable_interface", "device": device, "interface": name}
        if goal["kind"] == "ospf_neighbor":
            option = _area_option(goal, neighbors, facts, router_ids, observations, requirements)
        if option and option not in options:
            options.append(option)
    result = {"interface_facts": facts, "goal_checks": payload["goal_checks"],
              "actions": [dict(action_id=f"action-{index}", **option) for index, option in enumerate(options, 1)]}
    if not options:
        result["evidence_request"] = (
            "补充互联接口应使用的 OSPF 区域要求。" if neighbors and not requirements
            else "核对实验目标，并补充对应接口状态、配置和直连路由。")
    return result


def action_commands(option):
    interface = option["interface"]
    if option["kind"] == "enable_interface":
        lines = [f"ip link set dev {interface} up"]
    else:
        lines = ["configure terminal", f"interface {interface}", f"no ip ospf area {option['current_area']}",
                 f"ip ospf area {option['target_area']}", "end"]
    return {option["device"]: lines}
