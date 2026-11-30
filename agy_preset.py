"""Set a natural basic preset from one neutral JPEG using Antigravity CLI."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
from string import Template
import tempfile
import time

from contract_validation import artifact_schema, check, validate_artifact
from pixelcake_basic import CONTROLS
from process_runner import run_with_heartbeat

DEFAULT_MODEL = "gemini-3.8-flash-medium"
TEMPLATE = Path(__file__).parent / "prompts" / "preset_vision.txt"
PERMISSIONS = {"permissions": {
    "allow": ["read_file(zero.jpg)"],
    "deny": ["write_file(*)", "command(*)", "read_url(*)", "execute_url(*)", "mcp(*)"],
}}


class ModelFailure(ValueError):
    """A fixed diagnostic code, safe to include in a review package."""


# Persist only fixed provider/transport codes. Free-form messages can contain private paths or tokens.
_SYMBOLIC_CODES = re.compile(
    r"\b(?:RESOURCE_EXHAUSTED|UNAUTHENTICATED|PERMISSION_DENIED|UNAVAILABLE|"
    r"DEADLINE_EXCEEDED|INVALID_ARGUMENT|NOT_FOUND|FAILED_PRECONDITION|"
    r"INTERNAL|ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENOTFOUND)\b", re.IGNORECASE)
_HTTP_CODE = re.compile(
    r'\b(?:HTTP(?:/[0-9.]+)?(?:\s+(?:error|status))?|status(?:_code)?|code)["\x27]?\s*[:= ]+\s*["\x27]?'
    r'([45]\d\d)\b', re.IGNORECASE)


def _error_codes(stdout, stderr):
    messages = [stderr]
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        result = event.get("result")
        if event.get("event") == "error" or event.get("error") or (
                isinstance(result, dict) and (result.get("error") or result.get("status") == "ERROR")):
            messages.append(line)
    codes = set()
    for message in messages:
        codes.update(code.upper() for code in _SYMBOLIC_CODES.findall(message))
        codes.update("HTTP_" + code for code in _HTTP_CODE.findall(message))
    return sorted(codes) or ["UNCLASSIFIED"]


def _unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate JSON key")
    return data


def _nonfinite(value):
    raise ValueError("invalid JSON number")


def _decode(text):
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_nonfinite)


def _read_response(stream, folder, requested_model, diagnostic):
    result = None
    for line in stream.splitlines():
        if not line.strip():
            continue
        record = _decode(line)
        if not isinstance(record, dict) or not isinstance(record.get("event"), str):
            raise ModelFailure("invalid_cli_stream")
        event = record["event"]
        if result is not None or event == "error" or record.get("error"):
            raise ModelFailure("invalid_cli_stream")
        if event not in ("init", "step_update", "result"):
            continue
        item = record.get(event)
        if not isinstance(item, dict):
            raise ModelFailure("invalid_cli_stream")
        if event == "init":
            if diagnostic["reported_model"] is not None or item.get("error"):
                raise ModelFailure("invalid_cli_stream")
            if item.get("model") != requested_model:
                raise ModelFailure("model_mismatch")
            diagnostic["reported_model"] = requested_model
        elif event == "result":
            result = item
        elif item.get("state") == "DONE" and item.get("step_type") == "tool":
            info = item.get("tool_info", {})
            if not isinstance(info, dict):
                raise ModelFailure("invalid_cli_stream")
            name = item.get("tool_name") or info.get("name")
            if name in ("read_file", "view_file", "view_image"):
                if diagnostic["reported_model"] is None:
                    raise ModelFailure("missing_model_confirmation")
                params = info.get("parameters", {})
                if not isinstance(params, dict):
                    raise ModelFailure("invalid_cli_stream")
                target = params.get("Path") or params.get("AbsolutePath")
                if isinstance(target, str) and not item.get("error") and not info.get("error"):
                    actual = os.path.abspath(folder / target)
                    if os.path.normcase(actual) == os.path.normcase(str(folder / "zero.jpg")):
                        diagnostic["image_read"] = True
    if diagnostic["reported_model"] != requested_model:
        raise ModelFailure("missing_model_confirmation")
    if result is None or result.get("status") != "SUCCESS" or result.get("error"):
        raise ModelFailure("provider_result_failed")
    if not diagnostic["image_read"]:
        raise ModelFailure("image_read_unconfirmed")
    response = result.get("response")
    if not isinstance(response, str):
        raise ModelFailure("missing_response")
    return response


def _canonical(response, run_id):
    data = _decode(response)
    if not isinstance(data, dict) or not isinstance(data.get("adjustments"), dict):
        raise ModelFailure("invalid_model_json")
    if data.get("run_id") != run_id or data.get("schema_version") != 1.1 or data.get("source") != "model":
        raise ModelFailure("invalid_model_provenance")
    if set(data["adjustments"]) != set(CONTROLS):
        raise ModelFailure("invalid_model_knobs")
    validate_artifact("preset", data)
    return data


def _neutral(run_id):
    values = dict.fromkeys(CONTROLS, 0)
    preset = dict(schema_version=1.1, run_id=run_id, source="fallback",
                  degraded=True, dry_run=False, adjustments=values)
    validate_artifact("preset", preset)
    return preset


def generate_preset(run_id, sample_jpg, scene_stats, face_stats, *, agy_exe,
                    model=DEFAULT_MODEL, timeout, work_dir, heartbeat):
    """Return (validated preset, diagnostics). The caller owns persistence and its lock."""
    neutral = _neutral(run_id)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Agy timeout must be finite and positive")
    props = artifact_schema("selection_manifest")["properties"]
    check(props["scene_stats"], scene_stats)
    check(props["face_stats"], face_stats)
    work = Path(work_dir).resolve(strict=True)
    sample = Path(sample_jpg)
    source = sample.resolve(strict=True)
    if not source.is_relative_to(work) or source.suffix.lower() not in (".jpg", ".jpeg"):
        raise ValueError("Agy sample must be a JPEG from this run")
    st = sample.lstat()
    if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
            or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Agy sample must be an ordinary file")
    image = source.read_bytes()
    if not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
        raise ValueError("Invalid neutral JPEG")
    prompt = Template(TEMPLATE.read_text(encoding="utf-8")).substitute(
        run_id=run_id, scene_stats=json.dumps(scene_stats, ensure_ascii=False, allow_nan=False),
        face_stats=json.dumps(face_stats, ensure_ascii=False, allow_nan=False))
    diagnostic = dict(requested_model=model, reported_model=None, image_read=False, attempts=1,
                      sample_sha256=hashlib.sha256(image).hexdigest(),
                      prompt_sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                      timeout_seconds=timeout, exit_code=None, status="fallback", reason=None)
    # Files, stderr and tool outputs can include private data. Record only verified fields.
    preset = neutral
    with tempfile.TemporaryDirectory(dir=work, prefix="agy-input-") as scratch:
        folder = Path(scratch)
        (folder / "zero.jpg").write_bytes(image)
        (folder / "prompt.txt").write_text(prompt, encoding="utf-8", newline="\n")
        command = [str(agy_exe), "--model", model, "--sandbox", "--disable-slash-commands",
                   "--settings", json.dumps(PERMISSIONS), "--output-format", "stream-json",
                   "--print-timeout", f"{timeout:g}s", "-p", prompt]
        heartbeat_failed = False
        def on_heartbeat():
            nonlocal heartbeat_failed
            try:
                heartbeat()
            except Exception:
                heartbeat_failed = True
                raise
        start = time.monotonic()
        try:
            result = run_with_heartbeat(command, cwd=folder, output_dir=work, timeout=timeout,
                                        interval=2.0, heartbeat=on_heartbeat, memory_output=True)
            diagnostic["exit_code"] = result.returncode
            if result.returncode != 0:
                diagnostic["error_codes"] = _error_codes(result.stdout, result.stderr)
                raise ModelFailure("cli_nonzero_exit")
            response = _read_response(result.stdout, folder, model, diagnostic)
            preset = _canonical(response, run_id)
            diagnostic.update(status="success", first_response_valid=True, model_response=response)
        except (OSError, ModelFailure, ValueError, TypeError, OverflowError, RecursionError) as error:
            if heartbeat_failed:
                raise
            if isinstance(error, TimeoutError):
                reason = "timeout"
            elif isinstance(error, OSError):
                reason = "cli_io_failure"
            elif isinstance(error, ModelFailure):
                reason = str(error)
            else:
                reason = "invalid_cli_or_preset_json"
            diagnostic.update(reason=reason, first_response_valid=False)
        finally:
            diagnostic["seconds"] = round(time.monotonic() - start, 3)
    return preset, diagnostic
