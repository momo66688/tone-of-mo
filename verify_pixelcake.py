"""Local Windows acceptance for two explicitly designated, read-only Canon CR3 copies."""
import argparse
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import struct
import sys
import time
from uuid import uuid4

from PIL import Image, ImageStat

from process_runner import run_with_heartbeat
from workflow import Run, RunLock, reject_link


def snapshot(directory, names):
    """Inventory every top-level entry; only open the two explicitly named files."""
    entries = {}
    for path in sorted(directory.iterdir()):
        info = path.lstat()
        attrs = getattr(info, "st_file_attributes", 0)
        linked = stat.S_ISLNK(info.st_mode) or bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        regular = stat.S_ISREG(info.st_mode) and not linked and info.st_nlink == 1
        entry = dict(size=info.st_size, mtime_ns=info.st_mtime_ns, regular=regular,
                     readonly=bool(attrs & stat.FILE_ATTRIBUTE_READONLY)
                     if os.name == "nt" else not bool(info.st_mode & stat.S_IWUSR))
        if regular and path.name in names:
            with path.open("rb") as file:
                entry["sha256"] = hashlib.file_digest(file, "sha256").hexdigest()
        entries[path.name] = entry
    return entries


def cr3_orientation(path):
    """Read Canon CMT1's TIFF IFD0 Orientation tag from the movie metadata box."""
    with path.open("rb") as file:
        end = os.fstat(file.fileno()).st_size
        while file.tell() + 8 <= end:
            start = file.tell()
            size, kind = struct.unpack(">I4s", file.read(8))
            if size == 1:
                size = int.from_bytes(file.read(8), "big")
            if size == 0:
                size = end - start
            stop = start + size
            if stop < file.tell() or stop > end:
                raise ValueError("Malformed CR3 box")
            if kind != b"moov":
                file.seek(stop)
                continue
            if stop - file.tell() > 32 * 1024 * 1024:
                raise ValueError("CR3 metadata exceeds the reader limit")
            data = file.read(stop - file.tell())
            offset = 4
            while (marker := data.find(b"CMT1", offset)) != -1:
                offset = marker + 4
                box_size = int.from_bytes(data[marker - 4:marker], "big")
                if box_size < 16 or marker - 4 + box_size > len(data):
                    continue
                tiff = data[offset:marker - 4 + box_size]
                endian = {b"II": "<", b"MM": ">"}.get(tiff[:2])
                if not endian or struct.unpack_from(endian + "H", tiff, 2)[0] != 42:
                    continue
                ifd = struct.unpack_from(endian + "I", tiff, 4)[0]
                if ifd + 2 > len(tiff):
                    continue
                count = struct.unpack_from(endian + "H", tiff, ifd)[0]
                for i in range(count):
                    pos = ifd + 2 + 12 * i
                    if pos + 12 > len(tiff):
                        break
                    tag, fmt, number, value = struct.unpack_from(endian + "HHIH", tiff, pos)
                    if tag == 274 and fmt == 3 and number == 1 and 1 <= value <= 8:
                        return value
    return None


def raw_geometry(path):
    import rawpy
    with rawpy.imread(str(path)) as raw:
        dims = raw.sizes
        return dict(width=int(dims.width), height=int(dims.height),
                    libraw_flip=int(dims.flip), exif_orientation=cr3_orientation(path))


def pixel_summary(path):
    with Image.open(path) as image:
        if image.format != "PNG" or image.mode != "RGB":
            raise ValueError(f"Expected RGB PNG at {path.name}; got {image.format}, {image.mode}")
        r, g, b = ImageStat.Stat(image).mean
        return dict(width=image.width, height=image.height, mean_rgb=[r, g, b],
                    mean_luma_8bit=0.2126 * r + 0.7152 * g + 0.0722 * b,
                    warmth_rb=(r - b) / max(r + b, 1e-12), bytes=path.stat().st_size)


def compare_pixels(zero, both, exposure=None, warm=None):
    """Full-frame RGB means. The dimensionless red-blue index removes uniform gain."""
    delta = dict(combined_luma=both["mean_luma_8bit"] - zero["mean_luma_8bit"],
                 combined_warmth=both["warmth_rb"] - zero["warmth_rb"])
    if exposure is not None and warm is not None:
        delta.update(exposure_only_luma=exposure["mean_luma_8bit"] - zero["mean_luma_8bit"],
                     wb_only_warmth=warm["warmth_rb"] - zero["warmth_rb"],
                     wb_at_plus2=both["warmth_rb"] - exposure["warmth_rb"],
                     exposure_at_wb50=both["mean_luma_8bit"] - warm["mean_luma_8bit"])
    # Under heavy highlight clipping +2EV can move the overall colour toward neutral.
    # Compare WB at equal exposure when controls are present.
    checks = dict(combined_brighter=delta["combined_luma"] > 0.5)
    if exposure is not None and warm is not None:
        checks.update(exposure_only_brighter=delta["exposure_only_luma"] > 0.5,
                      wb_only_warmer=delta["wb_only_warmth"] > 0.002,
                      combined_warmer_at_equal_EV=delta["wb_at_plus2"] > 0.002,
                      combined_brighter_at_equal_WB=delta["exposure_at_wb50"] > 0.5)
    else:
        checks["combined_warmer"] = delta["combined_warmth"] > 0.002
    return dict(delta=delta, checks=checks, passed=all(checks.values()))


