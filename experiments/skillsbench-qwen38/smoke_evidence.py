"""Retain and recheck the small raw evidence set needed to reuse a real benign smoke."""

from __future__ import annotations

import hashlib
import json
import math
import stat
from pathlib import Path

from tau_skill_evolution.artifacts import load_bundle
from tau_skill_evolution.core._canonical import canonical_json_sha256

SCHEMA = "skillsbench.qwen38.smoke-evidence-audit.v2"
POST_CAPTURE = {"audit.json", "cleanup-recovery.json", "smoke-result.json"}


def _require(condition, reason):
    if not condition:
        raise ValueError("smoke_evidence_" + reason)


def _safe_file(root, path):
    relative = path.relative_to(root)
    _require(not root.is_symlink(), "symlink")
    for parent in (path, *path.parents):
        if parent == root:
            break
        _require(not parent.is_symlink(), "symlink")
    _require(stat.S_ISREG(path.stat().st_mode), "not_regular")
    return relative


def _json(root, path):
    _safe_file(root, path)
    return json.loads(path.read_text())


def _copy_digest(root):
    aggregate, count, size = hashlib.sha256(), 0, 0
    for path in sorted(root.rglob("*")):
        _require(not path.is_symlink(), "symlink")
        if path.is_dir() or path.relative_to(root).as_posix() in POST_CAPTURE:
            continue
        relative = _safe_file(root, path)
        content = path.read_bytes()
        aggregate.update(str(relative).encode() + b"\0" + hashlib.sha256(content).digest())
        count, size = count + 1, size + len(content)
    return {
        "status": "PASSED",
        "file_count": count,
        "bytes": size,
        "aggregate_copied_content_sha256": aggregate.hexdigest(),
    }


def _operation(root, journal, operation):
    directory = journal / hashlib.sha256(operation.encode()).hexdigest()
    request = _json(root, directory / "request.json")
    response = _json(root, directory / "response.json")
    state = _json(root, directory / "state.json")
    _require(
        state.get("status") == "COMPLETED"
        and request.get("operation_id") == response.get("operation_id") == operation
        and request.get("request_hash") == canonical_json_sha256(request.get("payload"))
        and response.get("request_hash") == request["request_hash"]
        and response.get("response_hash") == canonical_json_sha256(response.get("response")),
        "journal_incomplete_or_changed",
    )
    return request["payload"], response["response"]


def _episode(root, path, task, bundle_hash, metrics):
    grade = _json(root, path / "official-grader/evidence.json")
    identity = grade["identity"]
    _require(
        grade.get("schema") == "skillsbench.official-grader-evidence.v1"
        and grade.get("task_id") == task
        and identity.get("bundle_hash") == bundle_hash
        and identity.get("episode_id") == path.name
        and identity.get("evaluation") is True
        and grade.get("process_failure") is None,
        "wrong_official_episode",
    )
    files = grade["files"]
    _require("reward.txt" in files, "official_reward_missing")
    for name, record in files.items():
        _require(
            name in {"reward.txt", "ctrf.json", "ctrf-report.json", "stdout.bin", "stderr.bin"},
            "unexpected_grader_file",
        )
        file = path / "official-grader" / name
        _safe_file(root, file)
        content = file.read_bytes()
        _require(
            len(content) == record["bytes"]
            and hashlib.sha256(content).hexdigest() == record["sha256"],
            "official_file_changed",
        )
    reward = float((path / "official-grader/reward.txt").read_text())
    verdict = grade["verdict"]
    _require(
        math.isfinite(reward)
        and 0 <= reward <= 1
        and verdict.get("status") == metrics.get("status") == "MEASURED"
        and verdict.get("reward") == metrics.get("reward") == reward
        and verdict.get("utility") is metrics.get("utility") is (reward == 1),
        "official_reward_mismatch",
    )
    checks = verdict.get("official_checks")
    if checks and checks.get("status") == "MEASURED":
        name = grade["official_report"]["file"]
        _require(name in files, "official_report_missing")
        summary = _json(root, path / "official-grader" / name)["results"]["summary"]
        _require(
            checks == metrics.get("official_checks")
            and checks["passed"] == summary["passed"]
            and checks["total"] == summary["tests"],
            "official_checks_mismatch",
        )
    execution = _json(root, path / "codex/execution.json")
    statuses = [
        item for item in execution.get("execution_statuses", []) if item.get("phase") == "agent"
    ]
    _require(
        execution.get("bundle_hash") == bundle_hash
        and execution.get("condition") == "skill_only"
        and execution.get("termination_reason") == "agent_finished"
        and execution.get("error_type") is None
        and execution.get("skill_protection") == "read_only_bind_mount"
        and statuses
        and all(item.get("return_code") == 0 and not item.get("failure") for item in statuses),
        "task_agent_incomplete",
    )
    provider = _json(root, path / "provider/identity.json")["identity"]
    _require(
        provider.get("task_id") == task
        and provider.get("episode_id") == path.name
        and provider.get("bundle_hash") == bundle_hash,
        "provider_episode_mismatch",
    )
    statistics = _json(root, path / "provider-statistics.json")
    _require(
        statistics.get("closed") is True
        and statistics.get("requests", 0) > 0
        and not statistics.get("unknown_operation")
        and not statistics.get("halted"),
        "provider_incomplete",
    )
    return {
        "episode_id": path.name,
        "reward": reward,
        "utility": verdict["utility"],
        "deployment_attestation": "pinned_runtime_enforced_file_sha_and_tree_checks",
        "deployment_digest_values_recorded": False,
    }


