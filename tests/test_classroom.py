"""Exercise live acceptance across TCP console, stdio MCP, HTTP and SQLite."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import secrets
import socketserver
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from unittest.mock import Mock, patch

from labagent.classroom import (Classroom, CONFIG, DEFAULT, DEFAULT_ASSIGNMENT, ENSP_SAMPLE, INTERFACES,
                               OSPF_INTERFACES, PEERS, PRACTICE, ROUTES, assess, assignment_fields,
                               history_credit, watch_plan)
from labagent.device_console import ConsoleError, ensp_console_ports, probe_connectivity
from labagent.local_materials import LocalMaterials
from labagent.mcp_client import LabMCPTools
from labagent.observation_text import LOCAL_FILE_TOOL
from labagent.operation_history import inspect_history
from labagent.personal import Personal
from labagent.server import create_server
from labagent.store import Store
from labagent.workflow import run_open_workflow
from scripts.connect_lab import Website, WatchCollector, authorize_watch, execute_job, write_console_config

PING = "ping -c 5 10.2.2.2"
ROOT = Path(__file__).resolve().parents[1]


class VRPConsole(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(2)
        prompt = f"<{self.server.device}>".encode()
        self.request.sendall(prompt)
        with self.request.makefile("rb") as stream:
            command = stream.readline().strip().decode("ascii")
        self.server.commands.append(command)
        output = self.server.outputs[command]
        self.request.sendall(command.encode() + b"\r\n" + output.encode() + b"\r\n" + prompt)


def run_server(stack, server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stack.callback(server.server_close)
    stack.callback(thread.join, 4)
    stack.callback(server.shutdown)


def client(url):
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def call(path, data=None, *, status=200):
        request = Request(url + path, data=json.dumps(data).encode() if data is not None else None,
                          headers={"Content-Type": "application/json"})
        try:
            response = opener.open(request, timeout=10)
        except HTTPError as error:
            response = error
        with response:
            if response.status != status:
                raise AssertionError(f"{path}: {response.status}, {response.read().decode()}")
            if "json" in response.headers.get("Content-Type", ""):
                return json.load(response)
            return response.read().decode()
    return call


def console_outputs(area, protocol, received):
    peer = (" Area 0.0.0.0 interface 10.12.0.1\n Router ID: 2.2.2.2 Address: 10.12.0.2\n"
            " State: Full\n Dead timer due in 36 sec")
    return {
        "R1": {PEERS: peer, ROUTES: "Route Flags: R - relay, D - download to fib\n"
               "Routing Tables: Public\nDestinations : 1        Routes : 1\n"
               f"Destination/Mask Proto Pre Cost Flags NextHop Interface\n10.2.2.2/32 {protocol} 10 2 D 10.12.0.2 GigabitEthernet0/0/0",
               PING: f"PING 10.2.2.2: 56 data bytes\nReply time=2 ms\n5 packet(s) transmitted\n{received} packet(s) received",
               INTERFACES: "GigabitEthernet0/0/0 10.12.0.1/24 up up"},
        "R2": {PEERS: peer, INTERFACES: "GE0/0/0 10.12.0.2/24 up up",
               OSPF_INTERFACES: "OSPF Process 1 with Router ID 2.2.2.2\n Interfaces\n"
               f" Area: 0.0.0.{area}   (MPLS TE not enabled)\n"
               " IP Address     Type      State  Cost  Pri  DR         BDR\n"
               " 10.12.0.2     Broadcast BDR    1     1    10.12.0.1 10.12.0.2",
               CONFIG: f"[V200R003C00]\n#\nsysname R2\n#\ninterface GigabitEthernet0/0/0\n ip address 10.12.0.2 255.255.255.0\n"
               f" ospf enable 1 area {area}\n#\nlocal-user test password cipher test-fixture\nreturn"},
    }


class ClassroomTests(unittest.TestCase):
    def test_watch_reads_interfaces_on_connected_topology_devices_without_goals(self):
        assignment = assignment_fields(ENSP_SAMPLE)
        devices = {"r1": "R1", "r3": "R3", "other": "Other"}
        tools = [{"function": {"name": name, "parameters": {"properties": {"command": {"enum": commands}}}}}
                 for name, commands in (("r1", [ROUTES, INTERFACES]), ("r3", [INTERFACES, CONFIG]),
                                        ("other", [INTERFACES]))]
        checks = watch_plan(assignment, tools, devices)
        self.assertEqual([(item["device"], item["arguments"]["command"]) for item in checks],
                         [("R1", ROUTES), ("R1", INTERFACES), ("R3", INTERFACES)])
        self.assertEqual(watch_plan(assignment, tools[1:], devices), [])

        outputs = [None, "GigabitEthernet0/0/0 10.0.123.1/24 up up", "GE0/0/0 10.0.123.3/24 up up"]
        snapshot = assess(assignment, checks, outputs)
        self.assertEqual(snapshot["devices"], {"R1": True, "R3": True})
        router = next(node for node in snapshot["topology"]["nodes"] if node["id"] == "R3")
        self.assertEqual(router["interfaces"][0]["address"], "10.0.123.3")
        self.assertEqual({frozenset((edge["source"], edge["target"])) for edge in snapshot["topology"]["edges"]},
                         {frozenset((name, "CLOUD1")) for name in ("R1", "R2", "R3")})
        self.assertEqual([item["status"] for item in snapshot["checks"]], ["needs_evidence"] * 4)

    def test_classroom_area_uses_vrp_interface_address_and_original_quotes(self):
        commands = (INTERFACES, OSPF_INTERFACES)
        checks = [{"device": "R2", "arguments": {"command": command}} for command in commands]
        for area, status in ((0, "passed"), (1, "failed")):
            with self.subTest(area=area):
                console = console_outputs(area, "OSPF", 5)["R2"]
                outputs = [console[command] for command in commands]
                result = assess(DEFAULT_ASSIGNMENT, checks, outputs)["checks"][0]
                self.assertEqual(result["status"], status)
                self.assertEqual([ref["quote"] for ref in result["evidence"]],
                                 [outputs[0], outputs[1].splitlines()[2], outputs[1].splitlines()[4]])
                outputs[0] = outputs[0].replace("GE0/0/0", "GE0/0/1")
                result = assess(DEFAULT_ASSIGNMENT, checks, outputs)["checks"][0]
                self.assertEqual(result["status"], "needs_evidence")

    def test_classroom_reachability_requires_the_requested_five_packets(self):
        checks = [{"device": "R1", "arguments": {"command": PING}}]
        full = console_outputs(0, "OSPF", 5)["R1"][PING]
        partial = console_outputs(0, "OSPF", 4)["R1"][PING]
        short = full.replace("5 packet(s)", "1 packet(s)")
        for text, expected in ((full, "passed"), (partial, "failed"), (short, "needs_evidence"),
                               (full + "\n" + short, "needs_evidence")):
            with self.subTest(status=expected, text=text):
                snapshot = assess(DEFAULT_ASSIGNMENT, checks, [text])
                self.assertEqual(snapshot["checks"][3]["status"], expected)
                self.assertEqual(snapshot["captures"][0]["lines"], text.splitlines())

    def test_watch_updates_teacher_grade_when_ping_target_changes_with_the_same_counts(self):
        tmp_parent = ROOT / "runtime/tests"
        tmp_parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tmp_parent) as directory:
            store = Store(Path(directory) / "state.sqlite3")
            classroom = Classroom(store)
            personal = Personal(store)
            teacher, _ = personal.authenticate({"username": "teacher", "password": "test-teacher-password"}, register=True)
            student, _ = personal.authenticate({"username": "student", "password": "test-student-password"}, register=True)
            with patch.dict(os.environ, {"LABAGENT_TEACHER_IDS": teacher["id"]}):
                code = classroom.create(teacher, {**DEFAULT, "goals": DEFAULT["goals"][3:]})["code"]
                classroom.join(student["id"], code)
                checks = [{"device": "R1", "tool": "lab_r1", "arguments": {"command": PING}}]
                watch = {"id": "ping-watch", "checks": checks}
                passing = console_outputs(0, "OSPF", 5)["R1"][PING]
                failing = console_outputs(0, "OSPF", 0)["R1"][PING]
                lab = Mock()
                lab.execute.side_effect = [{"device": "R1", "command": PING, "text": body} for body in (
                    passing, passing.replace("2 ms", "8 ms"), passing.replace("10.2.2.2", "10.2.2.3"), failing, passing)]
                website = Mock()

                def send_snapshot(_path, body):
                    snapshot = classroom.prepare_snapshot(student["id"], code, checks, body["outputs"])
                    classroom.publish(student["id"], code, snapshot)
                    return {"received": True}

                website.post.side_effect = send_snapshot
                collector = WatchCollector(lab, website)
                for count, expected in (
                    (1, "passed"), (2, "passed"), (3, "needs_evidence"), (4, "failed"), (5, "passed"),
                ):
                    with self.subTest(status=expected):
                        collector.next_sample = 0
                        collector.update(watch)
                        self.assertEqual(website.post.call_count, count)
                        record = classroom.monitor(teacher, code)["students"][0]
                        current = classroom.student(student["id"], code)["snapshot"]["checks"][0]
                        self.assertEqual(current["status"], expected)
                        self.assertEqual(record["grade"]["passed"], int(expected == "passed"))
                        self.assertEqual(record["blocker"], None if expected == "passed" else
                                         {"title": current["title"], "detail": current["detail"]})

    def test_retried_snapshot_keeps_its_timestamp_until_device_evidence_changes(self):
        tmp_parent = ROOT / "runtime/tests"
        tmp_parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tmp_parent) as directory:
            classroom = Classroom(Store(Path(directory) / "state.sqlite3"))
            checks = [{"device": "R2", "arguments": {"command": CONFIG}}]
            initial = console_outputs(1, "Static", 5)["R2"][CONFIG]
            repaired = console_outputs(0, "OSPF", 5)["R2"][CONFIG]

            def publish(text, minute):
                captured_at = datetime(2026, 12, 5, 10, minute, tzinfo=timezone.utc)
                with patch("labagent.classroom.datetime") as clock:
                    clock.now.return_value = captured_at
                    snapshot = classroom.prepare_snapshot("student", PRACTICE, checks, [text])
                    classroom.publish("student", PRACTICE, snapshot)
                return classroom.student("student", PRACTICE)["snapshot"]

            first = publish(initial, 1)
            self.assertEqual(first["checks"][0]["status"], "failed")
            duplicate = publish(initial, 2)
            self.assertEqual(duplicate, first)
            changed = publish(repaired, 3)
            self.assertEqual(changed["checks"][0]["status"], "passed")
            self.assertEqual(changed["updated_at"], "2026-12-05T10:03:00+00:00")
            self.assertEqual(publish(repaired, 4), changed)

    def test_watch_retries_the_saved_snapshot_and_discards_it_when_the_task_changes(self):
        lab = Mock()
        lab.execute.return_value = {"device": "R1", "command": PEERS, "text": "State: Full"}
        website = Mock()
        website.post.side_effect = (ConnectionError("disconnected"), {"received": True},
                                    ConnectionError("disconnected"), {"received": True})
        collector = WatchCollector(lab, website)
        check = {"device": "R1", "tool": "lab_r1", "arguments": {"command": PEERS}}
        first_task = {"id": "first", "checks": [check]}
        with self.assertRaises(ConnectionError):
            collector.update(first_task)
        collector.next_sample = 0
        collector.update(first_task)
        self.assertEqual(lab.execute.call_count, 1)
        self.assertEqual(website.post.call_args_list[0], website.post.call_args_list[1])

        lab.execute.return_value["text"] = "State: Down"
        collector.next_sample = 0
        with self.assertRaises(ConnectionError):
            collector.update(first_task)
        lab.execute.return_value["text"] = "State: Init"
        collector.update({"id": "second", "checks": [check]})
        self.assertEqual(lab.execute.call_count, 3)
        website.post.assert_called_with("/api/lab/agent/watch", {"id": "second", "outputs": ["State: Init"]})

    def test_history_credit_needs_observations_around_changes_on_the_task_device(self):
        initial = ["<R2>display ip interface brief", "GE0/0/0 up"]
        changes = ["[R2-GigabitEthernet0/0/0]ospf enable 1 area 0",
                   "[R2-GigabitEthernet0/0/0]undo shutdown", "<R2>"]
        retest = ["<R2>display ospf peer", "State: Full", "<R2>"]

        def credit(*lines):
            report = inspect_history({"history": {"source_id": "history", "kind": "submitted_material",
                                                  "device": "console.log", "lines": lines}}, full=True)
            return history_credit(DEFAULT, report)

        self.assertEqual(credit(*initial, *changes), 0)
        self.assertEqual(credit(*changes, *retest), 0)
        self.assertEqual(credit(*initial, *changes, retest[0], retest[2]), 0)
        self.assertEqual(credit(*initial, *changes, *(line.replace("R2", "R1") for line in retest)), 0)
        self.assertEqual(credit(*(line.replace("R2", "R99") for line in initial + changes + retest)), 0)
        self.assertEqual(credit(*initial, *changes, *retest), 1.0)
        self.assertEqual(credit(*initial, *changes, *retest, *changes), 0.5)
        self.assertEqual(credit(*initial, *changes, *retest, "<R99>display ospf peer", "Error: wrong view", "<R99>"), 1.0)
        self.assertEqual(credit(*initial, *changes, *retest, "<R2>display broken", "Error: wrong view", "<R2>"), 0.5)

    def test_ping_rejects_non_whitelisted_destination_and_parameter_changes_before_connecting(self):
        device = {"host": "127.0.0.1", "port": 2000, "ping_targets": ["10.2.2.2"]}
        for bad in ("ping -c 99 10.2.2.2", "ping -c 5 10.2.2.3", PING + "\nsave"):
            with patch("labagent.device_console.socket.create_connection") as connection:
                with self.assertRaises(ConsoleError):
                    probe_connectivity(device, bad)
                connection.assert_not_called()

    def test_authorized_directory_can_supply_materials_without_a_device_monitor(self):
        with ExitStack() as stack:
            folder = ROOT / "runtime/tests"
            folder.mkdir(parents=True, exist_ok=True)
            temp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=folder)))
            workspace = temp / "lab"
            workspace.mkdir()
            config = workspace / "R1.cfg"
            config.write_text(f"sysname R1\npassword {secrets.token_urlsafe(16)}\n", encoding="utf-8")
            (temp / "outside.txt").write_text("outside", encoding="utf-8")
            (workspace / ".hidden.txt").write_text("hidden", encoding="utf-8")
            topology = workspace / "test.topo"
            topology.write_text('<topo><devices><dev id="1" name="R1" com_port="2000"/>'
                                '<dev id="2" name="R2" com_port="2001"/></devices>'
                                '<lines><line srcDeviceID="1" destDeviceID="2"/></lines></topo>', encoding="utf-16")
            materials = LocalMaterials(workspace)
            self.assertEqual(set(materials.files), {"R1.cfg", "test.topo"})
            self.assertEqual(materials.console_ports()["R2"]["port"], 2001)
            self.assertIn("R1 -- R2", materials.execute({"file": "test.topo"})["text"])
            with self.assertRaises(ValueError):
                materials.execute({"file": "../outside.txt"})

            site = create_server(0, temp / "state.sqlite3", diagnosis_backend="local")
            run_server(stack, site)
            url = f"http://127.0.0.1:{site.server_port}"
            student, other = client(url), client(url)
            student("/api/account/register", {"username": "reader", "password": secrets.token_urlsafe(16)})
            other("/api/account/register", {"username": "another", "password": secrets.token_urlsafe(16)})
            website = Website(url)
            lab = stack.enter_context(LabMCPTools(None, materials=materials))
            catalog = {"tools": lab.tools, "watch_devices": {}}

            def approve(link):
                query = parse_qs(urlsplit(link).fragment)
                self.assertEqual(query["mode"], ["files"])
                student("/api/classroom/authorize-watch", {"code": PRACTICE, "request": query["authorize"][0], "monitor": False})
                return True

            with patch("scripts.connect_lab.webbrowser.open", side_effect=approve):
                setup = authorize_watch(website, PRACTICE, None, mode="files")
            self.assertEqual(setup["state"], "approved")
            website.token = website.post("/api/lab/agent/claim", {**catalog, "authorization": setup["authorization"]})["token"]
            self.assertFalse(student("/api/classroom/student?code=practice")["active"])
            bridge = student("/api/lab/bridge")["bridge"]
            payload = {"bridge_id": bridge["id"], "tool": LOCAL_FILE_TOOL, "arguments": {"file": "R1.cfg"}}
            other("/api/lab/collect", payload, status=400)
            config.write_text(f"sysname R1-current\npassword {secrets.token_urlsafe(16)}\n", encoding="utf-8")
            with ThreadPoolExecutor(1) as worker:
                reading = worker.submit(student, "/api/lab/collect", payload)
                poll = website.post("/api/lab/agent/poll", {"watch": None})
                self.assertIsNone(poll["watch"])
                self.assertTrue(execute_job(lab, website, poll["job"]))
                result = reading.result(timeout=3)
            self.assertEqual(result["source"], "local_experiment_file")
            self.assertEqual(result["materials"], {"R1.cfg": "sysname R1-current\n[敏感内容已省略]"})

            def complete(messages):
                if messages[-1]["role"] == "tool":
                    read = json.loads(messages[-1]["content"])
                    name, arguments = "submit_learning_step", {"stage": "observe", "current_step": "核对设备名称",
                        "explanation": "已读取本机配置。", "action": "先查看配置首行的设备名。",
                        "expected_observation": "首行是 sysname。", "question": "这个名称与实验设备对应吗？",
                        "evidence": [{"source_id": read["source_id"], "line": 1}]}
                else:
                    name, arguments = LOCAL_FILE_TOOL, {"file": "R1.cfg"}
                return {"tool_calls": [{"id": name, "function": {"name": name, "arguments": json.dumps(arguments)}}]}

            with patch("labagent.investigation.configured", return_value=True), \
                    patch("labagent.server.run_open_workflow", side_effect=lambda request, db, **options:
                          run_open_workflow(request, db, completion=complete, **options)), ThreadPoolExecutor(1) as worker:
                diagnosis = worker.submit(student, "/api/diagnose", {"diagnostic_mode": "open_network", "configs": {},
                    "question": "请读取授权目录里的 R1.cfg，核对设备名称。", "learning": {"level": 1}, "use_llm": True})
                poll = website.post("/api/lab/agent/poll", {"watch": None})
                self.assertTrue(execute_job(lab, website, poll["job"]))
                answer = diagnosis.result(timeout=6)
            self.assertEqual(answer["llm"]["status"], "ok", answer["llm"])
            self.assertIn("sysname R1-current", answer["collected_materials"]["R1.cfg"])
            linked_file = Mock(st_mode=config.stat().st_mode, st_nlink=2, st_file_attributes=0)
            with patch.object(Path, "lstat", return_value=linked_file), self.assertRaises(ValueError):
                materials.execute({"file": "R1.cfg"})

    def test_assignment_live_transition_hints_and_teacher_grading(self):
        with ExitStack() as stack:
            tmp_parent = ROOT / "runtime/tests"
            tmp_parent.mkdir(parents=True, exist_ok=True)
            temp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=tmp_parent)))
            site = create_server(0, temp / "state.sqlite3", diagnosis_backend="local")
            run_server(stack, site)
            url = f"http://127.0.0.1:{site.server_port}"
            student, teacher, other = [client(url) for _ in range(3)]
            teacher_user = teacher("/api/account/register", {"username": "teacher", "password": "teacher-test-password"})["user"]
            student_user = student("/api/account/register", {"username": "student", "password": "student-test-password"})["user"]
            other("/api/account/register", {"username": "another", "password": "another-test-password"})
            stack.enter_context(patch.dict(os.environ, {"LABAGENT_TEACHER_IDS": teacher_user["id"],
                "LABAGENT_SOLUTION_CODE": "sample-code", "LABAGENT_LEARNING_KEY": "test-signing-key"}))
            self.assertIn('id="assignment-form"', teacher("/teacher"))
            self.assertIn('id="watch-button"', student("/live-lab"))
            student("/api/classroom/create", {"assignment": DEFAULT}, status=403)
            assignment = teacher("/api/classroom/create", {"assignment": DEFAULT}, status=201)
            code = assignment["code"]
            self.assertNotIn("solution", assignment["assignment"]["goals"][0])
            student("/api/classroom/join", {"code": code})
            other("/api/classroom/student?code=" + code, status=403)
            other("/api/classroom/monitor?code=" + code, status=403)
            self.assertEqual(teacher("/api/classroom/template?preset=ensp-single-area")["goals"][3]["target"], "10.0.2.2")
            restricted = teacher("/api/classroom/create", {"assignment": {**DEFAULT, "hint_limit": 2}}, status=201)["code"]
            other("/api/classroom/join", {"code": restricted})
            other("/api/classroom/hint", {"code": restricted, "goal": "1", "level": 3}, status=400)

            consoles = {}
            for device, outputs in console_outputs(1, "Static", 5).items():
                console = socketserver.TCPServer(("127.0.0.1", 0), VRPConsole)
                console.device, console.outputs, console.commands = device, outputs, []
                consoles[device] = console
                run_server(stack, console)
            config = temp / "mcp-ensp.json"
            topology = temp / "experiment.topo"
            members = [f'<dev name="{name}" com_port="{console.server_address[1]}"/>' for name, console in consoles.items()]
            topology.write_text("<topo><devices>" + "".join(members) + "</devices></topo>", encoding="utf-16")
            port_map = ensp_console_ports(topology)
            website = Website(url)
            secret = secrets.token_urlsafe(32)
            wrong_secret = secrets.token_urlsafe(32)
            prepare = {"authorization": secret, "prepare": True}
            request_path = "/api/lab/agent/claim"
            approval_path = "/api/classroom/authorize-watch"

            def approve(link):
                parsed = urlsplit(link)
                self.assertEqual(parsed.path, "/live-lab")
                self.assertEqual(parse_qs(parsed.query)["code"], [code])
                payload = {"code": code, "request": parse_qs(parsed.fragment)["authorize"][0]}
                self.assertNotIn(secret, link)
                self.assertEqual(website.post(request_path, prepare), {"state": "waiting"})
                other(approval_path, payload, status=403)
                self.assertEqual(student(approval_path, payload), {"approved": True})
                self.assertFalse(student("/api/classroom/student?code=" + code)["active"])
                self.assertEqual(website.post(request_path, {**prepare, "authorization": wrong_secret}),
                                 {"state": "waiting"})
                return True

            with patch("scripts.connect_lab.secrets.token_urlsafe", return_value=secret), \
                    patch("scripts.connect_lab.webbrowser.open", side_effect=approve):
                setup = authorize_watch(website, code, None)
            self.assertEqual(setup, {"state": "approved", "task": code,
                                     "ping_targets": {"r1": [PING.split()[-1]]}, "authorization": secret})
            self.assertFalse(student("/api/classroom/student?code=" + code)["active"])
            for name, device in port_map.items():
                device["ping_targets"] = setup["ping_targets"].get(name.casefold(), [])
            write_console_config(config, temp / "mcp-ensp.devices.json", port_map)
            lab = stack.enter_context(LabMCPTools(config, materials=LocalMaterials(temp)))
            devices = {name: binding["device"] for name, (_, binding) in lab.bindings.items() if name != LOCAL_FILE_TOOL}
            claim = {"tools": lab.tools, "watch_devices": devices, "authorization": setup["authorization"]}
            website.token = website.post(request_path, claim)["token"]
            self.assertEqual(website.post(request_path, claim)["token"], website.token)
            self.assertTrue(student("/api/classroom/student?code=" + code)["active"])
            watch = website.post("/api/lab/agent/poll", {"watch": None, "sampling": True})["watch"]
            collector = WatchCollector(lab, website)

            def sample():
                collector.next_sample = 0
                for _ in watch["checks"]:
                    collector.update(watch)
                return student("/api/classroom/student?code=" + code)

            first = sample()
            self.assertEqual(first["grade"]["passed"], 2)
            self.assertEqual([check["status"] for check in first["snapshot"]["checks"]], ["failed", "passed", "failed", "passed"])
            self.assertIn("R1", {node["id"] for node in first["snapshot"]["topology"]["nodes"]})
            self.assertIn(["R1", "R2"], [[edge["source"], edge["target"]] for edge in first["snapshot"]["topology"]["edges"]])
            self.assertNotIn("test-fixture", json.dumps(first))
            self.assertEqual(consoles["R1"].commands.count(PING), 1)
            self.assertEqual([event["kind"] for event in first["timeline"]], ["watch_started", "sample"])
            direction = student("/api/classroom/hint", {"code": code, "goal": "1", "level": 1})
            self.assertIn("不一致", direction["finding"])
            self.assertFalse(direction["evidence"])
            method = student("/api/classroom/hint", {"code": code, "goal": "1", "level": 2})
            self.assertIn("display ospf interface", method["text"])
            self.assertTrue(method["evidence"])
            framework = student("/api/classroom/hint", {"code": code, "goal": "1", "level": 3})
            self.assertIn("ospf enable [进程号] area [区域]", framework["text"])
            self.assertNotIn("ospf enable 1 area 0", framework["text"])
            consoles["R1"].outputs[PEERS] = consoles["R1"].outputs[PEERS].replace("36 sec", "32 sec")
            consoles["R1"].outputs[PING] = consoles["R1"].outputs[PING].replace("2 ms", "8 ms")
            heartbeat = sample()
            self.assertGreater(heartbeat["last_read_at"], first["last_read_at"])
            self.assertEqual(heartbeat["snapshot"]["updated_at"], first["snapshot"]["updated_at"])
            self.assertEqual([event["kind"] for event in heartbeat["timeline"]],
                             ["watch_started", "sample", "hint", "hint"])

            with ThreadPoolExecutor(1) as worker:
                result = worker.submit(student, "/api/classroom/check", {"code": code, "goal": "1"})
                poll = website.post("/api/lab/agent/poll", {"watch": watch["id"]})
                self.assertTrue(execute_job(lab, website, poll["job"]))
                self.assertIn("ospf enable 1 area 1", result.result()["text"])

            for device, outputs in console_outputs(0, "OSPF", 5).items():
                consoles[device].outputs = outputs
            fixed = sample()
            self.assertEqual(fixed["grade"]["passed"], 4)
            self.assertEqual(fixed["grade"]["result"], 60)
            self.assertEqual(fixed["grade"]["autonomy"], 22.5)
            self.assertTrue(all(check["evidence"] for check in fixed["snapshot"]["checks"]))
            self.assertEqual([event["kind"] for event in fixed["timeline"][-3:]],
                             ["manual_check", "configuration", "retest"])
            self.assertEqual(fixed["timeline"][-1]["passed"], 4)
            board = teacher("/api/classroom/monitor?code=" + code)
            self.assertEqual(board["students"][0]["grade"]["passed"], 4)
            self.assertTrue(board["students"][0]["active"])

            execute = lab.execute

            def execute_with_blank_route(tool, arguments):
                if arguments["command"] == ROUTES:
                    return {"device": "R1", "command": ROUTES, "text": "\r\n"}
                return execute(tool, arguments)

            with patch.object(lab, "execute", side_effect=execute_with_blank_route):
                partial = sample()
                self.assertEqual(partial["grade"]["passed"], 3)
                self.assertEqual(partial["snapshot"]["checks"][2]["status"], "needs_evidence")
                with ThreadPoolExecutor(1) as worker:
                    result = worker.submit(student, "/api/classroom/check", {"code": code, "goal": "3"}, status=400)
                    poll = website.post("/api/lab/agent/poll", {"watch": watch["id"]})
                    self.assertTrue(execute_job(lab, website, poll["job"]))
                    self.assertIn("没有返回设备输出", result.result()["error"])
            self.assertEqual(student("/api/classroom/student?code=" + code)["manual"], {"1": 1})
            self.assertEqual(sample()["grade"]["passed"], 4)

            original_ping = consoles["R1"].outputs[PING]
            consoles["R1"].outputs[PING] = original_ping.replace("10.2.2.2", "10.2.2.3")
            with ThreadPoolExecutor(1) as worker:
                result = worker.submit(student, "/api/classroom/check", {"code": code, "goal": "4"})
                poll = website.post("/api/lab/agent/poll", {"watch": watch["id"]})
                self.assertTrue(execute_job(lab, website, poll["job"]))
                self.assertIn("10.2.2.3", result.result()["text"])
            self.assertEqual(student("/api/classroom/student?code=" + code)["manual"], {"1": 1})
            consoles["R1"].outputs[PING] = original_ping

            current = console_outputs(0, "OSPF", 5)
            outputs = ["" if check["arguments"]["command"] == PING
                       else current[check["device"]][check["arguments"]["command"]] for check in watch["checks"]]
            self.assertTrue(website.post("/api/lab/agent/watch", {"id": watch["id"], "outputs": outputs})["received"])
            roster = teacher("/api/classroom/monitor?code=" + code)
            self.assertEqual(roster["students"][0]["grade"]["passed"], 3)

            history = "<R2>display ip interface brief\nGE0/0/0 up\n[R2-GigabitEthernet0/0/0]ospf enable 1 area 0\n<R2>"
            student("/api/classroom/history", {"code": code, "text": history})
            self.assertEqual(student("/api/classroom/student?code=" + code)["grade"]["practice"], 2.5)
            history += "display ospf peer\nState: Full\n<R2>"
            student("/api/classroom/history", {"code": code, "text": history})
            scored = teacher("/api/classroom/monitor?code=" + code + "&student=" + student_user["id"])["students"][0]
            self.assertEqual(scored["grade"]["practice"], 10.0)
            self.assertEqual(scored["history"]["practice_credit"], 1.0)
            self.assertEqual(scored["timeline"][-1]["kind"], "history")
            teacher("/api/classroom/review", {"code": code, "student": student_user["id"], "score": 95, "feedback": "邻居和路由已验证"})
            self.assertEqual(student("/api/classroom/student?code=" + code)["teacher_score"], 95)

            # Keep the same account, task and connector. Disconnect after a successful
            # round, then reconnect to devices that have changed in the meantime.
            self.assertTrue(sample()["sample_current"])
            now = site.lab_bridge.clock()
            site.lab_bridge.clock = lambda: now
            now += 35

            def check_progress(current, passed):
                records = [student("/api/classroom/student?code=" + code)]
                for suffix in ("", "&student=" + student_user["id"]):
                    records.append(teacher("/api/classroom/monitor?code=" + code + suffix)["students"][0])
                for rec in records:
                    self.assertEqual(rec["sample_current"], current)
                    self.assertEqual(rec["grade"]["passed"], passed)
                    self.assertEqual(rec["teacher_score"], 95)
                    self.assertEqual(rec["last_sample_at"], records[0]["last_sample_at"])
                return records[0]

            offline = check_progress(False, 4)
            self.assertEqual(offline["connection"], "offline")
            old_id = watch["id"]
            watch = website.post("/api/lab/agent/poll", {"watch": old_id, "sampling": True})["watch"]
            self.assertNotEqual(watch["id"], old_id)
            self.assertFalse(website.post("/api/lab/agent/watch", {"id": old_id, "outputs": outputs})["received"])
            waiting = check_progress(False, 4)
            self.assertEqual(waiting["connection"], "online")
            self.assertEqual(waiting["last_read_at"], offline["last_read_at"])
            self.assertEqual(waiting["timeline"], offline["timeline"])
            for device, values in console_outputs(1, "Static", 5).items():
                consoles[device].outputs = values
            sample()
            self.assertEqual(check_progress(True, 2)["timeline"][-1]["passed"], 2)
            for device, values in console_outputs(0, "OSPF", 5).items():
                consoles[device].outputs = values
            sample()
            check_progress(True, 4)
            student("/api/classroom/watch", {"code": code, "enabled": False})
            check_progress(False, 4)
            student("/api/classroom/watch", {"code": code, "enabled": True})
            check_progress(False, 4)
            student("/api/classroom/watch", {"code": code, "enabled": False})
            self.assertFalse(website.post("/api/lab/agent/watch", {"id": watch["id"], "outputs": []})["received"])
            self.assertFalse(teacher("/api/classroom/monitor?code=" + code)["students"][0]["active"])

            backup = stack.enter_context(site.workspace.export())
            restored = create_server(0, temp / "restored" / "state.sqlite3", diagnosis_backend="local")
            stack.callback(restored.server_close)
            restored.workspace.restore(backup)
            record = restored.classroom.student(student_user["id"], code)
            self.assertEqual(record["teacher_score"], 95)
            self.assertEqual(record["grade"]["practice"], 10.0)
            self.assertEqual(record["timeline"][-1]["kind"], "watch_stopped")
