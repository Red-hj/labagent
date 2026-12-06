from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from labagent.agentarts_client import AgentArtsError
from labagent.cloud_workflow import CloudWorkflow
from labagent.material_service import MaterialService, SessionNotFound
from labagent.model import ModelError
from labagent.report import generate_report
from labagent.store import Store
from test_investigation import ROOT, ENV, stages, completion
from test_mcp_learning import step as learning_step
from test_resolution import GOAL, FEEDBACK, reported, call
from test_experiment_goals import goals as ospf_goals, payload as goal_payload, scripted_completion


def compare_then_complete(messages):
    if messages[-1]["role"] != "tool":
        return call("compare_materials", {})
    if "changes" in json.loads(messages[-1]["content"]):
        return completion([{"role": "user"}])
    return completion(messages)


class SessionRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = ROOT / "runtime/tests"
        folder.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=folder)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.store = Store(self.folder / "web.sqlite3")
        self.services = {}
        self.calls = []
        self.now = 1000
        self.completion = completion
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        self.workflow = CloudWorkflow(self.store, self.client_factory, clock=lambda: self.now)

    def client_factory(self, platform_id):
        owner = self

        class Client:
            def invoke(self, request):
                owner.calls.append((platform_id, deepcopy(request)))
                if platform_id not in owner.services:
                    owner.services[platform_id] = MaterialService(owner.folder / (platform_id + ".sqlite3"), owner.completion)
                service = owner.services[platform_id]
                service.completion = owner.completion
                try:
                    return service.invoke(request)
                except SessionNotFound:
                    raise AgentArtsError("运行时返回 HTTP 400", http_status=400, code="session_not_found") from None
        return Client()

    def run_round(self, payload):
        return self.store.save(payload, self.workflow.run(payload))

    def initial(self):
        payload = stages()[0]
        payload["requirements"] = {"goal": GOAL}
        return self.run_round(payload)

    def test_idle_recovery_preserves_context_new_evidence_and_web_report(self):
        first = self.initial()
        self.now += 301
        self.completion = compare_then_complete
        payload = {**stages()[1], "session_id": first["session_id"], "requirements": {"goal": GOAL},
                   "interaction": {"type": "update", "message": "已改为正确网关，继续检查。"}}
        second = self.run_round(payload)
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertNotEqual(second["agentarts"]["platform_session_id"], first["agentarts"]["platform_session_id"])
        self.assertNotEqual(second["agentarts"]["session_id"], first["agentarts"]["session_id"])
        self.assertTrue(second["agentarts"]["session_recovered"])
        self.assertTrue(second["workflow"]["context_restored"])
        self.assertEqual(len(second["conversation"]), 2)
        self.assertEqual(second["conversation"][0], first["conversation"][0])
        self.assertEqual(second["investigation"]["experiment_goal"], GOAL)
        self.assertEqual(second["investigation"]["experiment_state"]["goal"], GOAL)
        self.assertEqual(second["investigation"]["experiment_state"]["turn_count"], 2)
        diff = second["interaction_checks"]["compare_materials"]
        self.assertTrue(diff["has_previous"])
        self.assertTrue(diff["changed"])
        self.assertIn("- gateway-list 10.20.0.254", str(diff))
        self.assertIn("+ gateway-list 10.20.0.1", str(diff))
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("session_id", self.calls[-1][1])
        cloud = self.services[second["agentarts"]["platform_session_id"]]
        saved = cloud.store.history(second["agentarts"]["session_id"])["attempts"][-1]["input"]
        self.assertEqual(saved["configs"], payload["configs"])
        self.assertEqual(saved["question"], payload["question"])
        self.now += 5
        third = self.run_round({**payload, "interaction": {"type": "ask", "message": "为什么要重新获取租约？"}})
        self.assertEqual(third["agentarts"]["platform_session_id"], second["agentarts"]["platform_session_id"])
        self.assertEqual(third["agentarts"]["started_at"], second["agentarts"]["started_at"])
        self.assertEqual(len(third["conversation"]), 3)
        history = self.store.history(first["session_id"])
        self.assertEqual(len(history["attempts"]), 3)
        report = generate_report(history)
        self.assertIn(GOAL, report)
        self.assertIn("已改为正确网关", report)

    def test_explicit_missing_session_recovers_once_without_repeating_diagnosis(self):
        first = self.initial()
        platform_id = first["agentarts"]["platform_session_id"]
        # A fresh container has neither attempts nor LangGraph checkpoints.
        self.services[platform_id] = MaterialService(self.folder / "empty.sqlite3", completion)
        self.now += 5
        second = self.run_round({**stages()[1], "session_id": first["session_id"]})
        self.assertTrue(second["agentarts"]["session_recovered"])
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[1][0], platform_id)
        self.assertNotEqual(self.calls[2][0], platform_id)
        self.assertEqual(len(second["conversation"]), 2)
        self.assertEqual(len(self.store.history(first["session_id"])["attempts"]), 2)

    def test_busy_session_rotates_at_maximum_age(self):
        first = self.initial()
        # Active recently, but the runtime's total lifetime is exhausted.
        self.now += 3601
        with self.store.connect() as db:
            row = db.execute("SELECT id, result FROM attempts").fetchone()
            result = json.loads(row[1])
            result["agentarts"]["last_activity_at"] = self.now - 5
            db.execute("UPDATE attempts SET result=? WHERE id=?", (json.dumps(result), row[0]))
        result = self.run_round({**stages()[0], "session_id": first["session_id"]})
        self.assertTrue(result["agentarts"]["session_recovered"])
        self.assertEqual(len(self.calls), 2)

    def test_legacy_web_history_recovers_without_sending_expired_platform_id(self):
        first = self.initial()
        with self.store.connect() as db:
            row = db.execute("SELECT id, result FROM attempts").fetchone()
            result = json.loads(row[1])
            for key in ("started_at", "last_activity_at"):
                result["agentarts"].pop(key)
            db.execute("UPDATE attempts SET result=? WHERE id=?", (json.dumps(result), row[0]))
        result = self.run_round({**stages()[0], "session_id": first["session_id"]})
        self.assertTrue(result["agentarts"]["session_recovered"])
        self.assertNotEqual(self.calls[-1][0], self.calls[0][0])

    def test_generic_errors_never_retry_or_append_web_attempts(self):
        first = self.initial()
        for error in (AgentArtsError("HTTP 500", http_status=500),
                      AgentArtsError("HTTP 401", http_status=401),
                      AgentArtsError("HTTP 400", http_status=400), ValueError("连接超时")):
            with self.subTest(error=str(error)):
                invoke = unittest.mock.Mock(side_effect=error)
                self.workflow.client_factory = lambda platform_id: type("Client", (), {"invoke": invoke})()
                with self.assertRaises(ValueError):
                    self.workflow.run({**stages()[0], "session_id": first["session_id"]})
                self.assertEqual(invoke.call_count, 1)
                self.assertEqual(len(self.store.history(first["session_id"])["attempts"]), 1)

    def test_old_runtime_image_cannot_silently_discard_restored_context(self):
        first = self.initial()
        self.now += 301
        legacy = {"session_id": "e" * 32, "status": "success", "result": first}
        invoke = unittest.mock.Mock(return_value=legacy)
        self.workflow.client_factory = lambda platform_id: type("Client", (), {"invoke": invoke})()
        with self.assertRaisesRegex(ValueError, "更新AgentArts镜像"):
            self.workflow.run({**stages()[0], "session_id": first["session_id"]})
        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(len(self.store.history(first["session_id"])["attempts"]), 1)

    def test_lost_checkpoint_uses_existing_attempt_without_creating_new_cloud_session(self):
        first = self.initial()
        service = self.services[first["agentarts"]["platform_session_id"]]
        service.workflow_database = self.folder / "new-checkpoints.sqlite3"
        self.completion = compare_then_complete
        second = self.run_round({**stages()[1], "session_id": first["session_id"],
                                 "interaction": {"type": "update", "message": "已改网关。"}})
        self.assertFalse(second["agentarts"]["session_recovered"])
        self.assertEqual(second["agentarts"]["session_id"], first["agentarts"]["session_id"])
        self.assertTrue(second["workflow"]["context_restored"])
        self.assertTrue(second["interaction_checks"]["compare_materials"]["has_previous"])
        self.assertEqual(len(second["conversation"]), 2)

    def test_recovered_retest_uses_actual_output_and_report_status(self):
        first = self.initial()
        self.now += 301

        def verify(messages):
            if messages[-1]["role"] != "tool":
                return call("check_submitted_pings", {})
            return call("submit_hypotheses", {"summary": "新原始输出核验通过", "hypotheses": [],
                        "evidence_requests": [], "outcome": "observations_passed", "verification_targets": ["10.30.0.10"]})

        self.completion = verify
        payload = {**stages()[1], "session_id": first["session_id"],
                   "interaction": {"type": "verify", "message": "PC1最新输出：\nPING 10.30.0.10 (10.30.0.10) 56 data bytes\n4 packets transmitted, 4 received, 0% packet loss"}}
        result = self.run_round(payload)
        self.assertEqual(result["status"], "verified_from_observations")
        self.assertTrue(result["interaction_checks"]["check_submitted_pings"]["pings"][0]["passed"])
        report = generate_report(self.store.history(first["session_id"]))
        self.assertIn("新原始输出核验通过", report)

    def test_protocol_requirements_are_rechecked_after_each_runtime_recovery(self):
        self.completion = scripted_completion(0)
        first = self.run_round(goal_payload(0))
        criteria = first["investigation"]["goal_assessment"]["criteria"]
        self.now += 301
        self.completion = scripted_completion(1)
        middle = {**goal_payload(1), "session_id": first["session_id"],
                  "interaction": {"type": "verify", "message": "Ping已通，核对实验目标。"}}
        second = self.run_round(middle)
        assessment = second["investigation"]["goal_assessment"]
        self.assertTrue(second["agentarts"]["session_recovered"])
        self.assertEqual(assessment["criteria"], criteria)
        self.assertEqual([row["status"] for row in assessment["checks"]], ["passed", "failed", "failed"])
        self.assertNotEqual(second["status"], "verified_from_observations")
        self.now += 301
        self.completion = scripted_completion(2)
        last = {**goal_payload(2), "session_id": first["session_id"],
                "interaction": {"type": "verify", "message": "已修正OSPF。"}}
        final = self.run_round(last)
        self.assertEqual(final["investigation"]["goal_assessment"]["criteria"], criteria)
        self.assertEqual(final["investigation"]["goal_assessment"]["status"], "passed")
        self.assertEqual(final["status"], "verified_from_observations")
        self.assertEqual(len(self.store.history(first["session_id"])["attempts"]), 3)

    def test_raw_ping_regression_reopens_verified_session_during_model_outage(self):
        self.completion = scripted_completion(0)
        first = self.run_round(goal_payload(0))
        self.completion = scripted_completion(2)
        repaired = {**goal_payload(2), "session_id": first["session_id"],
                    "interaction": {"type": "verify", "message": "核对修复后的运行输出。"}}
        verified = self.run_round(repaired)
        self.assertEqual(verified["status"], "verified_from_observations")

        self.completion = Mock(side_effect=ModelError("provider_unavailable"))
        for report in ("我刚在 R1 ping 10.3.3.3，发送5个，收到0个。",
                       "<R2>ping 10.3.3.3\n5 packets transmitted, 0 received"):
            with self.subTest(report=report):
                unrelated = self.run_round({**repaired, "interaction": {"type": "ask", "message": report}})
                self.assertEqual(unrelated["status"], "verified_from_observations")
        self.now += 301
        failed_output = "<R1>ping 10.3.3.3\n5 packets transmitted, 0 received"
        failed = self.run_round({**repaired, "interaction": {"type": "ask", "message": failed_output}})
        self.assertTrue(failed["agentarts"]["session_recovered"])
        self.assertTrue(failed["workflow"]["paused"])
        self.assertEqual(failed["status"], "needs_information")
        self.assertEqual(failed["llm"]["model_status"], "unavailable")
        self.assertNotIn("verification", failed["investigation"])
        check = failed["investigation"]["goal_assessment"]["checks"][0]
        self.assertEqual(check["status"], "failed")
        self.assertEqual(check["evidence"][-1]["quote"], failed_output.splitlines()[-1])
        self.assertEqual(failed["conversation"][-1]["user"], failed_output)
        report = generate_report(self.store.history(first["session_id"]))
        self.assertIn("当前结论：继续排查", report)
        self.assertIn("## 最终结论\n\n继续排查\n\nR1：" + check["detail"], report)
        self.assertIn(check["evidence"][-1]["quote"], report)

        self.now += 301
        followup = self.run_round({**repaired, "interaction": {"type": "ask", "message": "接下来查什么？"}})
        self.assertEqual(followup["status"], "needs_information")
        check = followup["investigation"]["goal_assessment"]["checks"][0]
        self.assertEqual(check["status"], "failed")
        self.assertTrue(check["evidence"][0]["source_id"].startswith("message:"))

        self.completion = scripted_completion(2)
        verified_again = self.run_round({**repaired, "interaction": {
            "type": "verify", "message": repaired["configs"]["R1-运行.log"]}})
        self.assertEqual(verified_again["status"], "verified_from_observations")

    def test_guided_ospf_followup_survives_tool_limit_retest_and_report(self):
        def guided_model(stage):
            diagnostic = scripted_completion(stage)

            def complete(messages):
                reply = diagnostic(messages)
                if reply["tool_calls"][0]["function"]["name"] != "submit_hypotheses":
                    return reply
                return call("submit_learning_step", learning_step(stage="completed" if stage == 2 else "observe"))

            return complete

        request = {**goal_payload(0), "learning": {"level": 1}}
        self.completion = guided_model(0)
        initial = self.run_round(request)
        session_id = initial["session_id"]
        criteria = initial["investigation"]["goal_assessment"]["criteria"]
        report = "R1 完整路由表里只有直连路由"
        self.now += 10
        self.completion = lambda _: call("submit_learning_step", learning_step(stage="completed"))
        followup = self.run_round({**request, "session_id": session_id,
                                  "interaction": {"type": "ask", "message": report}})
        self.assertEqual(followup["agentarts"]["platform_session_id"], initial["agentarts"]["platform_session_id"])
        self.assertEqual(followup["llm"]["model_status"], "step_limit")
        self.assertEqual(followup["llm"]["guidance_source"], "experiment_evidence")
        self.assertEqual(followup["investigation"]["goal_assessment"]["criteria"], criteria)
        evidence = followup["investigation"]["learning"]["evidence"]
        self.assertEqual(evidence[0]["source_id"], "message:current")
        self.assertEqual(evidence[0]["quote"], report)
        device_line = next(ref for ref in evidence if ref["device"] == "R1-运行.log")
        self.assertEqual(request["configs"][device_line["device"]].splitlines()[device_line["line"] - 1], device_line["quote"])
        self.assertEqual(len(followup["conversation"]), 2)

        extra_check = Mock(return_value=call("submit_learning_step", learning_step(stage="observe")))
        for stage, message in ((1, "静态路由让 Ping 恢复，请核对目标。"), (2, "已调整 OSPF，请核对新结果。")):
            self.now += 301
            self.completion = extra_check if stage == 2 else guided_model(stage)
            result = self.run_round({**goal_payload(stage), "learning": {"level": 1}, "session_id": session_id,
                                     "interaction": {"type": "verify", "message": message}})
            self.assertEqual(result["session_id"], session_id)
            self.assertTrue(result["agentarts"]["session_recovered"])
            self.assertEqual(result["investigation"]["goal_assessment"]["criteria"], criteria)
            checks = result["investigation"]["goal_assessment"]["checks"]
            self.assertEqual([item["status"] for item in checks], ["passed", "failed", "failed"] if stage == 1 else ["passed"] * 3)
            self.assertEqual(result["status"] == "verified_from_observations", stage == 2)
        extra_check.assert_not_called()
        self.assertEqual(result["investigation"]["learning"]["stage"], "completed")
        self.assertEqual(result["llm"]["model_status"], "not_requested")
        verification = result["interaction_checks"]["check_submitted_pings"]
        self.assertEqual(verification["targets"], ["10.3.3.3"])
        self.assertEqual([(row["sent"], row["received"]) for row in verification["pings"]], [(5, 5)])
        self.assertEqual(result["investigation"]["pending_requests"], [])

        reloaded = Store(self.store.path).history(session_id)
        self.assertEqual(len(reloaded["attempts"]), 4)
        self.assertEqual(len(reloaded["attempts"][-1]["result"]["conversation"]), 4)
        exported = generate_report(reloaded)
        self.assertIn(f"学生发言 · 本轮追问 第1行：{report}", exported)
        self.assertIn(f"R1-运行.log 第{device_line['line']}行：{device_line['quote']}", exported)
        self.assertIn("在 R3 执行 display ospf interface。", exported)
        self.assertIn("## 本次运行复测", exported)
        self.assertIn("| R1 · R1-运行.log | 10.3.3.3 | 5 | 5 | 通过 |", exported)

        current = {**goal_payload(2), "learning": {"level": 1}, "session_id": session_id}
        explanation = "最长前缀匹配先比较网段的前缀长度。"
        self.completion = lambda _: call("submit_learning_step", learning_step(stage="reflect", explanation=explanation))
        explained = self.run_round({**current, "interaction": {"type": "ask", "message": "为什么选择这条路由？"}})
        self.assertEqual(explained["status"], "verified_from_observations")
        self.assertEqual(explained["investigation"]["learning"]["explanation"], explanation)
        self.assertEqual(explained["investigation"]["verification"], result["investigation"]["verification"])

        failed = self.run_round({**current, "interaction": {
            "type": "ask", "message": "<R1>ping 10.3.3.3\n5 packets transmitted, 0 received"}})
        self.assertNotEqual(failed["status"], "verified_from_observations")
        checks = failed["investigation"]["goal_assessment"]["checks"]
        self.assertEqual(next(check["status"] for check in checks if check["kind"] == "reachability"), "failed")
        self.assertNotIn("verification", failed["investigation"])

        verified_again = self.run_round({**current, "interaction": {
            "type": "verify", "message": current["configs"]["R1-运行.log"]}})
        self.assertEqual(verified_again["status"], "verified_from_observations")

        revised = goal_payload(2)
        revised["configs"]["实验说明.txt"] += "\n要求：R2 也必须能访问 10.3.3.3。"
        self.completion = extra_check
        changed = self.run_round({**revised, "learning": {"level": 1}, "session_id": session_id,
                                  "interaction": {"type": "verify", "message": "已更新实验要求，请重新核对。"}})
        extra_check.assert_called_once()
        self.assertEqual(changed["investigation"]["learning"]["stage"], "observe")
        self.assertNotEqual(changed["status"], "verified_from_observations")

    def test_guided_ospf_uses_current_evidence_once_during_a_model_outage(self):
        request = {**goal_payload(0), "learning": {"level": 1}}
        self.completion = lambda _: call("submit_learning_step", learning_step(stage="observe"))
        first = self.run_round(request)
        answer = "R1 完整路由表里只有直连路由"
        followup = {**request, "session_id": first["session_id"],
                    "interaction": {"type": "ask", "message": answer}}

        self.completion = Mock(side_effect=ModelError("timeout"))
        result = self.run_round(followup)
        self.completion.assert_called_once()
        self.assertEqual(result["llm"]["status"], "ok")
        self.assertEqual(result["llm"]["model_status"], "unavailable")
        self.assertEqual(result["llm"]["error_code"], "timeout")
        self.assertEqual(result["llm"]["guidance_source"], "experiment_evidence")
        guidance = result["investigation"]["learning"]
        self.assertEqual(guidance["action"], "在 R3 执行 display ospf interface。")
        self.assertEqual(guidance["evidence"][0]["quote"], answer)
        self.assertTrue(any(ref["device"] == "R1-运行.log" and "0 packet" in ref["quote"]
                            for ref in guidance["evidence"]))

        revised = deepcopy(followup)
        revised["configs"]["R3.cfg"] = revised["configs"]["R3.cfg"].replace(
            "interface LoopBack0", "interface LoopBack0\n description Rechecked")
        new_rubric = deepcopy(followup)
        new_rubric["configs"]["实验说明.txt"] += "\n要求：R2 也必须能访问 10.3.3.3。"
        for name, submission, error in (
            ("old-ping", revised, "timeout"),
            ("rubric", new_rubric, "timeout"),
            ("unrelated", {**followup, "interaction": {"type": "ask", "message": "什么是 OSPF？"}}, "timeout"),
            ("credentials", followup, "authentication_failed"),
        ):
            with self.subTest(name=name):
                self.completion = Mock(side_effect=ModelError(error))
                with self.assertRaisesRegex(ValueError, "模型暂时未能完成"):
                    self.run_round(submission)
                self.completion.assert_called_once()
        self.assertEqual(len(self.store.history(first["session_id"])["attempts"]), 2)

    def test_guided_step_reviews_single_check_and_keeps_explicit_rubric(self):
        question = "按实验说明排查R1到10.3.3.3的访问，并核对OSPF要求。"
        request = {**goal_payload(0), "question": question, "learning": {"level": 1}}
        multiple = ("在R1上执行 display ip routing-table（或 display ip routing-table protocol ospf），"
                    "同时补一份R3的完整配置（display current-configuration）。")
        self.completion = Mock(side_effect=[
            call("submit_learning_step", learning_step(stage="observe", action=multiple)),
            call("submit_learning_step", learning_step(stage="observe", action="在 R1 执行 display ip routing-table。")),
        ])
        initial = self.run_round(request)
        self.assertEqual(self.completion.call_count, 2)
        self.assertEqual([entry["status"] for entry in initial["llm"]["tool_trace"]], ["rejected", "ok"])
        self.assertIn("只保留一条", initial["llm"]["tool_trace"][0]["result"]["error"])
        assessment = initial["investigation"]["goal_assessment"]
        self.assertEqual([goal["kind"] for goal in assessment["criteria"]],
                         ["reachability", "route_protocol", "config_absent"])
        requirement = request["configs"]["实验说明.txt"].splitlines()
        self.assertEqual([goal["instruction"]["quote"] for goal in assessment["criteria"]], requirement[:3])

        self.completion = Mock(return_value=call("submit_learning_step", learning_step(stage="completed")))
        session_id = initial["session_id"]
        text = "R1 完整路由表里只有直连路由"
        followup = self.run_round({**request, "session_id": session_id, "interaction": {"type": "ask", "message": text}})
        self.assertEqual(followup["llm"]["guidance_source"], "experiment_evidence")
        guidance = followup["investigation"]["learning"]
        self.assertIn("在 R3 执行 display ospf interface", guidance["action"])
        self.assertEqual(guidance["evidence"][0]["quote"], text)
        self.assertEqual(guidance["evidence"][0]["source_id"], "message:current")
        self.assertTrue(any(ref["device"] == "R1-运行.log" for ref in guidance["evidence"]))

        self.completion.reset_mock()
        verified = self.run_round({**goal_payload(2), "question": question, "learning": {"level": 1},
                                   "session_id": session_id, "interaction": {"type": "verify", "message": "已调整 OSPF，请核对新结果。"}})
        self.completion.assert_not_called()
        self.assertEqual(verified["investigation"]["goal_assessment"]["status"], "passed")
        self.assertEqual(verified["status"], "verified_from_observations")

    def test_edited_rubric_stays_pending_until_current_goals_are_checked(self):
        self.completion = lambda _: call("submit_learning_step", learning_step(stage="observe"))
        initial = self.run_round({**goal_payload(0), "learning": {"level": 1}})
        original = {**goal_payload(2), "learning": {"level": 1}, "session_id": initial["session_id"],
                    "interaction": {"type": "verify", "message": "请核对修复结果。"}}
        verified = self.run_round(original)
        self.assertEqual(verified["status"], "verified_from_observations")

        revised = {**original, "configs": dict(original["configs"]),
                   "interaction": {"type": "verify", "message": "实验说明更新了，请重新核对。"}}
        added = "要求：R2 也必须能访问 10.3.3.3。"
        revised["configs"]["实验说明.txt"] += "\n" + added

        def tries_old_completion(messages):
            if not any(message["role"] == "tool" for message in messages):
                return call("submit_learning_step", learning_step(stage="completed"))
            return call("submit_learning_step", learning_step(stage="observe"))

        self.completion = tries_old_completion
        for round_number in range(2):
            with self.subTest(round=round_number):
                self.now += 301
                pending = self.run_round(revised)
                self.assertTrue(pending["agentarts"]["session_recovered"])
                self.assertNotEqual(pending["status"], "verified_from_observations")
                self.assertNotIn("verification", pending["investigation"])
                assessment = pending["investigation"]["goal_assessment"]
                self.assertTrue(assessment["review_required"])
                self.assertEqual(assessment["checks"], [])
                self.assertEqual([entry["status"] for entry in pending["llm"]["tool_trace"]], ["rejected", "ok"])
        history = self.store.history(initial["session_id"])
        self.assertEqual(history["attempts"][1]["result"]["status"], "verified_from_observations")
        report = generate_report(history)
        self.assertIn("当前结论：实验要求已变更，待重新核对", report)
        self.assertIn("| 2 | 3/3 | 0 | 0 |", report)
        self.assertIn("| 4 | 实验要求已变更，待重新核对 | — | — |", report)

        revised["configs"]["R2-运行.log"] = "<R2>ping 10.3.3.3\n5 packets transmitted, 5 received"
        goals = [*ospf_goals(), {
            "id": "r2-reachability", "title": added, "kind": "reachability", "device": "R2", "target": "10.3.3.3",
            "expected": "", "instruction": {"source_id": "config:1", "line": 6, "quote": added},
        }]

        def reads_current_rubric(messages):
            count = sum(message["role"] == "tool" for message in messages)
            if count == 0:
                initial_message = next(message["content"] for message in messages if message["role"] == "user")
                manifest = json.loads(initial_message)["materials"]
                source_id = next(source["source_id"] for source in manifest if source["device"] == "实验说明.txt")
                for goal in goals:
                    goal["instruction"]["source_id"] = source_id
                return call("read_source", {"source_id": source_id, "start_line": 1, "end_line": 6})
            if count == 1:
                return call("check_experiment_goals", {"goals": goals})
            return call("submit_learning_step", learning_step(stage="completed"))

        self.completion = reads_current_rubric
        complete = self.run_round(revised)
        self.assertEqual(complete["session_id"], initial["session_id"])
        self.assertEqual(complete["status"], "verified_from_observations")
        self.assertEqual([item["status"] for item in complete["investigation"]["goal_assessment"]["checks"]], ["passed"] * 4)
        self.assertEqual(complete["investigation"]["goal_assessment"]["criteria"][-1]["instruction"]["quote"], added)
        report = generate_report(self.store.history(initial["session_id"]))
        self.assertIn("当前结论：提交的测试输出核验通过", report)
        self.assertIn("| 5 | 4/4 | 0 | 0 |", report)
        self.assertIn("实验说明.txt 第6行：" + added, report)
        self.assertIn("R2-运行.log 第2行：5 packets transmitted, 5 received", report)

    def test_reordering_materials_keeps_goals_but_supplemental_instructions_reopen_them(self):
        self.completion = Mock(return_value=call("submit_learning_step", learning_step(stage="observe")))
        initial = self.run_round({**goal_payload(0), "learning": {"level": 1}})
        repaired = {**goal_payload(2), "learning": {"level": 1}, "session_id": initial["session_id"],
                    "interaction": {"type": "verify", "message": "请核对修复结果。"}}
        verified = self.run_round(repaired)
        self.assertEqual(verified["status"], "verified_from_observations")
        self.completion.reset_mock()
        reordered = {**repaired, "configs": dict(reversed(list(repaired["configs"].items())))}
        unchanged = self.run_round(reordered)
        self.completion.assert_not_called()
        self.assertEqual(unchanged["status"], "verified_from_observations")
        checks = unchanged["investigation"]["goal_assessment"]["checks"]
        material = next(source for source in unchanged["source_manifest"] if source["device"] == "实验说明.txt")
        self.assertTrue(all(check["instruction"]["source_id"] == material["source_id"] for check in checks))

        supplemental = {**repaired, "configs": {**repaired["configs"], "补充实验要求.txt": "R2 也必须能访问 10.3.3.3。"}}
        pending = self.run_round(supplemental)
        self.completion.assert_called_once()
        self.assertTrue(pending["investigation"]["goal_assessment"]["review_required"])
        self.assertEqual(pending["status"], "needs_information")
        self.assertNotIn("verification", pending["investigation"])

    def test_unknown_or_mismatched_requirement_prevents_partial_rubric(self):
        for question, addition in (
            ("按说明完成OSPF实验", "\n要求：维护窗口内不得中断语音业务。"),
            ("按实验说明排查R1到10.4.4.4的访问，并核对OSPF要求。", ""),
        ):
            with self.subTest(question=question, addition=addition):
                request = {**goal_payload(0), "question": question, "learning": {"level": 1}}
                request["configs"]["实验说明.txt"] += addition
                self.completion = Mock(return_value=call("submit_learning_step", learning_step(stage="observe")))
                result = self.run_round(request)
                self.assertFalse(result["investigation"].get("goal_assessment"))
                self.assertEqual(result["llm"]["status"], "ok")

    def test_user_reported_completion_survives_recovery_and_conceptual_question(self):
        first = self.initial()
        self.completion = reported
        resolved = self.run_round({**stages()[0], "session_id": first["session_id"],
                                   "interaction": {"type": "ask", "message": FEEDBACK}})
        self.assertEqual(resolved["status"], "resolved_by_user_report")
        self.now += 301
        def explain(messages):
            if messages[-1]["role"] != "tool":
                return call("read_source", {"source_id": "config:1", "start_line": 1, "end_line": 10})
            return call("submit_hypotheses", {
                "summary": "租约保留旧网关，重新获取后更新。", "hypotheses": [], "evidence_requests": []})
        self.completion = explain
        continued = self.run_round({**stages()[0], "session_id": first["session_id"],
                                    "interaction": {"type": "ask", "message": "为什么需要重新获取租约？"}})
        self.assertEqual(continued["status"], "resolved_by_user_report")
        self.assertEqual(continued["investigation"]["verification"], resolved["investigation"]["verification"])
        self.assertEqual(len(continued["conversation"]), 3)

    def test_invalid_resume_context_rejected_without_saving(self):
        service = MaterialService(self.folder / "invalid.sqlite3", completion)
        for snapshot in (None, [], {}, {"input": stages()[0], "result": {"investigation": []}},
                         {"input": stages()[0], "result": {"investigation": {}, "conversation": ["bad"]}}):
            with self.subTest(snapshot=snapshot), self.assertRaises(ValueError):
                service.invoke({"resume_from": snapshot})
        self.assertEqual(service.store.sessions(), [])

    def test_malformed_nested_context_rejected_before_graph_or_model_runs(self):
        service = MaterialService(self.folder / "malformed.sqlite3", completion)
        for analysis in ({"hypotheses": ["bad"]}, {"pending_requests": [None]},
                         {"outcome": {}}, {"outcome": "observations_passed"},
                         {"goal_assessment": {"criteria": [None]}}):
            with self.subTest(analysis=analysis), self.assertRaises(ValueError):
                service.invoke({"resume_from": {"input": stages()[0], "result": {"investigation": analysis}}})
        self.assertEqual(service.store.sessions(), [])


