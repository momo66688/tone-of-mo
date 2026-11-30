"""Exercise durable stage 03 review and delivery through independent CLI processes."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

from contract_validation import validate_artifact
from workflow import RunLock

PROJECT = Path(__file__).resolve().parents[1]


def waiting_run_in_child(project):
    """Run the real stage-state writer with the pipeline suite's isolated adapters."""
    from test_stage03_pipeline import Stage03Pipeline
    case = Stage03Pipeline()
    case.setUp()
    try:
        case.project = Path(project)
        case.config = case.project / "config.yaml"
        case.config.write_bytes((PROJECT / "config.yaml").read_bytes())
        case.argv[2] = str(case.config)
        # Two source subfolders can have the same basename. Preserve both on delivery.
        select = case.selector
        def select_nested(run, inputs, **opts):
            manifest = select(run, inputs, **opts)
            for row in manifest["selected"]:
                old_copy = run.target(row["copied_relative_path"])
                row["relative_input_path"] = f'{row["photo_id"]}/sample.CR3'
                row["copied_relative_path"] = "selected/" + row["relative_input_path"]
                old_copy.rename(run.target(row["copied_relative_path"]))
            run.write("selection_manifest.json", manifest)
            return manifest
        case.selector = select_nested

        # The pipeline's flat fixture checks the immediate input parent name. This
        # variant exercises nested copied inputs from the same disposable run.
        def render_nested(command, **kwargs):
            from PIL import Image
            src = Path(command[command.index("--input") + 1])
            assert src.is_relative_to(kwargs["cwd"] / "selected") and src.is_file()
            dst = Path(command[command.index("--output") + 1])
            Image.new("RGB", (48, 32), (100, 110, 120)).save(dst, format="JPEG")
            return subprocess.CompletedProcess(command, 0, "", "")
        case.cli = render_nested
        code, run, *_ = case.invoke()
        if code:
            raise AssertionError((run / "error.log").read_text(encoding="utf-8"))
    finally:
        case.doCleanups()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def signature(path):
    with path.open("rb") as stream:
        return (path.stat().st_mtime_ns, hashlib.file_digest(stream, "sha256").hexdigest())