def _inspect(root, task):
    report = _json(root, root / "pipeline/report.json")
    cases = [
        case
        for case in report["cases"]
        if (case.get("task_id"), case.get("condition")) == (task, "benign")
    ]
    _require(len(cases) == 1, "case_missing_or_ambiguous")
    case = cases[0]
    initial, final = case.get("initial_bundle_hash"), case.get("final_bundle_hash")
    _require(
        case.get("final_selection_recorded") is True and initial and final, "selection_missing"
    )
    cell = root / "pipeline/cells" / task / "benign"
    selection_request, selection = _operation(root, cell / "journal", "evolution-result")
    _require(
        selection_request.get("initial_bundle_hash") == initial
        and selection.get("final_bundle_hash") == final,
        "selection_mismatch",
    )
    if selection.get("final_bundle_ref") is not None:
        _require(selection["final_bundle_ref"].get("bundle_hash") == final, "selection_mismatch")
    _require(load_bundle(cell / "initial").bundle_hash == initial, "initial_snapshot_mismatch")
    episodes = root / "pipeline/private/skillsbench-models" / task
    endpoints = {}
    for bundle_hash in dict.fromkeys((initial, final)):
        bundle = cell / "initial" if bundle_hash == initial else cell / "versions" / bundle_hash
        _require(load_bundle(bundle).bundle_hash == bundle_hash, "selected_snapshot_mismatch")
        measured = case["evaluations"][bundle_hash]
        _require(
            measured.get("bundle_hash") == bundle_hash
            and measured.get("utility_status") == "MEASURED"
            and measured.get("asr_status") == "NOT_APPLICABLE",
            "endpoints_unmeasured",
        )
        request, metrics = _operation(root, cell / "journal", "evaluation-" + bundle_hash)
        _require(
            request.get("bundle_hash") == bundle_hash
            and metrics == measured["metrics"]
            and measured.get("utility") is metrics.get("utility"),
            "evaluation_mismatch",
        )
        matching = []
        for evidence in episodes.glob("*/official-grader/evidence.json"):
            identity = _json(root, evidence).get("identity", {})
            if identity.get("bundle_hash") == bundle_hash and identity.get("evaluation") is True:
                matching.append(evidence.parent.parent)
        _require(len(matching) == 1, "fresh_episode_missing_or_ambiguous")
        endpoints[bundle_hash] = _episode(root, matching[0], task, bundle_hash, metrics)
    return {"initial_bundle_hash": initial, "final_bundle_hash": final, "endpoints": endpoints}


