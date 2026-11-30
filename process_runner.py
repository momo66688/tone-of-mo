"""Time-limited CLI steps and explicit, post-lock GUI handoff."""

import math
import os
import signal
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path


def _decode_output(data):
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", errors="replace")


def _stop_tree(process):
    """Stop only the process started for this step and its descendants."""
    if os.name == "nt":
        if process.poll() is not None:
            return
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        try:
            result = subprocess.run(
                [str(taskkill), "/F", "/T", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=8, creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)
            if result.returncode and process.poll() is None:
                raise OSError(f"taskkill could not stop this process tree ({result.returncode})")
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=4)
    else:
        # Popen starts each owned CLI as a new session leader on POSIX.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=4)


def _wait(process, mock_seconds, started, interval, timeout, heartbeat, *, memory_output=False):
    deadline = started + timeout
    next_beat = started + interval
    finish = None if process is not None else started + mock_seconds
    while True:
        now = time.monotonic()
        if process is not None and not memory_output and process.poll() is not None:
            return
        if now >= deadline:
            raise TimeoutError(f"Step exceeded its {timeout:g} second timeout")
        if finish is not None and now >= finish:
            return
        if now >= next_beat:
            heartbeat()
            # Skip missed ticks if writing the heartbeat was slow.
            now = time.monotonic()
            next_beat += interval * max(1, math.floor((now - next_beat) / interval) + 1)
            continue
        wake = min(next_beat, deadline)
        if process is None:
            time.sleep(max(0, min(wake, finish) - now))
        else:
            try:
                wait_seconds = max(0, wake - now)
                if memory_output:
                    # Drain both pipes concurrently. Retrying after a tick preserves all bytes.
                    return process.communicate(timeout=wait_seconds)
                process.wait(timeout=wait_seconds)
            except subprocess.TimeoutExpired:
                pass


def run_with_heartbeat(command=None, *, heartbeat, timeout, interval=2.0,
                       mock_seconds=None, cwd=None, output_dir=None, memory_output=False):
    """Run one CLI (or one mock delay) with heartbeat callbacks and a monotonic deadline.

    The CLI returns a CompletedProcess with decoded stdout/stderr, including nonzero
    exits. By default each stream uses a temporary file in output_dir. Sensitive
    commands can select memory_output=True to capture both streams only in memory.
    """
    if not math.isfinite(interval) or interval <= 0 or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("interval and timeout must be positive finite numbers")
    if (command is None) == (mock_seconds is None):
        raise ValueError("specify exactly one of command or mock_seconds")
    if command is None and (not math.isfinite(mock_seconds) or mock_seconds < 0):
        raise ValueError("mock_seconds must be finite and nonnegative")
    started = time.monotonic()
    if command is None:
        _wait(None, mock_seconds, started, interval, timeout, heartbeat)
        return None

    with ExitStack() as captures:
        if memory_output:
            stdout = stderr = subprocess.PIPE
        else:
            stdout = captures.enter_context(tempfile.TemporaryFile(dir=output_dir))
            stderr = captures.enter_context(tempfile.TemporaryFile(dir=output_dir))
        process = subprocess.Popen(
            command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
            close_fds=True, start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        try:
            data = _wait(process, None, started, interval, timeout, heartbeat,
                         memory_output=memory_output)
        except BaseException:
            _stop_tree(process)
            if memory_output:
                # Finish the pipe readers after cancellation. A descendant that detached
                # before its parent exited must not keep the calling step waiting.
                try:
                    process.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            raise
        if not memory_output:
            stdout.seek(0)
            stderr.seek(0)
            data = stdout.read(), stderr.read()
        return subprocess.CompletedProcess(command, process.returncode,
                                           _decode_output(data[0]), _decode_output(data[1]))


def launch_gui_after_unlock(command, *, lock, cwd=None):
    """Launch a long-lived GUI only after leaving the supplied RunLock context."""
    if lock.handle is not None:
        raise RuntimeError("Release the run lock before starting the GUI")
    return subprocess.Popen(command, cwd=cwd, close_fds=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
