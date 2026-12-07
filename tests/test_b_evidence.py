"""Synthetic fixtures for the evidence checker; these are not experiment captures."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.verify_b_evidence import (ROOT, TERMINAL_COMMANDS, capture_time, check_capture, check_stage,
                                       export_capture, import_terminals, read_json, split_terminal,
                                       CAPTURE_FILES, LAB02_INSTRUCTIONS, ROUTE_TARGETS)
from labagent.experiment_goals import check_goals, check_route_selection, evidence_blocks
from labagent.investigation import execute_tool, source_bundle


LAB = ROOT / 'data/team_cases/lab_02'
NORMAL = {'status': 'awaiting_verification', 'findings': [], 'unknowns': []}
HEADER = 'Destination/Mask Proto Pre Cost Flags NextHop Interface\n'


def fixture(healthy):
    case = read_json(LAB / ('repaired.json' if healthy else 'input.json'))
    files = {f'{router}-config.txt': config for router, config in case['configs'].items()}
    for router, local, remote, rid, prefix in (
        ('R1', '10.12.0.1', '10.12.0.2', '2.2.2.2', '192.168.20.0/24'),
        ('R2', '10.12.0.2', '10.12.0.1', '1.1.1.1', '192.168.10.0/24'),
    ):
        files[f'{router}-ospf.txt'] = (f'Area 0.0.0.0 interface {local}\nRouter ID: {rid} Address: {remote}\nState: Full\n'
                                       if healthy else 'OSPF Process 1\nTotal number of peer(s): 0\n')
        files[f'{router}-routes.txt'] = HEADER + f'10.12.0.0/24 Direct 0 0 D {local} GE0/0/0\n'
        if healthy:
            files[f'{router}-routes.txt'] += f'{prefix} OSPF 10 2 D {remote} GE0/0/0\n'
    for pc, target in (('PC1', '192.168.20.10'), ('PC2', '192.168.10.10')):
        received = 5 if healthy else 0
        files[f'{pc}-ping.txt'] = f'PING {target}:\n5 packet(s) transmitted\n{received} packet(s) received\n'
    return case, files


def static_fallback_fixture():
    case, files = fixture(False)
    _, restored = fixture(True)
    for router, (_, prefix) in ROUTE_TARGETS.items():
        network, length = prefix.split("/")
        hop = "10.12.0.2" if router == "R1" else "10.12.0.1"
        files[f"{router}-routes.txt"] = restored[f"{router}-routes.txt"].replace(" OSPF ", " Static ")
        files[f"{router}-config.txt"] = case["configs"][router].replace(
            "return", f"ip route-static {network} {length} {hop}\nreturn")
    for pc in ("PC1", "PC2"):
        files[f"{pc}-ping.txt"] = restored[f"{pc}-ping.txt"]
    return case, files


class BEvidenceTests(unittest.TestCase):
    def test_terminal_router_requires_full_commands_and_rejects_duplicates_or_wrong_device(self):
        good = '<R1>display current-configuration\n#\nsysname R1\nreturn\n<R1>display ospf peer\nTotal number of peer(s): 0\n<R1>display ip routing-table\nRouting Table : Public\n<R1>\n'
        self.assertEqual(set(split_terminal('R1', good)), {'R1-config.txt', 'R1-ospf.txt', 'R1-routes.txt'})
        for raw, problem in ((good.replace('routing-table', 'routing-table protocol ospf'), '缺少'),
                             (good.replace('<R1>display ospf', '<R2>display ospf'), '其他设备'),
                             (good + '<R1>display ospf peer\nTotal number of peer(s): 0\n', '多次输出')):
            with self.subTest(problem=problem), self.assertRaisesRegex(ValueError, problem):
                split_terminal('R1', raw)

    def test_lab02_synthetic_vrp_checklist_agrees_for_manual_and_mcp_observations(self):
        question = LAB02_INSTRUCTIONS + "R1 的 OSPF 邻居 2.2.2.2 应达到 Full。\nR2 的 OSPF 邻居 1.1.1.1 应达到 Full。"
        instructions = question.splitlines()
        specs = (
            ("reachability", "PC1", "192.168.20.10", "", 3),
            ("reachability", "PC2", "192.168.10.10", "", 3),
            ("route_protocol", "R1", "192.168.20.0/24", "OSPF", 4),
            ("route_protocol", "R2", "192.168.10.0/24", "OSPF", 4),
            ("ospf_neighbor", "R1", "2.2.2.2", "Full", 5),
            ("ospf_neighbor", "R2", "1.1.1.1", "Full", 6),
        )
        goals = [{"id": f"{kind}:{device}", "title": f"{device} {target}", "kind": kind, "device": device,
                  "target": target, "expected": expected,
                  "instruction": {"source_id": "question:initial", "line": line, "quote": instructions[line - 1]}}
                 for kind, device, target, expected, line in specs]
        for connected in (False, True):
            previous = None
            for healthy, expected_passes in ((False, 1), (True, 8)):
                with self.subTest(connected=connected, healthy=healthy):
                    _, files = fixture(healthy)
                    count = 1 + int(healthy)
                    for router in ("R1", "R2"):
                        name = f"{router}-routes.txt"
                        files[name] = f"Routing Table : Public\nDestinations : {count} Routes : {count}\n" + files[name]
                    materials = {}
                    for name, body in files.items():
                        device, command = CAPTURE_FILES[name]
                        if connected and device in {"R1", "R2"}:
                            hour = 9 + int(healthy)
                            prefix = f"设备：{device}\n命令：{command}\n采集时间：2026-12-02T{hour:02d}:00:00+00:00\n"
                            materials["MCP-" + name] = prefix + body
                        else:
                            materials[name] = f"<{device}>{command}\n" + body
                    sources, _ = source_bundle({"question": question, "configs": materials}, previous_materials=previous)
                    assessment = check_goals(goals, sources, previous_materials=previous)
                    statuses = [check["status"] for check in assessment["checks"]]
                    self.assertEqual(statuses.count("passed"), expected_passes)
                    self.assertEqual(statuses.count("failed"), 8 - expected_passes)
                    for check in assessment["checks"]:
                        self.assertTrue(check["evidence"], check)
                        for ref in check["evidence"]:
                            self.assertEqual(sources[ref["source_id"]]["lines"][ref["line"] - 1], ref["quote"])
                    previous = materials

    def test_real_source_mode_requires_proof_for_missing_route(self):
        case, files = fixture(False)
        expected = read_json(LAB / 'expected.json')
        result = check_stage(case, expected, files, healthy=False, require_route_evidence=True)
        self.assertTrue(any('未证明当前选路' in issue for issue in result['issues']))
        for router in ('R1', 'R2'):
            files[f'{router}-routes.txt'] = 'Routing Table : Public\nDestinations : 1 Routes : 1\n' + files[f'{router}-routes.txt']
        checked = check_stage(case, expected, files, healthy=False, require_route_evidence=True)
        self.assertEqual(checked['issues'], [])
        files['R1-routes.txt'] = '<R2>display ip routing-table\n' + files['R1-routes.txt']
        scoped = check_stage(case, expected, files, healthy=False, require_route_evidence=True)
        self.assertTrue(any('其他设备提示符' in issue for issue in scoped['issues']))

    def test_real_source_rejects_mislabeled_neighbor_and_ping_evidence(self):
        case, files = fixture(True)
        for router in ('R1', 'R2'):
            files[f'{router}-routes.txt'] = 'Routing Table : Public\nDestinations : 2 Routes : 2\n' + files[f'{router}-routes.txt']
        files['R1-ospf.txt'] = '<R2>display ospf peer\n' + files['R1-ospf.txt']
        files['PC1-ping.txt'] = ('eNSP terminal\nPC> ping 192.168.20.10\n' + files['PC1-ping.txt'] +
                                 'PC2> ping 192.168.10.10\n')
        result = check_stage(case, NORMAL, files, healthy=True, require_route_evidence=True)
        self.assertTrue(any('R1' in item and '其他设备提示符' in item for item in result['issues']))
        self.assertTrue(any('PC1' in item and '其他设备提示符' in item for item in result['issues']))
        self.assertEqual(result['pings'], {})

    def test_real_source_keeps_command_scope_and_requires_one_capture_per_file(self):
        case, files = fixture(False)
        expected = read_json(LAB / 'expected.json')
        for router in ('R1', 'R2'):
            files[f'{router}-routes.txt'] = 'Routing Table : Public\nDestinations : 1 Routes : 1\n' + files[f'{router}-routes.txt']
        files['PC1-ping.txt'] = 'PC> ping -c 5 192.168.20.10\n' + files['PC1-ping.txt']
        checked = check_stage(case, expected, files, healthy=False, require_route_evidence=True)
        self.assertEqual(checked['issues'], [])
        self.assertIn('PC1-ping.txt', split_terminal('PC1', files['PC1-ping.txt']))
        for name, prompt, problem in (
            ('R1-config.txt', '<R1>display current-configuration interface GigabitEthernet0/0/0', '完整输出'),
            ('R1-ospf.txt', '<R1>display ospf 2 peer', '完整输出'),
            ('R1-routes.txt', '<R1>display ip routing-table protocol ospf', '完整输出'),
            ('PC2-ping.txt', 'PC> ping 192.168.20.10', '完整输出'),
            ('R1-ospf.txt', '<R1>display ospf peer\nTotal number of peer(s): 0\n<R1>display ospf peer', '多次输出'),
        ):
            with self.subTest(capture=name, prompt=prompt):
                incorrect = {**files, name: prompt + '\n' + files[name]}
                result = check_stage(case, expected, incorrect, healthy=False, require_route_evidence=True)
                self.assertEqual(result['diagnosis_status'], 'needs_information')
                self.assertTrue(any(problem in issue for issue in result['issues']), result)

    def test_import_reads_windows_terminal_encodings_without_changing_sources(self):
        base = ROOT / 'runtime/tests'
        base.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=base) as directory:
            root = Path(directory)
            capture = root / 'capture'
            capture.mkdir()
            (capture / 'record.json').write_text('{"case_id":"lab_02"}', encoding='utf-8')
            terminals = root / 'terminals'
            terminals.mkdir()
            for router, encoding in (('R1', 'gb18030'), ('R2', 'utf-16')):
                raw = ''.join(f'\x1b[32m<{router}>\x1b[0m{command}\r\n终端原X\b文\r\n'
                              for command in TERMINAL_COMMANDS).encode(encoding)
                (terminals / f'{router}.txt').write_bytes(raw)
            for pc, target in (('PC1', '192.168.20.10'), ('PC2', '192.168.10.10')):
                (terminals / f'{pc}.txt').write_text(f'PC> ping {target}\n收包统计\n', encoding='utf-8-sig')
            originals = {path: path.read_bytes() for path in terminals.iterdir()}
            self.assertEqual(import_terminals(capture, 'before', terminals), 8)
            for router in ('R1', 'R2'):
                self.assertEqual((capture / 'before' / f'{router}-config.txt').read_text(encoding='utf-8'),
                                 f'<{router}>display current-configuration\n终端原文\n')
            self.assertEqual({path: path.read_bytes() for path in terminals.iterdir()}, originals)

    def test_malformed_manifest_names_the_invalid_section(self):
        base = ROOT / 'runtime/tests'
        base.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=base) as directory:
            folder = Path(directory)
            for meta, section in (([], 'record.json'), ({'case_id': 'lab_02', 'stages': None}, 'stages'),
                                  ({'case_id': 'lab_02', 'stages': {'before': []}}, 'before')):
                with self.subTest(section=section):
                    (folder / 'record.json').write_text(json.dumps(meta), encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, section):
                        check_capture(folder)

    def test_exports_only_checked_capture_and_keeps_phase_materials_separate(self):
        # Use an ephemeral simulation of the real-source file contract, never a shared device record.
        base = ROOT / 'runtime/tests'
        base.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=base) as directory:
            root = Path(directory)
            capture, output = root / 'capture', root / 'upload'
            capture.mkdir()
            meta = {'case_id': 'lab_02', 'source': 'fixture', 'environment': 'local synthetic test', 'stages': {}}
            for phase, healthy, hour in (('before', False, '09'), ('after', True, '10')):
                (capture / phase).mkdir()
                meta['stages'][phase] = {'captured_at': f'2026-11-19T{hour}:00:00+08:00', 'complete_route_tables': True}
                _, files = fixture(healthy)
                for router in ('R1', 'R2'):
                    count = 2 if healthy else 1
                    files[f'{router}-routes.txt'] = f'Routing Table : Public\nDestinations : {count} Routes : {count}\n' + files[f'{router}-routes.txt']
                for name in ('R2-config.txt', 'R1-ospf.txt'):
                    files[name] = files[name].replace('2.2.2.2', '2.2.2.22')
                terminals = root / (phase + '-terminals')
                terminals.mkdir()
                files['R1-config.txt'] = files['R1-config.txt'].replace(
                    '\nreturn\n', '\n# sample-password remove-this-value\nreturn\n')
                for router in ('R1', 'R2'):
                    (terminals / f'{router}.txt').write_text(''.join(
                        f'<{router}>{command}\n' + files[f'{router}-{kind}.txt']
                        for command, kind in TERMINAL_COMMANDS.items()), encoding='utf-8')
                for pc, target in (('PC1', '192.168.20.10'), ('PC2', '192.168.10.10')):
                    (terminals / f'{pc}.txt').write_text(f'PC> ping {target}\n' + files[f'{pc}-ping.txt'], encoding='utf-8')
            record = capture / 'record.json'
            record.write_text(json.dumps(meta), encoding='utf-8')
            for phase in ('before', 'after'):
                terminals = root / (phase + '-terminals')
                self.assertEqual(import_terminals(capture, phase, terminals), 8)
                with self.assertRaisesRegex(ValueError, '已有采集文件'):
                    import_terminals(capture, phase, terminals)
                self.assertIn('PC> ping', (terminals / 'PC1.txt').read_text(encoding='utf-8'))
            self.assertEqual(check_capture(capture)['status'], 'fixture_pass')
            route = capture / 'before/R1-routes.txt'
            route_text = route.read_text(encoding='utf-8')
            route.write_text(route_text, encoding='utf-16')
            self.assertEqual(check_capture(capture)['status'], 'fixture_pass')
            route.write_bytes(b'\x00\x00')
            malformed = check_capture(capture)
            self.assertEqual(malformed['status'], 'pending')
            self.assertTrue(any('before/R1-routes.txt 无法读取' in item for item in malformed['issues']))
            route.write_text(route_text, encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '仅导出'):
                export_capture(capture, output)
            self.assertFalse(output.exists())
            meta['source'] = 'vrp_simulator'
            record.write_text(json.dumps(meta), encoding='utf-8')
            neighbors = capture / 'before/R1-ospf.txt'
            original = neighbors.read_text(encoding='utf-8')
            neighbors.write_text(original.replace('<R1>', '<R2>'), encoding='utf-8')
            self.assertEqual(check_capture(capture)['status'], 'mismatch')
            with self.assertRaisesRegex(ValueError, '仅导出'):
                export_capture(capture, output)
            self.assertFalse(output.exists())
            neighbors.write_text(original, encoding='utf-8')
            export_capture(capture, output)
            self.assertEqual({p.name for p in (output / 'before').iterdir()}, {p.name for p in (output / 'after').iterdir()})
            self.assertEqual(len(list((output / 'after').iterdir())), 9)
            self.assertNotIn('remove-this-value', (output / 'after/R1.cfg').read_text(encoding='utf-8'))
            previous = None
            context = {}
            for phase, status, hour, passes in (('before', 'no_match', '01', 1), ('after', 'observed', '02', 8)):
                config = {p.name: p.read_text(encoding='utf-8') for p in (output / phase).iterdir()}
                for name, body in config.items():
                    if name != '实验说明.txt':
                        self.assertEqual(body.splitlines()[2], f'采集时间：2026-11-19T{hour}:00:00+00:00')
                self.assertEqual(config['PC1-ping.log'].splitlines()[3], '<PC1>ping 192.168.20.10')
                payload = {'configs': config}
                sources, _ = source_bundle(payload, previous_materials=previous)
                self.assertEqual(check_route_selection('R1', '192.168.20.10', evidence_blocks(sources))['status'], status)
                rubric = next(source for source in sources.values() if source['device'] == '实验说明.txt')
                rubric_id = rubric['source_id']
                seen = set()
                execute_tool('read_source', {'source_id': rubric_id, 'start_line': 1, 'end_line': 6}, payload, sources, seen)
                if previous is None:
                    specs = (
                        ('reachability', 'PC1', '192.168.20.10', '', 3),
                        ('reachability', 'PC2', '192.168.10.10', '', 3),
                        ('route_protocol', 'R1', '192.168.20.0/24', 'OSPF', 4),
                        ('route_protocol', 'R2', '192.168.10.0/24', 'OSPF', 4),
                        ('ospf_neighbor', 'R1', '2.2.2.22', 'Full', 5),
                        ('ospf_neighbor', 'R2', '1.1.1.1', 'Full', 6),
                    )
                    args = {'goals': [
                        {'id': f'{kind}:{device}', 'title': f'{device} {target}', 'kind': kind, 'device': device,
                         'target': target, 'expected': expected, 'instruction': {'source_id': rubric_id, 'line': line}}
                        for kind, device, target, expected, line in specs
                    ]}
                else:
                    self.assertEqual(config['实验说明.txt'], previous['实验说明.txt'])
                    args = {}
                assessment, _ = execute_tool('check_experiment_goals', args, payload, sources, seen,
                                             previous_materials=previous, diagnostic_context=context)
                statuses = [check['status'] for check in assessment['checks']]
                self.assertEqual(statuses.count('passed'), passes, assessment)
                self.assertEqual(statuses.count('failed'), 8 - passes, assessment)
                for check in assessment['checks']:
                    self.assertTrue(check['evidence'])
                    for ref in check['evidence']:
                        self.assertEqual(sources[ref['source_id']]['lines'][ref['line'] - 1], ref['quote'])
                previous = config

    def test_optional_static_fallback_is_checked_and_exported_between_the_two_captures(self):
        base = ROOT / "runtime/tests"
        base.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=base) as directory:
            root = Path(directory)
            capture, output = root / "capture", root / "upload"
            capture.mkdir()
            stages = {}
            for phase, hour, count, files in (
                    ("before", 9, 1, fixture(False)[1]),
                    ("fallback", 10, 2, static_fallback_fixture()[1]),
                    ("after", 11, 2, fixture(True)[1])):
                stages[phase] = {"captured_at": f"2026-12-02T{hour:02d}:00:00+08:00", "complete_route_tables": True}
                for router in ROUTE_TARGETS:
                    name = f"{router}-routes.txt"
                    files[name] = f"Routing Table : Public\nDestinations : {count} Routes : {count}\n" + files[name]
                transcripts = root / f"{phase}-terminals"
                transcripts.mkdir()
                for device in ("R1", "R2", "PC1", "PC2"):
                    text = "".join(f"<{device}>{command}\n{files[name].rstrip()}\n"
                                   for name, (owner, command) in CAPTURE_FILES.items() if owner == device)
                    (transcripts / f"{device}.txt").write_text(text, encoding="utf-8")
            record = capture / "record.json"
            meta = {"case_id": "lab_02", "source": "fixture", "environment": "synthetic tests",
                    "stages": {phase: data for phase, data in stages.items() if phase != "fallback"}}
            record.write_text(json.dumps(meta), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "登记 fallback"):
                import_terminals(capture, "fallback", root / "fallback-terminals")
            meta["stages"] = stages
            record.write_text(json.dumps(meta), encoding="utf-8")
            for phase in stages:
                self.assertEqual(import_terminals(capture, phase, root / f"{phase}-terminals"), 8)
            report = check_capture(capture)
            self.assertEqual(report["status"], "fixture_pass", report)
            self.assertEqual(list(report["stages"]), list(stages))
            fallback = report["stages"]["fallback"]
            self.assertEqual(fallback["diagnosis_status"], "fault_found")
            self.assertEqual(fallback["full_neighbor_sources"], [])
            self.assertTrue(all(route["protocol"] == "Static" for route in fallback["selected_routes"].values()))
            self.assertTrue(all(row["sent"] == row["received"] == 5 for row in fallback["pings"].values()))
            meta["source"] = "vrp_simulator"
            record.write_text(json.dumps(meta), encoding="utf-8")
            peer = capture / "fallback/R1-ospf.txt"
            original_peer = peer.read_text(encoding="utf-8")
            peer.write_text("<R1>display ospf peer\nArea 0.0.0.0 interface 10.12.0.1\n"
                            "Router ID: 2.2.2.2 Address: 10.12.0.2\nState: Unknown\n", encoding="utf-8")
            ambiguous = check_capture(capture)
            self.assertEqual(ambiguous["status"], "mismatch")
            neighbor = next(check for check in ambiguous["stages"]["fallback"]["goal_assessment"]["checks"]
                            if check["id"] == "ospf_neighbor:R1")
            self.assertEqual(neighbor["status"], "needs_evidence")
            with self.assertRaisesRegex(ValueError, "仅导出"):
                export_capture(capture, output)
            peer.write_text(original_peer, encoding="utf-8")

            route = capture / "fallback/R1-routes.txt"
            static_text = route.read_text(encoding="utf-8")
            route.write_text(static_text.replace(" Static ", " OSPF "), encoding="utf-8")
            wrong_protocol = check_capture(capture)
            self.assertEqual(wrong_protocol["status"], "mismatch")
            self.assertTrue(wrong_protocol["stages"]["fallback"]["issues"])
            with self.assertRaisesRegex(ValueError, "仅导出"):
                export_capture(capture, output)
            route.write_text(static_text, encoding="utf-8")

            stamp = stages["fallback"]["captured_at"]
            stages["fallback"]["captured_at"] = stages["after"]["captured_at"]
            record.write_text(json.dumps(meta), encoding="utf-8")
            unchanged = check_capture(capture)
            self.assertEqual(unchanged["status"], "pending")
            self.assertIn("after 的采集时间必须晚于 fallback。", unchanged["issues"])
            stages["fallback"]["captured_at"] = stamp
            record.write_text(json.dumps(meta), encoding="utf-8")
            report = check_capture(capture)
            self.assertEqual(report["status"], "recorded_observations_match", report)
            export_capture(capture, output)
            for phase, passes in (("before", 1), ("fallback", 3), ("after", 8)):
                with self.subTest(phase=phase):
                    goals = report["stages"][phase]["goal_assessment"]
                    self.assertEqual((goals["passed"], goals["total"]), (passes, 8))
                    self.assertEqual(len(goals["checks"]), 8)
                    for check in goals["checks"]:
                        self.assertTrue(check["evidence"])
                        for ref in [check["instruction"], *check["evidence"]]:
                            lines = (output / phase / ref["device"]).read_text(encoding="utf-8").splitlines()
                            self.assertEqual(lines[ref["line"] - 1], ref["quote"])
            bundle = {p.name: p.read_text(encoding="utf-8") for p in (output / "fallback").iterdir()}
            self.assertEqual(len(bundle), 9)
            self.assertIn("采集时间：2026-12-02T02:00:00+00:00", bundle["R1-routes.log"])
            self.assertEqual(bundle["实验说明.txt"], (output / "after/实验说明.txt").read_text(encoding="utf-8"))
            notes = (output / "上传说明.txt").read_text(encoding="utf-8")
            self.assertLess(notes.index("before/"), notes.index("fallback/"))
            self.assertLess(notes.index("fallback/"), notes.index("after/"))

    def test_area_fault_and_recovery_evidence(self):
        before, before_files = fixture(False)
        after, after_files = fixture(True)
        failed = check_stage(before, read_json(LAB / 'expected.json'), before_files, healthy=False)
        recovered = check_stage(after, NORMAL, after_files, healthy=True)
        self.assertEqual(failed['issues'], [])
        self.assertEqual(failed['diagnosis_status'], 'fault_found')
        self.assertEqual(recovered['issues'], [])
        self.assertEqual(recovered['diagnosis_status'], 'verified_from_observations')
        self.assertNotEqual(failed['config_fingerprint'], recovered['config_fingerprint'])

    def test_lab02_rejects_a_valid_repair_capture_from_a_different_topology(self):
        base = ROOT / "runtime/tests"
        base.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=base) as directory:
            root = Path(directory)
            capture = root / "capture"
            stages = {}
            snapshots = {}
            for phase, hour, count, files in (
                    ("before", 9, 1, fixture(False)[1]),
                    ("fallback", 10, 2, static_fallback_fixture()[1]),
                    ("after", 11, 2, fixture(True)[1])):
                stages[phase] = {"captured_at": f"2026-12-02T{hour:02d}:00:00+08:00", "complete_route_tables": True}
                for router in ROUTE_TARGETS:
                    name = f"{router}-routes.txt"
                    files[name] = f"Routing Table : Public\nDestinations : {count} Routes : {count}\n" + files[name]
                snapshots[phase] = files
                (capture / phase).mkdir(parents=True)
                for name, text in files.items():
                    (capture / phase / name).write_text(text, encoding="utf-8")
            (capture / "record.json").write_text(json.dumps({
                "case_id": "lab_02", "source": "vrp_simulator", "environment": "synthetic tests", "stages": stages,
            }), encoding="utf-8")
            good = check_capture(capture)
            self.assertEqual(good["status"], "recorded_observations_match", good)
            self.assertEqual(good["stages"]["before"]["topology_interfaces"]["R1 ge0/0/0"], "10.12.0.1/24")
            self.assertEqual(good["stages"]["before"]["topology_interfaces"]["R2 ge0/0/2"], "192.168.20.1/24")

            after = {name: text.replace("10.12.0.", "10.13.0.") for name, text in snapshots["after"].items()}
            case, _ = fixture(True)
            independent = check_stage(case, NORMAL, after, healthy=True, require_route_evidence=True)
            self.assertEqual(independent["issues"], [])
            for name, text in after.items():
                (capture / "after" / name).write_text(text, encoding="utf-8")
            mismatched = check_capture(capture)
            self.assertEqual(mismatched["status"], "mismatch")
            self.assertIn("R1 ge0/0/0 与 before 阶段不一致（10.12.0.1/24 → 10.13.0.1/24）。",
                          mismatched["stages"]["after"]["issues"])
            with self.assertRaisesRegex(ValueError, "仅导出"):
                export_capture(capture, root / "upload")
            self.assertFalse((root / "upload").exists())
            for name, text in snapshots["after"].items():
                (capture / "after" / name).write_text(text, encoding="utf-8")
            route = capture / "after/R1-routes.txt"
            original_route = snapshots["after"]["R1-routes.txt"]
            for wrong_route in (original_route.replace("10.12.0.2 GE0/0/0", "10.12.0.6 GE0/0/0"),
                                original_route.replace("10.12.0.2 GE0/0/0", "10.12.0.2 GE0/0/9")):
                with self.subTest(route=wrong_route.splitlines()[-1]):
                    route.write_text(wrong_route, encoding="utf-8")
                    mismatched = check_capture(capture)
                    self.assertEqual(mismatched["status"], "mismatch")
                    self.assertIn("R1 的目标路由与实验互联口、对端下一跳不一致（ge0/0/0 经 10.12.0.2）。",
                                  mismatched["stages"]["after"]["issues"])
            route.write_text(original_route, encoding="utf-8")
            lan = capture / "fallback/R2-config.txt"
            lan.write_text(snapshots["fallback"]["R2-config.txt"].replace("192.168.20.1 ", "192.168.20.254 "), encoding="utf-8")
            mismatched = check_capture(capture)
            self.assertEqual(mismatched["status"], "mismatch")
            self.assertIn("R2 ge0/0/2 与 before 阶段不一致（192.168.20.1/24 → 192.168.20.254/24）。",
                          mismatched["stages"]["fallback"]["issues"])

    def test_static_route_cannot_substitute_for_ospf(self):
        case, files = fixture(True)
        files['R2-routes.txt'] = files['R2-routes.txt'].replace(' OSPF ', ' Static ')
        result = check_stage(case, NORMAL, files, healthy=True)
        self.assertTrue(any('R2 未选中预期的 OSPF 路由' in item for item in result['issues']))

    def test_wrong_reverse_target_and_neighbor_are_detected(self):
        case, files = fixture(True)
        files['PC2-ping.txt'] = files['PC2-ping.txt'].replace('192.168.10.10', '10.12.0.1')
        files['R2-ospf.txt'] = files['R2-ospf.txt'].replace('Address: 10.12.0.1', 'Address: 10.12.0.9')
        result = check_stage(case, NORMAL, files, healthy=True)
        self.assertTrue(any('PC2 缺少' in item for item in result['issues']))
        self.assertTrue(any('各一条' in item for item in result['issues']))

    def test_recovery_rejects_duplicate_or_invalid_router_ids(self):
        case, files = fixture(True)
        for router_id in ('1.1.1.1', '256.2.2.2'):
            with self.subTest(router_id=router_id):
                wrong_id = {**files, 'R1-ospf.txt': files['R1-ospf.txt'].replace('2.2.2.2', router_id)}
                result = check_stage(case, NORMAL, wrong_id, healthy=True)
                self.assertTrue(any('有效且不同的对端 Router ID' in issue for issue in result['issues']))

    def test_unknown_neighbor_text_is_not_proof_of_failure(self):
        case, files = fixture(False)
        files['R2-ospf.txt'] = 'OSPF Process 1\n--- more ---\n'
        result = check_stage(case, read_json(LAB / 'expected.json'), files, healthy=False)
        self.assertTrue(any('R2 邻居输出' in item for item in result['issues']))

    def test_time_requires_zone(self):
        self.assertIsNone(capture_time('2026-11-12T09:30:00'))
        self.assertIsNotNone(capture_time('2026-11-12T09:30:00+08:00'))