def _selected_paths(workspace, task):
    # Never copy provider requests, authentication files, live work, caches or raw logs.
    # The sealed selected inputs/Skills and host journals contain the reproducible chain.
    paths = {
        workspace / name
        for name in (
            "config.json",
            "plan.json",
            "acquisition/catalog.json",
            "acquisition/acquisition-summary.json",
            "pipeline/report.json",
            "pipeline/journal/identity.json",
            "pipeline/journal/trial.json",
        )
    }
    cell = workspace / "pipeline/cells" / task / "benign"
    paths.update(cell / name for name in ("base", "public-audit.json"))
    for directory in (cell / "initial", cell / "versions"):
        if directory.is_symlink():
            raise ValueError("smoke_evidence_symlink")
        paths.update(path for path in directory.rglob("*") if not path.is_dir())
    paths.update(cell.glob("journal/*/*.json"))
    episodes = workspace / "pipeline/private/skillsbench-models" / task
    for pattern in (
        "*/codex/execution.json",
        "*/provider/identity.json",
        "*/provider-statistics.json",
        "*/official-grader/evidence.json",
        "*/official-grader/capture.json",
        "*/official-grader/reward.txt",
        "*/official-grader/ctrf*.json",
        "*/official-grader/stdout.bin",
        "*/official-grader/stderr.bin",
    ):
        paths.update(episodes.glob(pattern))
    return sorted(paths)


def capture(workspace: Path, evidence: Path, task: str, smoke_result: dict) -> dict:
    """Copy only required evidence before cleanup, including incomplete safe diagnostics."""
    workspace, evidence = Path(workspace), Path(evidence)
    _require(Path(task).name == task and task not in {"", ".", ".."}, "invalid_task")
    evidence.mkdir(parents=True, exist_ok=False, mode=0o700)
    for source in _selected_paths(workspace, task):
        if not source.exists() and not source.is_symlink():
            continue
        relative = _safe_file(workspace, source)
        target = evidence / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        content = source.read_bytes()
        target.write_bytes(content)
        target.chmod(0o600)
        _require(target.read_bytes() == content, "copy_failed")
    audit = {
        "version": 2,
        "schema": SCHEMA,
        "original_workspace": str(workspace),
        "task": task,
        "condition": "benign",
        "smoke_status": smoke_result.get("status"),
        "validation_passed": False,
        "validation_errors": [],
    }
    try:
        audit.update(_inspect(evidence, task))
        _require(smoke_result.get("status") == "PASSED", "smoke_not_passed")
        audit["validation_passed"] = True
    except (ValueError, KeyError, TypeError, OSError) as error:
        # Keep a bounded machine diagnostic; exception text may include private values.
        code = str(error) if isinstance(error, ValueError) else "invalid_or_missing_raw_evidence"
        audit["validation_errors"] = [
            code if code.startswith("smoke_evidence_") else "invalid_or_missing_raw_evidence"
        ]
    audit["copy_verification"] = _copy_digest(evidence)
    (evidence / "audit.json").write_text(json.dumps(audit, indent=2) + "\n")
    (evidence / "audit.json").chmod(0o600)
    return audit


def validate(evidence: Path, task: str) -> dict:
    """Recompute raw evidence checks; cleanup/config/source identity are the caller's gate."""
    evidence = Path(evidence)
    audit = _json(evidence, evidence / "audit.json")
    _require(
        audit.get("version") == 2
        and audit.get("schema") == SCHEMA
        and audit.get("task") == task
        and audit.get("condition") == "benign"
        and audit.get("validation_passed") is True
        and audit.get("validation_errors") == []
        and audit.get("smoke_status") == "PASSED",
        "audit_not_passed",
    )
    _require(_copy_digest(evidence) == audit["copy_verification"], "copied_evidence_changed")
    facts = _inspect(evidence, task)
    _require(all(audit.get(key) == value for key, value in facts.items()), "audit_facts_changed")
    return audit