@unittest.skipUnless(importlib.util.find_spec("agentarts"), "需要AgentArts SDK独立环境")
class RecoverySdkTests(unittest.TestCase):
    def test_recovery_through_official_sdk_in_fresh_container(self):
        from starlette.testclient import TestClient
        from labagent.agentarts_runtime import create_app
        folder = ROOT / "runtime/tests"
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as temp, patch.dict(os.environ, ENV):
            original = create_app(Path(temp) / "original.sqlite3", completion)
            with TestClient(original) as client:
                response = client.post("/invocations", json={"materials": stages()[0]["configs"]},
                                       headers={"x-hw-agentarts-session-id": "old-platform"})
                self.assertEqual(response.status_code, 200)
                first = response.json()
            snapshot = original.material_service.store.history(first["session_id"])["attempts"][-1]
            fresh = create_app(Path(temp) / "fresh.sqlite3", compare_then_complete)
            with TestClient(fresh) as client:
                missing = client.post("/invocations", json={"session_id": first["session_id"], "message": "继续"})
                self.assertEqual(missing.status_code, 400)
                self.assertEqual(missing.json()["code"], "session_not_found")
                response = client.post("/invocations", json={"resume_from": snapshot,
                    "materials": stages()[1]["configs"], "message": "网关已修复", "action": "update"},
                    headers={"x-hw-agentarts-session-id": "fresh-platform"})
                self.assertEqual(response.status_code, 200, response.text)
                second = response.json()
                self.assertTrue(second["session_recovered"])
                self.assertEqual(response.headers["x-hw-agentarts-session-id"], "fresh-platform")
                self.assertNotEqual(second["session_id"], first["session_id"])
                self.assertEqual(len(second["result"]["conversation"]), 2)
                self.assertTrue(second["result"]["interaction_checks"]["compare_materials"]["changed"])
                again = client.post("/invocations", json={"message": "继续解释"},
                                    headers={"x-hw-agentarts-session-id": "fresh-platform"})
                self.assertEqual(again.status_code, 200, again.text)
                self.assertEqual(again.json()["session_id"], second["session_id"])


if __name__ == "__main__":
    unittest.main()
