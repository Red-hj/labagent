import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from labagent.investigation import source_bundle, validate_open, execute_tool
from labagent.operation_history import inspect_history
from labagent.recordings import Recordings, MAX_IMAGE_BYTES
from scripts.extract_recording import create_ocr, image_regions, extract_image

ROOT = Path(__file__).resolve().parents[1]


class ScreenshotTests(unittest.TestCase):
    def test_ocr_disables_platform_telemetry_before_creating_sessions(self):
        events = []
        runtime = SimpleNamespace(disable_telemetry_events=lambda: events.append("disable"))
        def constructor(**kwargs):
            events.append("create")
            self.assertEqual(kwargs["params"]["Global.model_root_dir"], str(ROOT / "runtime/ocr-models"))
            return "ocr"
        with patch.dict("sys.modules", {"onnxruntime": runtime, "rapidocr": SimpleNamespace(RapidOCR=constructor)}):
            self.assertEqual(create_ocr(), "ocr")
        self.assertEqual(events, ["disable", "create"])

    def test_new_retest_screenshot_replaces_the_same_devices_old_failure(self):
        old = "<R1>ping 10.0.0.2\n5 packets transmitted, 0 received\n<R1>"
        new = "<R1>ping 10.0.0.2\n5 packets transmitted, 5 received\n<R1>"
        payload = {"configs":{"初次-a11111-截图识别.log":old,"复测-b22222-截图识别.log":new},"question":"复测完成"}
        sources = source_bundle(payload)[0]
        result, _ = execute_tool("check_submitted_pings", {}, payload, sources, set())
        self.assertEqual([row["passed"] for row in result["pings"]], [True])
        self.assertEqual(result["pings"][0]["test_device"], "R1")
        self.assertEqual(len(result["superseded_pings"]), 1)
        self.assertEqual(result["pings"][0]["source_id"], "config:2")

    def test_retest_keeps_other_devices_failures_and_original_line_locations(self):
        payload = {"configs":{"R2.log":"<R2>ping 10.0.0.2\n5 packets transmitted, 0 received", "截图-c33333-截图识别.log":"[00:01] <R1>ping 10.0.0.2\n[00:02] 5 packets transmitted, 5 received"},"question":"检查结果"}
        sources = source_bundle(payload)[0]
        result, _ = execute_tool("check_submitted_pings", {}, payload, sources, set())
        self.assertEqual([row["passed"] for row in result["pings"]], [False, True])
        for row in result["pings"]:
            for cite in row["evidence"]:
                self.assertEqual(sources[cite["source_id"]]["lines"][cite["line"]-1], cite["quote"])

    def test_later_ping_in_a_prompt_delimited_log_is_the_current_test(self):
        text="<R1>ping 10.0.0.2\n5 packets transmitted, 0 received\n<R1>ping 10.0.0.2\n5 packets transmitted, 5 received"
        payload={"configs":{"操作.log":text},"question":"检查复测"}
        result,_=execute_tool("check_submitted_pings",{},payload,source_bundle(payload)[0],set())
        self.assertEqual([row["passed"] for row in result["pings"]], [True])

    def test_unidentified_screenshots_keep_separate_device_origins(self):
        payload={"configs":{"粘贴截图-a11111-截图识别.log":"Ping 10.0.0.2\n5 packets transmitted, 0 received", "粘贴截图-b22222-截图识别.log":"Ping 10.0.0.2\n5 packets transmitted, 5 received"},"question":"检查复测"}
        result,_=execute_tool("check_submitted_pings",{},payload,source_bundle(payload)[0],set())
        self.assertEqual([row["passed"] for row in result["pings"]], [False,True])
        self.assertEqual(result["superseded_pings"], [])

    def test_columns_form_one_citable_line_with_union_coordinates(self):
        result = SimpleNamespace(txts=["4 packets transmitted,", "4 received", "<R1>ping 10.0.0.2", "noise"],
            boxes=[[[10,50],[190,50],[190,70],[10,70]], [[200,51],[290,51],[290,71],[200,71]],
                   [[10,10],[260,10],[260,30],[10,30]], [[0,90],[10,90],[10,100],[0,100]]], scores=[.98,.95,.99,.3])
        rows = image_regions(result)
        self.assertEqual([row["line"] for row in rows], [1,2])
        self.assertEqual(rows[1]["text"], "4 packets transmitted, 4 received")
        self.assertEqual(rows[1]["box"], [10,50,290,71])

    def test_image_jobs_keep_the_original_and_survive_service_reopening(self):
        root = ROOT / "runtime/tests"; root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as temp, patch("labagent.recordings.available", return_value=True), patch.object(Recordings, "_process"):
            service = Recordings(temp)
            job = service.upload(io.BytesIO(b"png-bytes"), 9, "报错.PNG")
            restored = Recordings(temp).status(job["id"])
            self.assertEqual(restored["kind"], "image")
            self.assertIn("/image", restored["image_url"])
            self.assertEqual((service.folder(job["id"]) / "image.png").read_bytes(), b"png-bytes")
            with self.assertRaisesRegex(ValueError, "20MB"):
                service.upload(io.BytesIO(), MAX_IMAGE_BYTES+1, "large.png")

    def test_topology_image_remains_available_without_ocr_text(self):
        from PIL import Image

        root = ROOT / "runtime/tests"; root.mkdir(parents=True, exist_ok=True)
        empty = SimpleNamespace(txts=[], boxes=[], scores=[])
        with tempfile.TemporaryDirectory(dir=root) as temp, patch("scripts.extract_recording.create_ocr", return_value=lambda *args, **kwargs: empty):
            folder = Path(temp)
            Image.new("RGB", (16, 16), "white").save(folder / "image.png")
            (folder / "status.json").write_text(json.dumps({"id":"a"*32,"name":"topology.png","suffix":".png","kind":"image"}), encoding="utf-8")
            extract_image(folder)
            status = json.loads((folder / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "ready")
            self.assertEqual(status["regions"], [])
            self.assertTrue((folder / "preview.jpg").is_file())
            self.assertTrue((folder / "transcript.log").read_text(encoding="utf-8"))

    def test_invalid_image_returns_a_reupload_message(self):
        root = ROOT / "runtime/tests"; root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as temp:
            folder = Path(temp)
            (folder / "image.png").write_bytes(b"not a picture")
            (folder / "status.json").write_text(json.dumps({"id":"a"*32,"name":"bad.png","suffix":".png","kind":"image"}), encoding="utf-8")
            with self.assertRaises(Exception):
                extract_image(folder)
            status = json.loads((folder / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "error")
            self.assertIn("重新导出", status["message"])

    def test_screenshot_commands_remain_visible_evidence_without_invented_times(self):
        payload = {"configs":{"报错-a12345-截图识别.log":"[R2-GigabitEthernet0/0/0]network 10.2.2.2 0.0.0.0\nError: Unrecognized command"}, "question":"这一步怎么改", "recordings":["a"*32]*10}
        validate_open(payload)
        sources = source_bundle(payload)[0]
        self.assertEqual(sources["config:1"]["kind"], "screenshot_ocr")
        history = inspect_history(sources)
        self.assertEqual(history["error_count"], 1)
        self.assertIsNone(history["events"][0]["seconds"])
        self.assertEqual(history["events"][0]["evidence"][0]["line"], 1)


if __name__ == "__main__":
    unittest.main()
