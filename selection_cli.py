"""Headless adapter for the installed Momo v3 selector and its YuNet detector."""
import argparse
from collections import Counter
import hashlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import stat
import sys
from uuid import uuid4

from process_runner import run_with_heartbeat
from workflow import Run, RunLock, path_overlaps, reject_link_chain, relative_posix, require_same_regular_file

CORE = "1113_photo_core_v3.py"
FACES = "momo_faces.py"
DETECTOR = "face_detection_yunet_2023mar.onnx"
MODEL_LIST = "1117_模型清单_v1.json"


def signature(path):
    reject_link_chain(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Expected a single-link regular file: {path}")
    return [info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino]


def choose(core, records, marks):
    if marks is not None:
        if not isinstance(marks, dict):
            raise ValueError("Expected a Momo selection.json object")
        selected = {}
        for row in records:
            choice = marks.get(row["id"], {})
            if not isinstance(choice, dict) or type(choice.get("selected", False)) is not bool:
                raise ValueError("Invalid selection.json mark for " + row["id"])
            if choice.get("selected", False):
                selected[row["id"]] = "operator_mark"
        return selected
    by_id = {row["id"]: row for row in records}
    selected = {}
    for ids in core.burst_groups(records):
        if len(ids) == 1:
            selected[ids[0]] = "singleton"
        else:
            cover = core.burst_cover([by_id[ident] for ident in ids])
            selected[cover["id"]] = "burst_cover"
    return selected


def union_ratio(boxes, width, height):
    """Area of the exact union of in-frame xywh rectangles, divided by image area."""
    events = []
    for i, (x, y, w, h) in enumerate(boxes):
        if not all(math.isfinite(v) for v in (x, y, w, h)):
            raise ValueError("Nonfinite face box")
        x1, y1 = max(0, x), max(0, y)
        x2, y2 = min(width, x + w), min(height, y + h)
        if x1 < x2 and y1 < y2:
            events.extend([(x1, 1, i, y1, y2), (x2, -1, i, y1, y2)])
    area = 0
    previous_x = 0
    active = {}
    for x, change, i, y1, y2 in sorted(events):
        if x > previous_x and active:
            vertical = end = 0
            for lo, hi in sorted(active.values()):
                vertical += max(0, hi - max(end, lo))
                end = max(end, hi)
            area += vertical * (x - previous_x)
        if change == 1:
            active[i] = (y1, y2)
        else:
            active.pop(i)
        previous_x = x
    return min(1.0, area / (width * height))


def face_summary(rows):
    known = [row["face_area_ratio"] for row in rows if row["face_area_ratio"] is not None]
    scenes = {"total_selected": len(rows), "counts": dict(Counter(row["scene"] for row in rows))}
    faces = {"with_face": sum((row["face_count"] or 0) > 0 for row in rows),
             "with_unknown_ratio": len(rows) - len(known),
             "mean_area_ratio": sum(known) / len(known) if known else None}
    return scenes, faces


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def oriented_preview(core, record):
    """Use the GUI's companion preference and correct RAW rotation if the JPEG lacks it."""
    for name in sorted(record["sources"], key=lambda value: Path(value).suffix.lower() in core.RAW):
        path = Path(name)
        signature(path)
        try:
            image, captured = core.read_preview(path)
        except Exception as exc:
            last_error = exc
            continue
        if path.suffix.lower() in core.RAW:
            try:
                with core.rawpy.imread(str(path)) as raw:
                    flip = raw.sizes.flip
                    thumb = raw.extract_thumb()
                    tag = None
                    if thumb.format == core.rawpy.ThumbFormat.JPEG:
                        with core.Image.open(io.BytesIO(thumb.data)) as embedded:
                            tag = embedded.getexif().get(274)
                    operations = {3: core.Image.Transpose.ROTATE_180, 5: core.Image.Transpose.ROTATE_90,
                                  6: core.Image.Transpose.ROTATE_270}
                    # A physically rotated embedded raster can have no EXIF tag.
                    already_swapped = ((raw.sizes.width > raw.sizes.height) != (image.width > image.height))
                    if tag in (None, 1) and flip in operations and (flip == 3 or not already_swapped):
                        fixed = image.transpose(operations[flip])
                        image.close()
                        image = fixed
            except BaseException:
                image.close()
                raise
        return image, captured
    raise ValueError("Unable to decode " + record["relative"]) from last_error


def prepare_burst(core, row):
    image, captured = oriented_preview(core, row)
    with image:
        row.update(core.technical_metrics(image))
        row.update(width=image.width, height=image.height, taken_at=captured, status="ready")
        image.thumbnail((560, 420), core.Image.Resampling.LANCZOS)
        # The desktop computes its similarity descriptor from this JPEG rendition.
        with io.BytesIO() as buffer:
            image.save(buffer, format="JPEG", quality=84)
            buffer.seek(0)
            with core.Image.open(buffer) as preview:
                row.update(core.burst_feature(preview))


def init_faces(engine):
    import cv2
    import numpy as np
    settings = load_module(engine / FACES, "momo_face_settings")
    model_path = engine / "models" / DETECTOR
    weights = model_path.read_bytes()
    actual = hashlib.sha256(weights).hexdigest()
    inventory = json.loads((model_path.parent / MODEL_LIST).read_text(encoding="utf-8"))
    if not any(row["name"] == DETECTOR and row["sha256"] == actual for row in inventory):
        raise ValueError("Momo detector SHA-256 mismatch")
    cv2.setNumThreads(2)
    detector = cv2.FaceDetectorYN_create(
        "onnx", np.frombuffer(weights, dtype=np.uint8), np.array([], dtype=np.uint8),
        (320, 320), settings.DETECTION_CONFIDENCE, settings.DETECTION_NMS)
    return detector, settings, actual


def measure_faces(image, detector, settings):
    import cv2
    import numpy as np
    bgr = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)
    h, w = bgr.shape[:2]
    scale = min(1, settings.DETECTION_MAX / max(h, w))
    if scale < 1:
        bgr = cv2.resize(bgr, (max(1, round(w * scale)), max(1, round(h * scale))))
    h, w = bgr.shape[:2]
    detector.setInputSize((w, h))
    _, found = detector.detect(bgr)
    boxes = [] if found is None else [tuple(map(float, face[:4])) for face in found]
    return len(boxes), union_ratio(boxes, w, h)


