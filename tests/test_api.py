import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from labagent.server import create_server
from labagent.store import Store
from test_engine import ROOT, case


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.client = build_opener(HTTPCookieProcessor())

    @classmethod
    def setUpClass(cls):
        folder = ROOT / "runtime" / "tests"
        folder.mkdir(parents=True, exist_ok=True)
        cls.temp = tempfile.TemporaryDirectory(dir=folder)
        cls.server = create_server(0, Path(cls.temp.name) / "test.sqlite3")
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(5)
        assert Path(cls.temp.name).resolve().is_relative_to((ROOT / "runtime" / "tests").resolve())
        cls.temp.cleanup()

    def request(self, path, payload=None, headers=None):
        options = {"headers": headers or {}}
        if payload is not None:
            options.update(data=json.dumps(payload).encode(), method="POST")
            options["headers"].setdefault("Content-Type", "application/json")
        with self.client.open(Request(self.base + path, **options), timeout=5) as response:
            return response.status, json.loads(response.read())

    def test_health_and_cases(self):
        self.assertEqual(self.request("/api/health")[1]["app"], "LabAgent")
        cases = self.request("/api/cases")[1]
        self.assertTrue({"team_lab_01", "team_lab_02", "team_lab_03", "team_lab_04", "team_lab_05"} <= {row["id"] for row in cases})
        self.assertNotIn("expected", self.request("/api/cases/01_area_mismatch")[1])

    def test_team_cases_load_diagnose_and_continue_with_repaired_input(self):
        for number in range(1, 6):
            name = f"lab_{number:02}"
            with self.subTest(case=name):
                payload = self.request("/api/cases/team_" + name)[1]
                original = json.loads((ROOT / "data/team_cases" / name / "input.json").read_text(encoding="utf-8"))
                expected = json.loads((ROOT / "data/team_cases" / name / "expected.json").read_text(encoding="utf-8"))
                self.assertEqual(payload["configs"], original["configs"])
                self.assertNotIn("expected", payload)
                self.assertNotIn("repair", payload)
                self.assertEqual(payload["knowledge_scope"], "b-ospf")
                self.assertFalse(payload["use_llm"])
                result = self.request("/api/diagnose", payload)[1]
                self.assertEqual(result["status"], expected["status"])
                self.assertEqual(sorted(row["code"] for row in result["findings"]), sorted(row["code"] for row in expected["findings"]))
                repaired = json.loads((ROOT / "data/team_cases" / name / "repaired.json").read_text(encoding="utf-8"))
                second = self.request("/api/diagnose", {**payload, **repaired, "session_id": result["session_id"]})[1]
                self.assertEqual(second["status"], "awaiting_verification")
                self.assertEqual(second["findings"], [])
                self.assertEqual(second["knowledge_scope"], "b-ospf")
                history = self.request("/api/sessions/" + result["session_id"])[1]
                self.assertEqual(len(history["attempts"]), 2)

    def test_open_mode_accepts_non_ospf_material_without_topology(self):
        payload = {"diagnostic_mode": "open_network", "question": "终端DHCP地址正常但外网不通，缺少哪些证据？", "configs": {"PC1": "Default Gateway: 10.0.0.1"}, "use_llm": False}
        result = self.request("/api/diagnose", payload)[1]
        self.assertEqual(result["mode"], "open_network")
        self.assertEqual(result["status"], "needs_information")
        self.assertEqual(result["llm"]["status"], "not_configured")
        self.assertEqual(result["findings"], [])
        report = self.request("/api/sessions/" + result["session_id"] + "/report")[1]["markdown"]
        self.assertIn("排查方向与原文依据", report)

    def test_demo_provides_current_materials_for_each_stage(self):
        from labagent.connectivity import parse_ping_records
        demo = self.request("/api/demos/network_access")[1]
        self.assertEqual(demo["source"], "合成演示材料")
        first, second = demo["stages"]
        self.assertEqual(set(first["materials"]), set(second["materials"]))
        initial = next(iter(first["materials"].values()))
        repaired = next(iter(second["materials"].values()))
        self.assertIn("gateway-list 10.20.0.254", initial)
        self.assertIn("gateway-list 10.20.0.1", repaired)
        self.assertNotIn("10.20.0.254", repaired)
        self.assertTrue(any(not row["passed"] for row in parse_ping_records(initial.splitlines())))
        records = parse_ping_records(repaired.splitlines())
        self.assertTrue(records)
        self.assertTrue(all(row["passed"] for row in records))
        self.assertTrue(any(row["target"] == "10.30.0.10" for row in records))

    def test_goals_demo_provides_three_stages_without_diagnosis_answers(self):
        demo = self.request("/api/demos/ospf_goals")[1]
        self.assertEqual(len(demo["stages"]), 3)
        self.assertIn("Static", demo["stages"][1]["materials"]["R1-运行.log"])
        self.assertIn("OSPF", demo["stages"][2]["materials"]["R1-运行.log"])
        for stage in demo["stages"]:
            self.assertNotIn("expected_result", stage)
            self.assertNotIn("hypotheses", stage)

    def test_operation_history_preview_and_demo_video_ranges(self):
        demo = self.request("/api/demos/operation_history")[1]
        history = self.request("/api/operations/inspect", {"materials": demo["materials"]})[1]
        self.assertEqual(history["error_count"], 1)
        event = next(item for item in history["events"] if item["id"] == history["first_issue_id"])
        self.assertEqual(event["seconds"], 3)
        url = self.base + "/api/demos/operation_history/video"
        with self.client.open(Request(url, headers={"Range": "bytes=0-15"}), timeout=5) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(len(response.read()), 16)
            self.assertTrue(response.headers["Content-Range"].startswith("bytes 0-15/"))
        with self.assertRaises(HTTPError) as denied:
            self.client.open(Request(url, headers={"Range": "bytes=999999999-"}), timeout=5)
        self.assertEqual(denied.exception.code, 416)

    def test_actual_repair_demo_is_recomputed_and_saved_with_the_session(self):
        demo=self.request("/api/demos/repair_comparison")[1]
        compared=self.request("/api/repair-labs/inspect",{"materials":demo["materials"]})[1]["comparisons"][0]
        self.assertEqual([row["passed_count"] for row in compared["phases"]],[1,1,3])
        self.assertEqual(compared["recommended"],"ospf")
        saved=self.request("/api/diagnose",{"diagnostic_mode":"open_network","configs":demo["materials"],"question":"比较修复结果","use_llm":False})[1]
        restored=self.request("/api/sessions/"+saved["session_id"])[1]
        self.assertEqual(restored["attempts"][-1]["result"]["repair_comparisons"][0]["run_id"],compared["run_id"])
        report=self.request("/api/sessions/"+saved["session_id"]+"/report")[1]
        self.assertIn("候选修复的运行对照",report["markdown"])

    def test_measured_area_demo_rechecks_bidirectional_observations_and_restores_session(self):
        demo = self.request("/api/demos/ospf_area_measured")[1]
        materials = demo["materials"]
        compared = self.request("/api/repair-labs/inspect", {"materials": materials})[1]["comparisons"][0]
        fault, repaired = compared["phases"]
        self.assertEqual([fault["passed_count"], repaired["passed_count"]], [1, 7])
        self.assertEqual(compared["recommended"], "area0")
        self.assertEqual([check["id"] for check in fault["checks"] if check["passed"]], ["ping_R1"])
        self.assertIn("1发0收", fault["checks"][0]["detail"])
        self.assertIn("5发5收", repaired["checks"][1]["detail"])
        self.assertEqual([change["device"] for change in repaired["changes"]], ["R2"])
        self.assertIn("+ ip ospf area 0.0.0.0", repaired["changes"][0]["diff"])
        result = self.request("/api/diagnose", {"diagnostic_mode": "open_network", "configs": materials,
                                                "question": "根据记录比较 OSPF 故障与恢复", "use_llm": False})[1]
        session = "/api/sessions/" + result["session_id"]
        saved = self.request(session)[1]["attempts"][-1]
        self.assertEqual(saved["result"]["repair_comparisons"][0]["run_id"], compared["run_id"])
        self.assertIn("FRRouting", self.request(session + "/report")[1]["markdown"])

    def test_measured_shutdown_demo_rechecks_interface_and_connectivity(self):
        demo = self.request("/api/demos/ospf_shutdown_measured")[1]
        comparison = self.request("/api/repair-labs/inspect", {"materials": demo["materials"]})[1]["comparisons"][0]
        fault, repaired = comparison["phases"]
        self.assertEqual((fault["passed_count"], repaired["passed_count"], repaired["total"]), (0, 8, 8))
        self.assertEqual(comparison["recommended"], "restore")
        before, after = (next(check for check in phase["checks"] if check["kind"] == "interface_admin_up")
                         for phase in (fault, repaired))
        self.assertFalse(before["passed"])
        self.assertIn("state DOWN", before["evidence"])
        self.assertTrue(after["passed"])
        self.assertIn("state UP", after["evidence"])
        self.assertEqual(repaired["commands"], {"R2": ["ip link set dev transit up"]})

    def test_backup_route_demo_keeps_ping_success_separate_from_ospf_goals(self):
        demo = self.request("/api/demos/ospf_backup_measured")[1]
        materials = demo["materials"]
        comparison = self.request("/api/repair-labs/inspect", {"materials": materials})[1]["comparisons"][0]
        fault, repaired = comparison["phases"]
        self.assertEqual((fault["passed_count"], repaired["passed_count"], repaired["total"]), (3, 7, 7))
        checks = {check["id"]: check for check in fault["checks"]}
        self.assertTrue(checks["PC1-ping"]["passed"])
        self.assertTrue(checks["PC2-ping"]["passed"])
        self.assertFalse(checks["route_R1"]["passed"])
        self.assertIn("static", checks["route_R1"]["detail"])
        result = self.request("/api/diagnose", {"diagnostic_mode": "open_network", "configs": materials,
            "question": "为什么Ping通过但OSPF实验尚未完成？", "use_llm": False})[1]
        saved = self.request("/api/sessions/" + result["session_id"])[1]
        self.assertEqual(saved["attempts"][-1]["result"]["repair_comparisons"][0], comparison)
        report = self.request("/api/sessions/" + result["session_id"] + "/report")[1]["markdown"]
        self.assertIn("3/7", report)
        self.assertIn("7/7", report)

    def test_recording_upload_and_status_use_the_same_saved_video(self):
        from labagent.recordings import Recordings
        with patch("labagent.recordings.available", return_value=True), patch.object(Recordings, "_process"):
            with self.client.open(Request(self.base + "/api/recordings", data=b"test-video", headers={"Content-Type": "video/mp4", "X-Recording-Name": "test.mp4"}), timeout=5) as response:
                self.assertEqual(response.status, 202)
                job = json.load(response)
            status = self.request("/api/recordings/" + job["id"])[1]
            self.assertEqual(status["status"], "queued")
            with self.client.open(Request(self.base + status["video_url"], headers={"Range": "bytes=-5"}), timeout=5) as response:
                self.assertEqual(response.read(), b"video")

    def test_session_modes_cannot_be_mixed(self):
        first = self.request("/api/diagnose", case())[1]
        payload = {"session_id": first["session_id"], "diagnostic_mode": "open_network", "question": "网络排查", "configs": {"PC1": "test"}, "use_llm": False}
        with self.assertRaises(HTTPError) as caught:
            self.request("/api/diagnose", payload)
        self.assertEqual(caught.exception.code, 400)

    def test_screenshot_upload_status_and_preview_share_the_same_media_id(self):
        from labagent.recordings import Recordings, write_status
        with patch("labagent.recordings.available", return_value=True), patch.object(Recordings, "_process"):
            with self.client.open(Request(self.base + "/api/recordings", data=b"image-bytes", headers={"Content-Type":"image/png", "X-Recording-Name":"error.png"}), timeout=5) as response:
                job = json.load(response)
            self.assertEqual(job["kind"], "image")
            folder = self.server.recordings.folder(job["id"])
            (folder / "preview.jpg").write_bytes(b"normalized-preview")
            (folder / "transcript.log").write_text("Error: failed\n", encoding="utf-8")
            write_status(folder, {**job, "status":"ready", "regions":[{"line":1,"text":"Error: failed","box":[1,2,30,15]}]})
            status = self.request("/api/recordings/" + job["id"])[1]
            self.assertEqual(status["regions"][0]["line"], 1)
            self.assertEqual(status["transcript"], "Error: failed\n")
            with self.client.open(self.base + job["image_url"], timeout=5) as response:
                self.assertEqual(response.headers["Content-Type"], "image/jpeg")
                self.assertEqual(response.read(), b"normalized-preview")
            with self.assertRaises(HTTPError) as error:
                self.client.open(self.base + "/api/recordings/" + job["id"] + "/video", timeout=5)
            self.assertEqual(error.exception.code, 404)

    def test_session_repair_cycle_and_learning_record(self):
        result = self.request("/api/diagnose", case("01_area_mismatch"))[1]
        self.assertEqual(result["status"], "fault_found")
        fixed = case("03_verified_demo")
        fixed["session_id"] = result["session_id"]
        second = self.request("/api/diagnose", fixed)[1]
        self.assertEqual(second["status"], "verified_from_observations")
        self.assertEqual(second["learning_record"]["config_revisions"], 1)
        history = self.request("/api/sessions/" + result["session_id"])[1]
        self.assertEqual(len(history["attempts"]), 2)

    def test_fingerprint_endpoint(self):
        self.assertEqual(len(self.request("/api/fingerprint", case())[1]["config_fingerprint"]), 64)

    def test_knowledge_import_search_and_scope_api(self):
        with patch("labagent.knowledge.NOTES_DIR", Path(self.temp.name) / "notes"):
            input = {"title": "API 测试资料", "content": "青岚课程要求记录回程路由。", "scope": "api-course"}
            first = self.request("/api/knowledge/import", input)[1]
            self.assertTrue(first["created"])
            self.assertFalse(self.request("/api/knowledge/import", input)[1]["created"])
            self.assertIn("api-course", self.request("/api/knowledge/scopes")[1]["scopes"])
            results = self.request("/api/knowledge/search", {"query": "青岚课程", "scope": "api-course"})[1]["results"]
            self.assertEqual(results[0]["id"], first["document"]["id"])
            listing = self.request("/api/knowledge/documents?scope=api-course")[1]
            self.assertIn(first["document"]["id"], {doc["id"] for doc in listing["documents"]})

    def test_invalid_knowledge_scope_returns_400(self):
        with self.assertRaises(HTTPError) as context:
            self.request("/api/knowledge/search", {"query": "x", "scope": "../outside"})
        self.assertEqual(context.exception.code, 400)

    def test_scenario_report_and_project_export(self):
        bundle = self.request("/api/scenarios/three_routers")[1]
        payload = bundle["stages"][0]
        result = self.request("/api/diagnose", payload)[1]
        report = self.request("/api/sessions/" + result["session_id"] + "/report")[1]
        self.assertIn("预置演示案例", report["markdown"])
        exported = self.request("/api/export", {"session_id": result["session_id"]})[1]
        self.assertTrue(Path(exported["report_path"]).resolve().is_relative_to(self.server.workspace.store.path.parent / "exports"))
        self.assertTrue(Path(exported["report_path"]).is_file())

    def test_unknown_session_rejected(self):
        payload = case(); payload["session_id"] = "f" * 32
        with self.assertRaises(HTTPError) as context:
            self.request("/api/diagnose", payload)
        self.assertEqual(context.exception.code, 404)

    def test_missing_saved_session_has_a_specific_error(self):
        with self.assertRaises(HTTPError) as context:
            self.request("/api/sessions/" + "f" * 32)
        self.assertEqual(context.exception.code, 404)
        error = json.loads(context.exception.read())
        self.assertEqual(error["code"], "session_not_found")
        self.assertIn("新的排查", error["error"])

    def test_stream_reports_actual_graph_progress_and_saves_final_result(self):
        import os
        from test_investigation import ENV, stages, completion
        payload = stages()[0]
        with patch.dict(os.environ, ENV), patch("labagent.investigation.chat_completion", side_effect=lambda messages, **kwargs: completion(messages)):
            request = Request(self.base + "/api/diagnose/stream", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"})
            with self.client.open(request, timeout=5) as response:
                self.assertIn("application/x-ndjson", response.headers["Content-Type"])
                events = [json.loads(line) for line in response if line.strip()]
        self.assertEqual(events[0]["stage"], "received")
        self.assertTrue(any(event.get("stage") == "tool" and "SW1" in event["message"] for event in events))
        self.assertTrue(any(event.get("stage") == "saving" for event in events))
        self.assertEqual(events[-1]["type"], "result")
        result = events[-1]["result"]
        self.assertEqual(result["llm"]["status"], "ok")
        self.assertEqual(len(self.request("/api/sessions/" + result["session_id"])[1]["attempts"]), 1)

    def test_cross_origin_write_rejected(self):
        with self.assertRaises(HTTPError) as context:
            self.request("/api/diagnose", case(), {"Origin": "https://untrusted.invalid"})
        self.assertEqual(context.exception.code, 403)

    def test_bad_request_returns_400_not_500(self):
        with self.assertRaises(HTTPError) as context:
            self.request("/api/diagnose", {"configs": None})
        self.assertEqual(context.exception.code, 400)

    def test_static_page_and_no_path_traversal(self):
        with self.client.open(self.base + "/") as response:
            self.assertIn("LabAgent", response.read().decode())
            self.assertIn("frame-ancestors", response.headers["Content-Security-Policy"])
        with self.assertRaises(HTTPError):
            self.request("/api/cases/../../.env")

    def test_history_repeated_hint_request_is_not_a_revision(self):
        payload = case("01_area_mismatch")
        first = self.request("/api/diagnose", payload)[1]
        payload["session_id"] = first["session_id"]; payload["hint_level"] = 3
        result = self.request("/api/diagnose", payload)[1]
        self.assertEqual(result["learning_record"]["config_revisions"], 0)
        self.assertEqual(result["learning_record"]["max_hint_level"], 3)


if __name__ == "__main__":
    unittest.main()
