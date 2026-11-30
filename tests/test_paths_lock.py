import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import workflow


class ArtifactPaths(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.lock = workflow.RunLock(self.base / "active_run.lock", "run-a")
        self.lock.__enter__()
        self.addCleanup(self.lock.__exit__, None, None, None)
        self.run = workflow.Run(self.base / "runs", self.lock, "run-a")

    def test_nested_artifacts_are_relative_and_use_forward_slashes(self):
        name = r"selected\batch-01\item.json"
        self.run.write(name, {"status": "ready"})
        self.run.write(name, {"status": "confirmed"})
        target = self.run.directory / "selected" / "batch-01" / "item.json"
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["status"], "confirmed")
        self.assertEqual(workflow.relative_posix(name), "selected/batch-01/item.json")
        self.run.append(Path("previews") / "logs" / "run.log", "one")
        self.run.append("previews/logs/run.log", "two")
        self.assertEqual((self.run.directory / "previews/logs/run.log").read_bytes(), b"one\ntwo\n")
        self.assertFalse(list(self.run.directory.rglob("*.tmp")))

    def test_non_relative_or_ambiguous_names_rejected_before_directory_creation(self):
        for invalid in ("", ".", "new/../bad", "/absolute", "C:relative", r"C:\absolute",
                        r"\\host\share\file", "new/file:stream", "new/NUL.txt",
                        "new/trailing. ", "new//item", "new/a?b", "new/tab\tname"):
            with self.subTest(invalid=invalid), self.assertRaises((ValueError, RuntimeError, workflow.SetupError)):
                self.run.write(invalid, {})
        self.assertEqual(list(self.run.directory.iterdir()), [])

    def test_hardlinked_artifact_cannot_be_replaced_or_appended(self):
        outer = self.base / "protected.txt"
        outer.write_bytes(b"baseline")
        (self.run.directory / "selected").mkdir()
        linked = self.run.directory / "selected/data"
        os.link(outer, linked)
        for action in (lambda: self.run.write("selected/data", {}),
                       lambda: self.run.append("selected/data", "new")):
            with self.assertRaises((RuntimeError, workflow.SetupError)):
                action()
        self.assertEqual(outer.read_bytes(), b"baseline")
        self.assertTrue(linked.samefile(outer))

    def test_nested_directory_link_is_rejected(self):
        other = self.base / "outside"
        other.mkdir()
        parent = self.run.directory / "selected"
        parent.mkdir()
        alias = parent / "link"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(other), str(alias))
            self.addCleanup(alias.rmdir)
        else:
            alias.symlink_to(other, target_is_directory=True)
        with self.assertRaises((RuntimeError, workflow.SetupError)):
            self.run.append("selected/link/events.log", "line")
        self.assertEqual(list(other.iterdir()), [])

    def test_on_disk_token_change_stops_writes(self):
        with self.lock.path.open("r+b", buffering=0) as changed:
            changed.seek(1)
            changed.write(b'{"run_id":"other"}\n')
            changed.truncate()
        with self.assertRaises(RuntimeError):
            self.run.write("previews/new.json", {})
        self.assertEqual(list(self.run.directory.iterdir()), [])

    def test_lock_name_must_still_identify_held_file(self):
        # Windows normally prevents renaming an open lock. Check both name
        # lookup outcomes against real NTFS paths without altering sharing flags.
        different = self.base / "different.lock"
        different.write_bytes(b' {"run_id":"run-a"}\n')
        for lookup in (self.base / "missing.lock", different):
            with self.subTest(lookup=lookup), patch.object(self.lock, "path", lookup):
                with self.assertRaises(RuntimeError):
                    self.lock.require_owner()

    def test_explicit_release_and_reacquisition(self):
        if os.name == "nt":
            import msvcrt
            with patch.object(msvcrt, "locking", wraps=msvcrt.locking) as actual:
                self.lock.__exit__(None, None, None)
                self.assertTrue(any(call.args[1] == msvcrt.LK_UNLCK for call in actual.call_args_list))
        else:
            import fcntl
            with patch.object(fcntl, "flock", wraps=fcntl.flock) as actual:
                self.lock.__exit__(None, None, None)
                self.assertTrue(any(call.args[1] == fcntl.LOCK_UN for call in actual.call_args_list))
        with self.assertRaises(RuntimeError):
            self.lock.require_owner()
        with workflow.RunLock(self.base / "active_run.lock", "run-b") as following:
            following.require_owner()
