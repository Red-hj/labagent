from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from labagent.mcp_client import StdioMCPClient, LabMCPTools, MCPError
from labagent.learning import grant_solution, solution_allowed, policy, validate_step
from labagent.investigation import investigate
from labagent.workflow import run_open_workflow
from labagent.store import Store

ROOT = Path(__file__).resolve().parents[1]
ENV = {"LABAGENT_LLM_URL": "https://model.invalid/chat", "LABAGENT_LLM_MODEL": "test", "LABAGENT_LLM_KEY": "test-key",
       "LABAGENT_SOLUTION_CODE": "test-teacher-code", "LABAGENT_LEARNING_KEY": "test-signing-key"}


def step(**changes):
    return {"stage": "try", "current_step": "先找到接口状态", "explanation": "先观察接口状态，不需要一次做完整个实验。",
        "action": "在R1输入 display ip interface brief。", "expected_observation": "找到连接R2的接口，观察它是否为up。",
        "question": "你看到哪一行？把这一行发回来。", "evidence": [], **changes}


def call(name, args):
    return {"tool_calls": [{"id": name, "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


def fixture_spec():
    return {"command": sys.executable, "args": ["-B", str(ROOT / "tests/helpers/mcp_lab_fixture.py")],
        "tools": {"r1": {"name": "device_exec", "device": "R1", "effect": "observe", "arguments": {"target": "R1"},
                         "choices": {"command": ["display ip interface brief"]}}}}


class MCPLearningTests(unittest.TestCase):
    def setUp(self):
        folder = ROOT / "runtime/tests"
        folder.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=folder)
        self.folder = Path(self.temp.name)
        self.config = self.folder / "mcp.json"
        self.config.write_text(json.dumps({"servers": {"test": fixture_spec()}}), encoding="utf-8")
        self.environment = patch.dict(os.environ, {**ENV, "LABAGENT_MCP_CONFIG": ""})
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.temp.cleanup()

    def test_real_stdio_handshake_pagination_notifications_and_reverse_ping(self):
        with StdioMCPClient(fixture_spec()) as client:
            self.assertEqual([tool["name"] for tool in client.list_tools()], ["device_exec", "other_check"])
            text = client.call_tool("device_exec", {"target": "R1", "command": "display ip interface brief"})
            self.assertIn("10.12.0.1/24 up up", text)
        self.assertIsNotNone(client.process.poll())

    def test_tool_failure_is_not_a_successful_observation(self):
        with StdioMCPClient(fixture_spec()) as client:
            with self.assertRaisesRegex(MCPError, "执行失败"):
                client.call_tool("device_exec", {"command": "fail"})

    def test_timeout_closes_connection_without_replaying(self):
        with StdioMCPClient(fixture_spec(), timeout=.5) as client:
            with self.assertRaisesRegex(MCPError, "未自动重复"):
                client.call_tool("device_exec", {"command": "slow"})
            self.assertIsNotNone(client.process.poll())

    def test_model_cannot_override_bound_device_or_select_unlisted_commands(self):
        with LabMCPTools(self.config) as tools:
            self.assertEqual(len(tools.tools), 1)
            for arguments in ({"target": "R2", "command": "display ip interface brief"}, {"command": "system-view"}):
                with self.assertRaises(MCPError):
                    tools.execute("lab_test_r1", arguments)

    def test_disconnected_mcp_keeps_uploaded_material_diagnosis_available(self):
        config = json.loads(self.config.read_text())
        config["servers"]["test"]["command"] = str(self.folder / "not-installed.exe")
        self.config.write_text(json.dumps(config))
        with LabMCPTools(self.config) as tools:
            self.assertEqual(tools.tools, [])
            self.assertTrue(tools.warnings)

    def test_mcp_observation_becomes_a_citable_material_in_same_round(self):
        def complete(messages):
            if messages[-1]["role"] != "tool":
                return call("lab_test_r1", {"command": "display ip interface brief"})
            observed = json.loads(messages[-1]["content"])
            row = observed["lines"][-1]
            return call("submit_learning_step", step(evidence=[{"source_id": observed["source_id"], "line": row["line"], "quote": row["text"]}]))
        payload = {"configs": {}, "question": "我做到接口配置了，接下来怎么看？", "use_llm": True, "learning": {"level": 1}}
        with patch.dict(os.environ, {"LABAGENT_MCP_CONFIG": str(self.config)}):
            result = investigate(payload, completion=complete)
        self.assertEqual(result["llm"]["status"], "ok")
        self.assertEqual(result["llm"]["tool_workflow"]["nodes"], ["select_check", "execute_check"] * 2 + ["review_learning_step"])
        evidence = result["investigation"]["learning"]["evidence"][0]
        self.assertEqual(payload["configs"][evidence["device"]].splitlines()[evidence["line"] - 1], evidence["quote"])
        self.assertTrue(result["collected_materials"])
        self.assertEqual(result["status"], "needs_information")

    def test_student_can_ask_halfway_without_materials_or_a_fault(self):
        result = investigate({"configs": {}, "question": "接口已经连好了，我不会看状态", "use_llm": True, "learning": {"level": 1}},
            completion=lambda messages: call("submit_learning_step", step()))
        self.assertEqual(result["llm"]["status"], "ok")
        self.assertEqual(result["investigation"]["learning"]["current_step"], "先找到接口状态")
        self.assertEqual(result["investigation"]["hypotheses"], [])

    def test_text_followup_ends_with_guidance_in_the_existing_round_budget(self):
        report = "R1 完整路由表里只有直连路由"
        payload = {"configs": {"R1.log": "<R1>display ip routing-table\n表项摘录"},
                   "question": "排查到 10.3.3.3 的访问", "use_llm": True, "learning": {"level": 1},
                   "interaction": {"type": "ask", "message": report}}
        submissions = []

        def model(messages, *, tools, tool_choice="auto", max_tokens):
            names = [tool["function"]["name"] for tool in tools]
            if "check_route_selection" in names:
                return call("check_route_selection", {"device": "R1", "target": "10.3.3.3"})
            self.assertEqual(names, ["submit_learning_step"])
            self.assertEqual(tool_choice, "required")
            current = next(json.loads(message["content"]) for message in messages
                           if message["role"] == "user" and message["content"].startswith('{"source_id":'))
            self.assertEqual(current["source_id"], "message:current")
            self.assertEqual(current["lines"][0], {"line": 1, "text": report})
            evidence_schema = tools[0]["function"]["parameters"]["properties"]["evidence"]["items"]
            self.assertEqual(set(evidence_schema["required"]), {"source_id", "line"})
            invalid = {"source_id": "material:1", "line": 99}
            submissions.append(True)
            if len(submissions) == 2:
                self.assertIn("实际读取过的原文行", messages[-1]["content"])
            return call("submit_learning_step", step(
                current_step="查看 R2 的 OSPF 路由", explanation="按你的描述，R1 表里没有目标路由。",
                action="在 R2 执行 display ip routing-table 10.3.3.3。",
                expected_observation="查看是否存在到 10.3.3.3 的 OSPF 路由。",
                question="R2 的路由表里有这条路由吗？",
                evidence=[invalid if len(submissions) == 1 else {"source_id": "message:current", "line": 1}]))

        with patch("labagent.investigation.chat_completion", side_effect=model) as complete:
            result = investigate(payload, previous_materials=payload["configs"].copy())
        self.assertEqual(complete.call_count, 6)
        self.assertEqual(result["llm"]["status"], "ok")
        self.assertEqual([row["status"] for row in result["llm"]["tool_trace"][-2:]], ["rejected", "ok"])
        self.assertEqual(result["investigation"]["learning"]["evidence"][0]["quote"], report)
        self.assertEqual(result["status"], "needs_information")

    def test_text_followup_rejects_a_quote_that_changes_the_report(self):
        report = "我在 R1 看到连接 R2 的接口是 up。"
        payload = {"configs": {}, "question": "查看接口状态", "use_llm": True, "learning": {"level": 1},
                   "interaction": {"type": "ask", "message": report}}
        replies = iter(call("submit_learning_step", step(evidence=[{"source_id": "message:current", "line": 1, "quote": quote}]))
                       for quote in (report.replace("up", "down"), report))
        result = investigate(payload, completion=lambda _: next(replies))
        self.assertEqual([item["status"] for item in result["llm"]["tool_trace"]], ["rejected", "ok"])
        self.assertEqual(result["investigation"]["learning"]["evidence"][0]["quote"], report)

    def test_ospf_followup_can_continue_after_model_submissions_fail(self):
        stages = json.loads((ROOT / "data/examples/ospf_goals.json").read_text(encoding="utf-8"))["stages"]
        report = "R1 完整路由表里只有直连路由"
        payload = {"configs": stages[0]["materials"], "question": "按实验说明排查 R1 到 10.3.3.3 的访问",
                   "use_llm": True, "learning": {"level": 1}, "interaction": {"type": "ask", "message": report}}

        def rejected_submission(_):
            return call("submit_learning_step", step(stage="completed"))

        completion = Mock(side_effect=rejected_submission)
        result = investigate(deepcopy(payload), completion=completion)
        self.assertEqual(completion.call_count, 6)
        self.assertEqual(result["llm"]["status"], "ok")
        self.assertEqual(result["llm"]["model_status"], "step_limit")
        self.assertEqual(result["llm"]["guidance_source"], "experiment_evidence")
        self.assertEqual(result["status"], "needs_information")
        learning = result["investigation"]["learning"]
        self.assertEqual(learning["action"], "在 R3 执行 display ospf interface。")
        self.assertIn("LoopBack0", learning["expected_observation"])
        self.assertIn("你报告", learning["explanation"])
        self.assertEqual(learning["evidence"][0]["source_id"], "message:current")
        self.assertEqual(learning["evidence"][0]["quote"], report)
        self.assertTrue(any(ref["device"] == "R1-运行.log" for ref in learning["evidence"][1:]))

        for materials, text in ((stages[2]["materials"], report),
                                (stages[0]["materials"], "R1 的路由表里可能有直连路由吗？"),
                                (stages[0]["materials"], report.replace("R1", "R2"))):
            with self.subTest(text=text, repaired=materials == stages[2]["materials"]):
                request = {**payload, "configs": materials, "interaction": {"type": "ask", "message": text}}
                result = investigate(deepcopy(request), completion=rejected_submission)
                self.assertEqual(result["llm"]["status"], "step_limit")

    def test_level_one_rejects_direct_repair_and_plain_diagnosis_submission(self):
        payload = {"configs": {}, "question": "直接给我答案", "use_llm": True, "learning": {"level": 1}}
        for name, args in (("submit_learning_step", step(action="ip address 10.12.0.1 255.255.255.0")),
                           ("submit_learning_step", None),
                           ("submit_hypotheses", {"summary": "完整答案"})):
            with self.subTest(name=name):
                result = investigate(deepcopy(payload), completion=lambda messages: call(name, args))
                self.assertNotEqual(result["llm"]["status"], "ok")
                self.assertNotIn("完整答案", result["investigation"].get("reply", ""))

    def test_cannot_complete_on_model_claim_without_goal_checks(self):
        with self.assertRaisesRegex(ValueError, "全部通过"):
            validate_step(step(stage="completed"), {"level": 1}, lambda ref: ref, {})

    def test_signed_solution_grant_is_subject_bound_expires_and_rejects_forgery(self):
        token = grant_solution("test-teacher-code", "student-a", now=100)
        self.assertTrue(solution_allowed(token, subject="student-a", now=101))
        self.assertFalse(solution_allowed(token, subject="student-b", now=101))
        self.assertFalse(solution_allowed(token, now=7400))
        self.assertFalse(solution_allowed(token + "0", now=101))
        with self.assertRaises(ValueError):
            policy({"learning": {"level": 3, "authorized": True}})
        with self.assertRaises(ValueError):
            policy({"learning": {"level": 3}})

    def test_guidance_resumes_same_session_and_does_not_restore_solution_privilege(self):
        store = Store(self.folder / "sessions.sqlite3")
        token = grant_solution("test-teacher-code", "student-a")
        payload = {"diagnostic_mode": "open_network", "configs": {}, "question": "接口这一句怎么写", "use_llm": True,
                   "learning": {"level": 3, "access_token": token}}
        first = store.save(payload, run_open_workflow(payload, self.folder / "workflow.sqlite3",
            lambda messages: call("submit_learning_step", step(action="ip address 10.12.0.1 255.255.255.0"))))
        history = store.history(first["session_id"])
        self.assertNotIn(token, json.dumps(history))
        self.assertNotIn("access_token", payload["learning"])
        next_payload = {**payload, "session_id": first["session_id"], "learning": {"level": 1},
                        "interaction": {"type": "ask", "message": "我还是不会看up，在哪里看？"}}
        second = store.save(next_payload, run_open_workflow(next_payload, self.folder / "workflow.sqlite3",
            lambda messages: call("submit_learning_step", step(current_step="找到Physical列", action="看输出的Physical列；先不用再改配置。"))))
        self.assertEqual(first["session_id"], second["session_id"])
        self.assertEqual(len(store.history(first["session_id"])["attempts"]), 2)
        self.assertEqual(second["investigation"]["learning"]["level"], 1)
        with self.assertRaises(ValueError):
            run_open_workflow({**next_payload, "learning": {"level": 3}}, self.folder / "workflow.sqlite3")


if __name__ == "__main__":
    unittest.main()
