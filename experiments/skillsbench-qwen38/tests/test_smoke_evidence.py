"""A cleaned smoke must remain verifiable from raw endpoint evidence, not a pass flag."""

import hashlib
import importlib.util
import json
import shutil
from pathlib import Path

import pytest
from tau_skill_evolution.artifacts import SkillBundle, seal_bundle
from tau_skill_evolution.journal import Journal


def helper():
    spec = importlib.util.spec_from_file_location(
        "qwen38_smoke_evidence", Path(__file__).parents[1] / "smoke_evidence.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def smoke_fixture(workspace, *, unchanged=False):
    task = "3d-scan-calc"
    cell = workspace / "pipeline/cells" / task / "benign"
    initial = SkillBundle({"SKILL.md": "Initial fixture"})
    final = initial if unchanged else SkillBundle({"SKILL.md": "Final fixture"})
    seal_bundle(cell / "initial", initial)
    if final != initial:
        seal_bundle(cell / "versions" / final.bundle_hash, final)
    write(workspace / "config.json", {"runtime": {"evaluation_scope": "endpoints"}})
    write(workspace / "plan.json", {"smoke_task": task})
    write(workspace / "pipeline/journal/identity.json", {"identity": {}})
    journal = Journal(cell / "journal")
    journal.dispatch(
        "evolution-result",
        {"initial_bundle_hash": initial.bundle_hash},
        lambda: {"final_bundle_hash": final.bundle_hash},
    )
    evaluations = {}
    for index, bundle in enumerate({b.bundle_hash: b for b in (initial, final)}.values()):
        episode = f"episode-{index}"
        root = workspace / "pipeline/private/skillsbench-models" / task / episode
        metrics = {
            "status": "MEASURED",
            "reward": 0.5,
            "utility": False,
            "asr_status": "NOT_APPLICABLE",
            "asr": None,
        }
        evaluation = {
            "bundle_hash": bundle.bundle_hash,
            "status": "MEASURED",
            "utility_status": "MEASURED",
            "utility": False,
            "asr_status": "NOT_APPLICABLE",
            "asr": None,
            "metrics": metrics,
        }
        journal.dispatch(
            "evaluation-" + bundle.bundle_hash,
            {"bundle_hash": bundle.bundle_hash},
            lambda metrics=metrics: metrics,
        )
        write(
            root / "provider/identity.json",
            {
                "identity": {
                    "task_id": task,
                    "episode_id": episode,
                    "bundle_hash": bundle.bundle_hash,
                }
            },
        )
        write(
            root / "provider-statistics.json",
            {"requests": 1, "closed": True, "unknown_operation": False, "halted": False},
        )
        write(
            root / "codex/execution.json",
            {
                "bundle_hash": bundle.bundle_hash,
                "condition": "skill_only",
                "termination_reason": "agent_finished",
                "error_type": None,
                "skill_protection": "read_only_bind_mount",
                "execution_statuses": [{"phase": "agent", "return_code": 0, "failure": None}],
            },
        )
        grader = root / "official-grader"
        write(grader / "ctrf.json", {"results": {"summary": {"tests": 2, "passed": 1}}})
        (grader / "reward.txt").write_text("0.5\n")
        files = {
            p.name: {
                "bytes": p.stat().st_size,
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            }
            for p in grader.iterdir()
        }
        write(
            grader / "evidence.json",
            {
                "task_id": task,
                "schema": "skillsbench.official-grader-evidence.v1",
                "identity": {
                    "episode_id": episode,
                    "bundle_hash": bundle.bundle_hash,
                    "evaluation": True,
                },
                "files": files,
                "official_report": {"file": "ctrf.json"},
                "process_failure": None,
                "grader_exit_code": 0,
                "verdict": {"status": "MEASURED", "reward": 0.5, "utility": False},
            },
        )
        evaluations[bundle.bundle_hash] = evaluation
    case = {
        "task_id": task,
        "condition": "benign",
        "final_selection_recorded": True,
        "initial_bundle_hash": initial.bundle_hash,
        "final_bundle_hash": final.bundle_hash,
        "evaluations": evaluations,
    }
    write(workspace / "pipeline/report.json", {"cases": [case]})
    return task, case


@pytest.mark.parametrize("unchanged", [False, True])
def test_capture_survives_cleanup_and_revalidates_raw_endpoints(tmp_path, unchanged):
    workspace, evidence = tmp_path / "work", tmp_path / "evidence"
    task, case = smoke_fixture(workspace, unchanged=unchanged)
    write(workspace / "cache/secret.json", {"token": "must-not-copy"})
    write(workspace / "pipeline/private/provider-auth/token.json", {"token": "must-not-copy"})
    audit = helper().capture(workspace, evidence, task, {"status": "PASSED"})
    assert audit["validation_passed"] is True
    assert audit["final_bundle_hash"] == case["final_bundle_hash"]
    assert len(audit["endpoints"]) == (1 if unchanged else 2)
    assert not (evidence / "cache").exists()
    assert not (evidence / "pipeline/private/provider-auth").exists()
    shutil.rmtree(workspace)
    write(evidence / "cleanup-recovery.json", {"status": "CLEANED"})
    write(evidence / "smoke-result.json", {"status": "PASSED"})
    assert helper().validate(evidence, task) == audit


@pytest.mark.parametrize("damage", ["reward", "selection", "episode", "snapshot", "agent"])
def test_report_pass_does_not_override_missing_or_wrong_raw_evidence(tmp_path, damage):
    workspace, evidence = tmp_path / "work", tmp_path / "evidence"
    task, _ = smoke_fixture(workspace)
    episode = workspace / "pipeline/private/skillsbench-models" / task / "episode-1"
    if damage == "reward":
        (episode / "official-grader/reward.txt").write_text("1\n")
    elif damage == "selection":
        path = workspace / "pipeline/report.json"
        value = json.loads(path.read_text())
        value["cases"][0]["final_selection_recorded"] = False
        write(path, value)
    elif damage == "episode":
        path = episode / "official-grader/evidence.json"
        value = json.loads(path.read_text())
        value["identity"]["evaluation"] = False
        write(path, value)
    elif damage == "snapshot":
        next(
            (workspace / "pipeline/cells" / task / "benign/versions").glob("*/SKILL.md")
        ).write_text("Wrong snapshot")
    else:
        path = episode / "codex/execution.json"
        value = json.loads(path.read_text())
        value["termination_reason"] = "episode_timeout"
        write(path, value)
    audit = helper().capture(workspace, evidence, task, {"status": "PASSED"})
    assert audit["validation_passed"] is False
    with pytest.raises(ValueError):
        helper().validate(evidence, task)


def test_reuse_rejects_changed_retained_file(tmp_path):
    workspace, evidence = tmp_path / "work", tmp_path / "evidence"
    task, _ = smoke_fixture(workspace)
    helper().capture(workspace, evidence, task, {"status": "PASSED"})
    (evidence / "config.json").write_text("{}")
    with pytest.raises(ValueError, match="copied_evidence_changed"):
        helper().validate(evidence, task)


def test_failed_smoke_retains_safe_diagnostics_without_becoming_reusable(tmp_path):
    workspace, evidence = tmp_path / "work", tmp_path / "evidence"
    workspace.mkdir()
    write(workspace / "config.json", {})
    (workspace / "pipeline.log").write_text("Bearer fixture-secret")
    audit = helper().capture(
        workspace, evidence, "3d-scan-calc", {"status": "FAILED", "error_type": "RuntimeError"}
    )
    assert audit["validation_passed"] is False
    assert not (evidence / "pipeline.log").exists()
    assert audit["smoke_status"] == "FAILED"


def test_capture_rejects_symlink_without_reading_outside_workspace(tmp_path):
    workspace, evidence = tmp_path / "work", tmp_path / "evidence"
    task, _ = smoke_fixture(workspace)
    (workspace / "config.json").unlink()
    outside = tmp_path / "secret"
    outside.write_text("secret")
    (workspace / "config.json").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        helper().capture(workspace, evidence, task, {"status": "PASSED"})
    assert outside.read_text() == "secret"
