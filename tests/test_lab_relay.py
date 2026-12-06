"""Cloud-to-workstation observations through real handlers, graph and stdio MCP."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from labagent.lab_bridge import LabBridge
from labagent.cloud_workflow import CloudWorkflow
from labagent.lab_relay import RelayLabTools
from labagent.material_service import MaterialService
from labagent.mcp_client import LabMCPTools, MCPError
from labagent.model import ModelError
from labagent.server import create_server
from labagent.store import Store
from scripts.connect_lab import execute_job, WatchCollector
from scripts.verify_b_evidence import CAPTURE_FILES, LAB02_INSTRUCTIONS, ROUTE_TARGETS, observation_material
import test_lab_bridge as bridge_fixture
from test_b_evidence import fixture as vrp_fixture
from test_linux_retest import INSTRUCTIONS, criteria, material_payload
from test_mcp_learning import ENV, fixture_spec, call, step

ROOT = Path(__file__).resolve().parents[1]
RELAY = "https://lab.example/api/lab/runtime/collect"
TOOL, ARGUMENTS, OBSERVED = bridge_fixture.TOOL, bridge_fixture.ARGUMENTS, bridge_fixture.OBSERVED


class RelayGrantTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.bridge = LabBridge(clock=lambda: self.now)
        self.pair = self.bridge.create("alice", "实验电脑")
        self.agent = self.bridge.claim(self.pair["code"], [TOOL])["token"]

    def test_grants_are_owner_scoped_and_close_with_the_diagnosis(self):
        with self.bridge.runtime_connection("bob", "https://lab.example") as missing:
            self.assertIsNone(missing)
        with self.bridge.runtime_connection("alice", "https://lab.example") as connection:
            self.assertEqual(connection["url"], RELAY)
            self.assertNotEqual(connection["token"], self.agent)
            with ThreadPoolExecutor(1) as worker:
                pending = worker.submit(self.bridge.runtime_collect, connection["token"], "lab_test_r1", ARGUMENTS)
                job = self.bridge.poll(self.agent, wait=1)
                self.bridge.finish(self.agent, job["id"], OBSERVED)
                self.assertEqual(pending.result(), OBSERVED)
        with self.assertRaises(PermissionError): self.bridge.runtime_collect(connection["token"], "lab_test_r1", ARGUMENTS)
        self.assertEqual(self.bridge.runtime_grants, {})

    def test_disconnect_and_failed_invocation_revoke_grants(self):
        with self.bridge.runtime_connection("alice", "https://lab.example") as connection:
            self.bridge.disconnect("alice", self.pair["id"])
            with self.assertRaises(PermissionError): self.bridge.runtime_collect(connection["token"], "lab_test_r1", ARGUMENTS)
        self.assertEqual(self.bridge.runtime_grants, {})
        pair = self.bridge.create("alice", "新电脑"); self.bridge.claim(pair["code"], [TOOL])
        with self.assertRaisesRegex(ValueError, "cloud failed"):
            with self.bridge.runtime_connection("alice", "https://lab.example") as failed:
                raise ValueError("cloud failed")
        with self.assertRaises(PermissionError): self.bridge.runtime_collect(failed["token"], "lab_test_r1", ARGUMENTS)

    def test_expired_grant_and_unlisted_command_are_rejected(self):
        with self.bridge.runtime_connection("alice", "https://lab.example") as connection:
            with self.assertRaises(MCPError): self.bridge.runtime_collect(connection["token"], "lab_test_r1", {"command":"system-view"})
            self.now += 601
            with self.assertRaises(PermissionError): self.bridge.runtime_collect(connection["token"], "lab_test_r1", ARGUMENTS)


class RelayAdapterTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"LABAGENT_LAB_RELAY_URL":RELAY}); env.start(); self.addCleanup(env.stop)
        self.connection = {"url":RELAY, "token":"a" * 43, "tools":[TOOL]}

    def test_trusted_endpoint_and_tool_choices_are_checked_before_sending(self):
        for connection in ({**self.connection,"url":"https://other.example/collect"}, {**self.connection,"token":"bad"}):
            with self.assertRaises(MCPError): RelayLabTools(connection)
        tools = RelayLabTools(self.connection)
        with patch("labagent.lab_relay.build_opener") as opener:
            with self.assertRaises(MCPError): tools.execute("lab_test_r1", {"command":"system-view"})
            opener.assert_not_called()

    def test_transport_failure_is_not_retried_and_does_not_expose_credentials(self):
        tools = RelayLabTools(self.connection)
        with patch("labagent.lab_relay.build_opener") as factory:
            factory.return_value.open.side_effect = HTTPError(RELAY, 401, "private text", {}, None)
            with self.assertRaises(MCPError) as error: tools.execute("lab_test_r1", ARGUMENTS)
            self.assertEqual(factory.return_value.open.call_count,1)
        self.assertNotIn("private", str(error.exception)); self.assertNotIn(self.connection["token"], str(error.exception))


class CloudRelayFlowTests(unittest.TestCase):
    request = bridge_fixture.BridgeApiTests.request

    def setUp(self):
        base = ROOT / "runtime/tests"; base.mkdir(parents=True,exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=base); self.addCleanup(temp.cleanup); self.folder = Path(temp.name)
        env = patch.dict(os.environ, {**ENV, "LABAGENT_MCP_CONFIG":"", "LABAGENT_CLOUD_PERSISTENCE":"",
            "LABAGENT_GUIDED_WORKFLOW":"1", "LABAGENT_LAB_RELAY_URL":RELAY})
        env.start(); self.addCleanup(env.stop)
        self.tokens, self.messages, self.requests = [], [], []
        self.service = MaterialService(self.folder / "cloud.sqlite3")
        outer = self
        class Client:
            def invoke(self, request):
                outer.requests.append(deepcopy(request))
                return outer.service.invoke(request)
        self.server = create_server(0, self.folder / "web.sqlite3", team_password="test-team",
            diagnosis_backend="agentarts", cloud_client_factory=lambda session:Client())
        self.addCleanup(self.server.server_close)
        self.server.public_url = "https://lab.example"
        self.user, token = self.server.personal.authenticate({"username":"student","password":"test-student-password"},register=True)
        self.cookie = "labagent_personal=" + token
        class Opener:
            def open(self, request, timeout):
                outer.assertEqual(request.full_url,RELAY)
                token=request.get_header("Authorization")[7:]; outer.tokens.append(token)
                status, data, _ = outer.request("/api/lab/runtime/collect", json.loads(request.data), agent=True, token=token)
                if status != 200: raise HTTPError(RELAY,status,"relay failed",{},None)
                return io.BytesIO(json.dumps(data).encode())
        transport=patch("labagent.lab_relay.build_opener", return_value=Opener()); transport.start(); self.addCleanup(transport.stop)
        def model(messages, **options):
            self.messages.extend(deepcopy(messages))
            if messages[-1]["role"] != "tool":
                names=[t["function"]["name"] for t in options["tools"]]
                self.assertIn("lab_test_r1",names)
                return call("lab_test_r1",ARGUMENTS)
            observed=json.loads(messages[-1]["content"])
            if "has_previous" in observed:
                self.material_comparison=observed
                observed=next(json.loads(message["content"]) for message in reversed(messages)
                    if message["role"]=="tool" and "source_id" in json.loads(message["content"]))
            elif json.loads(messages[1]["content"]).get("interaction",{}).get("type")=="verify":
                return call("compare_materials",{})
            row=observed["lines"][-1]
            return call("submit_learning_step",step(evidence=[{"source_id":observed["source_id"],"line":row["line"],"quote":row["text"]}]))
        model_patch=patch("labagent.investigation.chat_completion",side_effect=model); model_patch.start(); self.addCleanup(model_patch.stop)

    def test_cloud_model_collects_real_stdio_output_and_saves_citations_without_tokens(self):
        config=self.folder / "mcp.json"; config.write_text(json.dumps({"servers":{"test":fixture_spec()}}),encoding="utf-8")
        with LabMCPTools(config) as lab:
            pair=self.server.lab_bridge.create(self.user["id"],"课堂电脑")
            agent=self.server.lab_bridge.claim(pair["code"],lab.tools)["token"]
            payload={"diagnostic_mode":"open_network","configs":{},"question":"帮我看看接口状态","use_llm":True}
            with ThreadPoolExecutor(1) as worker:
                pending=worker.submit(self.request,"/api/diagnose",payload)
                job=self.server.lab_bridge.poll(agent,wait=5)
                self.assertIsNotNone(job)
                observed=lab.execute(job["tool"],job["arguments"])
                self.server.lab_bridge.finish(agent,job["id"],observed)
                status,result,_=pending.result(timeout=10)
                self.assertEqual(status,200,result)
                self.assertTrue(result["collected_materials"])
                followup={**payload,"session_id":result["session_id"],"configs":result["collected_materials"],
                    "interaction":{"type":"verify","message":"我修改后请重新读取接口状态"}}
                pending=worker.submit(self.request,"/api/diagnose",followup)
                job=self.server.lab_bridge.poll(agent,wait=5)
                self.assertIsNotNone(job)
                observed=lab.execute(job["tool"],job["arguments"])
                observed["text"] += "\nsecond collection marker"
                self.server.lab_bridge.finish(agent,job["id"],observed)
                status,second,_=pending.result(timeout=10)
                self.assertEqual(status,200,second)
                self.assertEqual(second["session_id"],result["session_id"])
                self.assertTrue(second["material_changes"]["changed"])
                change=second["material_changes"]["items"][0]
                self.assertEqual(change["kind"],"updated")
                self.assertEqual(change["added"], 2)
                self.assertEqual(change["removed"], 1)
                preview = [(entry["kind"], entry["text"]) for entry in change["preview"]]
                old_capture = next(iter(result["collected_materials"].values())).splitlines()[2]
                new_capture = next(iter(second["collected_materials"].values())).splitlines()[2]
                self.assertNotEqual(old_capture, new_capture)
                self.assertEqual(preview, [("removed", old_capture), ("added", new_capture),
                                           ("added", "second collection marker")])
                self.assertIn("second collection marker",self.material_comparison["changes"][0]["diff"])
                self.assertEqual(second["dialogue"][-1]["material_changes"],second["material_changes"])
                self.assertNotEqual(second["status"],"verified_from_observations",
                                    "Changed output alone must not complete an experiment")
                self.assertIn("second collection marker",next(iter(second["collected_materials"].values())),"A refreshed tool output must replace the same saved material on the website")
        self.assertEqual(status,200,result)
        self.assertEqual(result["llm"]["status"],"ok")
        evidence=result["investigation"]["learning"]["evidence"][0]
        self.assertEqual(result["collected_materials"][evidence["device"]].splitlines()[evidence["line"]-1],evidence["quote"])
        store=self.server.RequestHandlerClass.keywords["store"]
        history=store.history(result["session_id"])
        self.assertIn("10.12.0.1/24 up up",json.dumps(history,ensure_ascii=False))
        from labagent.report import generate_report
        self.assertIn("前后材料变化",generate_report(history))
        self.assertIn("second collection marker",generate_report(history))
        cloud=self.service.store.history(result["agentarts"]["session_id"])
        for token in self.tokens:
            self.assertNotIn(token,json.dumps(history)); self.assertNotIn(token,json.dumps(cloud)); self.assertNotIn(token,json.dumps(self.messages))
            for database in self.folder.glob("*.sqlite3"): self.assertNotIn(token.encode(),database.read_bytes())
            self.assertEqual(self.request("/api/lab/runtime/collect",{"tool":"lab_test_r1","arguments":ARGUMENTS},agent=True,token=token)[0],401)
        self.assertEqual(self.server.lab_bridge.runtime_grants,{})
        self.assertEqual(len(self.tokens),2,"One device command is sent per requested turn")
        self.assertEqual(len(set(self.tokens)),2,"Each turn uses a fresh grant")

    def test_agent_token_cannot_be_used_as_a_cloud_diagnosis_grant(self):
        pair=self.server.lab_bridge.create(self.user["id"],"电脑")
        token=self.server.lab_bridge.claim(pair["code"],[TOOL])["token"]
        self.assertEqual(self.request("/api/lab/runtime/collect",{"tool":"lab_test_r1","arguments":ARGUMENTS},agent=True,token=token)[0],401)

    def test_guided_goals_match_manual_upload_and_cloud_relay_for_the_same_frr_capture(self):
        commands = {"R1": "ip route show table main", "R2": "ip route show table main",
                    "PC1": "ping -n -c 5 -i 0.2 -W 1 -w 8 192.168.20.10",
                    "PC2": "ping -n -c 5 -i 0.2 -W 1 -w 8 192.168.10.10"}
        requirements = {"验证要求.txt": INSTRUCTIONS}
        goals = criteria({"configs": requirements})
        spec = fixture_spec()
        spec["tools"] = {device.lower(): {"name": "device_exec", "device": device, "effect": "observe",
                         "arguments": {"target": device}, "choices": {"command": [command]}}
                         for device, command in commands.items()}

        def complete(messages, *, tools, **options):
            submitted = [item["tool_call_id"] for item in messages if item["role"] == "tool"]
            if not submitted:
                reads = call("read_source", {"source_id": "config:1", "start_line": 1, "end_line": 4})
                available = {tool["function"]["name"] for tool in tools}
                for device, command in commands.items():
                    name = f"lab_test_{device.lower()}"
                    if name in available:
                        reads["tool_calls"].extend(call(name, {"command": command})["tool_calls"])
                return reads
            if "check_experiment_goals" not in submitted:
                saved = json.loads(messages[1]["content"])["saved_goals"]
                return call("check_experiment_goals", {} if saved else {"goals": goals})
            assessment = json.loads(messages[-1]["content"])
            passed = assessment["status"] == "passed"
            return call("submit_learning_step", step(stage="completed" if passed else "observe",
                current_step="核对实验要求", explanation="依据双向 Ping 和路由表逐项核对。", action="逐项对照当前设备输出。",
                expected_observation="找到双向收发统计和两端的路由来源。", question="还有哪一项目标需要验证？"))

        model = patch("labagent.investigation.chat_completion", side_effect=complete)
        model.start()
        self.addCleanup(model.stop)

        def payload(phase, previous, *, relay):
            request = material_payload(phase)
            request["configs"] = requirements if relay else {**requirements, **request["configs"]}
            if previous:
                request.update(session_id=previous["session_id"],
                               interaction={"type": "verify", "message": "请重新采集并核对四项目标。"})
            return request

        expected = {"fault": ["failed", "failed", "needs_evidence", "needs_evidence"], "repaired": ["passed"] * 4}
        manual, cloud = {}, {}
        for phase in expected:
            status, result, _ = self.request("/api/diagnose", payload(phase, manual.get("fault"), relay=False))
            self.assertEqual(status, 200, result)
            self.assertFalse(result["collected_materials"])
            manual[phase] = result

        pair = self.server.lab_bridge.create(self.user["id"], "FRRouting 采集回放")
        test = self

        class Peer:
            def __init__(self, token):
                self.token = token

            def post(self, path, value):
                status, data, _ = test.request(path, value, agent=True, token=self.token)
                test.assertEqual(status, 200, data)
                return data

        for phase, capture in (("fault", "fault"), ("repaired", "repaired"), ("regressed", "fault")):
            request = payload(capture, cloud.get("fault"), relay=True)
            if phase == "regressed":
                request["configs"] = {**requirements, **cloud["repaired"]["collected_materials"]}
                observed_at = self.server.lab_bridge.clock()
                with patch.object(self.server.lab_bridge, "clock", return_value=observed_at + 36), \
                        patch("labagent.investigation.chat_completion", side_effect=ModelError("timeout")):
                    self.assertEqual(self.server.lab_bridge.status(self.user["id"])["state"], "offline")
                    status, offline, _ = self.request("/api/diagnose", request)
                self.assertEqual(status, 200, offline)
                self.assertFalse(offline["collected_materials"])
                self.assertEqual(offline["llm"]["model_status"], "unavailable")
                self.assertEqual(offline["investigation"]["learning"]["stage"], "observe")
                self.assertEqual(offline["investigation"]["learning"]["current_step"], "补充本轮运行输出")
                self.assertEqual(offline["investigation"]["pending_requests"][0]["device"], "PC1")
                self.assertEqual(offline["status"], "needs_information")
                self.assertTrue(all(check["status"] == "needs_evidence"
                                    for check in offline["investigation"]["goal_assessment"]["checks"]))

                def time_out_after_capture(messages, **options):
                    if messages[-1]["role"] == "tool":
                        raise ModelError("timeout")
                    return complete(messages, **options)

                with patch("labagent.lab_relay.build_opener") as factory, \
                        patch("labagent.investigation.chat_completion", side_effect=time_out_after_capture):
                    factory.return_value.open.side_effect = TimeoutError
                    status, interrupted, _ = self.request("/api/diagnose", request)
                self.assertEqual(status, 200, interrupted)
                self.assertEqual(interrupted["status"], "needs_information")
                self.assertFalse(interrupted["collected_materials"])
                self.assertEqual(interrupted["investigation"]["learning"]["stage"], "observe")
                captures = [tool for tool in interrupted["llm"]["tool_trace"] if tool["tool"].startswith("lab_test_")]
                self.assertEqual([tool["status"] for tool in captures], ["rejected"] * 4)
            config = self.folder / f"{phase}-mcp.json"
            config.write_text(json.dumps({"servers": {"test": {**spec, "args": [*spec["args"], capture]}}}), encoding="utf-8")
            with LabMCPTools(config) as lab, ThreadPoolExecutor(1) as worker:
                if phase == "fault":
                    peer = Peer(self.server.lab_bridge.claim(pair["code"], lab.tools)["token"])
                pending = worker.submit(self.request, "/api/diagnose", request)
                for device, command in commands.items():
                    job = peer.post("/api/lab/agent/poll", {"wait": 5})["job"]
                    self.assertIsNotNone(job, f"{phase}: missing observation for {device}")
                    self.assertEqual(job["tool"], f"lab_test_{device.lower()}")
                    self.assertEqual(job["arguments"], {"command": command})
                    self.assertTrue(execute_job(lab, peer, job))
                status, result, _ = pending.result(timeout=10)
                self.assertEqual(status, 200, result)
                self.assertEqual(len(result["collected_materials"]), 4)
                observations = [item for item in result["execution"]["items"] if item["tool"].startswith("lab_test_")]
                self.assertEqual([item["status"] for item in observations], ["completed"] * 4)
                cloud[phase] = result

        self.assertEqual(manual["fault"]["session_id"], manual["repaired"]["session_id"])
        self.assertEqual(cloud["fault"]["session_id"], cloud["repaired"]["session_id"])
        self.assertEqual(cloud["fault"]["collected_materials"].keys(), cloud["repaired"]["collected_materials"].keys())
        store = self.server.RequestHandlerClass.keywords["store"]
        for phase, statuses in expected.items():
            with self.subTest(phase=phase):
                quotes = []
                for results in (manual, cloud):
                    result = results[phase]
                    passed = phase == "repaired"
                    self.assertEqual(result["llm"]["status"], "ok", result["llm"])
                    self.assertEqual(result["status"] == "verified_from_observations", passed)
                    self.assertEqual(result["investigation"]["learning"]["stage"], "completed" if passed else "observe")
                    checks = result["investigation"]["goal_assessment"]["checks"]
                    self.assertEqual([row["status"] for row in checks], statuses)
                    self.assertTrue(all(row["evidence"] for row in checks))
                    attempts = store.history(result["session_id"])["attempts"]
                    materials = attempts[int(passed)]["input"]["configs"]
                    for row in checks:
                        for ref in [row["instruction"], *row["evidence"]]:
                            self.assertEqual(ref["quote"], materials[ref["device"]].splitlines()[ref["line"] - 1])
                    quotes.append([[ref["quote"] for ref in row["evidence"]] for row in checks])
                self.assertEqual(quotes[0], quotes[1])

        session = cloud["repaired"]["session_id"]
        status, report, _ = self.request(f"/api/sessions/{session}/report")
        self.assertEqual(status, 200, report)
        self.assertEqual(cloud["regressed"]["session_id"], session)
        self.assertEqual(cloud["regressed"]["status"], "needs_information")
        regressed_checks = cloud["regressed"]["investigation"]["goal_assessment"]["checks"]
        self.assertEqual([row["status"] for row in regressed_checks], expected["fault"])
        self.assertIn("当前结论：继续排查", report["markdown"])
        self.assertIn("| 2 | 4/4 | 0 | 0 |", report["markdown"])
        self.assertIn("| 3 | 0/4 | 0 | 4 |", report["markdown"])
        self.assertIn("| 4 | 0/4 | 0 | 4 |", report["markdown"])
        self.assertIn("| 5 | 0/4 | 2 | 2 |", report["markdown"])
        self.assertIn("实验目标逐项核对", report["markdown"])
        self.assertIn("via 10.12.0.2 dev transit proto ospf", report["markdown"])
        self.assertIn("5 packets transmitted, 5 received", report["markdown"])
        latest_ping = regressed_checks[0]["evidence"][-1]["quote"]
        self.assertIn(", 0 received", latest_ping)
        self.assertIn(latest_ping, report["markdown"].split("### 第5轮", 1)[1])

    def test_vrp_classroom_acceptance_matches_upload_relay_and_teacher_grading(self):
        rubric = "实验说明.txt"
        requirements = {rubric: LAB02_INSTRUCTIONS + "R1 的 OSPF 邻居 2.2.2.2 应达到 Full。\n"
                        "R2 的 OSPF 邻居 1.1.1.1 应达到 Full。\n"}
        lines = requirements[rubric].splitlines()
        specs = (
            ("reachability", "PC1", "192.168.20.10", "", 3), ("reachability", "PC2", "192.168.10.10", "", 3),
            ("route_protocol", "R1", "192.168.20.0/24", "OSPF", 4), ("route_protocol", "R2", "192.168.10.0/24", "OSPF", 4),
            ("ospf_neighbor", "R1", "2.2.2.2", "Full", 5), ("ospf_neighbor", "R2", "1.1.1.1", "Full", 6),
            ("ospf_interface_area", "R1", "GE0/0/0", "0", 2), ("ospf_interface_area", "R2", "GE0/0/0", "0", 2),
        )
        goals = [{"title": f"{device} {kind} {target}", "kind": kind, "device": device, "target": target, "expected": expected}
                 for kind, device, target, expected, _ in specs]
        captures = [(name, device, command.replace("ping ", "ping -c 5 ", 1) if command.startswith("ping ") else command)
                    for name, (device, command) in CAPTURE_FILES.items()]

        def complete(messages, *, tools, **_options):
            called = {message["tool_call_id"] for message in messages if message["role"] == "tool"}
            context = json.loads(messages[1]["content"])
            source_id = next(item["source_id"] for item in context["materials"] if item["device"] == rubric)
            available = {tool["function"]["name"] for tool in tools}
            if not called:
                return call("read_source", {"source_id": source_id, "start_line": 1, "end_line": len(lines)})
            if "capture:0" not in called and "lab_test_r1" in available:
                selected = [call(f"lab_test_{device.lower()}", {"command": command})["tool_calls"][0]
                            for _, device, command in captures]
                return {"tool_calls": [{**item, "id": f"capture:{index}"} for index, item in enumerate(selected)]}
            if "check_experiment_goals" not in called:
                args = {"goals": [{**goal, "id": str(index), "instruction": {"source_id": source_id,
                        "line": spec[4], "quote": lines[spec[4] - 1]}}
                        for index, (goal, spec) in enumerate(zip(goals, specs), 1)]}
                return call("check_experiment_goals", {} if context["saved_goals"] else args)
            assessment = json.loads(messages[-1]["content"])
            return call("submit_learning_step", step(stage="completed" if assessment["status"] == "passed" else "observe"))

        model = patch("labagent.investigation.chat_completion", side_effect=complete)
        model.start()
        self.addCleanup(model.stop)
        expected = {
            "fault": ("failed", "failed", "failed", "failed", "failed", "failed", "passed", "failed"),
            "static": ("passed", "passed", "failed", "failed", "failed", "failed", "passed", "failed"),
            "fixed": ("passed",) * 8,
        }
        staged = {}
        for phase in expected:
            case, files = vrp_fixture(phase == "fixed")
            if phase == "static":
                _, restored = vrp_fixture(True)
                for router, (_, prefix) in ROUTE_TARGETS.items():
                    hop = "10.12.0.2" if router == "R1" else "10.12.0.1"
                    network, length = prefix.split("/")
                    files[f"{router}-routes.txt"] = restored[f"{router}-routes.txt"].replace(" OSPF ", " Static ")
                    files[f"{router}-config.txt"] = case["configs"][router].replace(
                        "return", f"ip route-static {network} {length} {hop}\nreturn")
                for pc in ("PC1", "PC2"):
                    files[f"{pc}-ping.txt"] = restored[f"{pc}-ping.txt"]
            count = 1 if phase == "fault" else 2
            for router in ROUTE_TARGETS:
                files[f"{router}-routes.txt"] = (
                    f"Routing Tables: Public\nDestinations : {count} Routes : {count}\n" + files[f"{router}-routes.txt"])
            staged[phase] = files

        def submit(configs, previous):
            request = {"diagnostic_mode": "open_network", "configs": configs, "use_llm": True,
                       "question": "请按实验说明核对八项目标。", "learning": {"level": 1}, "evidence_kind": "demo"}
            if previous:
                request.update(session_id=previous["session_id"], interaction={"type": "verify", "message": "请复测当前证据。"})
            return request

        def verify_result(result, phase):
            store = self.server.RequestHandlerClass.keywords["store"]
            saved = store.history(result["session_id"])["attempts"][-1]["input"]["configs"]
            checks = result["investigation"]["goal_assessment"]["checks"]
            self.assertEqual(tuple(check["status"] for check in checks), expected[phase])
            self.assertEqual(result["status"] == "verified_from_observations", phase == "fixed")
            for check in checks:
                self.assertTrue(check["evidence"])
                for ref in [check["instruction"], *check["evidence"]]:
                    self.assertEqual(saved[ref["device"]].splitlines()[ref["line"] - 1], ref["quote"])
            return {(check["kind"], check["device"]): check["status"] for check in checks}

        manual, manual_status = None, {}
        for offset, (phase, files) in enumerate(staged.items()):
            observed_at = f"2026-12-02T{9 + offset:02d}:00:00+00:00"
            uploaded = {Path(name).with_suffix(".log").name: observation_material(
                            device, command, files[name], observed_at=observed_at)
                        for name, device, command in captures}
            status, manual, _ = self.request("/api/diagnose", submit({**requirements, **uploaded}, manual))
            self.assertEqual(status, 200, manual)
            manual_status[phase] = verify_result(manual, phase)

        teacher, auth = self.server.personal.authenticate({"username": "teacher", "password": "teacher-test-password"}, register=True)
        teacher_cookie = "labagent_personal=" + auth
        env = patch.dict(os.environ, {"LABAGENT_TEACHER_IDS": teacher["id"]})
        env.start()
        self.addCleanup(env.stop)
        status, assignment, _ = self.request("/api/classroom/create", {"assignment": {
            "title": "lab_02 教学回放", "topology": "PC1 -- R1 -- R2 -- PC2", "goals": goals}}, cookie=teacher_cookie)
        self.assertEqual(status, 201, assignment)
        code = assignment["code"]
        self.assertEqual(self.request("/api/classroom/join", {"code": code})[0], 200)
        pair = self.server.lab_bridge.create(self.user["id"], "VRP 格式测试回放")
        spec = fixture_spec()
        spec["tools"] = {}
        for _, device, command in captures:
            binding = spec["tools"].setdefault(device.lower(), {"name": "device_exec", "device": device,
                "effect": "observe", "arguments": {"target": device}, "choices": {"command": []}})
            binding["choices"]["command"].append(command)

        relayed = None
        for phase, files in staged.items():
            transcripts = {}
            for name, device, command in captures:
                transcripts.setdefault(device, {})[command] = files[name]
            raw = self.folder / f"{phase}-vrp.json"
            raw.write_text(json.dumps(transcripts), encoding="utf-8")
            config = self.folder / f"{phase}-vrp-mcp.json"
            config.write_text(json.dumps({"servers": {"test": {**spec, "args": [*spec["args"], "transcripts", str(raw)]}}}), encoding="utf-8")
            with LabMCPTools(config) as lab, ThreadPoolExecutor(1) as worker:
                if phase == "fault":
                    devices = {name: binding["device"] for name, (_, binding) in lab.bindings.items()}
                    token = self.server.lab_bridge.claim(pair["code"], lab.tools, devices)["token"]

                    def post(path, body):
                        status, response, _ = self.request(path, body, agent=True, token=token)
                        self.assertEqual(status, 200, response)
                        return response

                    peer = type("Peer", (), {"post": staticmethod(post)})()
                    status, watch_state, _ = self.request("/api/classroom/watch", {"code": code, "enabled": True})
                    self.assertEqual(status, 200, watch_state)
                    watch = post("/api/lab/agent/poll", {"watch": None, "sampling": True})["watch"]
                    collector = WatchCollector(lab, peer)
                pending = worker.submit(self.request, "/api/diagnose", submit(requirements, relayed))
                for _, device, command in captures:
                    job = post("/api/lab/agent/poll", {"watch": watch["id"]})["job"]
                    self.assertIsNotNone(job, f"{phase}: {device} {command}")
                    self.assertEqual(job["tool"], f"lab_test_{device.lower()}")
                    self.assertEqual(job["arguments"], {"command": command})
                    self.assertTrue(execute_job(lab, peer, job))
                status, relayed, _ = pending.result(timeout=10)
                self.assertEqual(status, 200, relayed)
                self.assertEqual(verify_result(relayed, phase), manual_status[phase])
                collector.lab = lab
                collector.next_sample = 0
                for _ in watch["checks"]:
                    collector.update(watch)
            monitor = f"/api/classroom/monitor?code={code}&student={self.user['id']}"
            status, listing, _ = self.request(monitor, cookie=teacher_cookie)
            self.assertEqual(status, 200, listing)
            record = listing["students"][0]
            self.assertEqual(tuple(check["status"] for check in record["snapshot"]["checks"]), expected[phase])
            passed = expected[phase].count("passed")
            self.assertEqual(record["grade"]["passed"], passed)
            self.assertEqual(record["grade"]["result"], 60 * passed / 8)
            captured = {item["source_id"]: item for item in record["snapshot"]["captures"]}
            for check in record["snapshot"]["checks"]:
                self.assertTrue(check["evidence"])
                for ref in check["evidence"]:
                    self.assertEqual(captured[ref["source_id"]]["lines"][ref["line"] - 1], ref["quote"])

        for result in (manual, relayed):
            status, report, _ = self.request(f"/api/sessions/{result['session_id']}/report")
            self.assertEqual(status, 200, report)
            for row in ("| 1 | 1/8 | 7 | 0 |", "| 2 | 3/8 | 5 | 0 |", "| 3 | 8/8 | 0 | 0 |"):
                self.assertIn(row, report["markdown"])
            static_report = report["markdown"].split("### 第2轮", 1)[1].split("### 第3轮", 1)[0]
            self.assertIn("Ping全部通过", static_report)
            self.assertIn("STATIC 经", static_report)

    def test_other_account_and_forged_request_cannot_select_the_paired_computer(self):
        pair=self.server.lab_bridge.create(self.user["id"],"电脑")
        self.server.lab_bridge.claim(pair["code"],[TOOL])
        _, token=self.server.personal.authenticate({"username":"other","password":"test-student-password"},register=True)
        payload={"diagnostic_mode":"open_network","configs":{},"question":"接口在哪看","use_llm":True,
            "lab_owner":self.user["id"],"lab_connection":{"url":RELAY,"token":"forged","tools":[TOOL]}}
        with patch("labagent.investigation.chat_completion",return_value=call("submit_learning_step",step())):
            status,result,_=self.request("/api/diagnose",payload,cookie="labagent_personal="+token)
        self.assertEqual(status,200,result)
        self.assertNotIn("lab_connection",self.requests[-1])
        self.assertEqual(self.server.lab_bridge.runtime_grants,{})

    def test_old_runtime_must_acknowledge_the_temporary_tools(self):
        class OldClient:
            def invoke(self, request): return {"session_id":"a"*32}
        workflow=CloudWorkflow(Store(self.folder / "old-web.sqlite3"),lambda session:OldClient())
        with self.assertRaisesRegex(ValueError,"尚不支持实验电脑工具回传"):
            workflow.run({"configs":{}},lab_connection={"url":RELAY,"token":"a"*43,"tools":[TOOL]})
