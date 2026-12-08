"""Check collected before/after evidence for the five two-router OSPF labs."""
import argparse
from codecs import BOM_UTF16_BE, BOM_UTF16_LE
from datetime import datetime, timezone
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from labagent.connectivity import address_literal
from labagent.device_console import clean_terminal_text
from labagent.engine import diagnose, fingerprint, validate
from labagent.experiment_goals import check_goals, check_route_selection, evidence_blocks
from labagent.investigation import safe_text, source_bundle
from labagent.observation_text import observation_header
from labagent.operation_history import prompt_info
from labagent.parser import interface_id, parse_config
from labagent.runtime_parser import normalize_outputs, parse_neighbors, parse_ping, parse_routes, zero_vrp_peer_lines
from scripts.evaluate_b import assess

CASES = tuple(f'lab_{i:02d}' for i in range(1, 6))
STAGES = ('before', 'after')
FALLBACK_STAGES = ('before', 'fallback', 'after')
ROUTERS = ('R1', 'R2')
TARGETS = {'PC1': '192.168.20.10', 'PC2': '192.168.10.10'}
ROUTE_TARGETS = {'R1': (TARGETS['PC1'], '192.168.20.0/24'), 'R2': (TARGETS['PC2'], '192.168.10.0/24')}
LAN_TARGETS = {'R1': TARGETS['PC2'], 'R2': TARGETS['PC1']}
REAL_SOURCES = ('vrp_device', 'vrp_simulator')
TERMINAL_COMMANDS = {'display current-configuration': 'config', 'display ospf peer': 'ospf',
                     'display ip routing-table': 'routes'}
CAPTURE_FILES = {f'{router}-{kind}.txt': (router, command)
                 for router in ROUTERS for command, kind in TERMINAL_COMMANDS.items()}
CAPTURE_FILES.update({f'{pc}-ping.txt': (pc, f'ping {target}') for pc, target in TARGETS.items()})
RAW_FILES = tuple(CAPTURE_FILES)
INSTRUCTIONS_NAME = '实验说明.txt'
REPAIR_QUESTIONS = {
    'before': '请按实验要求核对故障阶段，指出是哪台设备的接口区域不符，并引用配置、邻居、路由表或 Ping 原文。',
    'fallback': '这是仅用静态路由恢复连通后的新材料。请核对双向 Ping，并分别判断 OSPF 区域、邻居和路由来源目标。',
    'after': '这是同一实验修改后新采集的材料。请按实验要求复测，分别核对双端邻居、路由来源和双向 Ping。',
}
LAB02_INSTRUCTIONS = ('拓扑：PC1 — R1 — R2 — PC2。R1 和 R2 通过 GE0/0/0 互联。\n'
                      'R1、R2 的 GE0/0/0 互联接口统一使用 Area 0。\n'
                      'PC1 必须 Ping 通 PC2 的 192.168.20.10；PC2 必须 Ping 通 PC1 的 192.168.10.10。\n'
                      'R1 到 192.168.20.0/24 的路由必须来自 OSPF；R2 到 192.168.10.0/24 的路由必须来自 OSPF。\n')