def supported_sources(folder, suffixes):
    def raise_error(error):
        raise error
    for directory, children, names in os.walk(folder, followlinks=False, onerror=raise_error):
        for child in children:
            reject_link_chain(Path(directory) / child)
        for name in names:
            if Path(name).suffix.lower() in suffixes:
                path = Path(directory) / name
                signature(path)
                yield path


def read_choices(engine, folder, explicit):
    key = hashlib.sha256(str(folder).casefold().encode("utf-8")).hexdigest()[:16]
    # The installed GUI shortcut passes its parent sessions directory explicitly.
    cache = engine.parent / "sessions"
    if not cache.is_dir():
        cache = engine / "sessions"
    candidates = [explicit] if explicit else [cache / key / "selection.json"]
    existing = []
    for path in candidates:
        reject_link_chain(path)
        if path.exists():
            signature(path)
            existing.append(path)
    if explicit and not existing:
        raise FileNotFoundError(explicit)
    if not existing:
        return None, None
    data = existing[0].read_bytes()
    choices = json.loads(data)
    if not isinstance(choices, dict):
        raise ValueError("Expected a Momo selection.json object")
    return choices, hashlib.sha256(data).hexdigest()


def _selection_limit(value):
    if value is None:
        from workflow import load_setup
        _, _, runtime = load_setup(Path(__file__).with_name("config.yaml"))
        value = runtime["max_selected"]
    if type(value) is not int or value < 1:
        raise ValueError("max_selected must be a positive integer")
    return value


