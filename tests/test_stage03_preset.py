"""Verify local agy protocol and fallback without contacting a model."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    import agy_preset
except ModuleNotFoundError:
    agy_preset = None

RUN = "dd89e22c-d085-4585-87cd-dc28d04a9688"
SCENE = {"total_selected": 1, "counts": {"portrait": 1}}
FACE = {"with_face": 1, "with_unknown_ratio": 0, "mean_area_ratio": 0.125}
SIX = dict(exposure_ev=.4, contrast=2, saturation=-3, wb_temp_shift=5, wb_tint_shift=1, vignette=0)


class AgyPresetTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(agy_preset, "stage03 agy adapter missing")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name)
        self.sample = self.run / "neutral-preview.jpg"
        self.sample.write_bytes(b"\xff\xd8jpeg fixture\xff\xd9")
        self.expected = dict(schema_version=1.1, run_id=RUN, source="model", dry_run=False,
                             degraded=False, adjustments=SIX.copy())
        self.response = json.dumps(self.expected)
        self.problem = ""
        self.diagnostic_input = "DONT_PERSIST_PRIVATE_PROVIDER_TEXT"

    def simulated_provider(self, command, *, cwd, **kw):
        self.assertEqual(sorted(p.name for p in cwd.iterdir()), ["prompt.txt", "zero.jpg"])
        self.assertEqual((cwd / "zero.jpg").read_bytes(), self.sample.read_bytes())
        self.assertNotIn("--mode", command)
        prompt = command[command.index("-p") + 1]
        self.assertEqual(prompt, (cwd / "prompt.txt").read_text(encoding="utf-8"))
        self.assertIn("0.125", prompt)
        self.assertIn("portrait", prompt)
        self.assertEqual(kw["output_dir"], self.run.resolve())
        self.assertIs(kw["memory_output"], True)
        if self.problem == "timeout":
            raise TimeoutError(self.diagnostic_input)
        if self.problem == "heartbeat":
            kw["heartbeat"]()
        if self.problem == "startup":
            raise FileNotFoundError(self.diagnostic_input)
        if self.problem == "cli":
            return subprocess.CompletedProcess(command, 1, "", self.diagnostic_input)
        model = command[command.index("--model") + 1]
        read_path = cwd / ("wrong.jpg" if self.problem == "different-image" else "zero.jpg")
        events = [{"event": "init", "init": {"model": model if self.problem != "model" else "different"}}]
        if self.problem != "no-read":
            info = {"name": "read_file", "parameters": {"Path": str(read_path)}}
            if self.problem == "soft-denial":
                info["error"] = {"message": self.diagnostic_input}
            events.append({"event": "step_update", "step_update": {
                "step_type": "tool", "state": "DONE", "tool_name": "read_file", "tool_info": info}})
        events.append({"event": "result", "result": {"status": "ERROR" if self.problem == "status" else "SUCCESS",
                                                    "response": self.response}})
        if self.problem == "two-results":
            events.append(events[-1])
        return subprocess.CompletedProcess(command, 0, "\n".join(map(json.dumps, events)), "")

    def call(self, heartbeat=lambda: None):
        with patch.object(agy_preset, "run_with_heartbeat", side_effect=self.simulated_provider):
            return agy_preset.generate_preset(RUN, self.sample, SCENE, FACE, agy_exe="agy",
                                               work_dir=self.run, timeout=90, heartbeat=heartbeat)

    def test_real_image_event_and_first_clean_six_knob_response(self):
        preset, diagnostic = self.call()
        self.assertEqual(preset["adjustments"], SIX)
        self.assertEqual(preset["source"], "model")
        self.assertIs(preset["degraded"], False)
        self.assertTrue(diagnostic["image_read"])
        self.assertEqual(diagnostic["status"], "success")
        self.assertEqual(list(self.run.iterdir()), [self.sample])

    def test_process_stream_and_image_failures_yield_valid_neutral_fallback(self):
        from contract_validation import validate_artifact
        for self.problem in ["timeout", "startup", "cli", "status", "model", "no-read",
                             "different-image", "soft-denial", "two-results"]:
            with self.subTest(case=self.problem):
                preset, diag = self.call()
                self.assertEqual(preset["source"], "fallback")
                self.assertIs(preset["degraded"], True)
                self.assertEqual(preset["adjustments"], dict.fromkeys(SIX, 0))
                validate_artifact("preset", preset)
                self.assertNotIn(self.diagnostic_input, json.dumps(diag))
                self.assertEqual(diag["status"], "fallback")

    def test_nonzero_exit_keeps_only_allowlisted_error_codes(self):
        for stdout, stderr, expected in [
            ('{"error":{"status":"RESOURCE_EXHAUSTED","message":"private body"}}',
             "HTTP 429, Bearer private-token", ["HTTP_429", "RESOURCE_EXHAUSTED"]),
            ("", "C:/private/F_429.jpg private-token=329", ["UNCLASSIFIED"]),
        ]:
            result = subprocess.CompletedProcess(["agy"], 7, stdout, stderr)
            with self.subTest(expected=expected), patch.object(agy_preset, "run_with_heartbeat", return_value=result):
                preset, diag = agy_preset.generate_preset(RUN, self.sample, SCENE, FACE, agy_exe="agy",
                                                          work_dir=self.run, timeout=95, heartbeat=lambda: None)
            self.assertTrue(preset["degraded"])
            self.assertEqual((diag["exit_code"], diag["reason"]), (7, "cli_nonzero_exit"))
            self.assertEqual(diag.get("error_codes"), expected)
            self.assertNotIn("private", json.dumps(diag))
            self.assertEqual(list(self.run.iterdir()), [self.sample])

    def test_refuses_dirty_json_provenance_extra_knobs_and_invalid_values(self):
        for value in [
            'Here is your preset: '+self.response, '```json\n'+self.response+'\n```',
            self.response.replace('"contrast": 2', '"contrast": 2, "contrast": 3'),
            json.dumps(dict(self.expected, run_id="not-the-run")),
            json.dumps(dict(self.expected, source="operator")),
            json.dumps(dict(self.expected, schema_version=1)),
            json.dumps(dict(self.expected, adjustments=dict(SIX, highlights=0))),
            json.dumps(dict(self.expected, adjustments=dict(SIX, shadows=0))),
            json.dumps(dict(self.expected, adjustments=dict(SIX, exposure_ev=6))),
            json.dumps(dict(self.expected, adjustments=dict(SIX, contrast=True))),
            json.dumps(dict(self.expected, adjustments=dict(SIX, contrast=float("nan")))),
            json.dumps(dict(self.expected, adjustments=dict(SIX, contrast=float("inf")))),
        ]:
            with self.subTest(response=value):
                self.response = value
                preset, diag = self.call()
                self.assertEqual(preset["source"], "fallback")
                self.assertEqual(diag["status"], "fallback")

    def test_disk_contract_supports_modern_six_and_legacy_neutral_pairs(self):
        from contract_validation import validate_artifact
        legacy = dict(SIX, highlights=0, shadows=0)
        for origin in ["model", "fallback", "operator", "mock"]:
            with self.subTest(origin=origin):
                doc = dict(self.expected, source=origin, dry_run=origin == "mock", degraded=origin == "fallback")
                validate_artifact("preset", dict(doc, adjustments=legacy))
                if origin in ("model", "fallback"):
                    validate_artifact("preset", doc)
                else:
                    with self.assertRaises(ValueError):
                        validate_artifact("preset", doc)
                for invalid in [dict(SIX, highlights=0), dict(SIX, shadows=0), dict(legacy, shadows=3),
                                dict(legacy, highlights=False), dict(SIX, contrast=False)]:
                    with self.assertRaises(ValueError):
                        validate_artifact("preset", dict(doc, adjustments=invalid))
        for invalid in [dict(source=False), dict(schema_version=True), dict(dry_run=0), dict(degraded=0)]:
            with self.assertRaises(ValueError):
                validate_artifact("preset", dict(self.expected, **invalid))

    def test_malformed_tool_protocol_returns_fallback(self):
        payload = "\n".join(json.dumps(event) for event in [
            {"event": "init", "init": {"model": agy_preset.DEFAULT_MODEL}},
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE",
                                                     "tool_info": "corrupt envelope"}},
        ])
        result = subprocess.CompletedProcess(["fake-agy"], 0, payload, "")
        with patch.object(agy_preset, "run_with_heartbeat", return_value=result):
            preset, diag = agy_preset.generate_preset(RUN, self.sample, SCENE, FACE, agy_exe="agy",
                                                       work_dir=self.run, timeout=20, heartbeat=lambda: None)
        self.assertTrue(preset["degraded"])
        self.assertEqual(diag["reason"], "invalid_cli_stream")

    def test_completed_image_read_must_precede_terminal_result_without_errors(self):
        model = agy_preset.DEFAULT_MODEL
        init = {"event": "init", "init": {"model": model}}
        info = {"name": "read_file", "parameters": {"Path": "zero.jpg"}}
        step = {"state": "DONE", "step_type": "tool", "tool_name": "read_file", "tool_info": info}
        read = {"event": "step_update", "step_update": step}
        result = {"event": "result", "result": {"status": "SUCCESS", "response": self.response}}
        error = {"message": self.diagnostic_input}
        for label, stream in {
            "result_before_read": [init, result, read],
            "read_before_init": [read, init, result],
            "step_error": [init, dict(read, step_update=dict(step, error=error)), result],
            "event_error": [init, dict(read, error=error), result],
            "result_envelope_error": [init, read, dict(result, error=error)],
            "invalid_record": [init, read, ["error"], result],
            "invalid_event_type": [init, read, {"event": ["error"]}, result],
            "invalid_event_body": [init, read, {"event": "step_update", "step_update": []}, result],
        }.items():
            with self.subTest(label=label):
                output = "\n".join(map(json.dumps, stream))
                process = subprocess.CompletedProcess(["test"], 0, output, "")
                with patch.object(agy_preset, "run_with_heartbeat", return_value=process):
                    preset, diag = agy_preset.generate_preset(RUN, self.sample, SCENE, FACE, agy_exe="test",
                                                              work_dir=self.run, timeout=20, heartbeat=lambda: None)
                self.assertEqual(preset["source"], "fallback")
                self.assertTrue(preset["degraded"])
                self.assertFalse(diag["first_response_valid"])
                self.assertNotIn(self.diagnostic_input, json.dumps(diag))

    def test_end_to_end_local_cli_reads_jpeg_and_exits(self):
        from process_runner import run_with_heartbeat
        with tempfile.TemporaryDirectory() as executable_dir:
            stub = Path(executable_dir) / "provider.py"
            stub.write_text("""import hashlib, json, sys
