import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
import workflow

ROOT = Path(workflow.__file__).resolve().parent


class Stage03Pipeline(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.inputs = self.root / "originals"
        self.inputs.mkdir()
        self.config = self.project / "config.yaml"
        self.config.write_bytes((ROOT / "config.yaml").read_bytes())
        self.argv = ["workflow.py", "--config", str(self.config), "--stage03",
                     "--input-dir", str(self.inputs), "--pixelcake-cli", sys.executable,
                     "--agy-cli", sys.executable, "--selector", str(self.root)]
        self.ids = ["one", "two"]
        self.fail_render = False
        self.use_fallback = False
        self.bad_hash = False

    def selector(self, run, input_dir, **kwargs):
        self.assertEqual(input_dir, self.inputs)
        selected = []
        for ident in self.ids:
            copied = "selected/" + ident + ".CR3"
            data = ("mock:" + ident).encode()
            run.target(copied).write_bytes(data)
            selected.append(dict(photo_id=ident, relative_input_path=ident + ".CR3",
                                 copied_relative_path=copied,
                                 sha256="0" * 64 if self.bad_hash else hashlib.sha256(data).hexdigest(),
                                 copy_verified=True, face_count=1, face_area_ratio=0.2, scene="portrait"))
        n = len(selected)
        manifest = {**run.base, "selected": selected, "scene_stats": {"total_selected": n, "counts": {"portrait": n}},
                    "face_stats": {"with_face": n, "with_unknown_ratio": 0, "mean_area_ratio": 0.2 if n else None}}
        run.write("selection_manifest.json", manifest)
        return manifest

    def preset(self, run_id, jpg, scenes, faces, **kwargs):
        self.assertTrue(jpg.is_file())
        with Image.open(jpg) as sample:
            self.assertEqual(sample.format, "JPEG")
        self.assertEqual(scenes["total_selected"], 2)
        self.assertEqual(faces["with_face"], 2)
        preset = dict(schema_version=1.1, run_id=run_id, dry_run=False,
                      source="fallback" if self.use_fallback else "model", degraded=self.use_fallback,
                      adjustments=dict(exposure_ev=0 if self.use_fallback else 1,
                                       contrast=0, saturation=0, wb_temp_shift=0, wb_tint_shift=0, vignette=0))
        diagnostic = {"status": "fallback" if self.use_fallback else "success",
                      "reason": "timeout" if self.use_fallback else None}
        return preset, diagnostic

    def cli(self, command, **kwargs):
        self.assertEqual(command[command.index("--max-edge") + 1], "1024")
        src = Path(command[command.index("--input") + 1])
        dest = Path(command[command.index("--output") + 1])
        self.assertEqual(src.parent.name, "selected")
        self.assertTrue(src.is_file())
        if self.fail_render and "--exposure" in command:
            dest.write_bytes(b"partial")
            return subprocess.CompletedProcess(command, 2, "", "render failed")
        Image.new("RGB", (1024, 682), (100, 110, 120)).save(dest, format="JPEG")
        return subprocess.CompletedProcess(command, 0, "", "")

    def invoke(self):
        with patch("stage03_pipeline.select_manifest", side_effect=self.selector) as sel, \
             patch("stage03_pipeline.generate_preset", side_effect=self.preset) as agy, \
             patch("stage03_pipeline.run_with_heartbeat", side_effect=self.cli) as pixel, \
             patch.object(sys, "argv", self.argv), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = workflow.main()
        run, = (self.project / "runs").iterdir()
        return result, run, sel, agy, pixel

    def test_configured_limits_and_separate_batch_budget(self):
        cfg = json.loads(self.config.read_text("utf-8"))
        runtime = cfg["runtime"]
        limits = runtime["step_timeouts_seconds"]
        self.assertEqual((limits["selection"], limits["preset"], limits.get("preview_item"),
                          limits.get("preview_batch"), runtime.get("max_selected")), (60, 95, 20, 120, 10))
        self.assertNotIn("preview", limits)
        limits.update(preview_item=9, preview_batch=4)
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        code, _, sel, agy, pixel = self.invoke()
        self.assertEqual(code, 0)
        self.assertEqual(sel.call_args.kwargs["timeout"], 60)
        self.assertEqual(sel.call_args.kwargs["max_selected"], 10)
        self.assertEqual(agy.call_args.kwargs["timeout"], 95)
        self.assertEqual(pixel.call_args_list[0].kwargs["timeout"], 9)
        for call in pixel.call_args_list[1:]:
            self.assertLessEqual(call.kwargs["timeout"], 4)
            self.assertGreater(call.kwargs["timeout"], 0)

    def test_legacy_aliased_cli_parameters_are_rejected(self):
        for flags in (["--agy-timeout", "240"], ["--mode", "plan"]):
            command = [sys.executable, "-B", str(ROOT / "workflow.py"), *self.argv[1:], *flags]
            result = subprocess.run(command, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"unrecognized arguments", result.stderr)
            self.assertFalse((self.project / "runs").exists())

    def test_rejects_invalid_selection_limit(self):
        for value in (0, -1, True, 1.5):
            cfg = json.loads(self.config.read_text("utf-8"))
            cfg["runtime"]["max_selected"] = value
            self.config.write_text(json.dumps(cfg), encoding="utf-8")
            with self.subTest(value=value), self.assertRaises(workflow.SetupError):
                workflow.load_setup(self.config)

    def test_help_exposes_real_entry(self):
        result = subprocess.run([sys.executable, "-B", str(ROOT / "workflow.py"), "--help"],
                              capture_output=True, timeout=10)
        self.assertIn(b"--stage03", result.stdout)

    def test_real_entry_renders_one_neutral_and_each_selected_image(self):
        result, run, sel, agy, pixel = self.invoke()
        self.assertEqual(result, 0, (run / "error.log").read_text("utf-8") if result else "")
        self.assertEqual([sel.call_count, agy.call_count, pixel.call_count], [1, 1, 3])
        self.assertNotIn("--exposure", pixel.call_args_list[0].args[0])
        self.assertIn("--exposure", pixel.call_args_list[1].args[0])
        self.assertEqual(len(list((run / "previews").glob("*.jpg"))), 2)
        self.assertFalse((run / "delivery_manifest.json").exists())
        state = json.loads((run / "job_state.json").read_text("utf-8"))
        self.assertEqual((state["dry_run"], state["stage"], state["status"], state["progress"]),
                         (False, "preview", "awaiting_review", 0.6))
        from contract_validation import validate_artifact
        validate_artifact("job_state", state)
        with self.assertRaises(ValueError):
            validate_artifact("job_state", {**state, "dry_run": True})
        report = json.loads((run / "preview_manifest.json").read_text("utf-8"))
        self.assertEqual([item["photo_id"] for item in report["items"]], self.ids)
        self.assertTrue(all((run / item["preview_relative_path"]).is_file() for item in report["items"]))
        self.assertEqual(report["sample_photo_id"], self.ids[0])
        self.assertTrue((run / report["sample_relative_path"]).is_file())
        self.assertEqual(report["sample_preview_relative_path"], report["items"][0]["preview_relative_path"])
        self.assertIn("[实拍]", (run / "main.log").read_text("utf-8"))

    def test_no_selections_stop_before_model(self):
        self.ids = []
        result, run, _, agy, pixel = self.invoke()
        self.assertNotEqual(result, 0)
        self.assertFalse(agy.called or pixel.called)
        state = json.loads((run / "job_state.json").read_text("utf-8"))
        self.assertEqual((state["status"], state["stage"]), ("failed", "selection"))

    def test_incomplete_jpeg_not_published_after_cli_failure(self):
        self.fail_render = True
        result, run, _, _, _ = self.invoke()
        self.assertNotEqual(result, 0)
        self.assertFalse(list((run / "previews").glob("*.jpg")))
        state = json.loads((run / "job_state.json").read_text("utf-8"))
        self.assertEqual((state["status"], state["stage"]), ("failed", "preview"))

    def test_model_fallback_finishes_with_recorded_degradation(self):
        self.use_fallback = True
        result, run, _, _, pixel = self.invoke()
        self.assertEqual(result, 0)
        self.assertEqual(pixel.call_count, 3)
        report = json.loads((run / "preview_manifest.json").read_text("utf-8"))
        self.assertEqual((report["preset_source"], report["degraded"]), ("fallback", True))
        diag = json.loads((run / "agy_diagnostics.json").read_text("utf-8"))
        self.assertEqual(diag["reason"], "timeout")

    def test_batch_deadline_stops_before_first_preset_preview(self):
        self.argv.extend(["--batch-timeout", "1e-14"])
        result, run, _, _, pixel = self.invoke()
        self.assertNotEqual(result, 0)
        self.assertEqual(pixel.call_count, 1)
        self.assertFalse((run / "preview_manifest.json").exists())
        state = json.loads((run / "job_state.json").read_text("utf-8"))
        self.assertEqual((state["status"], state["stage"]), ("failed", "preview"))

    def test_batch_deadline_includes_last_preview_completion(self):
        from types import SimpleNamespace
        import stage03_pipeline
        clock = [0.0]
        render = stage03_pipeline._render

        def delayed_finish(*args):
            record = render(*args)
            if record["output"] == "previews/0002.jpg":
                clock[0] = 121.0
            return record

        with patch.object(stage03_pipeline, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
                patch.object(stage03_pipeline, "_render", side_effect=delayed_finish):
            result, run, _, _, _ = self.invoke()
        self.assertEqual(result, 1)
        self.assertFalse((run / "preview_manifest.json").exists())
        state = json.loads((run / "job_state.json").read_text("utf-8"))
        self.assertEqual((state["stage"], state["status"]), ("preview", "failed"))

    def test_changed_selected_copy_fails_before_neutral_render(self):
        self.bad_hash = True
        result, run, _, model, pixel = self.invoke()
        self.assertNotEqual(result, 0)
        self.assertFalse(model.called or pixel.called)
        self.assertIn("SHA-256", (run / "error.log").read_text("utf-8"))
