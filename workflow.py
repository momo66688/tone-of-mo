"""Run the five-step simulation or the stage 03 photographic preview backend."""
import argparse
import json
import math
import ntpath
import os
import stat
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from uuid import UUID, uuid4

from process_runner import run_with_heartbeat

STAGES = (
    ("selection", "选片"),
    ("preset", "定预设"),
    ("preview", "批量套预设出预览"),
    ("review", "人工分流确认"),
    ("handoff", "精修交接"),
)
LABELS = dict(STAGES)


class SetupError(Exception):
    pass


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def path_overlaps(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def reject_link(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    ):
        raise SetupError(f"拒绝符号链接或目录联接：{path}")


def relative_posix(name):
    """Validate a portable relative artifact name and serialize it with slashes."""
    raw = os.fspath(name).replace("\\", "/")
    parts = raw.split("/")
    for part in parts:
        if (part in ("", ".", "..") or part.endswith((" ", "."))
                or any(ord(char) < 32 or char in '<>:"|?*' for char in part)):
            raise ValueError(f"无效的相对路径：{name}")
        reserved = (ntpath.isreserved(part) if hasattr(ntpath, "isreserved")
                    else PureWindowsPath(part).is_reserved())
        if reserved:
            raise ValueError(f"拒绝 Windows 保留名：{part}")
    return PureWindowsPath(*parts).as_posix()


def reject_link_chain(path):
    for parent in reversed(path.parents):
        reject_link(parent)
    reject_link(path)


def require_same_regular_file(path, handle):
    """Bind an open handle to its current regular, single-link directory entry."""
    try:
        reject_link_chain(path)
        named = path.lstat()
        opened = os.fstat(handle.fileno())
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise RuntimeError(f"文件路径已改变：{path}") from exc
    if (not stat.S_ISREG(named.st_mode) or opened.st_nlink != 1
            or not os.path.samestat(named, opened)):
        raise RuntimeError(f"文件身份已改变或存在硬链接：{path}")


def load_setup(file):
    config = json.loads(file.read_text(encoding="utf-8"))
    if config["schema_version"] != 1:
        raise SetupError("不支持此配置版本")
    project = file.parent.resolve()
    paths = config["paths"]
    if paths["runs_dir"] != "runs":
        raise SetupError("输出根必须是配置文件旁的 runs，不能改到其他位置")
    roots = project / paths["runs_dir"]
    reject_link(roots)
    origin = (project / paths["input_dir"]).resolve()
    if path_overlaps(roots.resolve(), origin):
        raise SetupError("原片目录与 runs 不能重叠")
    lock = project / "active_run.lock"
    reject_link(lock)
    if lock.exists() and (not lock.is_file() or path_overlaps(lock.resolve(), origin)):
        raise SetupError("锁文件位置无效")
    if path_overlaps(lock, origin):
        raise SetupError("锁文件与原片目录不能重叠")
    runtime = config["runtime"]
    if runtime["heartbeat_seconds"] != 2:
        raise SetupError("本版要求每 2 秒记录心跳")
    timeouts = runtime["step_timeouts_seconds"]
    if "preview" in timeouts and not {"preview_item", "preview_batch"}.intersection(timeouts):
        # Older stage-01 configs had one preview budget for all uses.
        timeouts["preview_item"] = timeouts["preview_batch"] = timeouts.pop("preview")
        runtime.setdefault("max_selected", 10)
    if type(runtime.get("max_selected")) is not int or runtime["max_selected"] < 1:
        raise SetupError("max_selected 必须是正整数")
    stages = ("selection", "preset", "preview_item", "preview_batch", "review", "handoff")
    if any(type(timeouts.get(name)) not in (int, float) or not math.isfinite(timeouts[name])
           or not 0 < timeouts[name] <= 86400 for name in stages):
        raise SetupError("各阶段超时必须是有限的正数（秒）")
    return roots, lock, runtime


class RunLock:
    """Persistent lock file; the OS releases the byte lock when the process exits."""
    def __init__(self, path, run_id):
        self.path, self.run_id = path, run_id
        self.handle = None

    def __enter__(self):
        reject_link_chain(self.path)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
        self.handle = os.fdopen(fd, "r+b", buffering=0)
        try:
            if os.fstat(self.handle.fileno()).st_nlink != 1:
                raise SetupError("拒绝使用硬链接作为锁文件")
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            self.handle = None
            raise SetupError("已有运行占用单实例锁或锁不可用；未创建新运行") from exc
        except BaseException:
            self.handle.close()
            self.handle = None
            raise
        try:
            require_same_regular_file(self.path, self.handle)
            payload = json.dumps({"run_id": self.run_id, "pid": os.getpid()}).encode("ascii")
            self.handle.seek(0)
            self.handle.write(b" " + payload + b"\n")
            self.handle.truncate()
            os.fsync(self.handle.fileno())
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def require_owner(self):
        if self.handle is None:
            raise RuntimeError("运行锁已释放")
        require_same_regular_file(self.path, self.handle)
        self.handle.seek(1)
        try:
            token = json.load(self.handle)
        except (UnicodeError, ValueError) as exc:
            raise RuntimeError("运行锁令牌无效") from exc
        if not isinstance(token, dict) or token.get("run_id") != self.run_id:
            raise RuntimeError("run_id 锁令牌不匹配，停止旧运行写入")

    def __exit__(self, *_):
        handle = self.handle
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
            self.handle = None


class Run:
    def __init__(self, roots, lock, run_id, *, existing=False):
        if relative_posix(run_id) != run_id or "/" in run_id or lock.run_id != run_id:
            raise ValueError("运行目录必须匹配当前锁的单段 run_id")
        lock.require_owner()
        reject_link_chain(roots)
        self.directory = roots / run_id
        if existing:
            reject_link(self.directory)
            if not self.directory.is_dir():
                raise SetupError("找不到待恢复的运行目录")
        else:
            roots.mkdir(exist_ok=True)
            reject_link(roots)
            self.directory.mkdir(exist_ok=False)
        self.lock, self.run_id = lock, run_id
        self.stage, self.progress = STAGES[0][0], 0.0
        self.context = {}
        self.base = {"schema_version": 1, "run_id": run_id, "dry_run": True}

    def target(self, name):
        """Return a file under this run, creating only validated intermediate folders."""
        relative = Path(relative_posix(name))
        self.lock.require_owner()
        reject_link_chain(self.directory)
        parent = self.directory
        for part in relative.parts[:-1]:
            parent = parent / part
            reject_link(parent)
            parent.mkdir(exist_ok=True)
            reject_link(parent)
        path = parent / relative.name
        reject_link(path)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return path
        if not stat.S_ISREG(info.st_mode) or path.stat().st_nlink != 1:
            raise RuntimeError(f"产物必须是普通单链接文件：{path}")
        return path

    def write(self, name, value):
        path = self.target(name)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump({**self.base, **value}, f, ensure_ascii=False, indent=2, allow_nan=False)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(5):
                self.target(name)
                try:
                    os.replace(temp, path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.025 * (attempt + 1))
        finally:
            Path(temp).unlink(missing_ok=True)

    def append(self, name, line):
        path = self.target(name)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as file:
            self.lock.require_owner()
            require_same_regular_file(path, file)
            file.write(line + "\n")

    def state(self, event, status="running", hint=None):
        ts = utc()
        self.write("job_state.json", {"stage": self.stage, "status": status, "heartbeat_ts": ts,
                                      "progress": self.progress, "error_human_hint": hint})
        self.append("events.jsonl", json.dumps(
            {"run_id": self.run_id, "event": event, "stage": self.stage, "status": status,
             "heartbeat_ts": ts, "progress": self.progress, "error_human_hint": hint},
            ensure_ascii=False))
        label = {"stage_start": "开始", "heartbeat": "心跳", "stage_finish": "完成",
                 "run_finish": "全链路完成", "run_error": "异常"}[event]
        if status == "awaiting_review":
            label = "预览就绪，待人工确认"
        mode = "模拟" if self.base["dry_run"] else "实拍"
        line = f"{ts} [{mode}] {label} | {LABELS[self.stage]} | {self.progress:.0%} | run_id={self.run_id}"
        if hint:
            line += " | " + hint
        self.append("main.log", line)
        print(line, flush=True)

    def stub(self):
        # Future stage adapters plug in here; this phase has only in-memory fixtures.
        if self.stage == "selection":
            self.write("selection_manifest.json", {
                "selected": [{"photo_id": "mock-01", "relative_input_path": relative_posix("sample.CR3"),
                              "copied_relative_path": None, "sha256": None,
                              "copy_verified": False, "face_count": 1,
                              "face_area_ratio": 0.18, "scene": "portrait"}],
                "scene_stats": {"total_selected": 1, "counts": {"portrait": 1}},
                "face_stats": {"with_face": 1, "with_unknown_ratio": 0, "mean_area_ratio": 0.18},
            })
        elif self.stage == "preset":
            self.write("preset.json", {
                "schema_version": 1.1, "source": "mock", "degraded": False,
                "adjustments": {"exposure_ev": 0.5, "contrast": 0, "saturation": 0,
                                "wb_temp_shift": 0, "wb_tint_shift": 0, "vignette": 0,
                                "highlights": 0, "shadows": 0},
            })
        elif self.stage == "preview":
            self.write("mock-preview.json", {"photo_id": "mock-01", "image_rendered": False})
        elif self.stage == "review":
            self.context["review"] = {"decision": "retouch", "confirmed_by": "mock"}
        else:
            self.write("delivery_manifest.json", {
                "items": [{"photo_id": "mock-01", "preview_relative_path": relative_posix("mock-preview.json"),
                           "decision": self.context["review"]["decision"]}],
                "review": self.context["review"],
                "handoff": {"status": "simulated", "desktop_opened": False},
            })

    def execute(self, runtime, seconds, fail):
        for index, (stage, _) in enumerate(STAGES):
            self.stage = stage
            self.state("stage_start")
            run_with_heartbeat(mock_seconds=seconds, interval=runtime["heartbeat_seconds"],
                               timeout=runtime["step_timeouts_seconds"]["preview_batch" if stage == "preview" else stage],
                               heartbeat=lambda: self.state("heartbeat"))
            if stage == fail:
                raise RuntimeError("主动注入模拟错误")
            self.stub()
            self.progress = (index + 1) / len(STAGES)
            self.state("stage_finish")
        self.state("run_finish", "succeeded")


def main():
    parser = argparse.ArgumentParser(description="Momo 摄影 Agent：模拟五步，或生成实拍审片预览")
    parser.add_argument("--config", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="运行五步模拟")
    mode.add_argument("--stage03", action="store_true", help="选片、定预设、出预览，等待人工审核")
    mode.add_argument("--resume", metavar="RUN_ID", help="从已保存的审片状态恢复第 4、5 步")
    review = parser.add_mutually_exclusive_group()
    review.add_argument("--approve-review", dest="confirmed_by", action="store_const", const="operator",
                        help="操作员已签收这一批预览，交接所有入选原片")
    review.add_argument("--rehearsal-review", dest="confirmed_by", action="store_const", const="rehearsal",
                        help="彩排专用审片放行，保留独立的彩排签收标记")
    real = parser.add_argument_group("阶段 03 实拍")
    real.add_argument("--input-dir", type=Path, help="独立的 CR3 输入目录")
    real.add_argument("--selector", type=Path, help="Momo 选片引擎目录或脚本")
    real.add_argument("--pixelcake-cli", type=Path, help="PixelCake CLI 的路径")
    real.add_argument("--agy-cli", type=Path, help="agy CLI 的路径")
    real.add_argument("--agy-model", help="agy 模型标识")
    real.add_argument("--selection-timeout", type=float, help="本次选片时限（秒）")
    real.add_argument("--preview-timeout", type=float, help="本次每张显影时限（秒）")
    real.add_argument("--batch-timeout", type=float, help="本次整批套预设预览时限（秒）")
    parser.add_argument("--step-seconds", type=float, default=0.05)
    parser.add_argument("--fail-stage", choices=LABELS)
    args = parser.parse_args()
    if (args.resume is not None) != (args.confirmed_by is not None):
        parser.error("--resume 须与 --approve-review 或 --rehearsal-review 搭配使用")
    try:
        if not math.isfinite(args.step_seconds) or not 0 <= args.step_seconds <= 30:
            raise SetupError("--step-seconds 必须是 0 到 30 间的有限数值")
        root, lock_path, runtime = load_setup(args.config.resolve())
        if args.resume is not None:
            from stage03_resume import resume_after_review
            ident = UUID(args.resume)
            if ident.version != 4 or str(ident) != args.resume:
                raise SetupError("恢复只接受完整的小写 UUID v4")
            with RunLock(lock_path, args.resume) as lock:
                run = Run(root, lock, args.resume, existing=True)
                try:
                    resume_after_review(run, args.confirmed_by)
                except (ValueError, RuntimeError, KeyError, TypeError, OSError, SetupError) as error:
                    print(f"恢复未完成 | {args.resume} | {error}", file=sys.stderr)
                    return 1
            return 0
        options = None
        if args.stage03:
            from stage03_pipeline import execute_stage03, stage03_settings
            config = json.loads(args.config.read_text(encoding="utf-8"))
            config["runtime"] = runtime
            options = stage03_settings(args, root, lock_path, config)
        run_id = str(uuid4())
        with RunLock(lock_path, run_id) as lock:
            run = Run(root, lock, run_id)
            try:
                if options is None:
                    run.execute(runtime, args.step_seconds, args.fail_stage)
                else:
                    execute_stage03(run, options)
            except (Exception, KeyboardInterrupt) as exc:
                hint = ("模拟阶段超时；检查测试延迟与本阶段超时设置。" if isinstance(exc, TimeoutError)
                        else "模拟流程已停止；检查诊断日志后重新运行。")
                if args.stage03:
                    hint = ("阶段 03 超时，请查看本次显影或模型调用记录。" if isinstance(exc, TimeoutError)
                            else "阶段 03 已停止，请查看本次运行的 error.log。")
                detail = run.directory / "error.log"
                try:
                    run.append("error.log", traceback.format_exc().rstrip())
                    run.state("run_error", "cancelled" if isinstance(exc, KeyboardInterrupt)
                              else "failed", hint)
                except Exception:
                    print("异常状态未能写入；请检查运行目录和锁令牌。", file=sys.stderr)
                print(f"{LABELS[run.stage]} | {hint} | {detail}", file=sys.stderr)
                return 1
        return 0
    except (SetupError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"运行准备 | 检查配置与锁：{exc} | 未启动流程，无阶段日志", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