from pathlib import Path
image = Path.cwd() / 'zero.jpg'
assert image.read_bytes().startswith(bytes([255, 216]))
assert Path('prompt.txt').read_text(encoding='utf8') == sys.argv[sys.argv.index('-p')+1]
model = sys.argv[sys.argv.index('--model')+1]
read = {'step_type':'tool','state':'DONE','tool_name':'read_file',
        'tool_info':{'parameters':{'Path': str(image)}}}
print(json.dumps({'event':'init','init':{'model':model}}))
print(json.dumps({'event':'step_update','step_update':read}))
print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':sys.argv[1]}}))
""", encoding="utf-8")
            def launch(command, **options):
                return run_with_heartbeat([sys.executable, "-X", "utf8", "-B", str(stub),
                                           self.response, *command[1:]], **options)
            with patch.object(agy_preset, "run_with_heartbeat", side_effect=launch):
                preset, diag = agy_preset.generate_preset(RUN, self.sample, SCENE, FACE, agy_exe="test-only",
                                                          work_dir=self.run, timeout=20, heartbeat=lambda: None)
        self.assertFalse(preset["degraded"])
        self.assertTrue(diag["image_read"])
        self.assertEqual(diag["exit_code"], 0)
        self.assertEqual(diag["status"], "success")

    def test_heartbeat_failure_propagates_without_conversion_to_model_fallback(self):
        self.problem = "heartbeat"
        def lost_owner():
            raise OSError("owner lost")
        with self.assertRaisesRegex(OSError, "owner lost"):
            self.call(lost_owner)


if __name__ == "__main__":
    unittest.main()