def analyze(folder, engine, choices_file=None, *, max_selected=None):
    max_selected = _selection_limit(max_selected)
    core = load_module(engine / CORE, "momo_installed_selector")
    records = core.scan_files(folder, supported_sources(folder, core.NORMAL | core.RAW))
    marks, marks_hash = read_choices(engine, folder, choices_file)
    signatures = {}
    for row in records:
        signatures[row["id"]] = signature(Path(row["sources"][0]))
        if marks is None:
            prepare_burst(core, row)
    picks = choose(core, records, marks)
    candidates = [row for row in records if row["id"] in picks]
    if marks is not None and len(candidates) > max_selected:
        raise ValueError(f"人工勾选 {len(candidates)} 张，超过 max_selected={max_selected}。请调整选片。")
    selected = []
    errors = {}
    detector, settings, model_hash = init_faces(engine)
    for row in candidates[:max_selected]:
        ident = row["id"]
        image, _ = oriented_preview(core, row)
        with image:
            try:
                count, ratio = measure_faces(image, detector, settings)
            except Exception as exc:
                count = ratio = None
                errors[ident] = f"{type(exc).__name__}: {exc}"
        scene = "group" if count and count > 1 else "portrait" if count == 1 else "unknown"
        selected.append({"photo_id": ident, "relative_input_path": relative_posix(row["relative"]),
                         "signature": signatures[ident], "face_count": count, "face_area_ratio": ratio,
                         "scene": scene})
    engine_info = {CORE: {"version": core.VERSION, "sha256": hashlib.sha256((engine / CORE).read_bytes()).hexdigest()},
                   FACES: {"version": settings.FACE_VERSION, "sha256": hashlib.sha256((engine / FACES).read_bytes()).hexdigest()},
                   DETECTOR: {"sha256": model_hash}}
    return {"selected": selected, "diagnostics": {"engine": engine_info, "frame_count": len(records),
            "policy": "operator_marks" if marks is not None else "native_burst_covers_and_singletons",
            "candidate_count": len(candidates), "selected_count": len(selected), "max_selected": max_selected,
            "choices_sha256": marks_hash, "selection_reasons": {row["photo_id"]: picks[row["photo_id"]] for row in selected},
            "face_errors": errors,
            "scene_source": "one detected face=portrait; multiple=group; otherwise unknown"}}


def copy_verified(run, origin, relative, expected):
    relative = relative_posix(relative)
    if relative.startswith("."):
        raise ValueError("Input path is outside the selection contract")
    source = origin / relative
    if signature(source) != expected:
        raise ValueError(f"Input changed after selection: {relative}")
    copied_relative = f"selected/{relative}"
    dest = run.target(copied_relative)
    digest = hashlib.sha256()
    identity = None
    try:
        with source.open("rb") as incoming:
            require_same_regular_file(source, incoming)
            with dest.open("xb") as out:
                identity = os.fstat(out.fileno())
                for block in iter(lambda: incoming.read(1024 * 1024), b""):
                    digest.update(block)
                    out.write(block)
                out.flush()
                os.fsync(out.fileno())
                require_same_regular_file(dest, out)
                require_same_regular_file(source, incoming)
                if signature(source) != expected:
                    raise ValueError(f"Input changed during copy: {relative}")
        run.lock.require_owner()
        with dest.open("rb") as reread:
            require_same_regular_file(dest, reread)
            verify = hashlib.sha256()
            for block in iter(lambda: reread.read(1024 * 1024), b""):
                verify.update(block)
            require_same_regular_file(dest, reread)
        if verify.digest() != digest.digest():
            raise OSError(f"Copy verification failed: {relative}")
    except BaseException:
        # Remove only this attempt's newly created entry, never an existing target.
        if identity is not None:
            run.target(copied_relative)
            if dest.exists() and os.path.samestat(dest.lstat(), identity):
                dest.unlink()
        raise
    return copied_relative, digest.hexdigest()


