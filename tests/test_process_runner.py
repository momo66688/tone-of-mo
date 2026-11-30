import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

import process_runner as runner
import workflow


class ProcessRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_child(self, source, **options):
        return runner.run_with_heartbeat(
            [sys.executable, "-B", "-c", source], cwd=self.root, output_dir=self.root,
            **{"timeout": 15, "heartbeat": lambda: None, **options})

    def test_subprocess_heartbeat_cwd_exit_code_and_large_dual_streams(self):
        beats = []
        result = self.run_child(
            "import os,sys,time; "
            "sys.stdout.buffer.write(b'x'*600000 + '\\u6d4b\\u8bd5'.encode('gbk')); "
            "sys.stderr.buffer.write(b'y'*500000 + '\\u8272\\u6e29'.encode('utf-8')); "
            "open('cwd.txt','w').close(); time.sleep(2.4); sys.exit(4)",
            heartbeat=lambda: beats.append(time.monotonic()))
        self.assertEqual(result.returncode, 4)
        self.assertEqual(result.stdout, "x" * 600000 + "\u6d4b\u8bd5")
        self.assertEqual(result.stderr, "y" * 500000 + "\u8272\u6e29")
        self.assertGreaterEqual(len(beats), 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["cwd.txt"])

    def test_memory_capture_drains_both_streams_without_creating_files(self):
        beats = []
        source = (
            "import sys,time; "
            "sys.stdout.buffer.write(b'x'*600000 + '测试'.encode('gbk')); "
            "sys.stderr.buffer.write(b'y'*600000 + '色温'.encode('utf-8')); "
            "time.sleep(0.35); sys.exit(9)"
        )
        with patch.object(runner.tempfile, "TemporaryFile", side_effect=AssertionError("disk capture")):
            result = self.run_child(source, memory_output=True, interval=0.05,
                                    heartbeat=lambda: beats.append(time.monotonic()))
        self.assertEqual(result.returncode, 9)
        self.assertEqual(result.stdout, "x" * 600000 + "测试")
        self.assertEqual(result.stderr, "y" * 600000 + "色温")
        self.assertGreaterEqual(len(beats), 2)
        self.assertFalse(list(self.root.iterdir()))

    def test_memory_capture_enforces_deadline_despite_output(self):
        source = ("import sys,time; print('start', flush=True); "
                  "sys.stderr.buffer.write(b'y'*250000); sys.stderr.flush(); "
                  "time.sleep(2); open('survived', 'w').close()")
        with self.assertRaises(TimeoutError), patch.object(
                runner.tempfile, "TemporaryFile", side_effect=AssertionError("disk capture")):
            self.run_child(source, timeout=0.4, interval=0.05, memory_output=True)
        self.assertFalse(list(self.root.iterdir()))

    def test_subprocess_malformed_output_remains_readable(self):
        result = self.run_child("import sys; sys.stdout.buffer.write(b'prefix\\xff')")
        self.assertIn("prefix", result.stdout)
        self.assertIn("\ufffd", result.stdout)

    def test_mock_uses_same_deadline_and_heartbeat(self):
        beats = []
        self.assertIsNone(runner.run_with_heartbeat(
            mock_seconds=0.16, timeout=1, interval=0.05, heartbeat=lambda: beats.append(1)))
        self.assertGreaterEqual(len(beats), 2)
        with self.assertRaises(TimeoutError):
            runner.run_with_heartbeat(mock_seconds=3, timeout=0.12, interval=0.05,
                                      heartbeat=lambda: None)

    def test_timeout_terminates_parent_and_grandchild(self):
        # Each marker represents a process from this test alone.
        nested = ("import os,time; from pathlib import Path; "
                  "Path('desc-pid').write_text(str(os.getpid())); time.sleep(3); "
                  "Path('survived').touch()")
        parent = ("import os,subprocess,sys,time; from pathlib import Path; "
                  "Path('parent-pid').write_text(str(os.getpid())); "
                  f"subprocess.Popen([sys.executable, '-B', '-c', {nested!r}]); time.sleep(8)")
        with self.assertRaises(TimeoutError):
            self.run_child(parent, timeout=1.3)
        self.assertTrue((self.root / "desc-pid").is_file())
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            for name in ("parent-pid", "desc-pid"):
                pid = int((self.root / name).read_text())
                handle = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
                if handle:
                    try:
                        self.assertEqual(k32.WaitForSingleObject(handle, 2000), 0, name)
                    finally:
                        k32.CloseHandle(handle)
                else:
                    self.assertEqual(ctypes.get_last_error(), 87, name)  # no such PID
        else:
            time.sleep(2.2)
            self.assertFalse((self.root / "survived").exists())

    def test_heartbeat_error_cancels_process(self):
        def cancel():
            raise RuntimeError("owner token stale")
        with self.assertRaisesRegex(RuntimeError, "owner token stale"):
            self.run_child("import time; time.sleep(1); open('orphan','w').close()",
                           interval=0.15, heartbeat=cancel)
        time.sleep(1.1)
        self.assertFalse((self.root / "orphan").exists())

    def test_gui_starts_outside_lock_with_no_inherited_project_lock(self):
        lock = workflow.RunLock(self.root / "active_run.lock", "one")
        cmd = [sys.executable, "-B", "-c", "import time; time.sleep(8)"]
        with lock:
            with self.assertRaises(RuntimeError):
                runner.launch_gui_after_unlock(cmd, lock=lock, cwd=self.root)
        process = runner.launch_gui_after_unlock(cmd, lock=lock, cwd=self.root)
        try:
            with workflow.RunLock(lock.path, "two") as next_owner:
                next_owner.require_owner()
                self.assertIsNone(process.poll())
        finally:
            process.terminate()
            process.wait(timeout=4)
