"""Workstation pairing, at-most-once delivery and real MCP observation flow."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from labagent.classroom import CONFIG, DEFAULT
from labagent.lab_bridge import LabBridge
from labagent.investigation import execute_tool, source_bundle
from labagent.mcp_client import LabMCPTools, MCPError
from labagent.server import create_server, Handler
from scripts.connect_lab import execute_job, Website, WatchCollector
from test_personal import RequestSocket
from test_mcp_learning import fixture_spec, ENV, call, step
from labagent.workflow import run_open_workflow

ROOT = Path(__file__).resolve().parents[1]
TOOL = {"type": "function", "function": {"name": "lab_test_r1", "description": "读取R1接口状态",
    "parameters": {"type": "object", "properties": {"command": {"type": "string", "enum": ["display ip interface brief"]}},
                   "required": ["command"], "additionalProperties": False}}}
ARGUMENTS = {"command": "display ip interface brief"}
OBSERVED = {"device": "R1", "command": "display ip interface brief", "text": "GE0/0/0 10.12.0.1/24 up up"}


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.bridge = LabBridge(clock=lambda: self.now)
        self.pair = self.bridge.create("alice", "课堂电脑")
        self.token = self.bridge.claim(self.pair["code"], [TOOL])["token"]

    def test_pair_is_one_use_and_scoped_to_account(self):
        self.assertIsNone(self.bridge.status("bob"))
        self.assertNotIn("token", json.dumps(self.bridge.status("alice")))
        with self.assertRaises(MCPError): self.bridge.claim(self.pair["code"], [TOOL])
        with self.assertRaises(MCPError): self.bridge.collect("bob", self.pair["id"], "lab_test_r1", ARGUMENTS)
        with self.assertRaises(MCPError): self.bridge.disconnect("bob", self.pair["id"])
        with self.assertRaises(PermissionError): self.bridge.poll("invalid", wait=0)

    def test_registered_devices_are_visible_to_the_owner_after_reconnect(self):
        pair = self.bridge.create("alice", "实验电脑")
        token = self.bridge.claim(pair["code"], [TOOL], {"lab_test_r1": "R1"})["token"]
        self.now += 36
        self.assertEqual(self.bridge.status("alice")["state"], "offline")
        self.assertIsNone(self.bridge.status("bob"))
        self.bridge.poll(token, wait=0)
        status = self.bridge.status("alice")
        self.assertEqual(status["id"], pair["id"])
        self.assertEqual(status["state"], "online")
        self.assertEqual(status["devices"], ["R1"])

    def start_watch(self, count=1):
        tool = TOOL["function"]["name"]
        pair = self.bridge.create("alice", "实验电脑")
        token = self.bridge.claim(pair["code"], [TOOL], {tool: "R1"})["token"]
        check = {"device": "R1", "tool": tool, "arguments": ARGUMENTS}
        self.bridge.set_watch("alice", "lesson", lambda *_: [check] * count)
        return token, self.bridge.poll_with_watch(token, None, sampling=True)["watch"]

    def test_reconnect_discards_delayed_upload_before_and_after_first_poll(self):
        token, watch = self.start_watch()
        published = []

        def upload(plan, text):
            return self.bridge.receive_watch(token, plan["id"], [text], lambda *args: args[-1],
                                             lambda *args: published.append(args[-1]))

        self.assertTrue(upload(watch, "first"))
        self.now += 35
        self.assertFalse(upload(watch, "stale"))
        self.assertEqual(self.bridge.status("alice")["state"], "offline")
        fresh = self.bridge.poll_with_watch(token, watch["id"], sampling=True)["watch"]
        self.assertNotEqual(fresh["id"], watch["id"])
        self.assertEqual(fresh["checks"], watch["checks"])
        self.assertEqual(fresh["scope"], watch["scope"])
        self.assertFalse(upload(watch, "stale"))
        self.assertTrue(upload(fresh, "new"))
        self.assertEqual(published, [["first"], ["new"]])

    def test_reconnect_restarts_both_partial_and_unsent_batches(self):
        token, watch = self.start_watch(2)
        lab, site = Mock(), Mock()
        collector = WatchCollector(lab, site)
        lab.execute.return_value = {**OBSERVED, "text": "old"}
        collector.update(watch)
        self.now += 34
        self.assertEqual(self.bridge.poll_with_watch(token, watch["id"], sampling=True)["watch"], watch)
        self.now += 35
        restarted = self.bridge.poll_with_watch(token, watch["id"], sampling=True)["watch"]
        lab.execute.return_value = {**OBSERVED, "text": "middle"}
        collector.update(restarted)
        site.post.assert_not_called()
        site.post.side_effect = [ConnectionError(), {"received": True}]
        with self.assertRaises(ConnectionError):
            collector.update(restarted)
        self.now += 36
        fresh = self.bridge.poll_with_watch(token, restarted["id"], sampling=True)["watch"]
        lab.execute.return_value = {**OBSERVED, "text": "new"}
        collector.update(fresh)
        collector.update(fresh)
        site.post.assert_called_with("/api/lab/agent/watch", {"id": fresh["id"], "outputs": ["new", "new"]})

    def test_timeout_during_grading_cannot_publish_or_revive_a_watch(self):
        token, watch = self.start_watch()

        def prepare(*args):
            self.now += 36
            return args[-1]

        self.assertFalse(self.bridge.receive_watch(token, watch["id"], ["stale"], prepare,
                                                   lambda *_: self.fail("published after timeout")))
        self.assertEqual(self.bridge.status("alice")["state"], "offline")

    def test_polling_without_uploads_expires_results_but_long_batches_can_progress(self):
        token, plan = self.start_watch(3)

        def poll(sampling):
            return self.bridge.poll_with_watch(token, plan["id"], sampling=sampling)["watch"]

        def current(stamp):
            return self.bridge.watch_state("alice", "lesson", stamp)["sample_current"]

        def upload():
            return self.bridge.receive_watch(token, plan["id"], ["a", "b", "c"],
                                             lambda *_: {"updated_at": "new"}, lambda *_: None)

        self.assertTrue(upload())
        self.assertFalse(current("old"))
        for _ in range(2):
            self.now += 20
            self.assertEqual(poll(True), plan)
            self.assertTrue(current("new"))
        self.assertTrue(upload())
        # Polls still reach the site while the upload route repeatedly fails.
        with patch.object(self.bridge.condition, "wait_for"):
            for _ in range(4):
                self.now += 8
                self.assertEqual(poll(False), plan)
            self.now += 3
            self.assertEqual(self.bridge.status("alice")["state"], "online")
            self.assertFalse(current("new"))
            self.assertFalse(upload())
            self.assertNotEqual(poll(False)["id"], plan["id"])

    def test_queued_job_is_delivered_once_and_result_unblocks_collection(self):
        with ThreadPoolExecutor(1) as worker:
            result = worker.submit(self.bridge.collect, "alice", self.pair["id"], "lab_test_r1", ARGUMENTS, timeout=2)
            job = self.bridge.poll(self.token, wait=1)
            self.assertEqual(job["arguments"], ARGUMENTS)
            self.assertIsNone(self.bridge.poll(self.token, wait=0), "A claimed command must never be delivered again")
            with self.assertRaises(MCPError): self.bridge.collect("alice", self.pair["id"], "lab_test_r1", ARGUMENTS)
            self.bridge.finish(self.token, job["id"], OBSERVED)
            self.assertEqual(result.result(), OBSERVED)
            with self.assertRaises(MCPError): self.bridge.finish(self.token, job["id"], OBSERVED)

    def test_timeout_disconnect_and_expiry_do_not_accept_late_results(self):
        with ThreadPoolExecutor(1) as worker:
            result = worker.submit(self.bridge.collect, "alice", self.pair["id"], "lab_test_r1", ARGUMENTS, timeout=.1)
            job = self.bridge.poll(self.token, wait=1)
            with self.assertRaises(MCPError): result.result()
            with self.assertRaises(MCPError): self.bridge.finish(self.token, job["id"], OBSERVED)
            result = worker.submit(self.bridge.collect, "alice", self.pair["id"], "lab_test_r1", ARGUMENTS, timeout=2)
            self.bridge.poll(self.token, wait=1)
            self.bridge.disconnect("alice", self.pair["id"])
            with self.assertRaises(MCPError): result.result()
        self.assertIsNone(self.bridge.status("alice"))
        new = self.bridge.create("alice", "新电脑")
        self.now += 301
        with self.assertRaises(MCPError): self.bridge.claim(new["code"], [TOOL])

    def test_catalog_and_arguments_are_limited_to_explicit_options(self):
        for arguments in ({"command": "system-view"}, {**ARGUMENTS, "target": "other-device"}, {"command": []}):
            with self.assertRaises(MCPError): self.bridge.collect("alice", self.pair["id"], "lab_test_r1", arguments)
        for mutation in (lambda t: t["function"]["parameters"].update(additionalProperties=True),
                         lambda t: t["function"]["parameters"].update(required=[[]]),
                         lambda t: t.update(function=[])):
            tool = deepcopy(TOOL); mutation(tool)
            with self.assertRaises(MCPError): self.bridge.claim("0" * 16, [tool])
        with self.assertRaises(MCPError): self.bridge.claim("非英文连接码", [TOOL])
        self.now += 36
        self.assertEqual(self.bridge.status("alice")["state"], "offline")
        with self.assertRaises(MCPError): self.bridge.collect("alice", self.pair["id"], "lab_test_r1", ARGUMENTS)

    def test_result_delivery_failure_never_reexecutes_device_command(self):
        class Lab:
            bindings = {"lab_test_r1": True}
            count = 0
            def execute(self, *args):
                self.count += 1
                return OBSERVED
        class Unreachable:
            def post(self, *args): raise ConnectionError()
        lab = Lab()
        with self.assertRaises(ConnectionError): execute_job(lab, Unreachable(), {"id": "test", "tool": "lab_test_r1", "arguments": ARGUMENTS})
        self.assertEqual(lab.count, 1)

    def test_site_urls_cannot_embed_credentials_or_follow_redirects(self):
        for url in ("http://example.com", "https://user:secret@example.com", "https://example.com/path", "https://example.com?token=value"):
            with self.assertRaises(MCPError): Website(url)
        self.assertEqual(Website("http://127.0.0.1:8765").url, "http://127.0.0.1:8765")

    def test_temporary_site_errors_can_enter_the_connector_retry_path(self):
        site = Website("http://127.0.0.1:8765")
        for status, expected in ((408, ConnectionError), (429, ConnectionError),
                                 (503, ConnectionError), (401, PermissionError), (400, MCPError)):
            with self.subTest(status=status), patch.object(site.opener, "open",
                    side_effect=HTTPError(site.url, status, "test response", {}, None)):
                with self.assertRaises(expected):
                    site.post("/api/lab/agent/watch", {"id": "watch", "outputs": []})

    def test_slow_snapshot_grading_allows_another_student_and_rechecks_the_active_task(self):
        tool = TOOL["function"]["name"]
        check = {"device": "R1", "tool": tool, "arguments": ARGUMENTS}

        def start(owner, scope):
            pair = self.bridge.create(owner, owner)
            token = self.bridge.claim(pair["code"], [TOOL], {tool: "R1"})["token"]
            self.bridge.set_watch(owner, scope, lambda *_: [check])
            watch = self.bridge.poll_with_watch(token, None, sampling=True)["watch"]
            return token, watch["id"]

        alice, alice_watch = start("alice", "first")
        bob, bob_watch = start("bob", "first")
        started, release = Event(), Event()
        published = []

        def prepare(owner, scope, checks, values):
            if owner == "alice":
                started.set()
                self.assertTrue(release.wait(5), "timed out waiting to finish grading")
            return tuple(values)

        def publish(owner, scope, snapshot):
            published.append((owner, scope, snapshot))

        with ThreadPoolExecutor(2) as worker:
            slow = worker.submit(self.bridge.receive_watch, alice, alice_watch, ["previous"], prepare, publish)
            try:
                self.assertTrue(started.wait(2))
                other = worker.submit(self.bridge.receive_watch, bob, bob_watch, ["ready"], prepare, publish)
                self.assertTrue(other.result(timeout=2))
                switching = worker.submit(self.bridge.set_watch, "alice", "second", lambda *_: [check])
                switching.result(timeout=2)
            finally:
                release.set()
            self.assertFalse(slow.result(timeout=2))
        self.assertEqual(published, [("bob", "first", ("ready",))])
        self.assertFalse(self.bridge.watch_state("alice", "first")["active"])
        self.assertTrue(self.bridge.watch_state("alice", "second")["active"])


class BridgeApiTests(unittest.TestCase):
    def setUp(self):
        base = ROOT / "runtime/tests"; base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base); self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        env = patch.dict(os.environ, {"LABAGENT_MCP_CONFIG": "", "LABAGENT_CLOUD_PERSISTENCE": ""})
        env.start(); self.addCleanup(env.stop)
        self.server = create_server(0, self.folder / "sessions.sqlite3", team_password="test-team", diagnosis_backend="local")
        self.addCleanup(self.server.server_close)
        user, token = self.server.personal.authenticate({"username": "student", "password": "test-student-password"}, register=True)
        self.cookie = "labagent_personal=" + token
        self.user = user

    def request(self, path, payload=None, *, agent=False, token="", cookie=None):
        import base64
        body = json.dumps(payload).encode() if payload is not None else b""
        headers = {"Host": f"127.0.0.1:{self.server.server_port}", "Content-Type": "application/json", "Content-Length": str(len(body))}
        if agent:
            headers["Authorization"] = "Bearer " + token
        else:
            headers["Authorization"] = "Basic " + base64.b64encode(b"labagent:test-team").decode()
            headers["Cookie"] = self.cookie if cookie is None else cookie
        raw = ("POST" if payload is not None else "GET") + " " + path + " HTTP/1.0\r\n"
        raw += "".join(k + ": " + v + "\r\n" for k, v in headers.items())
        sock = RequestSocket(raw.encode() + b"\r\n" + body)
        with patch.object(Handler, "log_message"):
            self.server.RequestHandlerClass(sock, ("127.0.0.1", 12345), self.server)
        head, content = sock.output.getvalue().split(b"\r\n\r\n", 1)
        status, fields = head.split(b"\r\n", 1)
        return int(status.split()[1]), json.loads(content), BytesParser().parsebytes(fields + b"\r\n\r\n")

    def test_classroom_separates_students_and_rejects_wrong_manual_check_provenance(self):
        teacher, teacher_token = self.server.personal.authenticate(
            {"username": "teacher", "password": "test-teacher-password"}, register=True)
        bob, bob_token = self.server.personal.authenticate(
            {"username": "bob", "password": "test-another-password"}, register=True)
        teacher_cookie = "labagent_personal=" + teacher_token
        bob_cookie = "labagent_personal=" + bob_token
        tool = deepcopy(TOOL)
        tool["function"]["parameters"]["properties"]["command"]["enum"] = [CONFIG]
        tool_name = tool["function"]["name"]
        with patch.dict(os.environ, {"LABAGENT_TEACHER_IDS": teacher["id"]}):
            status, assignment, _ = self.request("/api/classroom/create", {"assignment": DEFAULT}, cookie=teacher_cookie)
            self.assertEqual(status, 201)
            code = assignment["code"]

            def enroll(cookie):
                self.assertEqual(self.request("/api/classroom/join", {"code": code}, cookie=cookie)[0], 200)
                _, pair, _ = self.request("/api/lab/bridge", {"name": "课堂电脑"}, cookie=cookie)
                _, grant, _ = self.request("/api/lab/agent/claim", {"code": pair["code"], "tools": [tool],
                    "watch_devices": {tool_name: "R2"}}, agent=True)
                token = grant["token"]
                self.assertEqual(self.request("/api/classroom/watch", {"code": code, "enabled": True}, cookie=cookie)[0], 200)
                _, data, _ = self.request("/api/lab/agent/poll", {"watch": None, "sampling": True}, agent=True, token=token)
                return token, data["watch"]["id"]

            alice, alice_watch = enroll(self.cookie)
            other, other_watch = enroll(bob_cookie)
            config = "#\nsysname R2\n#\ninterface GigabitEthernet0/0/0\n ip address 10.12.0.2 255.255.255.0\n ospf enable 1 area {}\n#\nreturn"

            def upload(token, watch_id, area):
                return self.request("/api/lab/agent/watch", {"id": watch_id, "outputs": [config.format(area)]},
                                    agent=True, token=token)[1]["received"]

            self.assertFalse(upload(alice, other_watch, 0))
            self.assertTrue(upload(alice, alice_watch, 1))
            self.assertTrue(upload(other, other_watch, 0))
            roster = "/api/classroom/monitor?code=" + code
            self.assertEqual(self.request(roster, cookie=bob_cookie)[0], 403)

            def scores():
                _, data, _ = self.request(roster, cookie=teacher_cookie)
                return {entry["id"]: entry["grade"]["passed"] for entry in data["students"]}

            self.assertEqual(scores(), {self.user["id"]: 0, bob["id"]: 1})
            self.assertTrue(upload(alice, alice_watch, 0))
            self.assertEqual(scores(), {self.user["id"]: 1, bob["id"]: 1})

            for device, command in (("R1", CONFIG), ("R2", "display ospf peer")):
                with self.subTest(device=device, command=command), patch.object(self.server.lab_bridge, "collect",
                        return_value={"device": device, "command": command, "text": "unrelated response"}):
                    status, result, _ = self.request("/api/classroom/check", {"code": code, "goal": "1"})
                self.assertEqual(status, 400)
                self.assertIn("设备或命令不符", result["error"])
            self.assertEqual(self.request("/api/classroom/student?code=" + code)[1]["manual"], {})

    def test_pair_through_handlers_execute_real_mcp_and_return_materials(self):
        config = self.folder / "mcp.json"
        spec = fixture_spec()
        command = "ip route show table main"
        spec["tools"]["r1"]["choices"]["command"].append(command)
        config.write_text(json.dumps({"servers": {"test": spec}}), encoding="utf-8")
        with LabMCPTools(config) as lab:
            status, pair, _ = self.request("/api/lab/bridge", {"name": "课堂实验电脑"})
            self.assertEqual(status, 201)
            status, grant, headers = self.request("/api/lab/agent/claim", {"code": pair["code"], "tools": lab.tools}, agent=True)
            self.assertEqual(status, 200)
            self.assertIsNone(headers["Set-Cookie"], "A bridge must not acquire team login")
            token = grant["token"]
            self.assertEqual(self.request("/api/lab/tools")[1]["tools"][0]["bridge_id"], pair["id"])
            with ThreadPoolExecutor(1) as worker:
                pending = worker.submit(self.request, "/api/lab/collect", {"bridge_id": pair["id"], "tool": "lab_test_r1", "arguments": ARGUMENTS})
                status, data, _ = self.request("/api/lab/agent/poll", {}, agent=True, token=token)
                self.assertEqual(status, 200)
                test = self
                class Peer:
                    def post(self, path, value):
                        status, data, _ = test.request(path, value, agent=True, token=token)
                        test.assertEqual(status, 200)
                        return data
                self.assertTrue(execute_job(lab, Peer(), data["job"]))
                status, data, _ = pending.result(timeout=3)
            self.assertEqual(status, 200)
            text = next(iter(data["materials"].values()))
            self.assertIn("10.12.0.1/24 up up", text)
            self.assertEqual(data["source"], "mcp_device_observation")
            self.assertNotIn(token, json.dumps(data))
            def collect_route():
                with ThreadPoolExecutor(1) as worker:
                    pending = worker.submit(self.request, "/api/lab/collect", {"bridge_id": pair["id"], "tool": "lab_test_r1", "arguments": {"command": command}})
                    status, job, _ = self.request("/api/lab/agent/poll", {}, agent=True, token=token)
                    self.assertEqual(status, 200)
                    self.assertTrue(execute_job(lab, Peer(), job["job"]))
                    status, output, _ = pending.result(timeout=3)
                self.assertEqual(status, 200)
                return output

            data = collect_route()
            request = {"configs": data["materials"]}
            sources, _ = source_bundle(request)
            route, _ = execute_tool("check_route_selection", {"device": "R1", "target": "192.168.20.10"}, request, sources, set())
            self.assertEqual(route["status"], "observed")
            self.assertEqual(route["routes"], [{"network": "192.168.20.0/24", "protocol": "OSPF", "next_hop": "10.12.0.2", "interface": "transit"}])
            ref = route["evidence"][0]
            self.assertEqual(ref["line"], 6)
            self.assertEqual(ref["quote"], next(iter(data["materials"].values())).splitlines()[5])
            wrong, _ = execute_tool("check_route_selection", {"device": "R2", "target": "192.168.20.10"}, request, sources, set())
            self.assertEqual(wrong["status"], "needs_evidence")

            old_config = "sysname R1\nospf 1 router-id 1.1.1.1\nreturn"
            new_config = old_config.replace("1.1.1.1", "1.1.1.11")
            previous = {**data["materials"], "R1.cfg": old_config}
            carried = {"configs": {**data["materials"], "R1.cfg": new_config}}
            args = {"device": "R1", "target": "192.168.20.10"}
            stale, _ = execute_tool("check_route_selection", args, carried, source_bundle(carried)[0], set(),
                                    previous_materials=previous)
            self.assertEqual(stale["status"], "needs_evidence")

            fresh = collect_route()
            material, original = next(iter(data["materials"].items()))
            recaptured = fresh["materials"][material]
            self.assertNotEqual(recaptured, original)
            self.assertEqual(recaptured.splitlines()[3:], original.splitlines()[3:])
            self.assertEqual(recaptured.splitlines()[2], "采集时间：" + fresh["observed_at"])
            current = {"configs": {**fresh["materials"], "R1.cfg": new_config}}
            observed, _ = execute_tool("check_route_selection", args, current, source_bundle(current)[0], set(),
                                       previous_materials=previous)
            self.assertEqual(observed["status"], "observed")
            ref = observed["evidence"][0]
            self.assertEqual(ref["quote"], recaptured.splitlines()[ref["line"] - 1])

            self.assertEqual(self.request("/api/lab/bridge/disconnect", {"id": pair["id"]})[0], 200)
            self.assertEqual(self.request("/api/lab/agent/poll", {}, agent=True, token=token)[0], 401)

    def test_pair_requires_personal_login_and_agent_token_cannot_read_sessions(self):
        self.assertEqual(self.request("/api/lab/bridge", {"name": "电脑"}, cookie="")[0], 401)
        self.assertEqual(self.request("/api/lab/agent/poll", {}, agent=True, token="invalid")[0], 401)
        self.assertEqual(self.request("/api/lab/tools", agent=True, token="invalid")[0], 401)
        self.assertEqual(self.request("/api/lab/agent/claim", {"code": "bad", "tools": [TOOL]}, agent=True)[0], 400)

    def test_collected_output_advances_current_step_in_same_conversation(self):
        store = self.server.RequestHandlerClass.keywords["store"]
        def run(payload):
            history = store.history(payload["session_id"]) if payload.get("session_id") else None
            observed = any("10.12.0.1/24 up up" in text for text in payload.get("configs", {}).values())
            return run_open_workflow(payload, self.server.workflow_database,
                lambda messages: call("submit_learning_step", step(current_step="分辨Physical和Protocol两列" if observed else "先读取接口状态")),
                previous_attempt=history["attempts"][-1] if history else None)
        self.server.run_diagnosis = run
        with patch.dict(os.environ, {**ENV, "LABAGENT_GUIDED_WORKFLOW": "1"}):
            status, first, _ = self.request("/api/diagnose", {"diagnostic_mode":"open_network", "configs":{},
                "question":"做到一半，不会看接口", "use_llm":True})
            self.assertEqual(status, 200)
            status, second, _ = self.request("/api/diagnose", {"diagnostic_mode":"open_network", "configs":{"MCP-R1.log": OBSERVED["text"]},
                "question":"做到一半，不会看接口", "use_llm":True, "session_id":first["session_id"],
                "interaction":{"type":"verify", "message":"请用刚采集的输出核对当前一步"}})
        self.assertEqual(status, 200)
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertEqual(second["investigation"]["learning"]["current_step"], "分辨Physical和Protocol两列")
        history = store.history(first["session_id"])
        self.assertEqual(len(history["attempts"]), 2)
        self.assertEqual(history["attempts"][0]["input"]["configs"], {})
        self.assertEqual(history["attempts"][1]["input"]["configs"]["MCP-R1.log"], OBSERVED["text"])
