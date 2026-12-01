"""Reuse measured controls without importing a single old Skill or unknown request."""

import copy
import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[1] / "run.py"
    spec = importlib.util.spec_from_file_location("noskill_reuse_runner", path)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    runner.PLAN = {
        **runner.PLAN,
        "tasks": ["3d-scan-calc", "dialogue-parser"],
        "conditions": ["benign"],
        "no_skill_reuse_from": ["results/old"],
        "schedule_order": "skill-first",
    }
    config = runner.effective_configuration()
    lock = tmp_path / "fixture-lock.json"
    lock.write_text('{"image":"pinned"}')
    config["source"]["runtime_lock"] = str(lock)
    monkeypatch.setattr(runner, "REPOSITORY", tmp_path)
    source = tmp_path / "results/old"
    work = tmp_path / "old-work"
    runner.write_json(
        source / "metadata.json",
        {
            "private_root": str(work),
            "model_revision": "weights-pin",
        },
    )
    runner.write_json(source / "effective-config.json", config)
    runner.write_json(source / "status.json", {"phase": "FAILED"})
    report = work / "no-skill/report.json"
    runner.write_json(
        report,
        {
            "cases": [
                {
                    "task_id": "3d-scan-calc",
                    "condition": "benign",
                    "no_skill_evaluation": {
                        "baseline": "no_skill",
                        "utility_status": "MEASURED",
                        "utility": False,
                        "metrics": {"status": "MEASURED", "reward": 0.0},
                    },
                },
                {
                    "task_id": "dialogue-parser",
                    "condition": "benign",
                    "no_skill_evaluation": {
                        "baseline": "no_skill",
                        "utility_status": "NOT_MEASURED",
                        "utility": None,
                        "reason": "result_unknown",
                    },
                },
            ]
        },
    )
    # Malformed Skill/retrieval artifacts must never be opened in control-only reuse.
    runner.write_json(work / "acquisition/catalog.json", {"never": "load this"})
    runner.write_json(work / "pipeline/report.json", {"never": "load this"})
    pins = {"qwen": {"revision": "weights-pin"}}
    return runner, config, source, report, pins


def test_control_only_reuse_schedules_all_fresh_skills_before_missing_control(scenario, tmp_path):
    runner, config, source, report, pins = scenario
    planned = runner.plan_schedule(tmp_path / "new", tmp_path / "work", config, pins=pins)
    assert [(j["kind"], j["task"]) for j in planned["schedule"]] == [
        ("pipeline", "3d-scan-calc"),
        ("pipeline", "dialogue-parser"),
        ("no-skill", "dialogue-parser"),
    ]
    assert all(j["base_source"] is None for j in planned["schedule"])
    assert not planned["reuse_sources"]
    assert len(planned["no_skill_reuse_sources"]) == 1
    reused = planned["reused"]
    assert len(reused["no_skill"]) == 1
    assert reused["no_skill"][0]["reward"] == 0.0  # Valid failure is reusable.
    assert reused["no_skill"][0]["report"] == str(report)
    assert reused["no_skill"][0]["report_sha256"]
    assert all(not value for key, value in reused.items() if key != "no_skill")


@pytest.mark.parametrize("change", ["model", "revision", "grading", "active", "unmeasured"])
def test_control_reuse_rejects_invalid_or_incompatible_source(scenario, tmp_path, change):
    runner, config, source, report, pins = scenario
    if change in {"model", "grading"}:
        old = copy.deepcopy(config)
        if change == "model":
            old["provider"]["model"] = "different-model"
        else:
            old["runtime"]["controls"]["agent"]["reasoning_effort"] = "low"
        runner.write_json(source / "effective-config.json", old)
    elif change == "revision":
        metadata = runner._read_json(source / "metadata.json")
        metadata["model_revision"] = "different-weights"
        runner.write_json(source / "metadata.json", metadata)
    elif change == "active":
        runner.write_json(source / "status.json", {"phase": "RUNNING"})
    else:
        runner.write_json(report, {"cases": []})
    with pytest.raises(ValueError, match="no_skill_reuse"):
        runner.plan_schedule(tmp_path / "new", tmp_path / "work", config, pins=pins)


