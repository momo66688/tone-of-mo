"""Publish the reviewed local originals and preset without starting a renderer or GUI."""
from collections import Counter
from contextlib import contextmanager
import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import stat

from PIL import Image

from contract_validation import validate_artifact
from workflow import relative_posix, reject_link_chain, require_same_regular_file


ADJUSTMENT_KEYS = {"exposure_ev", "contrast", "saturation", "wb_temp_shift", "wb_tint_shift", "vignette"}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _relative(value):
    _require(isinstance(value, str) and relative_posix(value) == value, "Noncanonical relative path")
    return value


@contextmanager
def _regular(path):
    reject_link_chain(path)
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Expected single-link file: {path.name}")
    with path.open("rb") as handle:
        require_same_regular_file(path, handle)
        yield handle
        require_same_regular_file(path, handle)
        end = os.fstat(handle.fileno())
        _require((end.st_size, end.st_mtime_ns) == (info.st_size, info.st_mtime_ns),
                 f"File changed while reading: {path.name}")


def _pairs(pairs):
    data = dict(pairs)
    _require(len(data) == len(pairs), "Duplicate JSON key")
    return data


def _json_file(path):
    with _regular(path) as handle:
        raw = handle.read()
    return json.loads(raw, object_pairs_hook=_pairs), raw


def _digest(path):
    with _regular(path) as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _tree(directory, files, complete=True):
    """Match ordinary files and their exact ancestors, including otherwise empty directories."""
    reject_link_chain(directory)
    _require(stat.S_ISDIR(directory.lstat().st_mode), f"Expected directory: {directory.name}")
    expected_dirs = {p.as_posix() for name in files for p in PurePosixPath(name).parents if p.parts}
    found = set()
    dirs = set()
    def visit(base):
        for child in base.iterdir():
            reject_link_chain(child)
            name = child.relative_to(directory).as_posix()
            info = child.lstat()
            if stat.S_ISDIR(info.st_mode):
                _require(name in expected_dirs, f"Unexpected directory: {name}")
                dirs.add(name)
                visit(child)
            else:
                _require(name in files and stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                         f"Unexpected or linked file: {name}")
                found.add(name)
    visit(directory)
    if complete:
        _require(found == set(files) and dirs == expected_dirs, f"Incomplete tree: {directory.name}")