def select_manifest(run, input_dir, *, selector, timeout, heartbeat, max_selected=None, python=None, choices=None):
    from contract_validation import validate_artifact
    max_selected = _selection_limit(max_selected)
    run.lock.require_owner()
    origin, selector = Path(input_dir).absolute(), Path(selector).absolute()
    reject_link_chain(origin)
    reject_link_chain(selector)
    if not origin.is_dir() or path_overlaps(origin.resolve(), run.directory.resolve()):
        raise ValueError("Expected an input directory separate from the active run")
    engine = selector if selector.is_dir() else selector.parent
    if not selector.exists() or not (engine / CORE).is_file():
        raise FileNotFoundError(f"Expected installed Momo engine {engine / CORE}")
    executable = (Path(python).absolute() if python else engine / ".venv" / "Scripts" / "python.exe")
    command = [str(executable), "-X", "utf8", "-B", str(Path(__file__).resolve()), "--worker",
               "--selector", str(engine), "--input-dir", str(origin), "--worker-max-selected", str(max_selected)]
    if choices:
        command.extend(["--choices", str(Path(choices).absolute())])
    result = run_with_heartbeat(command, heartbeat=heartbeat, timeout=timeout, cwd=run.directory,
                                output_dir=run.directory)
    if result.returncode:
        raise RuntimeError(f"Momo selector failed ({result.returncode}): {result.stderr.strip()[-1800:]}")
    report = json.loads(result.stdout)
    rows = report["selected"]
    if len(rows) > max_selected:
        raise ValueError(f"入选 {len(rows)} 张，超过 max_selected={max_selected}。请减少选片后重试。")
    for row in rows:
        path, digest = copy_verified(run, origin, row["relative_input_path"], row.pop("signature"))
        row.update(sha256=digest, copied_relative_path=path, copy_verified=True)
    scenes, faces = face_summary(rows)
    manifest = {**run.base, "dry_run": False, "selected": rows, "scene_stats": scenes, "face_stats": faces}
    validate_artifact("selection_manifest", manifest)
    run.write("selection-evidence.json", {"dry_run": False, **report["diagnostics"]})
    run.write("selection_manifest.json", manifest)
    return manifest


def main():
    parser = argparse.ArgumentParser(description="Export a verified headless selection using the installed Momo engine")
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--selector", type=Path, required=True, help="Momo install directory or installed entry script")
    parser.add_argument("--choices", type=Path, help="Explicit operator selection.json for this input")
    parser.add_argument("--python", type=Path, help="Interpreter with the installed Momo dependencies")
    parser.add_argument("--timeout", type=float, help="Override the configured selection deadline in seconds")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--worker-max-selected", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    from workflow import load_setup
    project = Path(__file__).resolve().parent
    if args.worker:
        report = analyze(args.input_dir.resolve(), args.selector, args.choices,
                         max_selected=args.worker_max_selected)
        print(json.dumps(report, allow_nan=False))
        return
    if args.worker_max_selected is not None:
        parser.error("--worker-max-selected is an internal worker option")
    _, _, runtime = load_setup(project / "config.yaml")
    timeout = args.timeout if args.timeout is not None else runtime["step_timeouts_seconds"]["selection"]
    origin = args.input_dir.absolute()
    reject_link_chain(origin)
    if not origin.is_dir() or path_overlaps(origin.resolve(), project / "runs") or (project / "active_run.lock").is_relative_to(origin.resolve()):
        parser.error("Input directory would overlap the project lock or output")
    run_id = str(uuid4())
    with RunLock(project / "active_run.lock", run_id) as lock:
        run = Run(project / "runs", lock, run_id)
        run.base["dry_run"] = False
        def tick():
            lock.require_owner()
            print("selection heartbeat", file=sys.stderr, flush=True)
        select_manifest(run, origin, selector=args.selector, timeout=timeout, heartbeat=tick,
                        max_selected=runtime["max_selected"], python=args.python, choices=args.choices)
        print(run.target("selection_manifest.json"))


if __name__ == "__main__":
    main()
