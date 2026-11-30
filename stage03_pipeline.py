"""Stage 03 backend: verified picks, one neutral sample, a preset and review JPGs."""
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import time

from PIL import Image

from agy_preset import generate_preset
from contract_validation import validate_artifact
from pixelcake_basic import basic_args
from process_runner import run_with_heartbeat
from selection_cli import select_manifest
from workflow import path_overlaps, reject_link_chain, relative_posix, require_same_regular_file


def _configured_path(value, project):
    path = Path(value).expanduser()
    return path if path.is_absolute() else project / path


def _executable(value, project):
    resolved = shutil.which(os.fspath(value))
    return Path(resolved) if resolved else _configured_path(value, project)


def stage03_settings(args, roots, lock, config):
    """Resolve tools and budgets for this run from the validated configuration."""
    project = roots.parent
    paths = config["paths"]
    origin = _configured_path(args.input_dir or paths["input_dir"], project)
    reject_link_chain(origin.absolute())
    origin = origin.resolve(strict=True)
    if not origin.is_dir() or path_overlaps(roots.resolve(), origin) or path_overlaps(lock, origin):
        raise ValueError("输入须为独立原片目录，不能覆盖 runs 或锁文件")
    selector = _configured_path(args.selector or paths["momo_entry"], project)
    if not selector.exists():
        raise ValueError("请用 --selector 指定已安装选片引擎，或在 paths.momo_entry 中配置其路径")
    pixelcake = _executable(args.pixelcake_cli or paths["pixelcake_cli"], project)
    if not pixelcake.is_file():
        raise ValueError("请用 --pixelcake-cli 指定可执行文件")
    agy = args.agy_cli or paths.get("agy_cli") or shutil.which("agy")
    if not agy and os.name == "nt":
        agy = Path.home() / "AppData/Local/agy/bin/agy.exe"
    agy = _executable(agy or "agy", project)
    configured = config["runtime"]["step_timeouts_seconds"]
    overrides = {
        "selection_timeout": (args.selection_timeout, "selection"),
        "preview_timeout": (args.preview_timeout, "preview_item"),
        "batch_timeout": (args.batch_timeout, "preview_batch"),
    }
    limits = {key: configured[stage] if value is None else value
              for key, (value, stage) in overrides.items()}
    if any(not math.isfinite(v) or not 0 < v <= 86400 for v in limits.values()):
        raise ValueError("运行时限须为 0 到 86400 之间的有限正秒数")
    return dict(input_dir=origin, selector=selector, pixelcake=pixelcake, agy=agy,
                model=args.agy_model or config.get("model", {}).get("model") or "gemini-3.8-flash-medium",
                preset_timeout=configured["preset"], max_selected=config["runtime"]["max_selected"],
                **limits)


def _verified_sources(run, manifest):
    """Render only verified copies under this run, never a path supplied by a model."""
    validate_artifact("selection_manifest", manifest)
    if manifest["run_id"] != run.run_id or manifest["dry_run"] or not manifest["selected"]:
        raise ValueError("选片清单为空或与本次真实运行不匹配")
    paths = {}
    seen_paths = set()
    for item in manifest["selected"]:
        name = relative_posix(item["copied_relative_path"])
        if not name.startswith("selected/"):
            raise ValueError("入选副本必须位于本次 selected 目录")
        path = run.target(name)
        if item["photo_id"] in paths or path in seen_paths:
            raise ValueError("选片清单包含重复的照片 ID 或副本路径")
        with path.open("rb") as stream:
            require_same_regular_file(path, stream)
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            require_same_regular_file(path, stream)
            if digest != item["sha256"]:
                raise ValueError("入选副本的 SHA-256 与清单不符")
        seen_paths.add(path)
        paths[item["photo_id"]] = path
    return paths


