"""Exercise connector preflight with a real local MCP process and no website."""
from contextlib import redirect_stderr, redirect_stdout
from http.client import IncompleteRead
from io import BytesIO, StringIO
import json
from pathlib import Path
from secrets import token_urlsafe
from subprocess import list2cmdline
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch

from labagent.mcp_client import MCPError
from labagent.observation_text import LOCAL_FILE_TOOL
from labagent.project_binding import find_project, remember_project
from scripts.connect_lab import Website, main
from scripts.launch_lab import REGISTRY_PATH, main as launch


ROOT = Path(__file__).resolve().parents[1]
TEST_TOKEN = token_urlsafe(32)
TEST_AUTHORIZATION = token_urlsafe(32)


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        folder = ROOT / "runtime/tests"
        folder.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=folder)
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "mcp.json"
        self.settings = {"servers": {"test": {
            "command": sys.executable,
            "args": ["-B", str(ROOT / "tests/helpers/mcp_lab_fixture.py")],
            "tools": {"r1": {"name": "device_exec", "effect": "observe", "device": "R1",
                "arguments": {"target": "R1"},
                "choices": {"command": ["display ip interface brief"]}}}}}}
        self.write_config()

    def write_config(self):
        self.config.write_text(json.dumps(self.settings), encoding="utf-8")

    def run_main(self, *flags):
        output, errors = StringIO(), StringIO()
        with patch.object(sys, "argv", ["connect_lab.py", str(self.config), *flags]), redirect_stdout(output), redirect_stderr(errors):
            status = main()
        return status, output.getvalue(), errors.getvalue()

    def test_preflight_discovers_real_tools_without_pairing_or_device_commands(self):
        with patch("scripts.connect_lab.Website") as website, patch("scripts.connect_lab.getpass.getpass") as prompt, patch("scripts.connect_lab.LabMCPTools.execute") as execute:
            status, output, errors = self.run_main("--check")
        self.assertEqual(status, 0, errors)
        self.assertIn("lab_test_r1", output)
        self.assertIn("display ip interface brief", output)
        self.assertIn("本机MCP自检通过", output)
        website.assert_not_called()
        prompt.assert_not_called()
        execute.assert_not_called()

    def test_preflight_fails_when_no_mcp_server_connects(self):
        self.settings["servers"]["test"]["command"] = str(self.config.parent / "missing.exe")
        self.write_config()
        status, output, errors = self.run_main("--check")
        self.assertEqual(status, 1)
        self.assertNotIn("自检通过", output)
        self.assertIn("test：服务未连接", errors)
        self.assertIn("没有可用检查", errors)

    def test_missing_config_explains_setup_before_starting_mcp_or_pairing(self):
        self.config.unlink()
        with patch("scripts.connect_lab.LabMCPTools") as lab, patch("scripts.connect_lab.Website") as website:
            status, output, errors = self.run_main("--check")
        self.assertEqual(status, 1)
        self.assertIn(str(self.config), errors)
        self.assertIn("data/examples/mcp-ensp.example.json", errors)
        self.assertIn("实际配置文件", errors)
        self.assertEqual(output, "")
        lab.assert_not_called()
        website.assert_not_called()

    def test_partial_connection_reports_warning_and_lists_available_tools(self):
        self.settings["servers"]["offline"] = {"command": str(self.config.parent / "missing.exe")}
        self.write_config()
        status, output, errors = self.run_main("--check")
        self.assertEqual(status, 0)
        self.assertIn("lab_test_r1", output)
        self.assertIn("offline：服务未连接", errors)

    def test_input_closed_reports_actionable_error_without_claiming(self):
        with patch("scripts.connect_lab.getpass.getpass", side_effect=EOFError), patch.object(Website, "post") as post:
            status, _, errors = self.run_main()
        self.assertEqual(status, 1)
        self.assertIn("未读到连接码", errors)
        post.assert_not_called()

    def test_claim_without_token_does_not_poll_or_expose_response(self):
        for grant in ({}, {"token": 123}, {"token": "", "detail": "private-detail"}):
            with self.subTest(grant=grant), patch("scripts.connect_lab.getpass.getpass", return_value="A" * 16), patch.object(Website, "post", return_value=grant) as post:
                status, output, errors = self.run_main()
                self.assertEqual(status, 1)
                self.assertIn("有效连接令牌", errors)
                self.assertNotIn("private-detail", output + errors)
                post.assert_called_once()

    def test_website_rejects_invalid_and_oversized_responses_without_network_retry(self):
        website = Website("http://127.0.0.1:8765")
        for raw in (b"[]", b"null", b"<html>Unavailable</html>", b"\xff", b" " * 180_001):
            with self.subTest(raw=raw[:20]), patch.object(website.opener, "open", return_value=BytesIO(raw)) as opened:
                with self.assertRaises(MCPError):
                    website.post("/api/lab/agent/poll", {})
                opened.assert_called_once()

    def test_website_distinguishes_transport_failure_from_invalid_response(self):
        website = Website("http://127.0.0.1:8765")
        for failure in (OSError(), IncompleteRead(b'{"watch":')):
            with self.subTest(failure=failure), patch.object(website.opener, "open", side_effect=failure), self.assertRaises(ConnectionError):
                website.post("/api/lab/agent/poll", {})
        with patch.object(website.opener, "open", return_value=BytesIO(b'{"job":null}')):
            self.assertEqual(website.post("/api/lab/agent/poll", {}), {"job": None})

    def test_poll_reconnects_with_the_same_token_and_stops_when_it_expires(self):
        token = TEST_TOKEN
        responses = iter([ConnectionError()] * 6 + [
            {"job": None, "watch": None}, ConnectionError(), PermissionError("连接已失效"),
        ])

        def post(website, path, data):
            if path == "/api/lab/agent/claim":
                self.assertIsNone(website.token)
                return {"token": token}
            self.assertEqual(path, "/api/lab/agent/poll")
            self.assertEqual(website.token, token)
            response = next(responses)
            if isinstance(response, Exception):
                raise response
            return response

        with patch("scripts.connect_lab.getpass.getpass", return_value="A" * 16) as prompt, \
                patch.object(Website, "post", post), patch("scripts.connect_lab.time") as clock:
            status, output, errors = self.run_main()
        self.assertEqual(status, 1)
        self.assertEqual(output.count("连接器将自动重试"), 2)
        self.assertIn("已恢复连接", output)
        self.assertIn("连接已失效", errors)
        self.assertEqual(clock.sleep.call_args_list, [call(seconds) for seconds in (2, 4, 8, 16, 30, 30, 2)])
        prompt.assert_called_once()

    def test_authorize_mode_uses_saved_config_and_skips_the_connection_code_prompt(self):
        with patch("scripts.connect_lab.authorize_watch", return_value={"token": TEST_TOKEN}) as authorize, \
                patch("scripts.connect_lab.getpass.getpass") as prompt, \
                patch.object(Website, "post", side_effect=KeyboardInterrupt) as post:
            status, output, errors = self.run_main("--authorize", "--task", "AABBCCDDEE")
        self.assertEqual(status, 0, errors)
        website, task, catalog = authorize.call_args.args
        self.assertEqual(task, "AABBCCDDEE")
        self.assertEqual(catalog["watch_devices"], {"lab_test_r1": "R1"})
        self.assertEqual(website.token, TEST_TOKEN)
        post.assert_called_once_with("/api/lab/agent/poll", {"watch": None, "sampling": False})
        prompt.assert_not_called()
        self.assertIn("已连接", output)

    def test_workspace_mode_authorizes_before_sharing_the_file_list(self):
        (self.config.parent / "R1.cfg").write_text("sysname R1", encoding="utf-8")
        setup = {"state": "approved", "ping_targets": {}, "authorization": TEST_AUTHORIZATION}
        with patch("scripts.connect_lab.authorize_watch", return_value=setup) as authorize, \
                patch.object(Website, "post", side_effect=[{"token": TEST_TOKEN}, KeyboardInterrupt]) as post:
            status, output, errors = self.run_main("--authorize", "--workspace", str(self.config.parent))
        self.assertEqual(status, 0, errors)
        self.assertEqual(authorize.call_args.args[1:], ("practice", None))
        self.assertEqual(authorize.call_args.kwargs, {"mode": "files", "project": self.config.parent.name})
        claim = post.call_args_list[0].args[1]
        self.assertEqual(claim["watch_devices"], {})
        self.assertEqual(claim["tools"][0]["function"]["name"], LOCAL_FILE_TOOL)
        self.assertEqual(claim["tools"][0]["function"]["parameters"]["properties"]["file"]["enum"], ["R1.cfg"])
        self.assertIn("已连接实验目录", output)

    def test_web_launcher_forwards_only_a_valid_classroom_task(self):
        with patch("scripts.launch_lab.connect", return_value=0) as connect:
            self.assertEqual(launch(["--uri", "labagent-study://start?task=aabbccddee"]), 0)
            connect.assert_called_once_with(["--authorize", "--auto-project", "--task", "AABBCCDDEE"])
        with patch("scripts.launch_lab.connect") as connect, redirect_stderr(StringIO()):
            for uri in ("labagent-study://start?task=aabbccddee&site=https://example.com",
                        "labagent-study://start?task=..%5Csecret", "labagent-study://other?task=practice"):
                self.assertEqual(launch(["--uri", uri]), 1)
            self.assertEqual(launch(["--uri", "labagent-study://start?task=practice", "--setup"]), 1)
            connect.assert_not_called()

    def test_web_launcher_status_checks_current_registration_without_writing(self):
        registry = MagicMock()
        command = list2cmdline([sys.executable, "-B", str(ROOT / "scripts/launch_lab.py"), "--uri"]) + ' "%1"'
        with patch.object(sys, "platform", "win32"), patch.dict(sys.modules, {"winreg": registry}), \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            registry.QueryValueEx.side_effect = [("", 1), (command, 1)]
            self.assertEqual(launch(["--status"]), 0)
            self.assertEqual(registry.OpenKey.call_args_list, [
                call(registry.HKEY_CURRENT_USER, REGISTRY_PATH),
                call(registry.HKEY_CURRENT_USER, REGISTRY_PATH + r"\shell\open\command"),
            ])
            registry.QueryValueEx.side_effect = FileNotFoundError
            self.assertEqual(launch(["--status"]), 1)
            self.assertIn("尚未注册", errors.getvalue())
            registry.OpenKey.side_effect = PermissionError
            self.assertEqual(launch(["--status"]), 1)
            self.assertIn("start-lab.cmd --task", errors.getvalue())
        registry.CreateKey.assert_not_called()
        registry.SetValueEx.assert_not_called()
        registry.DeleteKey.assert_not_called()

    def test_invalid_task_in_authorize_mode_stops_before_website_or_picker(self):
        with patch("scripts.connect_lab.Website") as website, patch("scripts.connect_lab.select_topology") as picker, \
                redirect_stderr(StringIO()) as errors, self.assertRaises(SystemExit) as stopped:
            main(["--authorize", "--auto-project", "--task", "typo"])
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("10 位任务码", errors.getvalue())
        website.assert_not_called()
        picker.assert_not_called()

    def test_auto_start_remembers_project_after_first_claim_and_skips_the_next_picker(self):
        root = self.config.parent
        folder = root / "experiment"
        folder.mkdir()
        topology = folder / "实验.topo"
        topology.write_text('<topo><devices><dev name="R1" com_port="2000"/></devices></topo>', encoding="utf-16")
        setup = {"state": "approved", "task": "AABBCCDDEE", "ping_targets": {}, "authorization": TEST_AUTHORIZATION}
        site = "http://127.0.0.1:18765"
        with patch("scripts.connect_lab.find_project", side_effect=lambda _, url, task: find_project(root, url, task)), \
                patch("scripts.connect_lab.remember_project", side_effect=lambda _, *args: remember_project(root, *args)), \
                patch("scripts.connect_lab.select_topology", return_value=topology) as picker, \
                patch("scripts.connect_lab.authorize_watch", return_value=setup) as authorize, \
                patch.object(Website, "post", side_effect=[{"token": TEST_TOKEN}, KeyboardInterrupt] * 2) as post:
            for _ in range(2):
                status, _, errors = self.run_main("--site", site, "--authorize", "--auto-project", "--task", setup["task"])
                self.assertEqual(status, 0, errors)
            picker.assert_called_once()
            self.assertEqual(authorize.call_count, 2)
            self.assertEqual(authorize.call_args.kwargs, {"mode": "files_and_watch", "project": topology.name})
            tools = post.call_args_list[2].args[1]["tools"]
            self.assertEqual(tools[-1]["function"]["parameters"]["properties"]["file"]["enum"], [topology.name])
        self.assertEqual(find_project(root, site, setup["task"]), (None, topology.resolve()))
        self.assertEqual(find_project(root, "https://other.example", setup["task"]), (None, None))
        self.assertEqual(find_project(root, site, "0000000000"), (None, None))
        remember_project(root, "https://other.example", setup["task"], folder, topology)
        self.assertEqual(find_project(root, site, setup["task"]), (None, topology.resolve()))

    def test_workspace_reuses_the_same_topology_after_another_is_added(self):
        root = self.config.parent
        folder = root / "experiment"
        folder.mkdir()
        topology = folder / "original.topo"
        topology.write_text('<topo><devices><dev name="R1" com_port="2000"/></devices></topo>', encoding="utf-16")
        setup = {"state": "approved", "task": "practice", "ping_targets": {}, "authorization": TEST_AUTHORIZATION}
        with patch("scripts.connect_lab.find_project", side_effect=lambda _, site, task: find_project(root, site, task)), \
                patch("scripts.connect_lab.remember_project", side_effect=lambda _, *args: remember_project(root, *args)), \
                patch("scripts.connect_lab.select_topology") as picker, \
                patch("scripts.connect_lab.authorize_watch", return_value=setup), \
                patch.object(Website, "post", side_effect=[{"token": TEST_TOKEN}, KeyboardInterrupt] * 2) as post:
            status, _, errors = self.run_main("--authorize", "--workspace", str(folder))
            self.assertEqual(status, 0, errors)
            (folder / "new.topo").write_text('<topo><devices><dev name="R2" com_port="2001"/></devices></topo>', encoding="utf-16")
            status, _, errors = self.run_main("--authorize", "--auto-project")
            self.assertEqual(status, 0, errors)
            self.assertEqual(post.call_args_list[2].args[1]["watch_devices"], {"lab_console_r1": "R1"})
            picker.assert_not_called()