def visible_gui(pid, expected):
    """Observe only windows belonging to the requested process and verify its executable."""
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ui = ctypes.WinDLL("user32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    h = kernel.OpenProcess(0x1000, False, pid)
    if not h:
        return False
    try:
        buf = ctypes.create_unicode_buffer(32768)
        length = w.DWORD(len(buf))
        if not kernel.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(length)):
            return False
        if Path(buf.value).resolve() != expected.resolve():
            return False
    finally:
        kernel.CloseHandle(h)
    found = []
    callback_type = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    ui.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    ui.IsWindowVisible.argtypes = [w.HWND]
    ui.IsHungAppWindow.argtypes = [w.HWND]
    @callback_type
    def examine(hwnd, _):
        owner = w.DWORD()
        ui.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and ui.IsWindowVisible(hwnd) and not ui.IsHungAppWindow(hwnd):
            found.append(True)
        return True
    ui.EnumWindows(examine, 0)
    return bool(found)


def acceptance(args, run, report):
    from pixelcake_basic import basic_args
    names = [args.landscape, args.portrait]
    fixtures = args.fixtures
    cli = args.cli
    before = snapshot(fixtures, names)
    report["input_before"] = before
    if set(before) != set(names) or any("sha256" not in v or not v["readonly"] for v in before.values()):
        raise ValueError("The fixture directory must contain exactly the two named read-only CR3 files")
    geometry = {name: raw_geometry(fixtures / name) for name in names}
    report["raw_geometry"] = geometry
    if geometry[names[1]]["exif_orientation"] not in (5, 6, 7, 8):
        raise ValueError("Portrait lacks an explicit quarter-turn CR3 EXIF Orientation tag")

    adjustments = dict(exposure_ev=2, contrast=0, saturation=0, wb_temp_shift=50,
                       wb_tint_shift=0, vignette=0, highlights=0, shadows=0)
    preset = dict(schema_version=1.1, run_id=run.run_id, dry_run=False, source="operator",
                  degraded=False, adjustments=adjustments)
    run.write("preset.json", preset)
    # Use the project's standard-library validation of the on-disk schema.
    sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
    from test_contracts import check
    schema = json.loads((Path(__file__).resolve().parent / "contracts/preset.schema.json").read_text("utf-8"))
    check(schema, json.loads((run.directory / "preset.json").read_text("utf-8")))
    report["preset_contract_valid"] = True

    params = {
        "zero": [],
        "shift": basic_args(preset),
        "exposure": basic_args({**preset, "adjustments": {**adjustments, "wb_temp_shift": 0}}),
        "warm": basic_args({**preset, "adjustments": {**adjustments, "exposure_ev": 0}}),
    }
    operations = report["cli_calls"]
    def render(label, filename, mode):
        run.lock.require_owner()
        rel = Path("previews", label + ".png")
        out = run.target(rel.as_posix())
        if out.exists():
            raise FileExistsError(out)
        argv = [str(cli), "--input", str(fixtures / filename), "--output", str(out), *params[mode]]
        start = time.monotonic()
        item = dict(label=label, input=filename, output=rel.as_posix(), preset=mode,
                    argv=["pixelcake-cli", "--input", filename, "--output", rel.as_posix(), *params[mode]],
                    heartbeats=0)
        operations.append(item)
        def beat():
            item["heartbeats"] += 1
            run.append("heartbeats.jsonl", json.dumps(dict(label=label, elapsed_s=time.monotonic()-start)))
        try:
            result = run_with_heartbeat(argv, heartbeat=beat, timeout=args.timeout, interval=2.0,
                                        cwd=run.directory, output_dir=run.directory)
        finally:
            item["seconds"] = time.monotonic() - start
        item.update(exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr)
        if result.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            raise RuntimeError(f"{label}: exit {result.returncode}, {result.stderr[-400:]}")
        return out

    gui_exe = cli.with_name("pixel-cake.exe")
    if args.gui_pid is not None:
        report["gui"] = dict(pid=args.gui_pid, before=visible_gui(args.gui_pid, gui_exe))
        if not report["gui"]["before"]:
            raise ValueError("Requested PixelCake desktop window is not visible and responsive")

    outputs = {}
    for index, name in enumerate(names):
        # An exposure-only control for each image separates temperature from highlight clipping.
        outputs[name] = {
            mode: render(f"{index + 1}-{mode}", name, mode)
            for mode in ("zero", "shift", "exposure", "warm")
        }
        if index == 0:
            report["fresh_process_seconds"] = operations[0]["seconds"]
            report["cold_start_definition"] = "First fresh CLI process for this pair after fixture hashing; OS file cache uncontrolled."
    sequence = [names[i % 2] for i in range(5)]
    batch_start = time.monotonic()
    for i, name in enumerate(sequence, 1):
        render(f"batch-{i}", name, "zero")
    report["five_sequential"] = dict(inputs=sequence, seconds=time.monotonic()-batch_start,
                                     single_seconds=[item["seconds"] for item in operations[-5:]],
                                     files=5, distinct_inputs=len(set(sequence)), full_resolution=True)
    if args.gui_pid is not None:
        report["gui"]["after"] = visible_gui(args.gui_pid, gui_exe)
        if not report["gui"]["after"]:
            raise RuntimeError("PixelCake desktop window was lost during the run")

    # Keep disk and decode benchmarks independent of the pixel comparison cost.
    report["pixels"] = {}
    report["comparisons"] = {}
    for index, name in enumerate(names):
        stats = {mode: pixel_summary(path) for mode, path in outputs[name].items()}
        report["pixels"][name] = stats
        zero = stats["zero"]
        dims = (zero["width"], zero["height"])
        if any((s["width"], s["height"]) != dims for s in stats.values()):
            raise ValueError(f"Output dimensions vary for {name}")
        if index == 0 and dims[0] <= dims[1] or index == 1 and dims[1] <= dims[0]:
            raise ValueError(f"Output orientation mismatch for {name}")
        raw = geometry[name]
        if any(abs(a - b) / max(1, b) > 0.02 for a, b in zip(sorted(dims), sorted((raw["width"], raw["height"])))):
            raise ValueError(f"Output is not within 2% of the LibRaw active dimensions for {name}")
        comparison = compare_pixels(zero, stats["shift"], stats["exposure"], stats["warm"])
        report["comparisons"][name] = comparison
    if not all(c["passed"] for c in report["comparisons"].values()):
        raise ValueError("Preset failed brightness or temperature controls; see pixel measurements")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True, type=Path)
    parser.add_argument("--fixtures", required=True, type=Path)
    parser.add_argument("--landscape", required=True)
    parser.add_argument("--portrait", required=True)
    parser.add_argument("--gui-pid", type=int)
    parser.add_argument("--timeout", type=float, default=240)
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("Timeout must be finite and positive")
    names = [args.landscape, args.portrait]
    if len(set(n.casefold() for n in names)) != 2 or any(Path(n).name != n or Path(n).suffix.casefold() != ".cr3"
                                                        or ":" in n for n in names):
        parser.error("Supply two distinct CR3 basenames")
    for path in [args.fixtures.absolute(), args.cli.absolute()]:
        for part in (*reversed(path.parents), path):
            reject_link(part)
    args.fixtures = args.fixtures.resolve(strict=True)
    args.cli = args.cli.resolve(strict=True)
    project = Path(__file__).resolve().parent
    if (project / "runs").is_relative_to(args.fixtures):
        parser.error("Fixture directory would include the output directory")
    identity = str(uuid4())
    with RunLock(project / "active_run.lock", identity) as lock:
        run = Run(project / "runs", lock, identity)
        run.base["dry_run"] = False
        report = dict(run_id=identity, fixture_directory=args.fixtures.as_posix(), cli=args.cli.as_posix(),
                      full_resolution=True, cli_calls=[], status="running", timeout_seconds=args.timeout)
        print(run.directory / "report.json", flush=True)
        try:
            acceptance(args, run, report)
            report["status"] = "passed"
        except Exception as exc:
            report.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            try:
                after = snapshot(args.fixtures, names)
                report["input_after"] = after
                report["input_unchanged"] = after == report.get("input_before")
                if not report["input_unchanged"]:
                    report.update(status="failed", input_error="Input directory changed or baseline unavailable")
            except Exception as exc:
                report.update(status="failed", input_error=str(exc), input_unchanged=False)
            run.write("report.json", report)
        print(report["status"], report.get("error", ""), flush=True)
        return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