def capture_time(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.utcoffset() is not None else None


def lab02_transit(template):
    link = next(link for link in template['topology']['links'] if link['id'] == 'r1-r2')
    return {endpoint['device']: interface_id(endpoint['interface']) for endpoint in link['endpoints']}


def lab02_topology_interfaces(template, files):
    """Read only the inter-router and PC-facing interfaces of this experiment."""
    ports, issues = {}, []
    for router, transit in lab02_transit(template).items():
        config = parse_config(router, files[f'{router}-config.txt'])
        interface = config.interfaces.get(transit)
        if interface is None or interface.network is None:
            issues.append(f'{router} 缺少互联口 {transit} 的地址及掩码。')
        else:
            ports[f'{router} {transit}'] = f'{interface.address}/{interface.network.prefixlen}'
        host = IPv4Address(LAN_TARGETS[router])
        lan = [(name, port) for name, port in config.interfaces.items()
               if name != transit and port.network is not None and host in port.network]
        if len(lan) != 1:
            issues.append(f'{router} 无法从配置中唯一定位通往本地 PC {host} 的接口。')
        else:
            name, port = lan[0]
            ports[f'{router} {name}'] = f'{port.address}/{port.network.prefixlen}'
    return ports, issues


def check_stage(template, expected, files, *, healthy, require_route_evidence=False, fallback=False,
                topology_interfaces=None):
    evidence = {}
    route_protocol = 'ospf' if healthy else 'static' if fallback else None
    ping_passes = healthy or fallback
    if require_route_evidence or fallback:
        issues = []
        for name, (device, command) in CAPTURE_FILES.items():
            try:
                evidence[name] = observation_material(device, command, files[name])
            except ValueError as error:
                issues.append(str(error))
        if issues:
            return {'config_fingerprint': None, 'config_match': None, 'diagnosis_status': 'needs_information',
                    'full_neighbor_sources': [], 'full_neighbor_router_ids': {},
                    'selected_routes': {}, 'pings': {}, 'issues': issues}

    payload = {**template, 'configs': {r: files[f'{r}-config.txt'] for r in ROUTERS}, 'use_llm': False}
    static = diagnose(payload, _explain=False)
    errors = []
    config_match = assess(expected, static)
    if not config_match['strict_match']:
        errors.append('实采配置的静态诊断与本阶段预期不一致。')

    commands = []
    for router in ROUTERS:
        neighbor_text = files[f'{router}-ospf.txt']
        route_text = files[f'{router}-routes.txt']
        if not (parse_neighbors(neighbor_text) or zero_vrp_peer_lines(neighbor_text)):
            errors.append(f'{router} 邻居输出缺少可识别的详细记录或明确的零邻居汇总。')
        try:
            routes = parse_routes(route_text)
        except ValueError:
            routes = None
        if not routes:
            errors.append(f'{router} 路由表缺少可解析的条目，请提交完整原文。')
        commands += [
            {'device': router, 'command': 'display ospf peer', 'text': neighbor_text},
            {'device': router, 'command': 'display ip routing-table', 'text': route_text, 'complete': True},
        ]

    pings = {}
    for source, target in TARGETS.items():
        text = files[f'{source}-ping.txt']
        try:
            ping = parse_ping(text)
        except ValueError:
            ping = None
        pings[source] = ping
        if not ping or ping['target'] != target or ping['sent'] <= 0:
            errors.append(f'{source} 缺少发往 {target} 的唯一可解析 Ping 记录。')
        elif ping['received'] != (ping['sent'] if ping_passes else 0):
            errors.append(f'{source} → {target} 的收发数与本阶段预期不一致。')
        commands.append({'device': source, 'command': f'ping {target}', 'text': text})

    payload['routing_queries'] = [{'device': device, 'target': target} for device, (target, _) in ROUTE_TARGETS.items()]
    payload['topology'] = {**payload['topology'], 'ping_targets': [{'source': s, 'target': t} for s, t in TARGETS.items()]}
    digest = fingerprint(payload)
    payload['command_outputs'] = [{**item, 'config_fingerprint': digest} for item in commands]
    validate(payload)
    prepared, runtime = normalize_outputs(payload)
    result = diagnose(prepared, _runtime=runtime, _explain=False)
    neighbors = prepared['observations'].get('neighbors', [])
    mapped = [row for item in neighbors if item['link_id'] == 'r1-r2' for row in item['evidence']]
    full = {row['device']: row['router_id'] for row in mapped if row['state'].lower() == 'full'}
    if healthy:
        if len(mapped) != 2 or full.keys() != set(ROUTERS):
            errors.append('恢复阶段需要 R1、R2 各一条与互联链路匹配的 Full 邻居。')
        elif len(set(full.values())) != 2 or any(address_literal(rid) != rid for rid in full.values()):
            errors.append('恢复阶段两端的 Full 邻居须各有有效且不同的对端 Router ID。')
    if not healthy and full:
        errors.append('故障阶段仍观察到预期链路的 Full 邻居。')
    if not healthy:
        for router in ROUTERS:
            if not any(row['device'] == router for row in mapped) and not zero_vrp_peer_lines(files[f'{router}-ospf.txt']):
                errors.append(f'{router} 未提交预期链路的邻居详情或明确的零邻居汇总。')

    selected = {row['device']: row['route'] for row in runtime['runtime_checks'] if row['check'] == 'route_lookup'}
    if require_route_evidence or fallback:
        # Use the open-diagnosis verifier for actual captures: only installed entries count,
        # and a missing route counts only if the public table is demonstrably complete.
        selected = {}
        transit = lab02_transit(template) if topology_interfaces is not None else {}
        for router, (destination, prefix) in ROUTE_TARGETS.items():
            materials = {f'{router}-routes.log': evidence[f'{router}-routes.txt']}
            blocks = evidence_blocks(source_bundle({'configs': materials})[0])
            lookup = check_route_selection(router, destination, blocks)
            if lookup['status'] == 'no_match':
                selected[router] = None
            elif lookup['status'] == 'observed':
                rows = lookup['routes']
                selected[router] = rows[0]
                if route_protocol and any(row['network'] != prefix or row['protocol'].lower() != route_protocol for row in rows):
                    errors.append(f'{router} 的等价选路中有不符合实验要求的路由。')
                if route_protocol and transit:
                    peer = next(name for name in transit if name != router)
                    peer_address = topology_interfaces.get(f'{peer} {transit[peer]}', '').split('/', 1)[0]
                    if peer_address and any(row['next_hop'] != peer_address or interface_id(row['interface']) != transit[router]
                                            for row in rows):
                        errors.append(f'{router} 的目标路由与实验互联口、对端下一跳不一致（{transit[router]} 经 {peer_address}）。')
            else:
                errors.append(f'{router} 路由表未证明当前选路，请保留命令、Public 表标记和完整计数。')
    for router, (_, prefix) in ROUTE_TARGETS.items():
        route = selected.get(router)
        if router not in selected:
            errors.append(f'{router} 的远端路由未能核对。')
        elif route_protocol and (not route or route['network'] != prefix or route['protocol'].lower() != route_protocol):
            errors.append(f'{router} 未选中预期的 {route_protocol.upper()} 路由 {prefix}。')
        elif not route_protocol and route:
            errors.append(f'{router} 在故障阶段仍有目标路由；请检查是否有替代路径。')
    if healthy and result['status'] != 'verified_from_observations':
        errors.append('当前观测未达到 LabAgent 复测通过条件。')
    return {'config_fingerprint': digest, 'config_match': config_match, 'diagnosis_status': result['status'],
            'full_neighbor_sources': sorted(full), 'full_neighbor_router_ids': full,
            'selected_routes': selected, 'pings': pings, 'issues': errors}


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def read_terminal_text(path):
    raw = path.read_bytes()
    encodings = ('utf-16',) if raw.startswith((BOM_UTF16_LE, BOM_UTF16_BE)) else ('utf-8-sig', 'gb18030')
    for encoding in encodings:
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if '\x00' not in text:
            return clean_terminal_text(text.replace('\r\n', '\n').replace('\r', '\n'))
    raise ValueError(f'{path.name} 无法读取，请另存为 UTF-8、带 BOM 的 UTF-16 或 GB18030 文本。')


def matches_capture_command(expected, actual):
    actual = ' '.join(actual.lower().split())
    if actual == expected:
        return True
    if expected.startswith('ping '):
        target = re.escape(expected.removeprefix('ping '))
        return bool(re.fullmatch(r'ping -c [1-9][0-9]* ' + target, actual))
    return False


def observation_material(device, command, raw, *, observed_at=None):
    # Keep a real prompt and supply one for standalone bodies.
    text = safe_text(raw).rstrip()
    lines = text.splitlines()
    is_pc = device in TARGETS
    has_command = False
    for index, line in enumerate(lines):
        info = prompt_info(line)
        if not info or not info[3].strip() or (info[4] != 'vrp' and not is_pc):
            continue
        name, _, _, actual_command, dialect = info
        generic_pc = is_pc and dialect == 'ios' and name.casefold() == 'pc'
        if not generic_pc and name.casefold() != device.casefold():
            raise ValueError(f'{device} 的 {command} 文件包含其他设备提示符，请核对来源。')
        if not matches_capture_command(command, actual_command):
            raise ValueError(f'{device} 的采集文件须保留 {command} 的完整输出，当前命令为 {actual_command.strip()}。')
        if has_command:
            raise ValueError(f'{device} 的 {command} 文件有多次输出，请保留本阶段对应的一次。')
        if generic_pc:
            lines[index] = f'<{device}>{actual_command.strip()}'
        has_command = True
    if not has_command and not any(line.lstrip().startswith(f'<{device}>') for line in lines):
        lines.insert(0, f'<{device}>{command}')
    header = observation_header(device, command, observed_at) if observed_at else ''
    return header + '\n'.join(lines) + '\n'


def split_terminal(device, transcript):
    """Extract named command blocks from one device's saved terminal text."""
    required = TERMINAL_COMMANDS if device in ROUTERS else {f'ping {TARGETS[device]}': 'ping'}
    blocks = {}
    active, lines = None, []

    def save():
        if active is None:
            return
        if active in blocks:
            raise ValueError(f'{device} 的 {active} 有多次输出；请保留本阶段对应的一次。')
        if not any(line.strip() for line in lines[1:]):
            raise ValueError(f'{device} 的 {active} 缺少命令输出。')
        blocks[active] = '\n'.join(lines).strip('\n') + '\n'

    for line in transcript.splitlines():
        info = prompt_info(line)
        if info:
            name, _, _, command, style = info
            # Lab PC consoles may use the generic prompt PC> in each device's own log.
            valid = name.casefold() == device.casefold() or device in TARGETS and style == 'ios' and name.casefold() == 'pc'
            command = command.strip()
            if not valid and not command:
                info = None  # A bracketed output label is not a change of device.
        if not info:
            if active is not None:
                lines.append(line)
            continue
        save()
        if not valid:
            raise ValueError(f'{device} 的终端原文包含其他设备命令，请按设备分别保存。')
        active = next((kind for expected, kind in required.items() if matches_capture_command(expected, command)), None)
        lines = [line]
    save()
    missing = [command for command, kind in required.items() if kind not in blocks]
    if missing:
        raise ValueError(f'{device} 缺少：' + '、'.join(missing) + '。请保留命令所在行和完整输出。')
    return {f'{device}-{kind}.txt': text for kind, text in blocks.items()}


def import_terminals(folder, phase, terminal_folder):
    """Import one phase from four terminal transcripts without altering the originals."""
    if phase not in FALLBACK_STAGES:
        raise ValueError('请选择 before、fallback 或 after。')
    meta = read_json(folder / 'record.json')
    if not isinstance(meta, dict) or meta.get('case_id') != 'lab_02':
        raise ValueError('整段终端记录导入当前用于 lab_02。')
    stages = meta.get('stages')
    if phase == 'fallback' and (not isinstance(stages, dict) or not isinstance(stages.get('fallback'), dict)):
        raise ValueError('请先在 record.json 的 stages 中登记 fallback 阶段。')
    destination = folder / phase
    files = {}
    for device in (*ROUTERS, *TARGETS):
        source = terminal_folder / f'{device}.txt'
        if not source.is_file():
            raise ValueError(f'缺少 {source.name}；请分别保存 R1、R2、PC1、PC2 的原始终端记录。')
        files.update(split_terminal(device, read_terminal_text(source)))
    if any((destination / name).exists() for name in files):
        raise ValueError(f'{phase} 已有采集文件；请使用新的采集目录，原有文件不会覆盖。')
    if terminal_folder == destination:
        raise ValueError('原始终端记录与拆分输出须放在不同目录。')
    destination.mkdir(exist_ok=True)
    for name, text in files.items():
        with (destination / name).open('x', encoding='utf-8') as output:
            output.write(text)
    return len(files)


def lab02_upload_materials(files, captured_at, neighbors):
    instructions = LAB02_INSTRUCTIONS + ''.join(
        f'{router} 的 OSPF 邻居 Router ID {neighbors[router]} 应达到 Full。\n' for router in ROUTERS)
    observed_at = capture_time(captured_at).astimezone(timezone.utc).isoformat()
    materials = {INSTRUCTIONS_NAME: instructions}
    for name, (device, command) in CAPTURE_FILES.items():
        upload_name = f'{device}.cfg' if command == 'display current-configuration' else f'{Path(name).stem}.log'
        materials[upload_name] = observation_material(device, command, files[name], observed_at=observed_at)
    return materials


def lab02_goal_results(materials, neighbors):
    sources, _ = source_bundle({'configs': materials})
    instruction = next(source for source in sources.values() if source['device'] == INSTRUCTIONS_NAME)

    def goal(kind, device, target, expected, line):
        return {'id': f'{kind}:{device}', 'title': f'{device} · {instruction["lines"][line - 1]}',
                'kind': kind, 'device': device, 'target': target, 'expected': expected,
                'instruction': {'source_id': instruction['source_id'], 'device': INSTRUCTIONS_NAME,
                                'line': line, 'quote': instruction['lines'][line - 1]}}

    criteria = [
        *(goal('reachability', device, target, '', 3) for device, target in TARGETS.items()),
        *(goal('route_protocol', router, prefix, 'OSPF', 4) for router, (_, prefix) in ROUTE_TARGETS.items()),
        *(goal('ospf_neighbor', router, neighbors[router], 'Full', line) for line, router in enumerate(ROUTERS, 5)),
    ]
    # The shared verifier adds each side of the written Area 0 objective.
    checks = check_goals(criteria, sources)['checks']
    return {'passed': sum(check['status'] == 'passed' for check in checks), 'total': len(checks), 'checks': checks}


def verify_lab02_goals(stages, snapshots):
    neighbors = stages.get('after', {}).get('full_neighbor_router_ids', {})
    if neighbors.keys() != set(ROUTERS) or stages['after']['issues']:
        return
    for phase, stage in stages.items():
        if stage['issues']:
            continue
        materials = lab02_upload_materials(snapshots[phase], stage['captured_at'], neighbors)
        assessment = stage['goal_assessment'] = lab02_goal_results(materials, neighbors)
        if assessment['total'] != 8:
            stage['issues'].append('本阶段未能逐项核对八个实验目标。')
            continue
        for check in assessment['checks']:
            should_pass = (phase == 'after' or check['kind'] == 'ospf_interface_area' and check['device'] == 'R1'
                           or phase == 'fallback' and check['kind'] == 'reachability')
            if check['status'] != ('passed' if should_pass else 'failed'):
                stage['issues'].append(f'{check["title"]} 的状态与本阶段预期不一致。{check["detail"]}')


def check_capture(folder, *, snapshots=None):
    meta = read_json(folder / 'record.json')
    if not isinstance(meta, dict):
        raise ValueError('record.json 须为包含采集来源和阶段的对象。')
    case_id = meta.get('case_id')
    if case_id not in CASES:
        raise ValueError('record.json 的 case_id 应为 lab_01 至 lab_05')
    report = {'case_id': case_id, 'source': meta.get('source'), 'environment': meta.get('environment'),
              'stages': {}, 'status': 'pending', 'issues': []}
    if report['source'] not in (*REAL_SOURCES, 'fixture'):
        report['issues'].append('请填写采集来源：vrp_device、vrp_simulator 或 fixture。')
    if not isinstance(report['environment'], str) or not report['environment'].strip():
        report['issues'].append('请填写设备/仿真器型号与版本。')
    directory = ROOT / 'data/team_cases' / case_id
    fault_expected = read_json(directory / 'expected.json')
    normal_expected = {'status': 'awaiting_verification', 'findings': [], 'unknowns': []}
    stages = meta.get('stages', {})
    if not isinstance(stages, dict):
        raise ValueError('record.json 的 stages 须为包含 before 和 after 的对象。')
    if 'fallback' in stages and case_id != 'lab_02':
        raise ValueError('fallback 阶段当前仅用于 lab_02。')
    phases = FALLBACK_STAGES if 'fallback' in stages else STAGES
    times = {}
    stored_files = snapshots if snapshots is not None else {}
    real_source = report['source'] in REAL_SOURCES
    for phase in phases:
        stage_meta = stages.get(phase, {})
        if not isinstance(stage_meta, dict):
            raise ValueError(f'record.json 的 {phase} 须为包含采集时间和路由表说明的对象。')
        stamp = capture_time(stage_meta.get('captured_at'))
        times[phase] = stamp
        if stamp is None:
            report['issues'].append(f'{phase} 缺少带时区的采集时间。')
        if stage_meta.get('complete_route_tables') is not True:
            report['issues'].append(f'{phase} 尚未确认两份路由表均为完整输出。')
        files = {}
        unreadable = set()
        for name in RAW_FILES:
            path = folder / phase / name
            if path.is_file():
                try:
                    text = read_terminal_text(path)
                except ValueError as error:
                    report['issues'].append(f'{phase}/{error}')
                    unreadable.add(name)
                    continue
                if text.strip():
                    files[name] = text
        missing = sorted(set(RAW_FILES) - files.keys() - unreadable)
        report['issues'].extend(f'待采集：{phase}/{name}' for name in missing)
        if not missing and not unreadable and stamp is not None and stage_meta.get('complete_route_tables') is True:
            template = read_json(directory / ('repaired.json' if phase == 'after' else 'input.json'))
            healthy = phase == 'after' or case_id == 'lab_01'
            ports, issues = lab02_topology_interfaces(template, files) if case_id == 'lab_02' else (None, [])
            report['stages'][phase] = {'captured_at': stamp.isoformat(), **check_stage(
                template, normal_expected if healthy else fault_expected, files, healthy=healthy,
                require_route_evidence=real_source, fallback=phase == 'fallback',
                topology_interfaces=ports if real_source or phase == 'fallback' else None)}
            if ports is not None:
                stage = report['stages'][phase]
                stage['topology_interfaces'] = ports
                stage['issues'].extend(issues)
                if phase != 'before' and (baseline := report['stages'].get('before')):
                    baseline_ports = baseline['topology_interfaces']
                    for port in sorted(baseline_ports.keys() | ports.keys()):
                        old, current = baseline_ports.get(port), ports.get(port)
                        if old != current:
                            stage['issues'].append(f'{port} 与 before 阶段不一致（{old or "未识别"} → {current or "未识别"}）。')
            if snapshots is not None or case_id == 'lab_02' and real_source:
                stored_files[phase] = files
    for earlier, later in zip(phases, phases[1:]):
        if times[earlier] is not None and times[later] is not None and times[earlier] >= times[later]:
            report['issues'].append(f'{later} 的采集时间必须晚于 {earlier}。')
    if case_id == 'lab_02' and real_source:
        verify_lab02_goals(report['stages'], stored_files)
    if not report['issues']:
        bad = any(stage['issues'] for stage in report['stages'].values())
        report['status'] = 'mismatch' if bad else 'fixture_pass' if report['source'] == 'fixture' else 'recorded_observations_match'
    return report


def export_capture(folder, output):
    """Create one upload-ready material set per checked capture phase."""
    snapshots = {}
    report = check_capture(folder, snapshots=snapshots)
    if report['case_id'] != 'lab_02' or report['status'] != 'recorded_observations_match':
        raise ValueError('仅导出通过核验的 lab_02 华为设备或仿真实采。夹具与待采集目录不能导出。')
    neighbors = report['stages']['after']['full_neighbor_router_ids']
    # Do not place expected.json, answers, or raw originals in the website bundle.
    phases = {phase: lab02_upload_materials(snapshots[phase], stage['captured_at'], neighbors)
              for phase, stage in report['stages'].items()}
    if output.is_relative_to(folder):
        raise ValueError('导出目录须与原始采集目录分开。')
    output.mkdir(parents=True, exist_ok=False)
    for phase, materials in phases.items():
        destination = output / phase
        destination.mkdir()
        for name, content in materials.items():
            (destination / name).write_text(content, encoding='utf-8')
    notes = ['确认材料允许共享，并人工检查其中的账号、地址和设备信息后再上传。',
             f'新建同一实验会话，上传 before/ 内全部材料，提问：{REPAIR_QUESTIONS["before"]}']
    notes.extend(f'在同一会话补充 {phase}/ 同名材料，核对这一步，提问：{REPAIR_QUESTIONS[phase]}'
                 for phase in phases if phase != 'before')
    (output / '上传说明.txt').write_text('\n'.join(notes) + '\n', encoding='utf-8')


def local_capture(path):
    path = path.resolve()
    runtime = (ROOT / 'runtime').resolve()
    if path == runtime or not path.is_relative_to(runtime):
        raise ValueError('采集目录须放在项目 runtime/ 下，例如 runtime/b-evidence/lab_02')
    return path


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest='task', required=True)
    init = commands.add_parser('init', help='建立空的采集目录')
    init.add_argument('case', choices=CASES)
    init.add_argument('directory', type=Path)
    init.add_argument('--with-fallback', action='store_true', help='为 lab_02 增加静态路由过渡阶段')
    check = commands.add_parser('check', help='核验实际采集文件并输出 verification.json')
    check.add_argument('directory', type=Path)
    ingest = commands.add_parser('import-terminals', help='将某阶段的 4 份完整终端文本拆成待核验材料')
    ingest.add_argument('directory', type=Path)
    ingest.add_argument('phase', choices=FALLBACK_STAGES)
    ingest.add_argument('terminals', type=Path, help='含 R1.txt、R2.txt、PC1.txt、PC2.txt 的本地目录')
    export = commands.add_parser('export', help='核验 lab_02 实采并导出首页材料')
    export.add_argument('directory', type=Path)
    export.add_argument('output', type=Path)
    args = cli.parse_args()
    folder = local_capture(args.directory)
    if args.task == 'init':
        if args.with_fallback and args.case != 'lab_02':
            cli.error('--with-fallback 当前仅用于 lab_02。')
        phases = FALLBACK_STAGES if args.with_fallback else STAGES
        folder.mkdir(parents=True, exist_ok=False)
        for phase in phases:
            (folder / phase).mkdir()
        record = {'case_id': args.case, 'source': None, 'environment': '', 'stages': {
            phase: {'captured_at': None, 'complete_route_tables': False} for phase in phases}}
        (folder / 'record.json').write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(f'采集目录：{folder}\n{"、".join(phases)} 各保存：\n' + '\n'.join(RAW_FILES))
        return 0
    if args.task == 'export':
        try:
            output = local_capture(args.output)
            export_capture(folder, output)
        except (ValueError, OSError) as error:
            cli.error(str(error))
        print(f'首页材料：{output}')
        return 0
    if args.task == 'import-terminals':
        try:
            count = import_terminals(folder, args.phase, args.terminals.resolve())
        except (ValueError, OSError) as error:
            cli.error(str(error))
        print(f'{args.phase}：已拆分 {count} 份材料。请填写实际采集时间和来源，再运行 check。')
        return 0
    try:
        report = check_capture(folder)
    except (ValueError, OSError) as error:
        cli.error(str(error))
    target = folder / 'verification.json'
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'{report["case_id"]}: {report["status"]} → {target}')
    for item in report['issues']:
        print(f'- {item}')
    for phase, stage in report['stages'].items():
        if assessment := stage.get('goal_assessment'):
            print(f'{phase}：{assessment["passed"]}/{assessment["total"]} 项实验目标通过')
        for item in stage['issues']:
            print(f'- {phase}：{item}')
    return {'pending': 2, 'mismatch': 1}.get(report['status'], 0)


if __name__ == '__main__':
    raise SystemExit(main())
