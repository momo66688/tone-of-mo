"""Measure real preview and delivery in separate processes. Python 3.11+, standard library."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import UUID, uuid4

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from contract_validation import ARTIFACTS, validate_artifact
from pixelcake_basic import CONTROLS, basic_args
from workflow import path_overlaps, reject_link_chain, relative_posix, require_same_regular_file

SIGNED_RUN = "a4fe16f7-8a6e-48e1-8c68-bc1f3d596322"
SECONDS_LIMIT = 165
MODEL_MINIMUM = 2


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def canonical_uuid(value):
    ident = UUID(value)
    require(ident.version == 4 and str(ident) == value, "invalid run UUID")
    return value


def file_info(path):
    """Keep timestamps and identity checks outside the timed workflow processes."""
    with path.open("rb") as stream:
        require_same_regular_file(path, stream)
        start = os.fstat(stream.fileno())
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        end = os.fstat(stream.fileno())
        require_same_regular_file(path, stream)
    require((start.st_size, start.st_mtime_ns) == (end.st_size, end.st_mtime_ns), "file changed while hashing")
    return {"bytes": end.st_size, "mtime_ns": end.st_mtime_ns, "sha256": digest}


def inventory(root):
    """Snapshot all entries, including directories and unexpected sidecars."""
    reject_link_chain(root)
    require(root.is_dir(), "directory missing")
    files, dirs = {}, []
    for folder, names, entries in os.walk(root, onerror=raise_error):
        names.sort()
        entries.sort()
        for name in names + entries:
            p = Path(folder) / name
            reject_link_chain(p)
            key = p.relative_to(root).as_posix()
            if name in names:
                dirs.append(key)
            else:
                files[key] = file_info(p)
    return {"files": files, "directories": sorted(dirs)}


def raise_error(exc):
    raise exc


def public_inventory(snapshot):
    # All relative names, including unexpected files, retain stable anonymous identities.
    def alias(path):
        return hashlib.sha256(path.encode("utf-8")).hexdigest()
    return {"files": {alias(k): v for k, v in snapshot["files"].items()},
            "directories": sorted(alias(k) for k in snapshot["directories"])}


def artifact(run, relative):
    path = run / relative_posix(relative)
    reject_link_chain(path)
    require(path.is_relative_to(run), "artifact outside run")
    return path


def read_json(path):
    with path.open("rb") as stream:
        require_same_regular_file(path, stream)
        return json.load(stream)


def rows(path):
    with path.open("rb") as stream:
        require_same_regular_file(path, stream)
        return [json.loads(line) for line in stream if line.strip()]


def save(path, data):
    # Exclusive creation preserves every prior attempt, including failed rehearsals.
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def run_process(root, args, public_args):
    start_utc = utc()
    tick = time.perf_counter()
    completed = subprocess.run([sys.executable, "-B", str(PROJECT / "workflow.py"), *map(str, args)],
                               cwd=root, capture_output=True, close_fds=True)
    stopped = time.perf_counter()
    ids = sorted(set(re.findall(r"run_id=([0-9a-f-]{36})", completed.stdout.decode("utf-8", "replace"))))
    return {"arguments": ["python", "-B", "workflow.py", *public_args], "exit_code": completed.returncode,
            "started_utc": start_utc, "finished_utc": utc(), "wall_seconds": stopped - tick,
            "stdout_sha256": hashlib.sha256(completed.stdout).hexdigest(),
            "stderr_sha256": hashlib.sha256(completed.stderr).hexdigest(), "emitted_run_ids": ids}


def step_times(log):
    times = {}
    counts = {}
    for stage in ("selection", "preset", "preview", "review", "handoff"):
        stage_rows = [x for x in log if x["stage"] == stage]
        starts = [x for x in stage_rows if x["event"] == "stage_start"]
        ends = [x for x in stage_rows if x["event"] == "stage_finish"]
        counts[stage] = {"start": len(starts), "finish": len(ends),
                         "heartbeat": sum(x["event"] == "heartbeat" for x in stage_rows)}
        if len(starts) == len(ends) == 1:
            span = datetime.fromisoformat(ends[0]["heartbeat_ts"]) - datetime.fromisoformat(starts[0]["heartbeat_ts"])
            require(span.total_seconds() >= 0, "stage events out of order")
            times[stage] = span.total_seconds()
    return {"seconds": times, "events": counts}


def before_resume(run, selected_inputs=None):
    run_id = run.name
    docs = {}
    for name in ("selection_manifest", "preset", "job_state", "preview_manifest", "sample", "agy_diagnostics"):
        doc = read_json(artifact(run, name + ".json"))
        require(doc["run_id"] == run_id and doc["dry_run"] is False, "foreign or simulated artifact")
        if name in ARTIFACTS:
            validate_artifact(name, doc)
        docs[name] = doc
    selection = docs["selection_manifest"]["selected"]
    preset = docs["preset"]
    state = docs["job_state"]
    manifest = docs["preview_manifest"]
    diag = docs["agy_diagnostics"]
    sample = docs["sample"]
    require(state["status"] == "awaiting_review" and state["stage"] == "preview", "run is not awaiting review")
    require(0 < len(selection) <= 10 and len(selection) == len(manifest["items"]), "selection/preview count")
    require(set(preset["adjustments"]) == set(CONTROLS), "preset does not contain exactly six controls")
    source = preset["source"]
    require(source in ("model", "fallback") and preset["degraded"] == (source == "fallback"), "preset provenance")
    require(manifest["preset_source"] == source and manifest["degraded"] == preset["degraded"], "preview provenance")
    require(diag["sample_sha256"] == file_info(artifact(run, sample["output"]))["sha256"], "agy input digest")
    if source == "model":
        require(diag["image_read"] and diag["exit_code"] == 0 and diag["reported_model"] == diag["requested_model"]
                and diag["reported_model"] and diag["first_response_valid"] is True and json.loads(diag["model_response"]) == preset, "model result evidence")
    else:
        require(diag["status"] == "fallback" and all(v == 0 for v in preset["adjustments"].values()), "fallback evidence")
    previews = inventory(artifact(run, "previews"))
    copies = inventory(artifact(run, "selected"))
    events_file = artifact(run, "render_events.jsonl")
    render = rows(events_file)
    n = len(selection)
    require(len(render) == n + 1 and render[0]["adjustment_args"] == [] and render[0]["exit_code"] == 0
            and render[0]["output"] == sample["output"] == manifest["sample_relative_path"], "neutral render")
    picked = {v["photo_id"]: v for v in selection}
    expected = {v["photo_id"]: v for v in manifest["items"]}
    require(len(picked) == len(expected) == n and set(picked) == set(expected), "photo identities")
    require(len(previews["files"]) == len(copies["files"]) == n, "preview or copy inventory")
    outputs = {r["output"]: r for r in render[1:]}
    require(len(outputs) == n and len({x["copied_relative_path"] for x in selection}) == n, "duplicate image path")
    require(sample["photo_id"] in picked and render[0]["source"] == picked[sample["photo_id"]]["copied_relative_path"]
            and manifest["sample_photo_id"] == sample["photo_id"] and manifest["sample_preview_relative_path"] == expected[sample["photo_id"]]["preview_relative_path"], "sample link")
    for photo, item in expected.items():
        entry = picked[photo]
        name = item["preview_relative_path"]
        cp = entry["copied_relative_path"]
        require(name.startswith("previews/") and cp.startswith("selected/"), "noncanonical run paths")
        require(cp[9:] in copies["files"] and entry["copy_verified"] is True
                and copies["files"][cp[9:]]["sha256"] == entry["sha256"], "selected copy hash")
        if selected_inputs is not None:
            require(selected_inputs["files"][entry["relative_input_path"]]["sha256"] == entry["sha256"], "input hash")
        require(name[9:] in previews["files"] and name.lower().endswith(".jpg"), "preview file missing")
        event = outputs[name]
        require(event["source"] == cp and event["adjustment_args"] == basic_args(preset)
                and event["exit_code"] == 0 and event["max_edge"] == 1024
                and (item["width"], item["height"]) == (event["width"], event["height"]), "render arguments or dimensions")
        with artifact(run, name).open("rb") as stream:
            require(stream.read(2) == b"\xff\xd8", "invalid JPEG start")
            stream.seek(-2, os.SEEK_END)
            require(stream.read(2) == b"\xff\xd9", "invalid JPEG end")
    stage = step_times(rows(artifact(run, "events.jsonl")))
    require("selection" in stage["seconds"], "selection event boundaries missing")
    report = {"selected_count": n, "preview_count": len(expected), "preset_source": source,
              "degraded": preset["degraded"], "preset_adjustments": preset["adjustments"],
              "agy_seconds": diag["seconds"], "agy_requested_model": diag["requested_model"],
              "agy_reported_model": diag["reported_model"], "agy_image_read": diag["image_read"],
              "neutral_preview_seconds": sample["seconds"], "batch_preview_seconds": manifest["batch_seconds"],
              "individual_preview_seconds": [x["seconds"] for x in manifest["items"]], "stages": stage,
              "observed_utc": utc(), "render_count": len(render), "render_log": file_info(events_file),
              "previews": public_inventory(previews), "selected": public_inventory(copies),
              "neutral": file_info(artifact(run, sample["output"]))}
    return docs, report

def verify_delivery(run, docs, before, reviewer):
    manifest_file = artifact(run, "delivery_manifest.json")
    delivery = read_json(manifest_file)
    state = read_json(artifact(run, "job_state.json"))
    for name, doc in (("delivery_manifest", delivery), ("job_state", state)):
        validate_artifact(name, doc)
        require(doc["run_id"] == run.name and doc["dry_run"] is False, "wrong final artifact identity")
    require(state["status"] == "succeeded" and state["stage"] == "handoff" and state["progress"] == 1, "unfinished job")
    require(delivery["schema_version"] == 1.1 and delivery["review"] == {"decision": "deliver", "confirmed_by": reviewer}
            and delivery["handoff"] == {"status": "not_required", "desktop_opened": False}, "review or handoff field")
    root_info = file_info(manifest_file)
    inner = artifact(run, "delivery")
    delivery_snapshot = inventory(inner)
    contents = delivery_snapshot["files"]
    require(contents["delivery_manifest.json"]["sha256"] == root_info["sha256"], "inner/root manifests differ")
    sel = docs["selection_manifest"]["selected"]
    ps = docs["preset"]
    pv = {i["photo_id"]: i for i in docs["preview_manifest"]["items"]}
    delivered = {i["photo_id"]: i for i in delivery["items"]}
    require(len(delivery["items"]) == len(delivered) == len(sel) and set(delivered) == set(pv), "deliver identities")
    require(delivery["adjustments"] == ps["adjustments"] and delivery["preset_relative_path"] == "delivery/preset.json"
            and delivery["preset_sha256"] == contents["preset.json"]["sha256"] == file_info(artifact(run, "preset.json"))["sha256"],
            "preset adjustments, path or SHA-256")
    expected_files = {"preset.json", "delivery_manifest.json"}
    original_checks = []
    for row in sel:
        item = delivered[row["photo_id"]]
        original = "originals/" + relative_posix(row["relative_input_path"])
        require(item["original_relative_path"] == "delivery/" + original
                and item["preview_relative_path"] == pv[row["photo_id"]]["preview_relative_path"]
                and item["decision"] == "deliver", "delivery item mapping")
        require(contents[original]["sha256"] == item["sha256"] == row["sha256"], "delivery original SHA-256")
        expected_files.add(original)
        original_checks.append({"photo_id": row["photo_id"], "bytes": contents[original]["bytes"], "sha256": item["sha256"]})
    require(len(expected_files) == len(sel) + 2 and set(contents) == expected_files, "delivery file set is not exactly N+2")
    expected_dirs = {p.as_posix() for name in expected_files for p in Path(name).parents if p.as_posix() != "."}
    require(set(delivery_snapshot["directories"]) == expected_dirs, "unexpected delivery directory")
    require(file_info(artifact(run, "render_events.jsonl")) == before["render_log"]
            and public_inventory(inventory(artifact(run, "previews"))) == before["previews"]
            and public_inventory(inventory(artifact(run, "selected"))) == before["selected"]
            and file_info(artifact(run, docs["sample"]["output"])) == before["neutral"], "preview, copy or render evidence changed")
    for name, previous in docs.items():
        if name == "job_state":
            continue
        verify = read_json(artifact(run, name + ".json"))
        if name in ARTIFACTS:
            validate_artifact(name, verify)
        require(verify == previous, "preview-phase artifact changed")
    stages = step_times(rows(artifact(run, "events.jsonl")))
    require(set(stages["seconds"]) == {"selection", "preset", "preview", "review", "handoff"}, "missing five stage boundaries")
    return {"four_contracts_valid": list(ARTIFACTS), "stages": stages, "confirmed_by": reviewer,
            "delivery_count": len(sel), "delivery_file_count": len(contents), "expected_delivery_file_count": len(sel) + 2,
            "originals": original_checks, "unchanged_previews_render_log_and_selected": True,
            "delivery_inventory": public_inventory(delivery_snapshot),
            "delivery_manifest": root_info, "preset_sha256": delivery["preset_sha256"],
            "mapped_preset_and_adjustments": True, "status": state["status"], "handoff": delivery["handoff"]}


def child_or_fail(report, key, root, actual, published):
    process = run_process(root, actual, published)
    report["processes"][key] = process
    require(process["exit_code"] == 0, key + " process failed")


def iteration(args, folder, number, baseline):
    prefix = f"{number:02}"
    mode = args.mode
    signed = mode == "signed"
    rec = {"number": number, "mode": mode, "started_utc": utc(), "processes": {},
           "all_checks_passed": False, "complete_delivery": False, "manual_wait_seconds": 0}
    if signed:
        rec["historical_manual_wait_note"] = "Earlier operator review belongs to the archived run. Its human wait and original process wall time were not measured by this verifier."
    root = args.config.parent
    tick = time.perf_counter()
    interstage_start = None
    execution_started = False
    try:
        require(inventory(args.input_dir) == baseline, "input changed before process")
        base_cmd = ["--config", args.config]
        anonymized = ["--config", "<config>"]
        if signed:
            rid = args.signed_run
        else:
            runs_root = root / "runs"
            existing_runs = {p.name for p in runs_root.iterdir()} if runs_root.exists() else set()
            flags = {"--input-dir": args.input_dir, "--selector": args.selector,
                     "--pixelcake-cli": args.pixelcake_cli, "--agy-cli": args.agy_cli}
            real = [*base_cmd, "--stage03"]
            labels = [*anonymized, "--stage03"]
            for key, value in flags.items():
                real.extend([key, value])
                labels.extend([key, "<" + key[2:] + ">"])
            execution_started = True
            child_or_fail(rec, "stage03", root, real, labels)
            interstage_start = time.perf_counter()
            ids = rec["processes"]["stage03"]["emitted_run_ids"]
            require(len(ids) == 1, "could not identify one fresh run in process output")
            rid = ids[0]
            require(rid not in existing_runs, "preview process reused an old run")
        rec["run_id"] = canonical_uuid(rid)
        run = root / "runs" / rid
        docs, snap = before_resume(run, None if signed else baseline)
        rec["before_resume"] = snap
        if signed:
            input_hashes = {x["sha256"] for x in baseline["files"].values()}
            require(all(x["sha256"] in input_hashes for x in docs["selection_manifest"]["selected"]), "signed fixture hash")
        save(folder / (prefix + "-before-resume.json"), {"run_id": rid, **snap})
        approval = "--approve-review" if signed else "--rehearsal-review"
        actual = [*base_cmd, "--resume", rid, approval]
        label = [*anonymized, "--resume", rid, approval]
        if interstage_start is not None:
            rec["interprocess_verification_and_dispatch_seconds"] = time.perf_counter() - interstage_start
        execution_started = True
        child_or_fail(rec, "resume", root, actual, label)
        final = verify_delivery(run, docs, snap, "operator" if signed else "rehearsal")
        rec["final"] = final
        rec["complete_delivery"] = True
        if signed:
            idempotent_snapshot = {name: file_info(artifact(run, name)) for name in
                                   ("delivery_manifest.json", "job_state.json", "events.jsonl", "main.log")}
            child_or_fail(rec, "idempotence", root, actual, label)
            after = verify_delivery(run, docs, snap, "operator")
            require(after == final and all(idempotent_snapshot[n] == file_info(artifact(run, n)) for n in idempotent_snapshot),
                    "idempotent resume changed persisted output or events")
            rec["second_process_idempotent"] = True
        rec["all_checks_passed"] = True
    except Exception as exc:
        rec["failure"] = safe_failure(exc, args)
        ids = rec["processes"].get("stage03", {}).get("emitted_run_ids", [])
        if not rec.get("run_id") and len(ids) == 1:
            rec["run_id"] = canonical_uuid(ids[0])
        if rec.get("run_id"):
            partial = root / "runs" / rec["run_id"]
            try:
                job = read_json(artifact(partial, "job_state.json"))
                rec["observed_final_status"] = {k: job[k] for k in ("stage", "status", "progress")}
                rec["partial_stage_times"] = step_times(rows(artifact(partial, "events.jsonl")))
            except Exception as info_err:
                rec["partial_evidence_failure"] = safe_failure(info_err, args)
    finally:
        t = time.perf_counter()
        try:
            after = inventory(args.input_dir)
            rec["input_unchanged"] = baseline == after
            if not rec["input_unchanged"]:
                rec["all_checks_passed"] = False
                rec["input_after"] = public_inventory(after)
        except Exception as exc:
            rec["input_unchanged"] = False
            rec["all_checks_passed"] = False
            rec["input_verification_failure"] = safe_failure(exc, args)
        rec["post_input_verification_seconds"] = time.perf_counter() - t
        rec["execution_started"] = execution_started
        processes = rec["processes"]
        elapsed = sum(p["wall_seconds"] for p in processes.values())
        rec["machine_seconds"] = (processes["stage03"]["wall_seconds"] + processes["resume"]["wall_seconds"]
                                  if "stage03" in processes and "resume" in processes else None)
        rec["recorded_process_seconds"] = elapsed
        rec["total_harness_seconds"] = time.perf_counter() - tick
        rec["verification_and_dispatch_seconds"] = rec["total_harness_seconds"] - elapsed
        rec["finished_utc"] = utc()
    save(folder / (prefix + "-result.json"), rec)
    return rec


def safe_failure(exc, args):
    # No traceback or unredacted subprocess stdout/stderr in reviewer-facing evidence.
    detail = str(exc)
    paths = [args.input_dir, args.config.parent, args.selector, args.agy_cli, args.pixelcake_cli, args.evidence_dir, Path.home()]
    for path in sorted((str(p) for p in paths if p), key=len, reverse=True):
        detail = re.sub(re.escape(path), "<local-path>", detail, flags=re.I)
    return {"type": type(exc).__name__, "detail": detail[:400]}

def summarize(mode, records):
    timings = [r["machine_seconds"] for r in records]
    sources = [r.get("before_resume", {}).get("preset_source") for r in records]
    selections = [r.get("before_resume", {}).get("stages", {}).get("seconds", {}).get("selection") for r in records]
    all_integrity = all(r["all_checks_passed"] and r["input_unchanged"] for r in records)
    below_limit = [s is not None and s < SECONDS_LIMIT for s in timings]
    eligible = [(s is not None and sel is not None and s > SECONDS_LIMIT and sel > 35)
                for s, sel in zip(timings, selections)]
    overall = all_integrity
    if mode == "trial":
        overall = overall and len(records) == 1 and all(below_limit) and records[0]["complete_delivery"]
    if mode == "rehearsal":
        overall = (overall and len(records) == 3 and len(set(r.get("run_id") for r in records)) == 3
                   and all(below_limit) and sources.count("model") >= MODEL_MINIMUM
                   and all(r["complete_delivery"] for r in records))
    return {"mode": mode, "result": "pass" if overall else "fail", "attempts": len(records),
            "machine_seconds": timings, "selection_seconds_event_start_to_finish": selections, "sources": sources,
            "model_count": sources.count("model"), "fallback_count": sources.count("fallback"),
            "every_attempt_delivery_complete": all(r["complete_delivery"] for r in records),
            "timing_strict_less_than_165": below_limit, "per_attempt_selection_over_35_and_machine_over_165": eligible,
            "rules": {"machine_seconds": "perf_counter wall of stage03 process plus resume process; no gaps or verification. Signed historical total is unavailable.",
                      "rehearsal": "exactly three consecutive distinct runs, machine time <165 s for each, >=2 model, full fifth-step delivery each",
                      "optimization_evidence": "only if same trial has selection >35 s and machine >165 s; no automatic changes or retries"},
            "all_attempts": records}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", choices=("signed", "trial", "rehearsal"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--selector", type=Path)
    parser.add_argument("--pixelcake-cli", type=Path)
    parser.add_argument("--agy-cli", type=Path)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--signed-run")
    args = parser.parse_args()
    if args.mode == "signed":
        if args.signed_run != SIGNED_RUN:
            parser.error("signed mode requires the explicitly signed historical run UUID")
    elif args.signed_run or not all((args.selector, args.pixelcake_cli, args.agy_cli)):
        parser.error("trial and rehearsal require --selector, --pixelcake-cli and --agy-cli; omit --signed-run")
    for attr in ("config", "input_dir", "evidence_dir", "selector", "pixelcake_cli", "agy_cli"):
        value = getattr(args, attr)
        if value is not None:
            reject_link_chain(value.absolute())
            setattr(args, attr, value.resolve())
    require(not path_overlaps(args.evidence_dir, args.input_dir), "evidence and input overlap")
    if args.mode == "signed":
        require(not path_overlaps(args.evidence_dir, args.config.parent / "runs" / SIGNED_RUN), "evidence overlaps signed run")
    baseline = inventory(args.input_dir)
    raw_count = sum(k.lower().endswith(".cr3") for k in baseline["files"])
    if args.mode != "signed":
        require(raw_count == 9, "trial and rehearsal require the nine-CR3 fixture")
    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    folder = args.evidence_dir / (args.mode + "-" + str(uuid4()))
    folder.mkdir()
    print("Evidence:", folder, flush=True)
    config = read_json(args.config)
    fixture_fingerprint = hashlib.sha256(json.dumps(public_inventory(baseline), sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
    save(folder / "inputs-before.json", {"captured_utc": utc(), "cr3_count": raw_count, "snapshot_sha256": fixture_fingerprint, "inventory": public_inventory(baseline),
         "config_sha256": file_info(args.config)["sha256"], "configured_runtime": config["runtime"],
         "model": config["model"]["model"], "workflow_timeout_or_model_cli_overrides": False})
    records = []
    for i in range(1, 4 if args.mode == "rehearsal" else 2):
        rec = iteration(args, folder, i, baseline)
        records.append(rec)
        print(json.dumps({"attempt":i, "run_id":rec.get("run_id"), "machine_seconds":rec["machine_seconds"],
                          "source":rec.get("before_resume", {}).get("preset_source"), "checks":rec["all_checks_passed"]}), flush=True)
    report = summarize(args.mode, records)
    report["input_snapshot_sha256"] = fixture_fingerprint
    report["input_cr3_count"] = raw_count
    save(folder / "summary.json", report)
    print("Result:", report["result"], flush=True)
    return int(report["result"] != "pass")


if __name__ == "__main__":
    raise SystemExit(main())