def _number(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def _expected(run, confirmed_by):
    run.lock.require_owner()
    directory = run.directory
    reject_link_chain(directory)
    _require(directory.name == run.run_id and confirmed_by in ("operator", "rehearsal"), "Invalid run or reviewer")
    selection, _ = _json_file(directory / "selection_manifest.json")
    preset, preset_bytes = _json_file(directory / "preset.json")
    previews, _ = _json_file(directory / "preview_manifest.json")
    validate_artifact("selection_manifest", selection)
    validate_artifact("preset", preset)
    for obj in (selection, preset, previews):
        _require(obj["dry_run"] is False and obj["run_id"] == run.run_id, "Foreign or simulated input manifest")
    adjustments = preset["adjustments"]
    _require(set(adjustments) == ADJUSTMENT_KEYS, "The delivered preset must have six basic adjustments")
    expected_keys = {"schema_version", "run_id", "dry_run", "items", "sample_photo_id", "sample_relative_path",
                     "sample_preview_relative_path", "preset_source", "degraded", "batch_seconds"}
    _require(set(previews) == expected_keys and type(previews["schema_version"]) is int
             and previews["schema_version"] == 1 and type(previews["items"]) is list
             and previews["preset_source"] == preset["source"] and previews["degraded"] is preset["degraded"]
             and _number(previews["batch_seconds"]), "Invalid preview manifest")
    selected = selection["selected"]
    stats = selection["scene_stats"]
    _require(selected and len(selected) == stats["total_selected"] == len(previews["items"]),
             "Selection and preview counts differ")
    _require(Counter(item["scene"] for item in selected) == Counter(stats["counts"]), "Incorrect scene counts")
    items = []
    originals = {}
    previews_by_id = {}
    seen_paths = set()
    for index, (item, preview) in enumerate(zip(selected, previews["items"]), 1):
        ident = item["photo_id"]
        relative = _relative(item["relative_input_path"])
        copied = _relative(item["copied_relative_path"])
        _require(item["copy_verified"] is True and copied == "selected/" + relative and
                 relative.casefold() not in seen_paths and ident not in previews_by_id, "Invalid selected item identity")
        seen_paths.add(relative.casefold())
        _require(set(preview) == {"photo_id", "preview_relative_path", "width", "height", "seconds"}
                 and preview["photo_id"] == ident and _number(preview["seconds"]), "Invalid preview identity")
        rel_preview = _relative(preview["preview_relative_path"])
        _require(rel_preview == f"previews/{index:04d}.jpg", "Unexpected preview path or ordering")
        dims = (preview["width"], preview["height"])
        _require(all(type(v) is int and 1 <= v <= 1024 for v in dims), "Invalid preview dimensions")
        with _regular(directory / rel_preview) as stream:
            with Image.open(stream) as image:
                _require(image.format == "JPEG" and image.size == dims, "Invalid JPEG or preview size")
                image.load()
        origin = directory / copied
        digest = _digest(origin)
        _require(digest == item["sha256"], "Selected original digest mismatch")
        originals["originals/" + relative] = (origin, digest)
        previews_by_id[ident] = rel_preview
        items.append(dict(photo_id=ident, original_relative_path="delivery/originals/" + relative,
                          sha256=digest, preview_relative_path=rel_preview, decision="deliver"))
    _require(previews["sample_photo_id"] in previews_by_id and previews["sample_relative_path"] == "samples/zero.jpg"
             and previews["sample_preview_relative_path"] == previews_by_id[previews["sample_photo_id"]],
             "Invalid sample identity")
    _tree(directory / "selected", {name.removeprefix("originals/") for name in originals})
    _tree(directory / "previews", {name.removeprefix("previews/") for name in previews_by_id.values()})
    manifest = dict(schema_version=1.1, run_id=run.run_id, dry_run=False, items=items,
                    review=dict(decision="deliver", confirmed_by=confirmed_by),
                    handoff=dict(status="not_required", desktop_opened=False),
                    preset_relative_path="delivery/preset.json",
                    preset_sha256=hashlib.sha256(preset_bytes).hexdigest(), adjustments=adjustments)
    validate_artifact("delivery_manifest", manifest)
    return manifest, originals, preset_bytes


def _encode(manifest):
    return (json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _check_package(directory, manifest, originals, preset_bytes):
    _tree(directory, set(originals) | {"preset.json", "delivery_manifest.json"})
    for name, (_, digest) in originals.items():
        _require(_digest(directory / name) == digest, f"Delivered original digest mismatch: {name}")
    with _regular(directory / "preset.json") as source:
        _require(source.read() == preset_bytes, "Delivered preset bytes differ from run preset")
    saved, raw = _json_file(directory / "delivery_manifest.json")
    validate_artifact("delivery_manifest", saved)
    _require(saved == manifest, "Published delivery manifest differs from this review")
    return raw


def _check_root(path, raw):
    with _regular(path) as handle:
        _require(handle.read() == raw, "Top-level manifest differs from the package manifest")


def validate_review_inputs(run, confirmed_by):
    """Verify the reviewed source files, preset and previews without publishing anything."""
    manifest, _, _ = _expected(run, confirmed_by)
    run.lock.require_owner()
    return manifest


def validate_existing_delivery(run, confirmed_by):
    """Strict read-only verification. Never create directories or repair a missing file."""
    manifest, originals, preset_bytes = _expected(run, confirmed_by)
    raw = _check_package(run.directory / "delivery", manifest, originals, preset_bytes)
    _check_root(run.directory / "delivery_manifest.json", raw)
    run.lock.require_owner()
    return manifest


def _stage_file(path, source, lock):
    """Resume a known staging file only when its entire prefix equals the source."""
    lock.require_owner()
    reject_link_chain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    reject_link_chain(path)
    if os.path.lexists(path):
        with _regular(path) as old:
            for chunk in iter(lambda: old.read(1024 * 1024), b""):
                _require(source.read(len(chunk)) == chunk, f"Unexpected staging contents: {path.name}")
        chunk = source.read(1024 * 1024)
        if not chunk:
            return
        mode = "ab"
    else:
        chunk = source.read(1024 * 1024)
        mode = "xb"
    with path.open(mode) as target:
        require_same_regular_file(path, target)
        while chunk:
            lock.require_owner()
            target.write(chunk)
            chunk = source.read(1024 * 1024)
        target.flush()
        os.fsync(target.fileno())
        require_same_regular_file(path, target)


def _publish(source, dest, lock):
    """The Windows same-volume rename fails if any destination entry already exists."""
    lock.require_owner()
    reject_link_chain(source)
    reject_link_chain(dest)
    if os.path.lexists(dest):
        raise FileExistsError(dest)
    os.rename(source, dest)


def build_delivery(run, confirmed_by):
    """Assemble or recover under the caller's run lock. Existing final files are immutable."""
    manifest, originals, preset_bytes = _expected(run, confirmed_by)
    directory = run.directory
    final = directory / "delivery"
    root_manifest = directory / "delivery_manifest.json"
    if not os.path.lexists(final):
        _require(not os.path.lexists(root_manifest), "Top-level manifest exists without a delivery package")
        stage = directory / ".delivery-stage"
        reject_link_chain(stage)
        stage.mkdir(exist_ok=True)
        _tree(stage, set(originals) | {"preset.json", "delivery_manifest.json"}, complete=False)
        for name, (origin, _) in originals.items():
            with _regular(origin) as source:
                _stage_file(stage / name, source, run.lock)
        _stage_file(stage / "preset.json", io.BytesIO(preset_bytes), run.lock)
        _stage_file(stage / "delivery_manifest.json", io.BytesIO(_encode(manifest)), run.lock)
        _check_package(stage, manifest, originals, preset_bytes)
        _publish(stage, final, run.lock)
    raw = _check_package(final, manifest, originals, preset_bytes)
    if not os.path.lexists(root_manifest):
        pending = directory / ".delivery-manifest-pending"
        _stage_file(pending, io.BytesIO(raw), run.lock)
        _check_root(pending, raw)
        _publish(pending, root_manifest, run.lock)
    _check_root(root_manifest, raw)
    run.lock.require_owner()
    return manifest
