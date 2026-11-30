"""Exercise the four shipped JSON contracts using actual output from a new dry-run."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from contract_validation import ARTIFACTS, check


PROJECT = Path(__file__).resolve().parents[1]


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class RunContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "config.yaml"
            config.write_bytes((PROJECT / "config.yaml").read_bytes())
            subprocess.run([sys.executable, "-B", str(PROJECT / "workflow.py"),
                            "--config", str(config), "--dry-run", "--step-seconds", "0"],
                           capture_output=True, check=True, timeout=20)
            (run,) = (root / "runs").iterdir()
            cls.run_id = run.name
            cls.outputs = {name: load_json(run / (name + ".json")) for name in ARTIFACTS}
        cls.schemas = {name: load_json(PROJECT / "contracts" / (name + ".schema.json"))
                       for name in ARTIFACTS}

    def test_generated_outputs_match_all_four_contracts(self):
        for name, payload in self.outputs.items():
            with self.subTest(artifact=name):
                check(self.schemas[name], payload)
                self.assertEqual(payload["run_id"], self.run_id)
                self.assertIs(payload["dry_run"], True)

    def test_new_run_emits_the_current_preset(self):
        preset = self.outputs["preset"]
        self.assertEqual(preset["schema_version"], 1.1)
        for key in ("highlights", "shadows"):
            self.assertEqual(preset["adjustments"][key], 0)

    def test_legacy_archived_artifacts_still_validate(self):
        for name in ARTIFACTS:
            with self.subTest(artifact=name):
                payload = load_json(PROJECT / "verification" / (name + ".json"))
                self.assertEqual(payload["schema_version"], 1)
                check(self.schemas[name], payload)

    def test_required_fields_enforced_on_each_actual_artifact(self):
        for name, payload in self.outputs.items():
            for field in self.schemas[name]["required"]:
                with self.subTest(artifact=name, field=field):
                    changed = dict(payload)
                    del changed[field]
                    with self.assertRaises(ValueError):
                        check(self.schemas[name], changed)

    def test_invalid_types_ranges_and_conditions(self):
        cases = {
            "job_state": [
                (("progress",), True), (("progress",), 1.01),
                (("heartbeat_ts",), "2026-02-31T00:00:00Z"),
                (("status",), "failed"), (("stage",), "review"),
            ],
            "selection_manifest": [
                (("selected", 0, "relative_input_path"), r"sub\sample.CR3"),
                (("selected", 0, "face_count"), False),
                (("selected", 0, "face_area_ratio"), -0.1),
                (("scene_stats", "counts", "portrait"), 1.1),
                (("face_stats", "mean_area_ratio"), 2),
                (("dry_run",), False),
            ],
            "preset": [
                (("schema_version",), True), (("adjustments", "wb_temp_shift"), 6500),
                (("adjustments", "exposure_ev"), "2"), (("adjustments", "vignette"), -1),
                (("adjustments", "highlights"), 20), (("adjustments", "shadows"), -20),
                (("adjustments", "unlisted"), 0), (("degraded",), True),
            ],
            "delivery_manifest": [
                (("items", 0, "photo_id"), 42), (("items", 0, "preview_relative_path"), "../preview.png"),
                (("items", 0, "decision"), "discard"), (("handoff", "desktop_opened"), True),
                (("review", "confirmed_by"), "operator"),
            ],
        }
        for name, variants in cases.items():
            for keys, invalid in variants:
                with self.subTest(artifact=name, path=keys, value=invalid):
                    changed = copy.deepcopy(self.outputs[name])
                    parent = changed
                    for key in keys[:-1]:
                        parent = parent[key]
                    parent[keys[-1]] = invalid
                    with self.assertRaises(ValueError):
                        check(self.schemas[name], changed)

    def test_preset_versions_have_distinct_required_fields(self):
        legacy = load_json(PROJECT / "verification" / "preset.json")
        for key in ("highlights", "shadows"):
            with self.subTest(key=key):
                modern = copy.deepcopy(self.outputs["preset"])
                modern["adjustments"].pop(key, None)
                with self.assertRaises(ValueError):
                    check(self.schemas["preset"], modern)
                old = copy.deepcopy(legacy)
                old["adjustments"][key] = 0
                with self.assertRaises(ValueError):
                    check(self.schemas["preset"], old)

    def test_operator_preset_for_manual_render(self):
        preset = copy.deepcopy(self.outputs["preset"])
        preset.update(schema_version=1.1, source="operator", dry_run=False)
        preset["adjustments"].update(exposure_ev=2, wb_temp_shift=50, highlights=0, shadows=0)
        check(self.schemas["preset"], preset)
        preset["source"] = "fallback"
        with self.assertRaises(ValueError):
            check(self.schemas["preset"], preset)
        preset["degraded"] = True
        check(self.schemas["preset"], preset)
        legacy = load_json(PROJECT / "verification" / "preset.json")
        legacy.update(dry_run=False, source="operator")
        with self.assertRaises(ValueError):
            check(self.schemas["preset"], legacy)
