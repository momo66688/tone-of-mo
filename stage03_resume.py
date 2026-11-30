"""Resume an approved checkpoint without invoking the selector, model or renderer."""
import hashlib
import json

from contract_validation import check, validate_artifact
from stage03_delivery import build_delivery, validate_existing_delivery, validate_review_inputs
from workflow import require_same_regular_file, utc


def _read(run, name):
    path = run.target(name)
    with path.open("rb") as stream:
        require_same_regular_file(path, stream)
        data = stream.read()
        require_same_regular_file(path, stream)
    return data


def resume_after_review(run, confirmed_by):
    state = json.loads(_read(run, "job_state.json"))
    validate_artifact("job_state", state)
    if state["run_id"] != run.run_id or state["dry_run"]:
        raise ValueError("审片状态不属于这个实拍批次")
    checkpoint = state["stage"], state["status"], state["progress"]
    waiting = ("preview", "awaiting_review", 0.6)
    review_start = ("review", "running", 0.6)
    review_finish = ("review", "running", 0.8)
    handoff_start = ("handoff", "running", 0.8)
    handoff_finish = ("handoff", "running", 1.0)
    done = ("handoff", "succeeded", 1.0)
    if checkpoint not in (waiting, review_start, review_finish, handoff_start, handoff_finish, done):
        raise ValueError("该批次未到审片点，也没有可恢复的交接")

    run.base["dry_run"] = False
    run.stage, run.progress = state["stage"], state["progress"]
    receipt_name = "review_decision.json"
    fingerprints = {name: hashlib.sha256(_read(run, name)).hexdigest() for name in
                    ("selection_manifest.json", "preset.json", "preview_manifest.json")}
    approval = {**run.base, "decision": "deliver", "confirmed_by": confirmed_by,
                "artifact_sha256": fingerprints}
    if run.target(receipt_name).exists():
        receipt = json.loads(_read(run, receipt_name))
        if (not isinstance(receipt, dict) or set(receipt) != set(approval) | {"confirmed_at"}
                or type(receipt["schema_version"]) is not int or receipt["dry_run"] is not False
                or any(receipt[key] != value for key, value in approval.items())):
            raise ValueError("签收身份或已签收清单发生变化，不能重复批准")
        check({"type": "string", "format": "date-time"}, receipt["confirmed_at"])
    elif checkpoint == waiting:
        validate_review_inputs(run, confirmed_by)
        run.write(receipt_name, {**approval, "confirmed_at": utc()})
    else:
        raise ValueError("恢复交接所需的审片签收记录缺失")

    if checkpoint == done:
        validate_existing_delivery(run, confirmed_by)
        print(f"已核验既有交付 | run_id={run.run_id}", flush=True)
        return
    if checkpoint == waiting:
        run.stage = "review"
        run.state("stage_start")
        checkpoint = review_start
    if checkpoint == review_start:
        run.progress = 0.8
        run.state("stage_finish")
        checkpoint = review_finish
    if checkpoint == review_finish:
        run.stage = "handoff"
        run.state("stage_start")
        checkpoint = handoff_start
    if checkpoint == handoff_start:
        build_delivery(run, confirmed_by)
        run.progress = 1.0
        run.state("stage_finish")
    else:
        validate_existing_delivery(run, confirmed_by)
    run.state("run_finish", "succeeded")
