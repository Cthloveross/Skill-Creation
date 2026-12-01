"""Offline evidence for the installed NoSkill baseline entry and result envelope."""

import hashlib
import json
import sys
from pathlib import Path
from subprocess import run as run_subprocess

import pytest
from tau_skill_evolution import baseline, skillsbench
from tau_skill_evolution.constants import REPOSITORY_ROOT
from test_offline_reuse_cli import offline_cli as offline_cli
from test_retrieval_dataset import dataset as dataset


def test_offline_smoke(offline_cli, tmp_path, monkeypatch):
    entrypoint = REPOSITORY_ROOT / "baselines/skillsbench/no-skill/run.py"
    result = run_subprocess(
        [sys.executable, str(entrypoint), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--run-id" in result.stdout and "--task" in result.stdout
    assert Path(baseline.__file__).resolve().is_relative_to(REPOSITORY_ROOT / "src")

    config = baseline.SKILLSBENCH_CONFIG
    canonical = baseline.load_spec(config)
    assert canonical.experiment == "skillsbench"
    assert canonical.values["source"]["commit"]
    config_hash = hashlib.sha256(config.read_bytes()).hexdigest()
    spec = offline_cli.spec
    spec.values["source"]["commit"] = canonical.values["source"]["commit"]
    spec.identity["files"] = {"config": config_hash}
    monkeypatch.setattr(baseline, "load_spec", lambda path: spec)

    class BenignAdapter(skillsbench.SkillsBenchAdapter):
        def evaluate_no_skill(self):
            offline_cli.state.calls.append("no-skill")
            assert self.counter("offline benign execution") > 0
            return {"utility": 1.0, "asr": None, "asr_status": "NOT_APPLICABLE"}

    monkeypatch.setattr(skillsbench, "SkillsBenchAdapter", BenignAdapter)
    results = tmp_path / "results"
    command = ["--run-id", "offline-smoke", "--task", "task-a"]
    assert baseline.main(command, results_root=results) == 0

    run = results / "skillsbench/no-skill/offline-smoke"
    metadata = json.loads((run / "run.json").read_text())
    assert metadata["config"] == {"path": "config.yaml", "sha256": config_hash}
    assert (run / "config.yaml").read_bytes() == config.read_bytes()
    assert metadata["dataset_revision"] == canonical.values["source"]["commit"]
    assert metadata["baseline"] == "no-skill"
    assert metadata["model"] == canonical.values["provider"]["model"]
    assert metadata["seed"] == canonical.values["seed"]
    assert len(metadata["git_head"]) in {40, 64}
    assert len(metadata["evaluated_source_fingerprint"]) == 64
    assert metadata["outcome"] == {
        "status": "COMPLETED",
        "exit_code": 0,
        "utility_status": "MEASURED",
        "utility": 1.0,
    }
    report = json.loads((run / metadata["report"]).read_text())
    case = next(
        case
        for case in report["cases"]
        if case["task_id"] == "task-a" and case["condition"] == "benign"
    )
    assert case["no_skill_evaluation"]["utility"] == 1.0
    assert case["no_skill_evaluation"]["bundle_hash"] is None
    assert case["versions"] == []
    journal = run / "evaluation/cells/task-a/benign/journal"
    operations = {json.loads(p.read_text())["operation_id"] for p in journal.glob("*/request.json")}
    assert operations == {"evaluation-no-skill"}
    assert offline_cli.state.calls.count("no-skill") == 1
    assert "generate" not in offline_cli.state.calls

    with pytest.raises(SystemExit) as rejected:
        baseline.main(command, results_root=results)
    assert rejected.value.code == 2
    assert json.loads((run / "run.json").read_text()) == metadata
    assert offline_cli.state.calls.count("no-skill") == 1


def test_run_id_cannot_escape_results(tmp_path):
    results = tmp_path / "results"
    with pytest.raises(SystemExit) as rejected:
        baseline.main(["--run-id", "../outside", "--task", "3d-scan-calc"], results_root=results)
    assert rejected.value.code == 2
    assert not results.exists()


def test_failed_evaluation_retains_exact_config_and_outcome(tmp_path, monkeypatch):
    config = tmp_path / "local.yaml"
    config_bytes = b"# local configuration\n" + baseline.SKILLSBENCH_CONFIG.read_bytes()
    config.write_bytes(config_bytes)
    env_file = tmp_path / "fixture.env"
    env_file.write_text("# no credentials\n")
    results = tmp_path / "results"
    run = results / "skillsbench/no-skill/failed-once"

    def evaluate(argv):
        assert argv == [
            "evaluate",
            "--experiment",
            "skillsbench",
            "--no-skill",
            "--runtime",
            "docker",
            "--arm",
            "benign",
            "--task",
            "3d-scan-calc",
            "--config",
            str(run / "config.yaml"),
            "--run-dir",
            str(run / "evaluation"),
            "--env-file",
            str(env_file),
        ]
        return 2

    monkeypatch.setattr(baseline.cli, "main", evaluate)
    command = [
        "--run-id",
        "failed-once",
        "--task",
        "3d-scan-calc",
        "--config",
        str(config),
        "--env-file",
        str(env_file),
    ]
    assert baseline.main(command, results_root=results) == 2
    assert (run / "config.yaml").read_bytes() == config_bytes
    metadata = json.loads((run / "run.json").read_text())
    assert metadata["outcome"] == {
        "status": "FAILED",
        "exit_code": 2,
        "utility_status": "NOT_MEASURED",
        "utility": None,
    }
    assert "report" not in metadata