def _render(run, exe, source, relative_out, args, timeout):
    """Publish only complete, decodable JPEG output within the run directory."""
    final = run.target(relative_out)
    if final.exists():
        raise FileExistsError(final)
    started = time.monotonic()
    fd, tmp_name = tempfile.mkstemp(dir=final.parent, prefix=".partial-", suffix=".jpg")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        cmd = [str(exe), "--input", str(source), "--output", str(tmp), "--max-edge", "1024", *args]
        result = run_with_heartbeat(cmd, cwd=run.directory, output_dir=run.directory,
                                    timeout=timeout, heartbeat=lambda: run.state("heartbeat"))
        if result.returncode:
            raise RuntimeError(f"PixelCake 退出码 {result.returncode}: {result.stderr[-500:]}")
        with Image.open(tmp) as image:
            if image.format != "JPEG" or max(image.size) > 1024:
                raise ValueError(f"预览格式或长边像素数无效: {image.format} {image.size}")
            width, height = image.size
            image.load()
        run.target(tmp.relative_to(run.directory).as_posix())
        os.replace(tmp, run.target(relative_out))
        seconds = time.monotonic() - started
        record = dict(output=relative_out, seconds=seconds, width=width, height=height,
                      max_edge=1024, source=source.relative_to(run.directory).as_posix(),
                      adjustment_args=args, exit_code=result.returncode)
        run.append("render_events.jsonl", json.dumps(record, ensure_ascii=False))
        return record
    finally:
        if tmp.exists():
            tmp.unlink()


def execute_stage03(run, options):
    run.base["dry_run"] = False
    run.state("stage_start")
    beat = lambda: run.state("heartbeat")
    manifest = select_manifest(run, options["input_dir"], selector=options["selector"],
                               timeout=options["selection_timeout"], max_selected=options["max_selected"],
                               heartbeat=beat)
    sources = _verified_sources(run, manifest)
    run.progress = 0.2
    run.state("stage_finish")
    run.stage = "preset"
    run.state("stage_start")
    # In a mixed group, sample its most represented scene. Manifest order breaks ties.
    rows = manifest["selected"]
    scene_counts = manifest["scene_stats"]["counts"]
    sample = max(rows, key=lambda item: scene_counts.get(item["scene"], 0))
    sample_rel = "samples/zero.jpg"
    sample_info = _render(run, options["pixelcake"], sources[sample["photo_id"]],
                          sample_rel, [], options["preview_timeout"])
    run.write("sample.json", {"photo_id": sample["photo_id"], **sample_info})
    preset, diagnostic = generate_preset(
        run.run_id, run.target(sample_rel), manifest["scene_stats"], manifest["face_stats"],
        agy_exe=options["agy"], model=options["model"], timeout=options["preset_timeout"],
        work_dir=run.directory, heartbeat=beat)
    validate_artifact("preset", preset)
    if preset["run_id"] != run.run_id or preset["dry_run"]:
        raise ValueError("模型预设与本次真实运行不匹配")
    run.write("preset.json", preset)
    run.write("agy_diagnostics.json", diagnostic)
    run.progress = 0.4
    run.state("stage_finish")
    run.stage = "preview"
    run.state("stage_start")
    flags = basic_args(preset)
    previews = []
    batch_start = time.monotonic()
    for index, row in enumerate(rows, 1):
        remaining = options["batch_timeout"] - (time.monotonic() - batch_start)
        if remaining <= 0:
            raise TimeoutError("预览批次已超过本次总时限")
        rel = f"previews/{index:04d}.jpg"
        rendered = _render(run, options["pixelcake"], sources[row["photo_id"]], rel,
                           flags, min(remaining, options["preview_timeout"]))
        previews.append(dict(photo_id=row["photo_id"], preview_relative_path=rel,
                             width=rendered["width"], height=rendered["height"],
                             seconds=rendered["seconds"]))
        run.progress = 0.4 + 0.2 * index / len(rows)
    sample_final = next(item["preview_relative_path"] for item in previews
                        if item["photo_id"] == sample["photo_id"])
    batch_seconds = time.monotonic() - batch_start
    if batch_seconds >= options["batch_timeout"]:
        raise TimeoutError("预览批次已超过本次总时限")
    run.write("preview_manifest.json", {"items": previews, "sample_photo_id": sample["photo_id"],
              "sample_relative_path": sample_rel, "sample_preview_relative_path": sample_final,
              "preset_source": preset["source"],
              "degraded": preset["degraded"], "batch_seconds": batch_seconds})
    run.progress = 0.6
    run.state("stage_finish", "awaiting_review")