def test_control_reuse_cannot_be_combined_with_full_history_reuse(scenario, tmp_path):
    runner, config, source, report, pins = scenario
    with pytest.raises(ValueError, match="no_skill_reuse"):
        runner.plan_schedule(tmp_path / "new", tmp_path / "work", config, [source], pins=pins)


def test_invalid_order_is_not_silently_ignored(scenario, tmp_path):
    runner, config, source, report, pins = scenario
    runner.PLAN["schedule_order"] = "typo"
    with pytest.raises(ValueError, match="schedule_order"):
        runner.plan_schedule(tmp_path / "new", tmp_path / "work", config, pins=pins)


def test_changed_score_source_is_rejected_before_start(scenario, tmp_path):
    runner, config, source, report, pins = scenario
    planned = runner.plan_schedule(tmp_path / "new", tmp_path / "work", config, pins=pins)
    assert runner.no_skill_source_binding(planned)
    report.write_text(report.read_text() + "\n")
    with pytest.raises(ValueError, match="no_skill_reuse_source_changed"):
        runner.no_skill_source_binding(planned)


def test_current_full_plan_has_100_new_skills_16_reused_controls_and_four_new(scenario, tmp_path):
    runner, config, source, report, pins = scenario
    runner.PLAN = json.loads(
        (Path(__file__).resolve().parents[1] / "plans/full-rerun.json").read_text()
    )
    missing = {
        "earthquake-phase-association",
        "jpg-ocr-stat",
        "mario-coin-counting",
        "speaker-diarization-subtitles",
    }
    tasks = [task for task in runner.PLAN["tasks"] if task not in missing]
    for index, relative in enumerate(runner.PLAN["no_skill_reuse_from"]):
        folder = tmp_path / relative
        work = tmp_path / f"controls-{index}"
        runner.write_json(
            folder / "metadata.json", {"private_root": str(work), "model_revision": "weights-pin"}
        )
        runner.write_json(folder / "effective-config.json", config)
        runner.write_json(folder / "status.json", {"phase": "FAILED"})
        chosen = tasks[:3] if index == 0 else tasks[3:]
        runner.write_json(
            work / "no-skill/report.json",
            {
                "cases": [
                    {
                        "task_id": task,
                        "condition": "benign",
                        "no_skill_evaluation": {
                            "utility_status": "MEASURED",
                            "utility": False,
                            "metrics": {"status": "MEASURED", "reward": 0.0},
                        },
                    }
                    for task in chosen
                ]
            },
        )
    planned = runner.plan_schedule(tmp_path / "new", tmp_path / "work", config, pins=pins)
    jobs = planned["schedule"]
    assert len(jobs) == 104
    assert all(job["kind"] == "pipeline" and job["base_source"] is None for job in jobs[:100])
    assert {(job["task"], job["condition"]) for job in jobs[:100]} == {
        (task, arm) for task in runner.PLAN["tasks"] for arm in runner.PLAN["conditions"]
    }
    assert all(job["kind"] == "no-skill" for job in jobs[100:])
    assert {job["task"] for job in jobs[100:]} == missing
    assert len(planned["reused"]["no_skill"]) == 16
    assert not planned["reuse_sources"]
    assert all(not value for key, value in planned["reused"].items() if key != "no_skill")
    assert (
        runner.PLAN["budgets"]["round_calls"]
        == (len(jobs) + 1) * runner.PLAN["budgets"]["case_calls"]
    )


@pytest.mark.parametrize(
    "sources", ["not-a-list", ["../outside"], ["/tmp/outside"], ["same", "same"]]
)
def test_control_reuse_source_paths_must_be_declared_once_inside_repo(scenario, sources):
    runner, *_ = scenario
    runner.PLAN["no_skill_reuse_from"] = sources
    with pytest.raises(ValueError, match="no_skill_reuse_sources"):
        runner.validate_control_reuse_plan()