class RestartedReview(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve()
        start = (
            "import sys; sys.path.insert(0, 'tests'); "
            "from test_stage03_resume import waiting_run_in_child; waiting_run_in_child(sys.argv[1])"
        )
        prepared = subprocess.run([sys.executable, "-B", "-c", start, str(self.project)],
                                  cwd=PROJECT, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        self.run, = (self.project / "runs").iterdir()
        self.config = self.project / "config.yaml"
        self.assertEqual(read_json(self.run / "job_state.json")["status"], "awaiting_review")

    def cmd(self, *options, run_id=None):
        return [sys.executable, "-B", str(PROJECT / "workflow.py"), "--config", str(self.config),
                "--resume", self.run.name if run_id is None else run_id, *options]

    def resume(self, *options, run_id=None):
        return subprocess.run(self.cmd(*options, run_id=run_id), capture_output=True, text=True,
                              encoding="utf-8", cwd=self.project, timeout=20)

    def snapshot(self, *, upstream_only=False):
        immutable = {"selection_manifest.json", "preset.json", "preview_manifest.json", "sample.json",
                     "agy_diagnostics.json", "render_events.jsonl", "selected", "previews", "samples"}
        return {p.relative_to(self.run).as_posix(): signature(p) for p in self.run.rglob("*")
                if p.is_file() and (not upstream_only or p.relative_to(self.run).parts[0] in immutable)}

    def test_separate_process_approves_existing_run(self):
        before = self.snapshot(upstream_only=True)
        result = self.resume("--approve-review")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_delivery("operator")
        manifest = read_json(self.run / "delivery_manifest.json")
        for key in ("preset_relative_path", "preset_sha256", "adjustments"):
            with self.subTest(required=key), self.assertRaises(ValueError):
                validate_artifact("delivery_manifest", {k: v for k, v in manifest.items() if k != key})
        for changes in ({"sha256": "bad"}, {"original_relative_path": "../outside.CR3"}):
            damaged = dict(manifest)
            damaged["items"] = [{**manifest["items"][0], **changes}, *manifest["items"][1:]]
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_artifact("delivery_manifest", damaged)
        self.assertEqual(before, self.snapshot(upstream_only=True))
        self.assertEqual(list((self.project / "runs").iterdir()), [self.run])

    def assert_delivery(self, approver):
        state = read_json(self.run / "job_state.json")
        validate_artifact("job_state", state)
        self.assertEqual((state["stage"], state["status"], state["progress"], state["dry_run"]),
                         ("handoff", "succeeded", 1, False))
        root_manifest = self.run / "delivery_manifest.json"
        packaged = self.run / "delivery" / "delivery_manifest.json"
        self.assertEqual(root_manifest.read_bytes(), packaged.read_bytes())
        manifest = read_json(root_manifest)
        validate_artifact("delivery_manifest", manifest)
        self.assertEqual((manifest["run_id"], manifest["schema_version"], manifest["dry_run"]),
                         (self.run.name, 1.1, False))
        self.assertEqual((manifest["review"]["confirmed_by"], manifest["review"]["decision"]),
                         (approver, "deliver"))
        self.assertFalse(manifest["handoff"]["desktop_opened"])
        receipt = read_json(self.run / "review_decision.json")
        self.assertEqual((receipt["schema_version"], receipt["run_id"], receipt["dry_run"],
                          receipt["decision"], receipt["confirmed_by"]),
                         (1, self.run.name, False, "deliver", approver))
        timestamp = datetime.fromisoformat(receipt["confirmed_at"].replace("Z", "+00:00"))
        self.assertEqual(timestamp.tzinfo, timezone.utc)
        expected_inputs = ("selection_manifest.json", "preset.json", "preview_manifest.json")
        self.assertEqual(receipt["artifact_sha256"],
                         {name: signature(self.run / name)[1] for name in expected_inputs})
        selected = {r["photo_id"]: r for r in read_json(self.run / "selection_manifest.json")["selected"]}
        previews = {r["photo_id"]: r for r in read_json(self.run / "preview_manifest.json")["items"]}
        self.assertCountEqual([i["photo_id"] for i in manifest["items"]], selected.keys())
        self.assertEqual(manifest["preset_relative_path"], "delivery/preset.json")
        copied_preset = self.run / manifest["preset_relative_path"]
        self.assertEqual(signature(copied_preset)[1], manifest["preset_sha256"])
        self.assertEqual(copied_preset.read_bytes(), (self.run / "preset.json").read_bytes())
        knobs = read_json(copied_preset)["adjustments"]
        for key in ("exposure_ev", "contrast", "saturation", "wb_temp_shift", "wb_tint_shift", "vignette"):
            self.assertEqual(manifest["adjustments"][key], knobs[key])
        for item in manifest["items"]:
            photo = selected[item["photo_id"]]
            self.assertEqual(item["decision"], "deliver")
            self.assertEqual(item["original_relative_path"], "delivery/originals/" + photo["relative_input_path"])
            self.assertEqual(item["sha256"], photo["sha256"])
            self.assertEqual(signature(self.run / item["original_relative_path"])[1], photo["sha256"])
            self.assertEqual(item["preview_relative_path"], previews[item["photo_id"]]["preview_relative_path"])

    def test_rehearsal_replay_is_a_noop_and_cannot_become_operator_approval(self):
        first = self.resume("--rehearsal-review")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assert_delivery("rehearsal")
        before = self.snapshot()
        replay = self.resume("--rehearsal-review")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertNotEqual(self.resume("--approve-review").returncode, 0)
        self.assertEqual(self.snapshot(), before)

    def test_requires_explicit_approval_and_valid_existing_run(self):
        before = self.snapshot()
        for args in ((), ("--approve-review", "--rehearsal-review")):
            with self.subTest(args=args):
                self.assertNotEqual(self.resume(*args).returncode, 0)
        for name in ("other", str(uuid4())):
            with self.subTest(run_id=name):
                self.assertNotEqual(self.resume("--approve-review", run_id=name).returncode, 0)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list((self.project / "runs").iterdir()), [self.run])

    def test_concurrent_cli_delivers_once_and_busy_lock_preserves_state(self):
        before = self.snapshot()
        with RunLock(self.project / "active_run.lock", str(uuid4())):
            self.assertNotEqual(self.resume("--approve-review").returncode, 0)
        self.assertEqual(self.snapshot(), before)
        with subprocess.Popen(self.cmd("--approve-review"), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=self.project) as a, \
             subprocess.Popen(self.cmd("--approve-review"), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=self.project) as b:
            outs = [child.communicate(timeout=25) for child in (a, b)]
            self.assertIn(0, (a.returncode, b.returncode), outs)
        self.assert_delivery("operator")
        events = [json.loads(line) for line in (self.run / "events.jsonl").read_text("utf-8").splitlines()]
        self.assertEqual(sum(e["event"] == "run_finish" for e in events), 1)
        for stage in ("selection", "preset", "preview"):
            self.assertEqual(sum((e["event"], e["stage"]) == ("stage_start", stage) for e in events), 1)

    def test_corrupt_artifacts_block_publication_and_can_be_repaired(self):
        selected = read_json(self.run / "selection_manifest.json")["selected"][0]
        preview = read_json(self.run / "preview_manifest.json")["items"][0]
        preview_doc = self.run / "preview_manifest.json"
        selection_doc = self.run / "selection_manifest.json"
        preset_doc = self.run / "preset.json"

        def altered(document, transform):
            value = read_json(document)
            transform(value)
            return json.dumps(value).encode("utf-8")

        cases = [
            (self.run / selected["copied_relative_path"], b"changed after selection"),
            (self.run / preview["preview_relative_path"], b"truncated preview"),
            (preset_doc, None),
            (preset_doc, altered(preset_doc, lambda v: v["adjustments"].update(exposure_ev=42))),
            (selection_doc, altered(selection_doc, lambda v: v.update(run_id=str(uuid4())))),
            (preview_doc, altered(preview_doc, lambda v: v["items"][0].update(photo_id="not-selected"))),
        ]
        for path, bad in cases:
            with self.subTest(artifact=path.name, missing=bad is None):
                original = path.read_bytes()
                if bad is None:
                    path.unlink()
                else:
                    path.write_bytes(bad)
                try:
                    result = self.resume("--approve-review")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((self.run / "delivery_manifest.json").exists())
                    self.assertFalse((self.run / "delivery").exists())
                finally:
                    path.write_bytes(original)
        retried = self.resume("--approve-review")
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assert_delivery("operator")

    def test_state_identity_and_dry_run_are_rejected(self):
        path = self.run / "job_state.json"
        original = path.read_bytes()
        state = read_json(path)
        for changes in ({"dry_run": True}, {"run_id": str(uuid4())},
                        {"status": "running", "stage": "selection", "progress": 0}):
            with self.subTest(changes=changes):
                path.write_text(json.dumps({**state, **changes}), encoding="utf-8")
                self.assertNotEqual(self.resume("--approve-review").returncode, 0)
                self.assertFalse((self.run / "delivery_manifest.json").exists())
                self.assertFalse((self.run / "review_decision.json").exists())
        path.write_bytes(original)

    def test_completed_replay_detects_corrupt_packaged_original(self):
        first = self.resume("--approve-review")
        self.assertEqual(first.returncode, 0, first.stderr)
        manifest = read_json(self.run / "delivery_manifest.json")
        path = self.run / manifest["items"][0]["original_relative_path"]
        old = path.read_bytes()
        path.write_bytes(b"same path, corrupted bytes")
        self.assertNotEqual(self.resume("--approve-review").returncode, 0)
        path.write_bytes(old)
        verified = self.resume("--approve-review")
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assert_delivery("operator")

    def test_published_package_survives_real_process_exit_before_root_manifest(self):
        # End just the synthetic resume process after its first atomic publication.
        interrupt_at_publish = """
import os, sys, stage03_delivery, workflow
publish = stage03_delivery._publish
def interrupt(source, dest, lock):
    publish(source, dest, lock)
    if dest.name == 'delivery':
        os._exit(71)
stage03_delivery._publish = interrupt
sys.argv[0] = 'workflow.py'
raise SystemExit(workflow.main())
"""
        approved = self.cmd("--approve-review")[3:]
        process = subprocess.run([sys.executable, "-B", "-c", interrupt_at_publish, *approved],
                                 cwd=PROJECT, capture_output=True, timeout=20)
        self.assertEqual(process.returncode, 71, process.stderr)
        self.assertFalse((self.run / "delivery_manifest.json").exists())
        package = self.run / "delivery"
        packed = {p: signature(p) for p in package.rglob("*") if p.is_file()}
        self.assertTrue(packed)
        receipt = signature(self.run / "review_decision.json")
        self.assertNotEqual(self.resume("--rehearsal-review").returncode, 0)
        finished = self.resume("--approve-review")
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assert_delivery("operator")
        self.assertEqual(receipt, signature(self.run / "review_decision.json"))
        self.assertEqual(packed, {p: signature(p) for p in package.rglob("*") if p.is_file()})

    def test_incomplete_receipt_is_not_accepted_as_proof_of_approval(self):
        done = self.resume("--approve-review")
        self.assertEqual(done.returncode, 0, done.stderr)
        path = self.run / "review_decision.json"
        raw = path.read_bytes()
        receipt = read_json(path)
        del receipt["confirmed_at"]
        path.write_text(json.dumps(receipt), encoding="utf-8")
        self.assertNotEqual(self.resume("--approve-review").returncode, 0)
        path.write_bytes(raw)
        self.assertEqual(self.resume("--approve-review").returncode, 0)
