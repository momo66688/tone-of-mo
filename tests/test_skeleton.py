import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
STAGES = ["selection", "preset", "preview", "review", "handoff"]


class Skeleton(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.config = self.project / "test.yaml"
        cfg = json.loads((PROJECT / "config.yaml").read_text(encoding="utf-8"))
        self.cfg = cfg
        self.save_config()

    def save_config(self):
        self.config.write_text(json.dumps(self.cfg), encoding="utf-8")

    def command(self, *args):
        return [sys.executable, "-B", str(PROJECT / "workflow.py"),
                "--config", str(self.config), "--dry-run", *args]

    def run_mock(self, *args):
        return subprocess.run(self.command(*args), capture_output=True, text=True,
                              encoding="utf-8", timeout=20)

    def runs(self):
        return sorted(p for p in (self.project / "runs").iterdir() if p.is_dir())

    def events(self, run):
        return [json.loads(line) for line in (run / "events.jsonl").read_text(
            encoding="utf-8").splitlines()]

    def test_success_five_steps_and_run_isolation(self):
        for _ in range(2):
            r = self.run_mock()
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.runs()), 2)
        for run in self.runs():
            es = self.events(run)
            self.assertEqual([e["stage"] for e in es if e["event"] == "stage_start"], STAGES)
            self.assertEqual([e["stage"] for e in es if e["event"] == "stage_finish"], STAGES)
            self.assertEqual({e["run_id"] for e in es}, {run.name})
            for stem in ("job_state", "selection_manifest", "preset", "delivery_manifest"):
                payload = json.loads((run / (stem + ".json")).read_text(encoding="utf-8"))
                self.assertEqual(payload["run_id"], run.name)
                self.assertFalse(list(run.glob("*.tmp")))
            state = json.loads((run / "job_state.json").read_text(encoding="utf-8"))
            self.assertEqual((state["status"], state["progress"]), ("succeeded", 1.0))
            self.assertTrue((run / "main.log").is_file())

    def test_real_lock_and_heartbeat_and_failure_release(self):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        with subprocess.Popen(self.command("--step-seconds", "2.4", "--fail-stage", "selection"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", env=env) as p:
            try:
                until = time.monotonic() + 6
                while time.monotonic() < until:
                    if list((self.project / "runs").glob("*/job_state.json")):
                        break
                    if p.poll() is not None:
                        self.fail(p.communicate()[1])
                    time.sleep(0.025)
                denied = self.run_mock()
                self.assertEqual(denied.returncode, 2, denied.stderr)
                _, error = p.communicate(timeout=8)
                self.assertEqual(p.returncode, 1, error)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.communicate()
        (run,) = self.runs()
        es = self.events(run)
        self.assertTrue(any(e["event"] == "heartbeat" and e["stage"] == "selection" for e in es))
        state = json.loads((run / "job_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "failed")
        self.assertTrue(state["error_human_hint"])
        self.assertEqual(self.run_mock().returncode, 0)

    def test_runs_cannot_escape_or_overlap_input(self):
        for bad in ("../outside", "other", "runs/deeper"):
            self.cfg["paths"]["runs_dir"] = bad
            self.save_config()
            self.assertEqual(self.run_mock().returncode, 2)
        self.cfg["paths"]["runs_dir"] = "runs"
        for bad in (".", "runs", "runs/originals"):
            self.cfg["paths"]["input_dir"] = bad
            self.save_config()
            self.assertEqual(self.run_mock().returncode, 2)
        self.assertFalse((self.project / "runs").exists())


if __name__ == "__main__":
    unittest.main()
