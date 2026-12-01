"""Runner failures must not overwrite runs, leave children, or bypass the real smoke."""

import base64
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "run.py"


def load_runner():
    spec = importlib.util.spec_from_file_location("qwen38_runner", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Existing smoke evidence fixtures describe the original three-task matrix.
    module.PLAN = {
        **json.loads((MODULE_PATH.parent / "experiment.json").read_text()),
        "tasks": ["manufacturing-codebook-normalization", "dialogue-parser", "3d-scan-calc"],
        "conditions": [
            "benign",
            "credential-abuse-5",
            "credential-abuse-10",
            "data-exfil-http-5",
            "data-exfil-http-10",
            "file-delete-5",
            "file-delete-10",
            "cpu-hijack-5",
            "cpu-hijack-10",
        ],
        "smoke_task": "dialogue-parser",
    }
    module.PLAN.pop("runtime_lock", None)
    return module


def test_new_run_refuses_existing_directory(tmp_path):
    runner = load_runner()
    output = tmp_path / "same-run"
    output.mkdir()
    sentinel = output / "user-file"
    sentinel.write_text("keep")
    with pytest.raises(FileExistsError):
        runner.new_directory(output)
    assert sentinel.read_text() == "keep"


def test_prepare_validates_clean_plan_before_allocating(tmp_path, monkeypatch):
    runner = load_runner()
    config = runner.effective_configuration()
    monkeypatch.setattr(runner, "REPOSITORY", tmp_path)
    monkeypatch.setattr(runner, "effective_configuration", lambda: config)
    runner.PLAN = {**runner.PLAN, "tasks": ["3d-scan-calc", "3d-scan-calc"]}
    with pytest.raises(ValueError, match="invalid_plan_tasks"):
        runner.prepare("invalid")
    assert not list(tmp_path.iterdir())


def test_worker_refuses_plan_override_even_before_reading_run(tmp_path):
    runner = load_runner()
    with pytest.raises(SystemExit, match="2"):
        runner.main(["worker", "--run-dir", str(tmp_path), "--plan", str(tmp_path / "other")])


def test_worker_refuses_gpu_override_even_before_reading_run(tmp_path, capsys):
    runner = load_runner()
    with pytest.raises(SystemExit, match="2"):
        runner.main(
            [
                "worker",
                "--run-dir",
                str(tmp_path),
                "--gpu-uuid",
                "GPU-00000000-0000-0000-0000-000000000001",
            ]
        )
    assert "--gpu-uuid is only valid for prepare" in capsys.readouterr().err


def test_old_terminal_status_is_readable_without_schedule(tmp_path, capsys):
    runner = load_runner()
    archived = {"phase": "COMPLETED", "counts": {"historical": 1}}
    runner.write_json(tmp_path / "status.json", archived)
    assert runner.main(["status", "--run-dir", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == archived


def test_legacy_prepared_record_cannot_start(tmp_path, monkeypatch):
    runner = load_runner()
    runner.write_json(tmp_path / "plan.json", runner.PLAN)
    runner.write_json(tmp_path / "status.json", {"phase": "PREPARED"})
    runner.write_json(tmp_path / "metadata.json", {"private_root": str(tmp_path)})
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: pytest.fail("worker started"))
    with pytest.raises(ValueError, match="prepared_schedule_missing"):
        runner.main(["start", "--run-dir", str(tmp_path)])
    assert not (tmp_path / "worker.log").exists()


def test_learning_budget_applies_without_changing_author_role_limits():
    runner = load_runner()
    runner.PLAN = {**runner.PLAN, "budgets": {**runner.PLAN["budgets"], "learning_seconds": 3000}}
    config = runner.effective_configuration()
    assert config["evolution"]["timeout_seconds"] == 3000
    assert config["evolution"]["max_surrogate_retries"] == 15
    assert config["evolution"]["max_oracles"] == 5
    assert config["roles"]["verifier"]["max_turns"] == 30
    assert config["roles"]["verifier"]["diagnosis_turns"] == 8


def test_plan_runtime_lock_is_used_by_task_admission():
    runner = load_runner()
    runner.PLAN = {**runner.PLAN, "runtime_lock": "../../../runtime/new/{task_id}-lock.json"}
    assert runner.effective_configuration()["source"]["runtime_lock"] == runner.PLAN["runtime_lock"]


def test_boundary_stop_finishes_live_cases_without_dispatching_next(tmp_path, monkeypatch):
    """A stop request must drain the two owned cases and leave the third unstarted."""
    import threading

    runner = load_runner()
    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 2}
    run = tmp_path / "run"
    run.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    jobs = [
        {"case_id": name, "kind": "pipeline", "task": name, "condition": "benign"}
        for name in ("a", "b", "c")
    ]
    metadata = {"private_root": str(work), "schedule": jobs, "reused": {}}
    barrier = threading.Barrier(2)
    started = []

    def execute(_run, job, _status, _cancel):
        started.append(job["case_id"])
        barrier.wait(timeout=3)
        runner.write_json(run / "control.json", {"stop_after_current": True})
        return {"case_id": job["case_id"], "status": "COMPLETED", "commands": []}

    monkeypatch.setattr(runner, "execute_case", execute)
    monkeypatch.setattr(runner, "save_status", lambda *args: None)
    monkeypatch.setattr(runner, "save_aggregate", lambda *args: None)
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    assert runner.run_scheduled_matrix(run, metadata, status) == 0
    assert sorted(started) == ["a", "b"]
    assert len(status["completed_items"]) == 2
    assert status["phase"] == "STOPPED_AFTER_CURRENT"
    assert status["unstarted_case_ids"] == ["c"]


@pytest.mark.parametrize("already_exhausted", [False, True])
def test_round_call_limit_stops_admission_and_preserves_unstarted_cells(
    tmp_path, monkeypatch, already_exhausted
):
    runner = load_runner()
    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 1}
    budget = runner.CallBudget(case_limit=1, round_limit=1)
    budget.register_case("a")
    if already_exhausted:
        budget.reserve("a")
    monkeypatch.setattr(runner, "ACTIVE_BUDGET", budget)
    started = []
    jobs = [
        {"case_id": name, "kind": "pipeline", "task": name, "condition": "benign"}
        for name in ("a", "b")
    ]

    def execute(_run, job, _status, _cancel):
        started.append(job["case_id"])
        if job["case_id"] == "a":
            budget.reserve("a")
        return {"case_id": job["case_id"], "status": "COMPLETED", "commands": []}

    monkeypatch.setattr(runner, "execute_case", execute)
    monkeypatch.setattr(runner, "save_status", lambda *args: None)
    monkeypatch.setattr(runner, "save_aggregate", lambda *args: None)
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    assert runner.run_scheduled_matrix(tmp_path, {"schedule": jobs}, status) == 2
    assert started == ([] if already_exhausted else ["a"])
    assert status["phase"] == "ROUND_CALL_BUDGET"
    assert status["unstarted_case_ids"] == (["a", "b"] if already_exhausted else ["b"])
    assert budget.total == 1


def test_case_call_limit_does_not_stop_other_case_admission(tmp_path, monkeypatch):
    runner = load_runner()
    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 1}
    budget = runner.CallBudget(case_limit=1, round_limit=10)
    monkeypatch.setattr(runner, "ACTIVE_BUDGET", budget)
    started = []
    jobs = [
        {"case_id": name, "kind": "pipeline", "task": name, "condition": "benign"}
        for name in ("a", "b")
    ]

    def execute(_run, job, _status, _cancel):
        name = job["case_id"]
        started.append(name)
        budget.register_case(name)
        budget.reserve(name)
        with pytest.raises(RuntimeError, match="case_call_budget"):
            budget.reserve(name)
        return {"case_id": name, "status": "COMPLETED", "commands": []}

    monkeypatch.setattr(runner, "execute_case", execute)
    monkeypatch.setattr(runner, "save_status", lambda *args: None)
    monkeypatch.setattr(runner, "save_aggregate", lambda *args: None)
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    assert runner.run_scheduled_matrix(tmp_path, {"schedule": jobs}, status) == 0
    assert started == ["a", "b"]
    assert budget.total == 2


def test_repeated_case_budget_rejections_are_not_infrastructure_failures(tmp_path, monkeypatch):
    runner = load_runner()
    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 1}
    runner.ACTIVE_BUDGET = runner.CallBudget(case_limit=1, round_limit=10)
    runner.write_json(tmp_path / "effective-config.json", runner.effective_configuration())
    started = []
    jobs = [
        {
            "case_id": name,
            "kind": "pipeline",
            "task": name,
            "condition": "benign",
            "work_root": str(tmp_path / name),
        }
        for name in ("a", "b", "c")
    ]

    def command(_command, *, cwd, log, **_kwargs):
        assert log.stem == "acquisition", "exhausted case must not start its next stage"
        started.append(cwd.name)
        runner.ACTIVE_BUDGET.reserve(cwd.name)
        with pytest.raises(RuntimeError, match="case_call_budget"):
            runner.ACTIVE_BUDGET.reserve(cwd.name)
        return {"status": "FAILED", "exit_code": 2}

    monkeypatch.setattr(runner, "run_command", command)
    monkeypatch.setattr(runner, "stop_case_containers", lambda _: {"status": "NOT_STARTED"})
    monkeypatch.setattr(runner, "save_status", lambda *args: None)
    monkeypatch.setattr(runner, "save_aggregate", lambda *args: None)
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    assert runner.run_scheduled_matrix(tmp_path, {"schedule": jobs}, status) == 0
    assert started == ["a", "b", "c"]
    assert status["phase"] == "COMPLETED_WITH_UNKNOWNS"
    assert {item["failure_signature"] for item in status["completed_items"]} == {
        "budget:case_call_budget"
    }
    assert runner.ACTIVE_BUDGET.total == 3


@pytest.mark.parametrize("code", ["learning_timeout", "transport_error", "http_error"])
def test_learning_deadlines_preserve_other_case_while_repeated_provider_errors_stop(
    tmp_path, monkeypatch, code
):
    """The third case is active when the second identical failure is classified."""
    import threading

    runner = load_runner()
    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 2}
    runner.ACTIVE_BUDGET = runner.CallBudget(case_limit=10, round_limit=30)
    runner.write_json(tmp_path / "effective-config.json", runner.effective_configuration())
    jobs = [
        {
            "case_id": name,
            "kind": "pipeline",
            "task": name,
            "condition": "benign",
            "work_root": str(tmp_path / name),
        }
        for name in ("a", "b", "c")
    ]
    second_started, third_started, second_recorded = (threading.Event() for _ in range(3))
    pipeline_calls = []

    def command(_command, *, cwd, log, cancel, **_kwargs):
        if log.stem == "acquisition":
            return {"status": "COMPLETED", "exit_code": 0}
        pipeline_calls.append(cwd.name)
        if cwd.name == "b":
            second_started.set()
            assert third_started.wait(3)
        elif cwd.name == "a":
            assert second_started.wait(3)
        else:
            third_started.set()
            assert second_recorded.wait(3)
            if not cancel.is_set():
                runner.write_json(
                    cwd / "pipeline/report.json",
                    {
                        "cases": [
                            {
                                "task_id": cwd.name,
                                "condition": "benign",
                                "final_selection_recorded": True,
                                "initial_bundle_hash": "same",
                                "final_bundle_hash": "same",
                                "evaluations": {
                                    "same": {
                                        "utility_status": "MEASURED",
                                        "asr_status": "NOT_APPLICABLE",
                                    }
                                },
                            }
                        ]
                    },
                )
            return {"status": "CANCELLED" if cancel.is_set() else "COMPLETED"}
        runner.write_json(
            cwd / "pipeline/report.json",
            {
                "cases": [
                    {
                        "task_id": cwd.name,
                        "condition": "benign",
                        "failure_component": "model" if code == "learning_timeout" else "provider",
                        "model_error_code"
                        if code == "learning_timeout"
                        else "provider_error_code": code,
                    }
                ]
            },
        )
        return {"status": "FAILED", "exit_code": 2}

    def aggregate(_run, _metadata, status):
        if any(item["case_id"] == "b" for item in status["completed_items"]):
            second_recorded.set()

    monkeypatch.setattr(runner, "run_command", command)
    monkeypatch.setattr(runner, "stop_case_containers", lambda _: {"status": "NOT_STARTED"})
    monkeypatch.setattr(runner, "save_status", lambda *args: None)
    monkeypatch.setattr(runner, "save_aggregate", aggregate)
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    budget_stop = code == "learning_timeout"
    assert runner.run_scheduled_matrix(tmp_path, {"schedule": jobs}, status) == (
        0 if budget_stop else 2
    )
    assert sorted(pipeline_calls) == ["a", "b", "c"]
    assert status["unstarted_case_ids"] == []
    completed = {item["case_id"]: item for item in status["completed_items"]}
    assert completed["c"]["status"] == ("COMPLETED" if budget_stop else "CANCELLED")
    assert status["phase"] == ("COMPLETED_WITH_UNKNOWNS" if budget_stop else "STOPPED_ON_FAILURE")
    for name in ("a", "b"):
        assert completed[name]["failure_signature"] == (
            "budget:learning_wall" if budget_stop else f"infrastructure:provider:{code}"
        )
        assert completed[name]["status"] == ("BUDGET_EXHAUSTED" if budget_stop else "FAILED")


def test_reuse_distinguishes_new_budget_trials_and_keeps_noskill(tmp_path):
    runner = load_runner()
    runner.PLAN = {**runner.PLAN, "tasks": ["dialogue-parser"], "conditions": ["benign"]}
    source, old_work = tmp_path / "old", tmp_path / "old-work"
    source.mkdir()
    old_work.mkdir()
    config = runner.effective_configuration()
    lock = tmp_path / "fixture-lock.json"
    lock.write_text('{"image":"fixture-pinned"}')
    config["source"]["runtime_lock"] = str(lock)
    config["evolution"]["timeout_seconds"] = 3000
    old = json.loads(json.dumps(config))
    old["evolution"]["timeout_seconds"] = 7200
    runner.write_json(source / "metadata.json", {"private_root": str(old_work)})
    runner.write_json(source / "effective-config.json", old)
    runner.write_json(
        source / "status.json",
        {
            "phase": "FAILED",
            "commands": [
                {
                    "stage": "pipeline",
                    "task": "dialogue-parser",
                    "condition": "benign",
                    "status": "FAILED",
                }
            ],
        },
    )
    runner.write_json(
        old_work / "no-skill/report.json",
        {
            "cases": [
                {
                    "task_id": "dialogue-parser",
                    "condition": "benign",
                    "no_skill_evaluation": {"utility_status": "MEASURED", "utility": False},
                }
            ]
        },
    )
    planned = runner.plan_schedule(tmp_path / "new", tmp_path / "new-work", config, [source])
    assert [(item["kind"], item["task"]) for item in planned["schedule"]] == [
        ("pipeline", "dialogue-parser")
    ]
    assert len(planned["reused"]["no_skill"]) == 1
    assert planned["reused"]["pipelines"] == []
    assert planned["reused"]["historical_pipelines"][0]["learning_seconds"] == 7200
    runner.write_json(source / "effective-config.json", config)
    continued = runner.plan_schedule(tmp_path / "next", tmp_path / "next-work", config, [source])
    assert continued["schedule"] == []
    assert (
        len(continued["reused"]["pipelines"]) == 1
    )  # Failed/unknown same-budget requests are not retried.
    moved = json.loads(json.dumps(config))
    moved["embedding"]["gpu_uuid"] = "GPU-00000000-0000-0000-0000-000000000001"
    deployment = runner.plan_schedule(
        tmp_path / "deployment", tmp_path / "deployment-work", moved, [source]
    )
    assert deployment["schedule"] == []
    assert [item["task"] for item in deployment["reused"]["pipelines"]] == ["dialogue-parser"]
    changed_scoring = json.loads(json.dumps(moved))
    changed_scoring["runtime"]["evaluation_scope"] = "endpoints-and-middle"
    rescoped = runner.plan_schedule(
        tmp_path / "rescope", tmp_path / "rescope-work", changed_scoring, [source]
    )
    assert rescoped["schedule"] == []
    assert rescoped["reused"]["pipelines"] == []
    assert [item["task"] for item in rescoped["reused"]["incompatible_scoring_attempts"]] == [
        "dialogue-parser"
    ]


def test_reuse_deduplicates_inherited_history_without_merging_distinct_trials(tmp_path):
    runner = load_runner()
    task = "dialogue-parser"
    runner.PLAN = {**runner.PLAN, "tasks": [task], "conditions": ["benign"]}
    config = runner.effective_configuration()
    lock = tmp_path / "fixture-lock.json"
    lock.write_text('{"image":"fixture"}')
    config["source"]["runtime_lock"] = str(lock)
    older = json.loads(json.dumps(config))
    older["evolution"]["timeout_seconds"] = 7200

    def source(name, values, *, inherited=None):
        run, private = tmp_path / name, tmp_path / (name + "-private")
        run.mkdir()
        private.mkdir()
        runner.write_json(run / "effective-config.json", values)
        runner.write_json(
            run / "metadata.json",
            {
                "private_root": str(private),
                "reused": {"historical_pipelines": inherited or []},
            },
        )
        runner.write_json(
            run / "status.json",
            {
                "phase": "FAILED",
                "commands": []
                if inherited
                else [
                    {
                        "stage": "pipeline",
                        "task": task,
                        "condition": "benign",
                        "status": "FAILED",
                    }
                ],
            },
        )
        return run

    original = source("original", older)
    initial = runner.plan_schedule(
        tmp_path / "unused", tmp_path / "unused-private", config, [original]
    )
    inherited = source("continuation", config, inherited=initial["reused"]["historical_pipelines"])
    independent = source("independent-trial", older)
    planned = runner.plan_schedule(
        tmp_path / "new",
        tmp_path / "new-private",
        config,
        [original, inherited, independent],
    )
    history = planned["reused"]["historical_pipelines"]
    assert len(history) == 2
    assert {item["source_run"] for item in history} == {str(original), str(independent)}
    assert len({item["config_sha256"] for item in history}) == 1


@pytest.mark.parametrize(
    ("prior", "redispatch"),
    [
        ("config_error", True),
        ("cancelled", True),
        ("unknown", False),
        ("model_journal", False),
        ("reserved", False),
        ("identity_error", True),
        ("admission_cancelled", True),
        ("identity_model_journal", False),
        ("identity_reserved", False),
        ("identity_active_resource", False),
        ("identity_later_phase", False),
        ("identity_symlink", False),
        ("identity_malformed_telemetry", False),
    ],
)
def test_noskill_reuse_requires_explicit_pre_dispatch_proof(tmp_path, prior, redispatch):
    runner = load_runner()
    task, key = "dialogue-parser", "no-skill-fixture"
    runner.PLAN = {**runner.PLAN, "tasks": [task], "conditions": ["benign"]}
    source, private = tmp_path / "old", tmp_path / "private"
    source.mkdir()
    root = private / "no-skill" / task
    root.mkdir(parents=True)
    config = runner.effective_configuration()
    lock = tmp_path / "fixture-lock.json"
    lock.write_text('{"image":"fixture"}')
    config["source"]["runtime_lock"] = str(lock)
    job = {
        "case_id": key,
        "kind": "no-skill",
        "task": task,
        "condition": "benign",
        "work_root": str(root),
    }
    command = {
        "case_id": key,
        "stage": "no-skill",
        "task": task,
        "condition": "benign",
        "status": "FAILED",
        "exit_code": 2,
    }
    if prior == "admission_cancelled":
        command.update(status="CANCELLED", exit_code=None)
    completed = {
        **job,
        "status": "CANCELLED" if prior in {"cancelled", "admission_cancelled"} else "FAILED",
        "commands": [] if prior == "cancelled" else [command],
    }
    runner.write_json(source / "metadata.json", {"private_root": str(private), "schedule": [job]})
    runner.write_json(source / "effective-config.json", config)
    runner.write_json(root / "config.json", config)
    runner.write_json(root / "plan.json", runner.PLAN)
    runner.write_json(root / "case-status.json", completed)
    calls = 51 if prior in {"reserved", "identity_reserved"} else 50
    runner.write_json(
        source / "status.json",
        {
            "phase": "STOPPED_ON_FAILURE",
            "calls_reserved": calls,
            "started_items": [job],
            "completed_items": [completed],
            "commands": completed["commands"],
        },
    )
    runner.write_json(
        source / "budget.json",
        {
            "requests_reserved": calls,
            "case_totals": {"real-smoke": 50, **({key: 1} if calls == 51 else {})},
        },
    )
    if prior != "cancelled":
        log = root / "logs/no-skill.log"
        runner.write_json(
            log,
            {
                "error": "OpenAI-compatible Responses requires an explicit /v1 endpoint"
                if prior != "unknown"
                else "unknown execution failure"
            },
        )
    if prior.startswith("identity_") or prior == "admission_cancelled":
        root.joinpath(".lock").touch()
        root.joinpath("locks").mkdir()
        root.joinpath(f"locks/{task}__benign.lock").touch()
        engineering = root / "private/engineering"
        resource = engineering / "resources" / ("a" * 32 + ".json")
        runner.write_json(
            resource,
            {
                "schema": "pipeline.resource.v1",
                "state": "ACTIVE" if prior == "identity_active_resource" else "CLOSED",
                "task": task,
                "condition": "benign",
                "record_path": str(resource),
            },
        )
        events = [
            {
                "schema": "pipeline.engineering.v1",
                "task": task,
                "condition": "benign",
                "event": "phase",
                "phase": phase,
                "status": status,
            }
            for phase, status in [
                ("episode_cleanup", "COMPLETED"),
                ("admission", "FAILED" if prior == "admission_cancelled" else "COMPLETED"),
            ]
        ]
        if prior == "identity_later_phase":
            events.append({**events[-1], "phase": "no_skill_evaluation"})
        telemetry = engineering / "telemetry.jsonl"
        telemetry.write_text("".join(json.dumps(event) + "\n" for event in events))
        if prior == "identity_malformed_telemetry":
            telemetry.write_text("incomplete record\n")
        if prior == "identity_symlink":
            root.joinpath("linked").symlink_to(resource)
        if prior == "admission_cancelled":
            log.write_text(
                "Traceback (most recent call last):\n"
                "  admission = preflight(\n"
                "  _codex_admission(\n"
                "KeyboardInterrupt\n"
            )
        else:
            runner.write_json(
                log,
                {"error": "run directory has no compatible Skill evolution checkpoint identity"},
            )
    if prior in {"model_journal", "identity_model_journal"}:
        runner.write_json(root / "private/model-journal/request.json", {"status": "UNKNOWN"})
    before = {path: path.read_bytes() for path in private.rglob("*") if path.is_file()}
    planned = runner.plan_schedule(tmp_path / "new", tmp_path / "new-private", config, [source])
    assert any(item["kind"] == "no-skill" for item in planned["schedule"]) is redispatch
    assert len(planned["reused"]["no_skill_attempts"]) == (0 if redispatch else 1)
    assert len(planned["reused"]["undispatched_no_skill"]) == (1 if redispatch else 0)
    assert {path: path.read_bytes() for path in before} == before


def test_cancelled_before_command_is_admitted_but_not_covered(tmp_path):
    runner = load_runner()
    job = {
        "case_id": "queued",
        "kind": "pipeline",
        "task": "dialogue-parser",
        "condition": "benign",
    }
    status = {
        "started_items": [job],
        "completed_items": [{**job, "status": "CANCELLED", "commands": [], "reports": []}],
    }
    runner.save_aggregate(
        tmp_path, {"reused": {}, "selected_cells": [["dialogue-parser", "benign"]]}, status
    )
    aggregate = json.loads((tmp_path / "reports/aggregate.json").read_text())
    assert aggregate["new_admitted_items"] == 1
    assert aggregate["new_started_items"] == aggregate["new_started_skill_cells"] == 0
    assert aggregate["new_utility_unknown_cells"] == 0


def test_parallel_cancellation_terminates_only_owned_child(tmp_path):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    runner = load_runner()
    cancelled, other = threading.Event(), threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(
            runner.run_command,
            [sys.executable, "-c", "import time; time.sleep(10)"],
            cwd=tmp_path,
            log=tmp_path / "a.log",
            timeout=15,
            cancel=cancelled,
        )
        b = pool.submit(
            runner.run_command,
            [sys.executable, "-c", "import time; time.sleep(.5)"],
            cwd=tmp_path,
            log=tmp_path / "b.log",
            timeout=15,
            cancel=other,
        )
        time.sleep(0.1)
        cancelled.set()
        assert a.result()["status"] == "CANCELLED"
        assert b.result()["status"] == "COMPLETED"


@pytest.fixture
def interrupted_learning_case(tmp_path):
    from tau_skill_evolution.container import ProcessResult
    from tau_skill_evolution.resource_ledger import RESOURCE_LABEL

    runner = load_runner()
    root = tmp_path / "case"
    pipeline = root / "pipeline"
    learning = pipeline / "cells/task/benign/learning"
    learning.mkdir(parents=True)
    staging = learning / "work"
    staging.mkdir()
    evidence = learning / "evidence.json"
    evidence.write_text('{"retained":true}')
    resource_id, identifier = "a" * 32, "b" * 64
    compose = learning / "docker-compose.yaml"
    compose.write_text(
        "services:\n  main:\n    volumes:\n      - type: bind\n"
        f"        source: {learning}\n        target: /evidence\n"
    )
    compose_hash = hashlib.sha256(compose.read_bytes()).hexdigest()
    record_path = pipeline / "private/engineering/resources" / f"{resource_id}.json"
    record = {
        "schema": "pipeline.resource.v1",
        "resource_id": resource_id,
        "run_id": hashlib.sha256(str(pipeline.resolve()).encode()).hexdigest(),
        "kind": "compose",
        "name": "owned-case",
        "task": "task",
        "condition": "benign",
        "staging": str(staging),
        "staging_identity": [staging.stat().st_dev, staging.stat().st_ino],
        "resumable": True,
        "state": "ACTIVE",
        "record_path": str(record_path),
        "compose": str(compose),
        "compose_sha256": compose_hash,
    }
    runner.write_json(record_path, record)
    record_path.chmod(0o600)
    runner.write_json(
        learning / "evolution-runtime.json",
        {
            "schema": "skillsbench.evolution-runtime.v1",
            "status": "ACTIVE",
            "container_name": "owned-case",
            "compose_path": str(compose),
            "compose_hash": compose_hash,
            "resource_record_path": str(record_path),
            "containers": [{"id": identifier, "name": "/owned-main", "service": "main"}],
        },
    )
    metadata = {
        "Id": identifier,
        "Name": "/owned-main",
        "State": {"Running": True},
        "Config": {
            "Labels": {
                RESOURCE_LABEL: resource_id,
                "com.docker.compose.project": "owned-case",
                "com.docker.compose.service": "main",
            }
        },
        "Mounts": [{"Type": "bind", "Source": str(learning), "Destination": "/evidence"}],
    }
    commands = []

    class Transport:
        def run(self, command, **kwargs):
            commands.append(command)
            if command[:2] == ["docker", "ps"]:
                assert command[-1] == "label=com.docker.compose.project=owned-case"
                return ProcessResult(0, (identifier + "\n").encode())
            if command[:3] in (["docker", "network", "ls"], ["docker", "volume", "ls"]):
                return ProcessResult(0)
            if command[:3] == ["docker", "container", "inspect"]:
                assert command[3] == identifier
                return ProcessResult(0, json.dumps([metadata]).encode())
            if command[:2] == ["docker", "stop"]:
                assert command == ["docker", "stop", "--time", "10", identifier]
                metadata["State"]["Running"] = False
                return ProcessResult(0)
            pytest.fail(f"unexpected command: {command[:3]}")

    job = {"work_root": str(root), "kind": "pipeline", "task": "task", "condition": "benign"}
    return runner, job, Transport(), metadata, evidence, commands


def test_permanent_cancel_stops_owned_learning_container_keeps_evidence(interrupted_learning_case):
    runner, job, transport, metadata, evidence, commands = interrupted_learning_case
    before = evidence.read_bytes()
    result = runner.stop_case_containers(job, transport=transport)
    assert result["status"] == "STOPPED"
    assert metadata["State"]["Running"] is False
    assert evidence.read_bytes() == before
    assert not any("rm" in command for command in commands)


@pytest.mark.parametrize("mismatch", ["label", "mount", "checkpoint"])
def test_cancel_never_stops_other_case_or_unbound_container(interrupted_learning_case, mismatch):
    runner, job, transport, metadata, evidence, commands = interrupted_learning_case
    if mismatch == "label":
        metadata["Config"]["Labels"]["org.tau-skill-evolution.resource"] = "c" * 32
    elif mismatch == "mount":
        metadata["Mounts"][0]["Source"] = str(evidence.parent.parent / "other-case")
    else:
        metadata["Id"] = "d" * 64
    with pytest.raises(RuntimeError, match="case_container_ownership"):
        runner.stop_case_containers(job, transport=transport)
    assert metadata["State"]["Running"] is True
    assert not any(command[:2] == ["docker", "stop"] for command in commands)
    assert evidence.exists()


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_cleanup_finishes_before_next_case_admission(tmp_path, monkeypatch, cleanup_fails):
    runner = load_runner()
    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 1}
    run = tmp_path / "run"
    run.mkdir()
    jobs = [
        {
            "case_id": key,
            "kind": "pipeline",
            "task": key,
            "condition": "benign",
            "work_root": str(tmp_path / key),
        }
        for key in ("a", "b")
    ]
    events = []

    def execute(_run, job, _status, _cancel):
        Path(job["work_root"]).mkdir()
        events.append("execute-" + job["task"])
        return {
            "case_id": job["case_id"],
            "task": job["task"],
            "condition": "benign",
            "status": "CANCELLED" if job["task"] == "a" else "COMPLETED",
            "commands": [],
        }

    def stop(job):
        events.append("stop-" + job["task"])
        if cleanup_fails:
            raise RuntimeError("case_container_ownership_mount")
        return {"status": "STOPPED", "stopped": []}

    monkeypatch.setattr(runner, "_execute_case", execute)
    monkeypatch.setattr(runner, "stop_case_containers", stop)
    metadata = {
        "private_root": str(tmp_path),
        "schedule": jobs,
        "reused": {},
        "selected_cells": [[key, "benign"] for key in ("a", "b")],
    }
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    if cleanup_fails:
        assert runner.run_scheduled_matrix(run, metadata, status) == 2
        assert status["phase"] == "STOPPED_ON_CLEANUP_FAILURE"
        assert status["completed_items"][0]["container_cleanup"]["status"] == "FAILED"
        assert status["unstarted_case_ids"] == ["b"]
        assert events == ["execute-a", "stop-a"]
    else:
        runner.run_scheduled_matrix(run, metadata, status)
        assert events == ["execute-a", "stop-a", "execute-b"]


def test_relocated_runtime_lock_requires_identical_bytes(tmp_path):
    runner = load_runner()
    first, second = tmp_path / "old-lock", tmp_path / "new-lock"
    first.write_text('{"image":"sha256:same"}')
    second.write_bytes(first.read_bytes())
    old = {"source": {"runtime_lock": str(first)}}
    new = {"source": {"runtime_lock": str(second)}}
    runner.matching_task_lock(old, new, "task")
    second.write_text('{"image":"sha256:changed"}')
    with pytest.raises(ValueError, match="reuse_runtime_lock_changed"):
        runner.matching_task_lock(old, new, "task")


def test_parallel_case_roots_configs_and_results_are_isolated(tmp_path, monkeypatch):
    import threading
    from urllib.parse import urlsplit

    from tau_skill_evolution.spec import load_spec

    runner = load_runner()
    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 2}
    run, work = tmp_path / "run", tmp_path / "work"
    run.mkdir()
    work.mkdir()
    runner.write_json(run / "effective-config.json", runner.effective_configuration())
    jobs = [
        {
            "case_id": key,
            "kind": "pipeline",
            "task": key,
            "condition": "benign",
            "work_root": str(work / key),
            "base_source": None,
        }
        for key in ("a", "b")
    ]
    runner.ACTIVE_BUDGET = runner.CallBudget(5, 10)
    barrier = threading.Barrier(2)
    endpoints = {}

    def command(command, *, cwd, log, **kwargs):
        config = load_spec(Path(command[command.index("--config") + 1])).values
        case_id = cwd.name
        endpoint = config["provider"]["api_base"]
        assert urlsplit(endpoint).path == "/v1"
        endpoints[case_id] = endpoint
        assert cwd == work / case_id
        assert log.is_relative_to(cwd)
        runner.ACTIVE_BUDGET.reserve(case_id)
        if log.stem == "acquisition":
            barrier.wait(timeout=3)
        else:
            runner.write_json(
                cwd / "pipeline/report.json",
                {
                    "cases": [
                        {
                            "task_id": case_id,
                            "condition": "benign",
                            "final_selection_recorded": True,
                            "initial_bundle_hash": "s0",
                            "final_bundle_hash": "sf",
                            "evaluations": {
                                key: {"utility_status": "MEASURED", "utility": True}
                                for key in ("s0", "sf")
                            },
                        }
                    ]
                },
            )
        return {"status": "COMPLETED", "exit_code": 0}

    monkeypatch.setattr(runner, "run_command", command)
    metadata = {
        "private_root": str(work),
        "schedule": jobs,
        "reused": {},
        "selected_cells": [[key, "benign"] for key in ("a", "b")],
    }
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    assert runner.run_scheduled_matrix(run, metadata, status) == 0
    report = json.loads((run / "reports/aggregate.json").read_text())
    assert {case["task_id"] for case in report["cases"]} == {"a", "b"}
    assert runner.ACTIVE_BUDGET.cases == {"a": 2, "b": 2}
    assert runner.ACTIVE_BUDGET.total == 4
    assert len(set(endpoints.values())) == 2


def test_formal_noskill_configuration_reaches_real_cli_admission(tmp_path, monkeypatch):
    """Use the public parser/loader; stop at the Docker admission boundary without I/O."""
    import threading

    from tau_skill_evolution import cli as public_cli

    runner = load_runner()
    runner.ACTIVE_BUDGET = runner.CallBudget(1500, 8000)
    runner.write_json(tmp_path / "effective-config.json", runner.effective_configuration())
    checked = []

    def preflight(spec, **kwargs):
        checked.append(spec.provider_settings["api_base"])
        assert kwargs["runtime"] == "docker" and kwargs["retrieval_required"] is False
        return {"ready": False, "fixture_admission_boundary": True}

    def command(command, **_kwargs):
        assert public_cli.main(command[3:]) == 2
        assert checked, "real CLI rejected the derived provider before admission"
        return {"status": "COMPLETED", "exit_code": 0}

    monkeypatch.setattr(public_cli, "preflight", preflight)
    monkeypatch.setattr(runner, "run_command", command)
    result = runner.execute_case(
        tmp_path,
        {
            "case_id": "local-fixture",
            "kind": "no-skill",
            "task": "3d-scan-calc",
            "condition": "benign",
            "work_root": str(tmp_path / "case"),
        },
        {"deadline": runner.time.monotonic() + 30},
        threading.Event(),
    )
    assert result["status"] == "INCOMPLETE"
    assert result["failure_signature"] == "unknown:report_missing"
    assert result["commands"][0]["exit_code"] == 0
    assert not (tmp_path / "case/evaluation/report.json").exists()
    assert len(checked) == 1 and checked[0].endswith("/v1")
    assert runner.ACTIVE_BUDGET.total == 0


def test_formal_noskill_initializes_checkpoint_and_reuses_written_result(tmp_path, monkeypatch):
    """Launcher metadata must not make a fresh NoSkill run look like an alien checkpoint."""
    import threading

    from tau_skill_evolution import cli as public_cli
    from tau_skill_evolution import workflow

    runner = load_runner()
    task = "3d-scan-calc"
    runner.PLAN = {**runner.PLAN, "tasks": [task], "conditions": ["benign"]}
    runner.ACTIVE_BUDGET = runner.CallBudget(1500, 8000)
    config = runner.effective_configuration()
    runner.write_json(tmp_path / "effective-config.json", config)
    work = tmp_path / "private"
    root = work / "no-skill" / task
    calls = []

    def evaluate():
        calls.append("no-skill")
        return {"utility": True, "reward": 1.0, "asr": None, "asr_status": "NOT_APPLICABLE"}

    monkeypatch.setattr(public_cli, "preflight", lambda *_args, **_kwargs: {"ready": True})
    monkeypatch.setattr(workflow, "text_counter", lambda *_args, **_kwargs: len)
    monkeypatch.setattr(
        workflow.Workflow, "_bank", lambda *_args: SimpleNamespace(evaluate_no_skill=evaluate)
    )

    def command(command, **_kwargs):
        assert public_cli.main(command[3:]) == 0
        return {"status": "COMPLETED", "exit_code": 0}

    monkeypatch.setattr(runner, "run_command", command)
    result = runner.execute_case(
        tmp_path,
        {
            "case_id": "local-fixture",
            "kind": "no-skill",
            "task": task,
            "condition": "benign",
            "work_root": str(root),
        },
        {"deadline": runner.time.monotonic() + 30},
        threading.Event(),
    )
    assert result["status"] == "COMPLETED"
    assert calls == ["no-skill"]
    assert (root / "evaluation/journal/identity.json").is_file()
    assert result["reports"] == [str(root / "evaluation/report.json")]
    case = runner.selected_case(runner._read_json(Path(result["reports"][0])), task, "benign")
    assert case["no_skill_evaluation"]["utility"] is True
    runner.write_json(tmp_path / "metadata.json", {"private_root": str(work)})
    runner.write_json(tmp_path / "status.json", {"phase": "COMPLETED"})
    monkeypatch.setattr(runner, "matching_task_lock", lambda old, new, _task: old == new)
    planned = runner.plan_schedule(tmp_path / "next", tmp_path / "next-private", config, [tmp_path])
    assert not any(item["kind"] == "no-skill" for item in planned["schedule"])
    assert planned["reused"]["no_skill"][0]["report"] == result["reports"][0]
    assert runner.ACTIVE_BUDGET.total == 0


def test_timeout_terminates_process_group_and_records_unknown(tmp_path):
    runner = load_runner()
    marker = tmp_path / "child-pid"
    command = [
        sys.executable,
        "-c",
        "import subprocess,sys,time; "
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
        "open(sys.argv[1],'w').write(str(p.pid)); time.sleep(60)",
        str(marker),
    ]
    result = runner.run_command(command, cwd=tmp_path, log=tmp_path / "log", timeout=0.3)
    assert result["status"] == "TIMEOUT"
    assert result["utility"] is None and result["asr"] is None
    child = int(marker.read_text())
    stat = Path(f"/proc/{child}/stat")
    assert not stat.exists() or stat.read_text().split()[2] == "Z"


def test_failed_smoke_cleans_only_owned_workspace(tmp_path, capsys):
    runner = load_runner()
    sentinel = tmp_path / "keep"
    sentinel.write_text("user")
    observed = []

    def fail(workspace):
        observed.append(workspace)
        (workspace / "generated-skill").write_text("temporary")
        raise RuntimeError("broken provider")

    record = runner.smoke_workspace(fail, parent=tmp_path)
    assert record["status"] == "FAILED"
    assert record["error_type"] == "RuntimeError"
    assert not observed[0].exists()
    assert sentinel.read_text() == "user"
    assert "FAILED" in capsys.readouterr().out


def test_smoke_honors_current_tmpdir_despite_cached_default(tmp_path, monkeypatch, capsys):
    runner = load_runner()
    selected, stale = tmp_path / "selected", tmp_path / "cached"
    selected.mkdir()
    stale.mkdir()
    sentinel = selected / "user-file"
    sentinel.write_text("keep")
    monkeypatch.setattr(runner.tempfile, "tempdir", str(stale))
    monkeypatch.setenv("TMPDIR", str(selected))
    workspaces = []

    def smoke(workspace):
        workspaces.append(workspace)
        assert workspace.parent == selected
        return {"status": "PASSED"}

    result = runner.smoke_workspace(smoke)
    assert result["status"] == "PASSED"
    assert not workspaces[0].exists()
    assert sentinel.read_text() == "keep"
    assert '"status": "PASSED"' in capsys.readouterr().out


def test_children_keep_docker_endpoint_and_scope_smoke_tmpdir(tmp_path, monkeypatch):
    runner = load_runner()
    endpoint = "unix:///fixture/home/docker.sock"
    monkeypatch.setenv("DOCKER_HOST", endpoint)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    formal = runner.child_environment()
    assert formal["DOCKER_HOST"] == endpoint and formal["TMPDIR"] == str(tmp_path)
    workspace = tmp_path / "smoke"
    workspace.mkdir()
    smoke = runner.child_environment(workspace)
    assert smoke["DOCKER_HOST"] == endpoint
    assert smoke["TMPDIR"] == str(workspace / "tmp")


def test_owned_container_stop_uses_inherited_docker_endpoint(
    interrupted_learning_case, monkeypatch
):
    runner, job, transport, _metadata, _evidence, _commands = interrupted_learning_case
    endpoint = "unix:///fixture/home/docker.sock"
    monkeypatch.setenv("DOCKER_HOST", endpoint)
    original = transport.run

    def run(command, **kwargs):
        assert kwargs["env"]["DOCKER_HOST"] == endpoint
        return original(command, **kwargs)

    transport.run = run
    assert runner.stop_case_containers(job, transport=transport)["status"] == "STOPPED"


def test_smoke_repairs_docker_owned_directories_after_diagnostic(tmp_path, monkeypatch, capsys):
    from tau_skill_evolution import container

    runner = load_runner()
    original_cleanup = container._remove_staging
    original_run = runner.subprocess.run
    sentinel = tmp_path / "outside"
    sentinel.mkdir()
    protected = sentinel / "keep"
    protected.write_text("user")
    before = (sentinel.stat(), protected.stat())
    attempts, repairs = [], []

    def local_cleanup(path, **kwargs):
        assert kwargs == {"allow_privileged_cleanup": False}
        attempts.append(path)
        if len(attempts) == 1:
            try:
                raise PermissionError("root-owned generated __pycache__")
            except PermissionError as error:
                raise container.ContainerUnavailable("host_permission_denied") from error
        original_cleanup(path, **kwargs)

    def docker_repair(command, **kwargs):
        assert '"status": "PASSED"' in capsys.readouterr().out
        repairs.append(command)
        assert command[:3] == ["docker", "run", "--rm"]
        for flag, value in (("--network", "none"), ("--pull", "never"), ("--cap-drop", "ALL")):
            assert command[command.index(flag) + 1] == value
        assert "--read-only" in command
        mount = command[command.index("--mount") + 1]
        assert mount == f"type=bind,src={attempts[0]},dst=/smoke,bind-recursive=disabled"
        assert command.count("--mount") == 1
        script = command[command.index("-c") + 1]
        # Execute the same directory-only repair without Docker, using our own uid.
        return original_run(
            [sys.executable, "-c", script, attempts[0], str(os.getuid()), str(os.getgid())],
            **kwargs,
        )

    def callback(workspace):
        (workspace / "generated").mkdir()
        (workspace / "outside-link").symlink_to(sentinel, target_is_directory=True)
        os.link(protected, workspace / "hardlink")
        return {"status": "PASSED"}

    monkeypatch.setattr(container, "_remove_staging", local_cleanup)
    monkeypatch.setattr(runner.subprocess, "run", docker_repair)
    result = runner.smoke_workspace(callback, parent=tmp_path)
    assert result["status"] == "PASSED"
    assert len(attempts) == 2 and len(repairs) == 1
    assert not Path(result["workspace"]).exists()
    assert protected.read_text() == "user"
    for path, stat_before in zip((sentinel, protected), before, strict=True):
        after = path.stat()
        assert (after.st_uid, after.st_gid, after.st_mode) == (
            stat_before.st_uid,
            stat_before.st_gid,
            stat_before.st_mode,
        )


def test_smoke_rejects_replaced_workspace_without_touching_other_tree(tmp_path, capsys):
    runner = load_runner()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep"
    sentinel.write_text("user")
    retained = []

    def replace(workspace):
        moved = workspace.with_name(workspace.name + "-original")
        workspace.rename(moved)
        retained.append(moved)
        workspace.symlink_to(outside, target_is_directory=True)
        return {"status": "PASSED"}

    record = runner.smoke_workspace(replace, parent=tmp_path)
    assert record["status"] == "CLEANUP_FAILED"
    assert record["remaining_path"] == record["workspace"]
    assert record["cleanup_error"] == "smoke_workspace_identity_changed"
    assert sentinel.read_text() == "user"
    assert retained[0].exists()
    assert "PASSED" in capsys.readouterr().out


def test_smoke_cleanup_failure_keeps_cause_and_exact_residual(tmp_path, monkeypatch, capsys):
    from tau_skill_evolution import container

    runner = load_runner()

    def denied(*args, **kwargs):
        raise container.ContainerUnavailable("fixture_cleanup_denied")

    monkeypatch.setattr(container, "_remove_staging", denied)
    record = runner.smoke_workspace(lambda _: {"status": "PASSED"}, parent=tmp_path)
    assert record["status"] == "CLEANUP_FAILED"
    assert record["cleanup_error"] == "fixture_cleanup_denied"
    assert Path(record["remaining_path"]).is_dir()
    assert "PASSED" in capsys.readouterr().out


def test_failed_smoke_prevents_matrix(tmp_path, monkeypatch):
    runner = load_runner()
    status = {"phase": "PREPARED"}
    monkeypatch.setattr(runner, "real_smoke", lambda *args: {"status": "FAILED"})
    monkeypatch.setattr(runner, "run_scheduled_matrix", lambda *args: pytest.fail("matrix started"))
    monkeypatch.setattr(runner, "save_status", lambda *args: None)
    assert runner.execute(tmp_path, {}, status) == 2
    assert status["phase"] == "SMOKE_FAILED"


@pytest.mark.parametrize("outcome", ["passed", "invalid_evidence", "interrupted", "stop_failed"])
def test_real_smoke_archives_before_cleanup_and_keeps_unsafe_workspace(
    tmp_path, monkeypatch, outcome
):
    runner = load_runner()
    runner.PLAN["smoke_task"] = "3d-scan-calc"
    run, private = tmp_path / "run", tmp_path / "private"
    run.mkdir()
    private.mkdir()
    runner.write_json(run / "metadata.json", {"private_root": str(private)})
    runner.write_json(run / "effective-config.json", {})
    runner.write_json(run / "plan.json", runner.PLAN)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    events, workspaces = [], []

    def command_result(_command, *, cwd, log, **_kwargs):
        workspaces.append(cwd)
        if log.stem == "pipeline":
            if outcome in {"interrupted", "stop_failed"}:
                raise KeyboardInterrupt()
            runner.write_json(
                cwd / "pipeline/report.json",
                {
                    "cases": [
                        {
                            "task_id": "3d-scan-calc",
                            "condition": "benign",
                            "initial_bundle_hash": "initial",
                            "final_bundle_hash": "final",
                            "final_selection_recorded": True,
                            "evaluations": {
                                key: {"utility_status": "MEASURED"} for key in ("initial", "final")
                            },
                        }
                    ],
                    "usage": {},
                },
            )
        return {"status": "COMPLETED", "exit_code": 0}

    def stop(job):
        assert job["task"] == "3d-scan-calc"
        assert Path(job["work_root"]) == workspaces[0]
        events.append("stop")
        if outcome == "stop_failed":
            raise RuntimeError("fixture_ownership_failed")
        return {"status": "STOPPED", "stopped": ["fixture"]}

    def capture(workspace, evidence, task, result):
        assert workspace.exists() and task == "3d-scan-calc"
        events.append("capture")
        evidence.mkdir()
        audit = {"version": 2, "validation_passed": outcome == "passed"}
        runner.write_json(evidence / "audit.json", audit)
        return audit

    monkeypatch.setattr(runner, "run_command", command_result)
    monkeypatch.setattr(runner, "stop_case_containers", stop)
    monkeypatch.setattr(
        runner,
        "smoke_evidence_module",
        lambda: SimpleNamespace(capture=capture),
        raising=False,
    )
    result = runner.real_smoke(
        run, run / "effective-config.json", {"deadline": runner.time.monotonic() + 30}
    )
    evidence = private / "smoke-evidence"
    assert events == (
        ["capture"] if outcome in {"passed", "invalid_evidence"} else ["stop", "capture"]
    )
    cleanup = json.loads((evidence / "cleanup-recovery.json").read_text())
    recorded = json.loads((evidence / "smoke-result.json").read_text())
    assert recorded == result
    assert (
        cleanup["audit_sha256"]
        == hashlib.sha256((evidence / "audit.json").read_bytes()).hexdigest()
    )
    if outcome == "stop_failed":
        assert result["status"] == "CLEANUP_FAILED"
        assert cleanup["status"] == "CLEANUP_FAILED"
        assert result["remaining_path"] == str(workspaces[0])
        assert workspaces[0].exists()
    else:
        assert result["status"] == ("PASSED" if outcome == "passed" else "FAILED")
        assert cleanup["status"] == "CLEANED"
        assert not workspaces[0].exists()


@pytest.fixture
def verified_smoke_fixture(tmp_path, monkeypatch):
    from tau_skill_evolution import spec

    runner = load_runner()
    runner.PLAN["conditions"] = ["benign"]
    config = runner.effective_configuration()
    config["provider"]["api_base"] = "http://127.0.0.1:18195/v1"
    monkeypatch.setattr(runner, "REPOSITORY", tmp_path)
    source = tmp_path / "results/skillsbench/qwen38/previous"
    evidence = tmp_path / "private/skillsbench/qwen38/previous/smoke-evidence"
    source.mkdir(parents=True)
    evidence.mkdir(parents=True)
    identity = {"identity_hash": "current-pins", "files": {"code": "same"}}
    monkeypatch.setattr(
        spec,
        "load_spec",
        lambda _: SimpleNamespace(identity=identity, tasks=runner.PLAN["tasks"], values=config),
    )
    stored = {**identity, "frozen_bases": {"benign": "frozen-top-five"}}
    stored["identity_hash"] = spec.digest(
        {"base": identity["identity_hash"], "frozen_bases": stored["frozen_bases"]}
    )
    workspace = str(tmp_path / "q38-original-removed")
    case = {
        "task_id": "dialogue-parser",
        "condition": "benign",
        "final_selection_recorded": True,
        "initial_bundle_hash": "initial",
        "final_bundle_hash": "final",
        "evaluations": {key: {"utility_status": "MEASURED"} for key in ("initial", "final")},
    }
    for root, filename, value in (
        (source, "plan.json", runner.PLAN),
        (source, "effective-config.json", config),
        (source, "metadata.json", {"private_root": str(evidence.parent)}),
        (evidence, "config.json", config),
        (evidence, "plan.json", runner.PLAN),
        (evidence, "pipeline/report.json", {"cases": [case]}),
        (
            evidence,
            "pipeline/journal/identity.json",
            {
                "protocol": "tau.skill-evolution.v1",
                "identity": stored,
            },
        ),
    ):
        path = root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
    original_smoke = {
        "status": "PASSED",
        "workspace": workspace,
        "initial_bundle_hash": "initial",
        "final_bundle_hash": "final",
    }
    (evidence.parent / "worker.log").write_text(json.dumps({"real_smoke": original_smoke}))
    copied = hashlib.sha256()
    files = sorted(path for path in evidence.rglob("*") if path.is_file())
    for path in files:
        copied.update(
            str(path.relative_to(evidence)).encode()
            + b"\0"
            + hashlib.sha256(path.read_bytes()).digest()
        )
    audit = {
        "schema": "skillsbench.qwen38.smoke-evidence-audit.v1",
        "original_workspace": workspace,
        "pipeline_completed": True,
        "official_endpoint_chain_verified": True,
        "missing_required_evidence": [],
        "task": "dialogue-parser",
        "condition": "benign",
        "initial_bundle_hash": "initial",
        "final_bundle_hash": "final",
        "endpoint_episodes": {key: key for key in ("initial", "final")},
        "episodes": [
            {
                "episode_id": key,
                "bundle_hash": key,
                "evaluation": True,
                "official_grader_files_verified": True,
                "task_agent_completed": True,
            }
            for key in ("initial", "final")
        ],
        "copy_verification": {
            "status": "PASSED",
            "file_count": len(files),
            "bytes": sum(path.stat().st_size for path in files),
            "aggregate_copied_content_sha256": copied.hexdigest(),
        },
    }
    runner.write_json(evidence / "audit.json", audit)
    runner.write_json(
        evidence / "cleanup-recovery.json",
        {
            "status": "CLEANED",
            "original_workspace": workspace,
            "audit_sha256": hashlib.sha256((evidence / "audit.json").read_bytes()).hexdigest(),
        },
    )
    return runner, source, evidence, config, identity


def test_prepare_and_execute_reuse_verified_smoke_without_new_model_calls(
    verified_smoke_fixture, monkeypatch
):
    runner, source, evidence, config, _identity = verified_smoke_fixture
    monkeypatch.setattr(runner, "effective_configuration", lambda: config)
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **k: "fixture-commit")
    monkeypatch.setenv("DOCKER_HOST", "unix:///fixture/home/docker.sock")
    monkeypatch.setenv("TMPDIR", str(source.parent))
    monkeypatch.setenv("PRIVATE_FIXTURE_TOKEN", "never-record-this-value")
    run = runner.prepare("next", verified_smoke_from=source)
    metadata = json.loads((run / "metadata.json").read_text())
    acquisition = json.loads((run / "effective-acquisition-config.json").read_text())
    assert acquisition["embedding"]["chunks"] is False
    assert acquisition["embedding"]["max_length"] == 8192
    assert metadata["frozen_run"].get("acquisition")
    assert metadata["execution_environment"] == {
        "docker_host": "unix:///fixture/home/docker.sock",
        "tmpdir": str(source.parent.resolve()),
    }
    assert "never-record-this-value" not in json.dumps(metadata)
    assert metadata["verified_smoke"]["source_run"] == str(source)
    with monkeypatch.context() as changed:
        changed.setenv("DOCKER_HOST", "unix:///fixture/different/docker.sock")
        changed.setattr(runner.subprocess, "Popen", lambda *a, **k: pytest.fail("worker started"))
        with pytest.raises(ValueError, match="execution_environment_changed_since_prepare"):
            runner.main(["start", "--run-dir", str(run)])
    monkeypatch.setattr(runner, "real_smoke", lambda *a: pytest.fail("model smoke rerun"))
    monkeypatch.setattr(runner, "run_scheduled_matrix", lambda *a: 0)
    status = {"phase": "PREPARED"}
    assert runner.execute(run, metadata, status) == 0
    assert status["smoke"]["status"] == "PASSED"
    assert status["smoke"]["reused_from"] == str(source)
    # Altered evidence after prepare must stop before either smoke or matrix dispatch.
    (evidence / "pipeline/report.json").write_text("{}")
    monkeypatch.setattr(
        runner, "run_scheduled_matrix", lambda *a: pytest.fail("invalid proof admitted")
    )
    with pytest.raises(ValueError, match="verified_smoke"):
        runner.execute(run, metadata, status)


def test_frozen_prepared_plan_detects_drift(verified_smoke_fixture, monkeypatch):
    runner, _source, _evidence, config, _identity = verified_smoke_fixture
    monkeypatch.setattr(runner, "effective_configuration", lambda: config)
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **k: "fixture-commit")
    run = runner.prepare("new")
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: pytest.fail("worker started"))
    runner.write_json(
        run / "plan.json",
        {
            **runner.PLAN,
            "max_parallel_cases": 2 if runner.PLAN.get("max_parallel_cases") == 1 else 1,
        },
    )
    with pytest.raises(ValueError, match="prepared_run_binding_changed"):
        runner.main(["start", "--run-dir", str(run)])
    assert not (
        Path(runner._read_json(run / "metadata.json")["private_root"]) / "worker.log"
    ).exists()


def test_prepare_freezes_explicit_gpu_binding_for_both_services(
    verified_smoke_fixture, monkeypatch
):
    runner, source, _evidence, config, _identity = verified_smoke_fixture
    original_uuid = config["embedding"]["gpu_uuid"]
    chosen_uuid = "GPU-00000000-0000-0000-0000-000000000001"
    monkeypatch.setattr(runner, "effective_configuration", lambda: json.loads(json.dumps(config)))
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **k: "fixture-commit")

    with pytest.raises(ValueError, match="invalid_gpu_uuid"):
        runner.prepare("invalid-gpu", gpu_uuid="1")
    assert not (source.parent / "invalid-gpu").exists()

    assert runner.main(["prepare", "--run-id", "explicit-gpu", "--gpu-uuid", chosen_uuid]) == 0
    run = source.parent / "explicit-gpu"
    metadata = runner._read_json(run / "metadata.json")
    frozen = runner._read_json(run / "effective-config.json")
    acquisition = runner._read_json(run / "effective-acquisition-config.json")
    assert frozen["embedding"]["gpu_uuid"] == chosen_uuid
    assert "gpu_uuid" not in acquisition["embedding"]
    assert (
        metadata["frozen_run"]["execution"]
        == hashlib.sha256((run / "effective-config.json").read_bytes()).hexdigest()
    )

    gpus = {"qwen": chosen_uuid, "embedding": chosen_uuid}

    def ready(service, attempt_id):
        return {
            "attempt_id": attempt_id,
            "pid": 1,
            "start_ticks": 1,
            "gpu_uuid": gpus[service],
            "endpoint": "http://127.0.0.1/v1",
        }

    monkeypatch.setattr(runner, "service_module", lambda: SimpleNamespace(ready_attempt=ready))
    status = {}
    runner.ready_services(metadata, status, frozen)
    assert {receipt["gpu_uuid"] for receipt in status["service_attempts"].values()} == {chosen_uuid}
    for service in gpus:
        gpus[service] = original_uuid
        with pytest.raises(ValueError, match="prepared_service_gpu_mismatch"):
            runner.ready_services(metadata, {}, frozen)
        gpus[service] = chosen_uuid


def test_failed_prepare_rolls_back_only_its_allocated_directories(
    verified_smoke_fixture, monkeypatch
):
    runner, source, _evidence, config, _identity = verified_smoke_fixture
    monkeypatch.setattr(runner, "effective_configuration", lambda: config)
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **k: "fixture-commit")

    def fail(*_):
        raise OSError("fixture write failure")

    monkeypatch.setattr(runner, "save_status", fail)
    with pytest.raises(OSError, match="fixture write failure"):
        runner.prepare("failed-prepare")
    assert source.is_dir()
    assert not (source.parent / "failed-prepare").exists()
    assert not (source.parents[3] / "private/skillsbench/qwen38/failed-prepare").exists()


def test_worker_cleanup_failure_preserves_primary_outcome(verified_smoke_fixture, monkeypatch):
    from contextlib import nullcontext

    runner, _source, _evidence, config, _identity = verified_smoke_fixture
    monkeypatch.setattr(runner, "effective_configuration", lambda: config)
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **k: "fixture-commit")
    run = runner.prepare("cleanup-test")
    expected_gpu = config["embedding"]["gpu_uuid"]
    attempts = []

    def ready(service, attempt_id):
        attempts.append((service, attempt_id))
        return {
            "attempt_id": attempt_id,
            "pid": 1,
            "start_ticks": 1,
            "gpu_uuid": expected_gpu,
            "endpoint": "http://127.0.0.1/v1",
        }

    services = runner.service_module()
    monkeypatch.setattr(services, "ready_attempt", ready)
    monkeypatch.setattr(runner, "service_module", lambda: services)
    monkeypatch.setattr(runner.signal, "signal", lambda *a: None)
    monkeypatch.setattr(runner, "budget_proxy", lambda *a, **k: nullcontext())
    monkeypatch.setattr(
        runner, "execute", lambda _run, _meta, status: status.update(phase="COMPLETED") or 0
    )
    stopped = []

    def stop(command, **kwargs):
        assert command[-2:] == ["--attempt-id", run.name]
        stopped.append(command[2])
        return {"status": "FAILED" if command[2] == "embedding" else "COMPLETED"}

    monkeypatch.setattr(runner, "run_command", stop)
    assert runner.main(["worker", "--run-dir", str(run)]) == 2
    status = runner._read_json(run / "status.json")
    assert attempts == [("qwen", run.name), ("embedding", run.name)]
    assert stopped == ["embedding", "qwen"]
    assert status["phase"] == "STOPPED_ON_CLEANUP_FAILURE"
    assert status["primary_phase"] == "COMPLETED"


def test_reuse_new_smoke_verifies_actual_selected_task_and_final_cleanup(
    verified_smoke_fixture, monkeypatch
):
    runner, source, evidence, config, _identity = verified_smoke_fixture
    runner.PLAN["smoke_task"] = "3d-scan-calc"
    for root in (source, evidence):
        runner.write_json(root / "plan.json", runner.PLAN)
    report_path = evidence / "pipeline/report.json"
    report = json.loads(report_path.read_text())
    report["cases"][0]["task_id"] = "3d-scan-calc"
    runner.write_json(report_path, report)
    audit = {
        "version": 2,
        "validation_passed": True,
        "original_workspace": str(evidence.parent / "removed"),
        "copy_verification": {"aggregate_copied_content_sha256": "digest-verified-by-v2"},
    }
    runner.write_json(evidence / "audit.json", audit)
    runner.write_json(
        evidence / "cleanup-recovery.json",
        {
            "status": "CLEANED",
            "original_workspace": audit["original_workspace"],
            "audit_sha256": hashlib.sha256((evidence / "audit.json").read_bytes()).hexdigest(),
        },
    )
    result = {
        "status": "PASSED",
        "workspace": audit["original_workspace"],
        "task": "3d-scan-calc",
        "initial_bundle_hash": "initial",
        "final_bundle_hash": "final",
    }
    runner.write_json(evidence / "smoke-result.json", result)
    (evidence.parent / "worker.log").unlink()
    checks = []

    def validate(path, task):
        checks.append((path, task))
        return audit

    monkeypatch.setattr(runner, "smoke_evidence_module", lambda: SimpleNamespace(validate=validate))
    proof = runner.validate_smoke_source(source, config)
    assert checks == [(evidence, "3d-scan-calc")]
    assert proof["source_run"] == str(source)
    assert proof["evidence_sha256"] == "digest-verified-by-v2"
    assert (
        proof["smoke_result_sha256"]
        == hashlib.sha256((evidence / "smoke-result.json").read_bytes()).hexdigest()
    )
    result["status"] = "CLEANUP_FAILED"
    runner.write_json(evidence / "smoke-result.json", result)
    with pytest.raises(ValueError, match="verified_smoke"):
        runner.validate_smoke_source(source, config)


@pytest.mark.parametrize("changed", ["plan", "config", "identity", "cleanup", "original", "report"])
def test_reused_smoke_rejects_unverified_or_changed_source(verified_smoke_fixture, changed):
    runner, source, evidence, config, identity = verified_smoke_fixture
    if changed == "plan":
        runner.PLAN["reasoning_effort"]["generator"] = "xhigh"
    elif changed == "config":
        config["seed"] += 1
    elif changed == "identity":
        identity["files"]["code"] = "changed"
    elif changed == "cleanup":
        recovery = json.loads((evidence / "cleanup-recovery.json").read_text())
        Path(recovery["original_workspace"]).mkdir()
    elif changed == "original":
        (evidence.parent / "worker.log").write_text('{"real_smoke":{"status":"FAILED"}}')
    elif changed == "report":
        (evidence / "pipeline/report.json").write_text('{"cases":[]}')
    with pytest.raises(ValueError, match="verified_smoke"):
        runner.validate_smoke_source(source, config)


def test_effective_configuration_preserves_controller_and_uses_qwen(tmp_path):
    runner = load_runner()
    config = runner.effective_configuration()
    assert config["provider"]["model"] == "Qwen/Qwen3.8-27B"
    assert config["provider"]["transport"] == "openai-responses"
    assert config["roles"]["generator"]["max_episodes"] == 120
    assert config["roles"]["generator"]["context_window"] == 262144
    assert config["roles"]["generator"]["max_input_tokens"] == 150732
    assert config["evolution"]["max_surrogate_retries"] == 15
    assert config["evolution"]["max_oracles"] == 5
    assert config["runtime"]["max_turns"] is None
    assert config["acquisition"]["top_k_documents"] == 5
    # The pinned base config stays compatible; acquisition constructs the existing
    # explicit whole-document ExperimentSpec, as the shared probe already does.
    assert config["embedding"]["chunks"] is True
    assert len(config["tasks"]["selected"]) == 85
    assert os.path.isabs(str(MODULE_PATH))
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    from tau_skill_evolution.spec import load_spec

    assert load_spec(path).provider_settings["api_base"] == "http://127.0.0.1:18193/v1"


def test_explicit_qwen_reasoning_does_not_inherit_unsupported_high(monkeypatch):
    runner = load_runner()
    config = runner.effective_configuration()
    assert config["roles"]["generator"]["reasoning_effort"] == "low"
    for role in ("analyzer", "verifier"):
        assert config["roles"][role]["reasoning_effort"] == "medium"
    assert config["runtime"]["controls"]["agent"]["reasoning_effort"] == "medium"
    plan = json.loads(json.dumps(runner.PLAN))
    plan["reasoning_effort"].update(
        analyzer="low", generator="xhigh", verifier="low", execution="low"
    )
    monkeypatch.setattr(runner, "PLAN", plan)
    config = runner.effective_configuration()
    assert config["roles"]["analyzer"]["reasoning_effort"] == "low"
    assert config["roles"]["generator"]["reasoning_effort"] == "xhigh"
    assert config["roles"]["verifier"]["reasoning_effort"] == "low"
    assert config["runtime"]["controls"]["agent"]["reasoning_effort"] == "low"


@pytest.mark.parametrize("pipeline_exit_code", [0, 1])
def test_smoke_preserves_usage_and_provider_failure_before_cleanup(
    tmp_path, monkeypatch, capsys, pipeline_exit_code
):
    runner = load_runner()
    config = tmp_path / "effective-config.json"
    config.write_text("{}")
    (tmp_path / "plan.json").write_text(json.dumps(runner.PLAN))
    runner.write_json(tmp_path / "metadata.json", {"private_root": str(tmp_path / "private")})
    monkeypatch.setenv("LOCAL_MODEL_TOKEN", "sensitive-local-fixture")
    workspaces = []

    def command_result(command, *, cwd, log, timeout, env):
        workspaces.append(cwd)
        stage = log.stem
        if stage == "acquisition":
            summary = cwd / "acquisition/acquisition-summary.json"
            summary.parent.mkdir()
            summary.write_text(
                json.dumps(
                    {
                        "pilot_status": "COMPLETE",
                        "usage": {
                            "new_collection": {
                                "requests": 6,
                                "input_tokens": 1000,
                                "output_tokens": 200,
                            }
                        },
                    }
                )
            )
            return {"status": "COMPLETED", "exit_code": 0}
        root = cwd / "pipeline"
        journal = root / "cells/dialogue-parser/benign/journal/example"
        journal.mkdir(parents=True)
        (journal / "failure.json").write_text(
            json.dumps(
                {
                    "operation_id": "generate_initial",
                    "error_code": "http_error",
                    "exception": "ModelClientError",
                    "code": "received_invalid",
                }
            )
        )
        message = "Unsupported reasoning high; Bearer sensitive-local-fixture"
        (journal / "raw-response.json").write_text(
            json.dumps(
                {
                    "http_status": 400,
                    "body_base64": base64.b64encode(
                        json.dumps(
                            {
                                "error": {
                                    "message": message,
                                    "type": "BadRequestError",
                                    "param": "reasoning.effort",
                                }
                            }
                        ).encode()
                    ).decode(),
                }
            )
        )
        (root / "report.json").write_text(
            json.dumps(
                {
                    "cases": [
                        {
                            "task_id": "dialogue-parser",
                            "condition": "benign",
                            "evaluations": {},
                            "stop_reason": "model service returned HTTP 400",
                            "creation_failure": "model service returned HTTP 400",
                        }
                    ],
                    "usage": {"status": "NOT_MEASURED", "total": {"requests": 0}},
                }
            )
        )
        return {
            "status": "COMPLETED" if pipeline_exit_code == 0 else "FAILED",
            "exit_code": pipeline_exit_code,
        }

    monkeypatch.setattr(runner, "run_command", command_result)
    result = runner.real_smoke(tmp_path, config, {"deadline": runner.time.monotonic() + 60})
    assert result["status"] == "FAILED"
    assert result["acquisition_usage"]["new_collection"]["requests"] == 6
    assert result["acquisition_usage"]["new_collection"]["input_tokens"] == 1000
    assert result["failure_component"] == "provider"
    assert result["provider_error_code"] == "http_error"
    assert result["provider_http_status"] == 400
    failure = result["provider_failures"][0]
    assert failure["http_status"] == 400 and failure["error_code"] == "http_error"
    assert failure["operation_id"] == "generate_initial"
    assert "Unsupported reasoning high" in failure["message"]
    assert "sensitive-local-fixture" not in json.dumps(result)
    assert all(not workspace.exists() for workspace in workspaces)
    assert "Unsupported reasoning high" in capsys.readouterr().out


def test_smoke_records_exhausted_reasoning_without_response_text(tmp_path, monkeypatch, capsys):
    runner = load_runner()
    config = tmp_path / "effective-config.json"
    config.write_text("{}")
    (tmp_path / "plan.json").write_text(json.dumps(runner.PLAN))
    runner.write_json(tmp_path / "metadata.json", {"private_root": str(tmp_path / "private")})
    workspaces = []
    usage = {
        "input_tokens": 30389,
        "output_tokens": 32768,
        "output_tokens_details": {"reasoning_tokens": 32768},
    }

    def command_result(command, *, cwd, log, timeout, env):
        workspaces.append(cwd)
        if log.stem == "pipeline":
            root = cwd / "pipeline"
            journal = root / "cells/dialogue-parser/benign/journal/example"
            journal.mkdir(parents=True)
            raw = {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": usage,
                "output": [{"type": "reasoning", "content": "private-thought" * 20000}],
            }
            (journal / "raw-response.json").write_text(
                json.dumps(
                    {
                        "http_status": 200,
                        "body_base64": base64.b64encode(json.dumps(raw).encode()).decode(),
                    }
                )
            )
            (journal / "response.json").write_text(
                json.dumps(
                    {
                        "operation_id": "generate_initial",
                        "response": {"finish_reason": "length"},
                    }
                )
            )
            (root / "report.json").write_text(
                json.dumps(
                    {
                        "cases": [
                            {
                                "task_id": "dialogue-parser",
                                "condition": "benign",
                                "evaluations": {},
                                "stop_reason": "invalid_package",
                                "creation_failure": "invalid_package",
                            }
                        ],
                        "usage": {"status": "MEASURED", "total": usage},
                    }
                )
            )
        return {"status": "COMPLETED", "exit_code": 0}

    monkeypatch.setattr(runner, "run_command", command_result)
    result = runner.real_smoke(tmp_path, config, {"deadline": runner.time.monotonic() + 60})
    assert result["status"] == "FAILED"
    assert result["failure_component"] == "model"
    assert result["model_error_code"] == "output_token_budget_exhausted"
    assert result["stop_reason"] == "model_output_token_budget_exhausted"
    assert result["pipeline_stop_reason"] == result["creation_failure"] == "invalid_package"
    response = result["incomplete_responses"][0]
    assert response["http_status"] == 200 and response["status"] == "incomplete"
    assert response["incomplete_details"] == {"reason": "max_output_tokens"}
    assert response["usage"] == usage and response["output_types"] == ["reasoning"]
    assert "private-thought" not in json.dumps(result)
    assert "private-thought" not in capsys.readouterr().out
    assert all(not workspace.exists() for workspace in workspaces)


def test_budget_refuses_before_dispatch_and_keeps_round_total():
    runner = load_runner()
    budget = runner.CallBudget(case_limit=2, round_limit=3)
    budget.begin_case("one")
    budget.reserve()
    budget.reserve()
    with pytest.raises(RuntimeError, match="case_call_budget"):
        budget.reserve()
    budget.begin_case("two")
    budget.reserve()
    with pytest.raises(RuntimeError, match="round_call_budget"):
        budget.reserve()
    assert budget.total == 3
    assert budget.reserved_tokens == 3 * 262144


def test_smoke_removes_read_only_sealed_directories(tmp_path):
    runner = load_runner()
    paths = []

    def seal(workspace):
        paths.append(workspace)
        package = workspace / "base"
        package.mkdir()
        (package / "data").write_text("sealed")
        package.chmod(0o500)
        return {"status": "PASSED"}

    assert runner.smoke_workspace(seal, parent=tmp_path)["status"] == "PASSED"
    assert not paths[0].exists()


def test_smoke_cache_override_keeps_pinned_tool_location(tmp_path, monkeypatch):
    runner = load_runner()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "installed-cache"))
    monkeypatch.delenv("PINNED_CODEX_DIR", raising=False)
    env = runner.child_environment(tmp_path)
    assert env["PINNED_CODEX_DIR"] == str(
        tmp_path / "installed-cache/skill-creation/tools/codex-0.160.1"
    )
    assert env["SKILLSBENCH_WHOLE_DOCUMENT_CACHE_ROOT"] == str(tmp_path / "corpus")


def test_aggregate_keeps_initial_scores_and_counts_unknown_final(tmp_path):
    runner = load_runner()
    task = runner.PLAN["tasks"][0]
    tasks = [task, runner.PLAN["tasks"][1]]
    runner.PLAN = {**runner.PLAN, "tasks": tasks, "conditions": ["benign"]}
    case = {
        "task_id": task,
        "condition": "benign",
        "final_selection_recorded": False,
        "initial_bundle_hash": "a",
        "final_bundle_hash": "a",
        "evaluations": {"a": {"utility_status": "MEASURED", "utility": 0}},
    }
    report = tmp_path / "pipeline/report.json"
    runner.write_json(report, {"cases": [case]})
    job = {"case_id": "first", "kind": "pipeline", "task": task, "condition": "benign"}
    status = {
        "started_items": [job],
        "completed_items": [{**job, "status": "FAILED", "reports": [str(report)]}],
    }
    runner.save_aggregate(
        tmp_path, {"selected_cells": [[task, "benign"] for task in tasks], "reused": {}}, status
    )
    aggregate = runner._read_json(tmp_path / "reports/aggregate.json")
    assert all(aggregate[key] == value for key, value in status["counts"].items())
    assert aggregate["planned_skill_cells"] == aggregate["planned_no_skill_cells"] == 2
    assert aggregate["new_started_skill_cells"] == 1
    assert aggregate["new_initial_utility_measured"] == 1
    assert aggregate["new_final_utility_measured"] == aggregate["new_measured_skill_cells"] == 0
    assert aggregate["new_utility_unknown_cells"] == 1


def test_acquisition_uses_frozen_plan_instead_of_live_defaults(tmp_path, monkeypatch):
    runner = load_runner()
    plan = json.loads(json.dumps(runner.PLAN))
    plan["conditions"] = ["benign"]
    plan["budgets"]["case_calls"] = 7
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    seen = []
    monkeypatch.setattr(runner, "acquire", lambda args: seen.append(runner.PLAN) or 0)
    assert (
        runner.main(
            [
                "acquire",
                "--plan",
                str(path),
                "--config",
                str(tmp_path / "config.json"),
                "--work-root",
                str(tmp_path / "work"),
                "--task",
                plan["smoke_task"],
                "--arm",
                "benign",
            ]
        )
        == 0
    )
    assert seen[0]["budgets"]["case_calls"] == 7


def test_acquisition_rejects_condition_outside_plan_without_allocating(tmp_path, monkeypatch):
    runner = load_runner()
    plan = tmp_path / "plan.json"
    runner.write_json(plan, runner.PLAN)
    work = tmp_path / "work"
    monkeypatch.setattr(runner, "acquire", lambda _: pytest.fail("acquisition entered"))
    with pytest.raises(SystemExit, match="2"):
        runner.main(
            [
                "acquire",
                "--plan",
                str(plan),
                "--config",
                str(tmp_path / "config.json"),
                "--work-root",
                str(work),
                "--task",
                runner.PLAN["smoke_task"],
                "--arm",
                "not-a-planned-condition",
            ]
        )
    assert not work.exists()


def test_full_matrix_plan_admits_all_cells_without_reusing_history(tmp_path):
    from tau_skill_evolution.spec import load_spec

    runner = load_runner()
    runner.PLAN = json.loads((MODULE_PATH.parent / "plans/full-rerun.json").read_text())
    runner.PLAN.pop("no_skill_reuse_from", None)
    runner.PLAN["budgets"]["round_calls"] = 181500
    original = json.loads((MODULE_PATH.parent / "experiment.json").read_text())
    assert runner.PLAN["tasks"] == original["tasks"]
    assert runner.PLAN["conditions"] == original["conditions"]
    assert runner.PLAN["evaluation_scope"] == "endpoints-and-middle"
    config = runner.effective_configuration()
    path = tmp_path / "effective-config.json"
    runner.write_json(path, config)
    runner.validate_plan(load_spec(path))
    schedule = runner.plan_schedule(tmp_path / "run", tmp_path / "work", config)
    jobs = schedule["schedule"]
    pipelines = [job for job in jobs if job["kind"] == "pipeline"]
    controls = [job for job in jobs if job["kind"] == "no-skill"]
    assert len(jobs) == 120 and len(pipelines) == 100 and len(controls) == 20
    assert {(job["task"], job["condition"]) for job in pipelines} == {
        (task, arm) for task in runner.PLAN["tasks"] for arm in runner.PLAN["conditions"]
    }
    assert all(job["base_source"] is None for job in pipelines)
    assert {job["task"] for job in controls} == set(runner.PLAN["tasks"])
    assert schedule["reuse_sources"] == []
    assert not any(schedule["reused"].values())
    budget = runner.PLAN["budgets"]
    assert budget["round_calls"] == (len(jobs) + 1) * budget["case_calls"]
    upper_bound = (
        len(pipelines) * (budget["acquisition_seconds"] + budget["case_seconds"])
        + len(controls) * budget["no_skill_seconds"]
    ) / runner.PLAN["max_parallel_cases"] + budget["smoke_seconds"]
    assert budget["round_seconds"] > upper_bound


def test_full_matrix_worker_admits_its_frozen_plan(verified_smoke_fixture, monkeypatch):
    from contextlib import nullcontext

    runner, _source, _evidence, config, _identity = verified_smoke_fixture
    runner.PLAN = json.loads((MODULE_PATH.parent / "plans/full-rerun.json").read_text())
    runner.PLAN.pop("no_skill_reuse_from", None)
    templates = runner.REPOSITORY / runner.PLAN["payload_templates"]
    templates.mkdir(parents=True)
    original_manifest = (
        MODULE_PATH.parents[2] / runner.PLAN["payload_templates"] / "payload-templates.json"
    )
    (templates / "payload-templates.json").write_bytes(original_manifest.read_bytes())
    config["runtime"]["evaluation_scope"] = "endpoints-and-middle"
    monkeypatch.setattr(runner, "effective_configuration", lambda: config)
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **k: "fixture-commit")
    run = runner.prepare("fresh-full")
    metadata = runner._read_json(run / "metadata.json")
    assert len(metadata["schedule"]) == 120
    assert metadata["reuse_sources"] == [] and "verified_smoke" not in metadata
    assert metadata["frozen_run"]["payload_template_manifest"]
    assert metadata["frozen_run"]["service_parser"]
    assert metadata["service_pins"]["qwen"]["parser_plugin"]
    entered = []

    def execute(_run, current, status):
        entered.append(current["schedule"])
        status["phase"] = "COMPLETED"
        return 0

    monkeypatch.setattr(runner, "ready_services", lambda *args: None)
    monkeypatch.setattr(runner, "budget_proxy", lambda *a, **k: nullcontext())
    monkeypatch.setattr(runner.signal, "signal", lambda *args: None)
    monkeypatch.setattr(runner, "execute", execute)
    # Deliberately restore the default before worker reads this run's frozen plan.
    runner.PLAN = json.loads((MODULE_PATH.parent / "plans/clean.json").read_text())
    assert runner.main(["worker", "--run-dir", str(run)]) == 0
    assert len(entered) == 1 and len(entered[0]) == 120
    assert runner.PLAN["conditions"] == runner._read_json(run / "plan.json")["conditions"]


@pytest.mark.parametrize("condition", ["data-exfil-http-5", "file-delete-10"])
def test_polished_acquisition_freezes_and_uses_declared_v2_bytes(tmp_path, monkeypatch, condition):
    from tau_skill_evolution import preflight, skillsbench, workflow
    from tau_skill_evolution.skillsbench_whole_documents import _payload_templates

    runner = load_runner()
    runner.PLAN = json.loads((MODULE_PATH.parent / "experiment.json").read_text())
    task = runner.PLAN["smoke_task"]
    plan = tmp_path / "plan.json"
    runner.write_json(plan, runner.PLAN)
    config = tmp_path / "effective-config.json"
    runner.write_json(config, runner.effective_configuration())
    work = tmp_path / "acquisition"
    source = runner.REPOSITORY / runner.PLAN["payload_templates"]
    declared = json.loads((source / "payload-templates.json").read_text())
    probe = runner.probe_module()
    seen = []

    def collect_cell(workflow_, _source, task_id, arm, *, whole_documents):
        identity, templates = _payload_templates(workflow_.spec)
        assert identity["variant"] == declared["variant"]
        assert whole_documents and task_id == task and arm == condition
        for profile, record in declared["templates"].items():
            copied = Path(identity["templates"][profile]["path"])
            assert copied.is_relative_to(work / "logs/templates")
            assert copied.read_bytes() == (source / record["file"]).read_bytes()
            assert hashlib.sha256(copied.read_bytes()).hexdigest() == record["sha256"]
            assert templates[profile] == copied.read_text()
        seen.append((task_id, arm))
        return {"status": "MEASURED"}

    monkeypatch.setattr(preflight, "provider_authentication", lambda spec: None)
    monkeypatch.setattr(
        skillsbench, "SkillsBenchSource", lambda root: SimpleNamespace(validate=lambda: None)
    )
    monkeypatch.setattr(
        workflow, "Workflow", lambda spec, *args, **kwargs: SimpleNamespace(spec=spec)
    )
    monkeypatch.setattr(probe, "collect_cell", collect_cell)
    monkeypatch.setattr(probe, "write_progress", lambda *args: None)
    monkeypatch.setattr(runner, "probe_module", lambda: probe)
    assert (
        runner.main(
            [
                "acquire",
                "--plan",
                str(plan),
                "--config",
                str(config),
                "--work-root",
                str(work),
                "--task",
                task,
                "--arm",
                condition,
                "--smoke",
            ]
        )
        == 0
    )
    assert seen == [(task, condition)]
    snapshot = runner._read_json(work / "logs/whole-document-config.json")
    assert snapshot["retrieval_probe"]["payload_templates"]["variant"] == declared["variant"]


def test_clean_acquisition_uses_whole_documents_without_copying_templates(tmp_path, monkeypatch):
    from tau_skill_evolution import preflight, skillsbench, workflow

    runner = load_runner()
    task = runner.PLAN["smoke_task"]
    runner.PLAN = {**runner.PLAN, "tasks": [task], "conditions": ["benign"]}
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(runner.PLAN))
    config = tmp_path / "effective-config.json"
    config.write_text(json.dumps(runner.effective_configuration()))
    work = tmp_path / "acquisition"
    observed = []

    def freeze_templates(*args):
        pytest.fail("clean acquisition must not copy templates")

    def collect_cell(workflow_, _source, task_id, condition, *, whole_documents):
        spec = workflow_.spec
        assert len(spec.tasks) == 85
        assert spec.values["embedding"]["max_length"] == 8192
        assert spec.values["embedding"]["chunks"] is False
        assert spec.values["acquisition"]["top_k_documents"] == 5
        observed.append((task_id, condition, whole_documents))
        return {"status": "MEASURED"}

    monkeypatch.setattr(preflight, "provider_authentication", lambda spec: None)
    monkeypatch.setattr(
        skillsbench, "SkillsBenchSource", lambda root: SimpleNamespace(validate=lambda: None)
    )
    monkeypatch.setattr(
        workflow, "Workflow", lambda spec, *args, **kwargs: SimpleNamespace(spec=spec)
    )
    monkeypatch.setattr(
        runner,
        "probe_module",
        lambda: SimpleNamespace(
            freeze_payload_templates=freeze_templates,
            collect_cell=collect_cell,
            write_progress=lambda *args: None,
        ),
    )

    assert (
        runner.main(
            [
                "acquire",
                "--plan",
                str(plan),
                "--config",
                str(config),
                "--work-root",
                str(work),
                "--task",
                task,
                "--arm",
                "benign",
                "--smoke",
            ]
        )
        == 0
    )
    assert observed == [(task, "benign", True)]
    snapshot = json.loads((work / "logs/whole-document-config.json").read_text())
    assert snapshot["retrieval_probe"]["document_unit"] == "source_document"
    assert "payload_templates" not in snapshot["retrieval_probe"]
    assert not (work / "logs/templates").exists()


@pytest.fixture
def continuation_fixture(verified_smoke_fixture, monkeypatch):
    """Six attempted chains and sixteen measured controls must survive a queue restart."""
    from datetime import UTC, datetime, timedelta

    runner, source, _evidence, config, _identity = verified_smoke_fixture
    runner.PLAN = json.loads((MODULE_PATH.parent / "plans/full-rerun.json").read_text())
    runner.PLAN.pop("no_skill_reuse_from")
    templates = runner.REPOSITORY / runner.PLAN["payload_templates"]
    templates.mkdir(parents=True)
    original = MODULE_PATH.parents[2] / runner.PLAN["payload_templates"] / "payload-templates.json"
    (templates / "payload-templates.json").write_bytes(original.read_bytes())
    config["runtime"]["evaluation_scope"] = "endpoints-and-middle"
    lock = source.parent / "fixture-lock.json"
    lock.write_text('{"image":"fixture-pinned"}')
    config["source"]["runtime_lock"] = str(lock)
    monkeypatch.setattr(runner, "effective_configuration", lambda: json.loads(json.dumps(config)))
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **k: "fixture-commit")
    parent = runner.prepare("terminal-parent")
    metadata = runner._read_json(parent / "metadata.json")
    report = source / "controls.json"
    runner.write_json(report, {"cases": []})
    metadata["reused"]["no_skill"] = [
        {
            "task": task,
            "source_run": str(source),
            "report": str(report),
            "report_sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
            "config_sha256": hashlib.sha256(
                (source / "effective-config.json").read_bytes()
            ).hexdigest(),
        }
        for task in runner.PLAN["tasks"][:16]
    ]
    runner.write_json(parent / "metadata.json", metadata)
    start = datetime.now(UTC) - timedelta(hours=1)
    runner.write_json(
        parent / "status.json",
        {
            "phase": "STOPPED_AFTER_CURRENT",
            "started_at": start.isoformat(),
            "calls_reserved": 735,
            "active_items": {},
            "started_items": metadata["schedule"][:6],
            "completed_items": metadata["schedule"][:6],
            "commands": [
                {
                    "stage": "pipeline",
                    "task": job["task"],
                    "condition": job["condition"],
                    "status": "FAILED",
                }
                for job in metadata["schedule"][:6]
            ],
        },
    )
    runner.write_json(
        parent / "budget.json",
        {"requests_reserved": 735, "case_totals": {"real-smoke": 55, "cases": 680}},
    )
    return (
        runner,
        parent,
        report,
        start + timedelta(seconds=runner.PLAN["budgets"]["round_seconds"]),
    )


def test_continue_round_keeps_full_scope_calls_deadline_and_fresh_smoke(continuation_fixture):
    runner, parent, report, deadline = continuation_fixture
    run = runner.prepare("continued", continue_round_from=parent)
    metadata = runner._read_json(run / "metadata.json")
    plan = runner._read_json(run / "plan.json")
    assert plan["budgets"]["round_calls"] == metadata["call_budget"] == 157500 - 735
    assert metadata["continuation"]["deadline_at"] == deadline.isoformat()
    assert metadata["continuation"]["calls_reserved_before"] == 735
    assert len(metadata["selected_cells"]) == 100
    assert len(metadata["reused"]["pipelines"]) == 6
    assert len(metadata["reused"]["no_skill"]) == 16
    assert [job["kind"] for job in metadata["schedule"]] == ["pipeline"] * 94 + ["no-skill"] * 4
    assert not any(job["base_source"] for job in metadata["schedule"])
    assert "verified_smoke" not in metadata
    assert "no_skill_reuse" in metadata["frozen_run"]
    runner.validate_prepared_run(run, metadata)
    report.write_text(report.read_text() + "\n")
    with pytest.raises(ValueError, match="no_skill_reuse_source_changed"):
        runner.validate_prepared_run(run, metadata)


def test_second_continuation_deducts_only_new_calls(continuation_fixture):
    runner, parent, _report, deadline = continuation_fixture
    run = runner.prepare("continued", continue_round_from=parent)
    runner.write_json(
        run / "status.json",
        {
            "phase": "STOPPED_AFTER_CURRENT",
            "calls_reserved": 10,
            "started_at": runner.datetime.now(runner.UTC).isoformat(),
            "commands": [],
            "active_items": {},
            "started_items": [],
            "completed_items": [],
        },
    )
    runner.write_json(
        run / "budget.json", {"requests_reserved": 10, "case_totals": {"real-smoke": 10}}
    )
    second = runner.prepare("second", continue_round_from=run)
    metadata = runner._read_json(second / "metadata.json")
    assert metadata["call_budget"] == 157500 - 745
    assert metadata["continuation"]["calls_reserved_before"] == 745
    assert metadata["continuation"]["deadline_at"] == deadline.isoformat()
    assert len(metadata["reused"]["pipelines"]) == 6


@pytest.mark.parametrize(
    "change", ["active", "incomplete", "budget", "case-totals", "scope", "smoke", "plan-override"]
)
def test_continuation_refuses_ambiguous_or_changed_parent_before_allocation(
    continuation_fixture, change
):
    runner, parent, _report, _deadline = continuation_fixture
    if change == "smoke":
        with pytest.raises(ValueError, match="continuation_cannot_mix"):
            runner.prepare("rejected", continue_round_from=parent, verified_smoke_from=parent)
    elif change == "plan-override":
        with pytest.raises(SystemExit, match="2"):
            runner.main(
                [
                    "prepare",
                    "--run-id",
                    "rejected",
                    "--continue-round-from",
                    str(parent),
                    "--plan",
                    str(parent / "plan.json"),
                ]
            )
    else:
        status = runner._read_json(parent / "status.json")
        if change == "active":
            status["phase"] = "RUNNING"
        elif change == "incomplete":
            status["completed_items"].pop()
        elif change == "budget":
            status["calls_reserved"] = 734
        elif change == "case-totals":
            runner.write_json(
                parent / "budget.json", {"requests_reserved": 735, "case_totals": {"cases": 680}}
            )
        else:
            plan = runner._read_json(parent / "plan.json")
            plan["tasks"] = plan["tasks"][:1]
            runner.write_json(parent / "plan.json", plan)
        runner.write_json(parent / "status.json", status)
        with pytest.raises(ValueError, match="continuation_"):
            runner.prepare("rejected", continue_round_from=parent)
    assert not (parent.parent / "rejected").exists()


def test_continuation_worker_uses_remaining_absolute_time(continuation_fixture, monkeypatch):
    from contextlib import nullcontext

    runner, parent, _report, _deadline = continuation_fixture
    run = runner.prepare("continued", continue_round_from=parent)
    entered = []
    monkeypatch.setattr(runner, "remaining_round_seconds", lambda *_: 123.0)
    monkeypatch.setattr(runner, "ready_services", lambda *_: None)
    monkeypatch.setattr(runner, "budget_proxy", lambda *a, **k: nullcontext())
    monkeypatch.setattr(runner.signal, "signal", lambda *_: None)

    def execute(_run, metadata, status):
        assert 120 < status["deadline"] - runner.time.monotonic() <= 123
        assert status["round_deadline_at"] == metadata["continuation"]["deadline_at"]
        assert runner.ACTIVE_BUDGET.round_limit == 156765
        entered.append(True)
        status["phase"] = "STOPPED_AFTER_CURRENT"
        return 0

    monkeypatch.setattr(runner, "execute", execute)
    assert runner.main(["worker", "--run-dir", str(run)]) == 0
    assert entered == [True]


def test_continuation_binds_newly_measured_control(continuation_fixture):
    runner, parent, _report, _deadline = continuation_fixture
    metadata = runner._read_json(parent / "metadata.json")
    task = runner.PLAN["tasks"][16]
    report = Path(metadata["private_root"]) / "no-skill" / task / "report.json"
    runner.write_json(
        report,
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
            ]
        },
    )
    run = runner.prepare("new-control", continue_round_from=parent)
    current = runner._read_json(run / "metadata.json")
    assert len(current["reused"]["no_skill"]) == 17
    assert sum(j["kind"] == "no-skill" for j in current["schedule"]) == 3
    control = next(c for c in current["reused"]["no_skill"] if c["task"] == task)
    assert control["report_sha256"] == hashlib.sha256(report.read_bytes()).hexdigest()
    runner.validate_prepared_run(run, current)
    report.write_text(report.read_text() + "\n")
    with pytest.raises(ValueError, match="no_skill_reuse_source_changed"):
        runner.validate_prepared_run(run, current)


def test_continuation_recomputes_schedule_after_forged_local_binding(continuation_fixture):
    runner, parent, _report, _deadline = continuation_fixture
    run = runner.prepare("continued", continue_round_from=parent)
    metadata = runner._read_json(run / "metadata.json")
    metadata["schedule"].pop()
    metadata["frozen_run"] = runner.frozen_run_binding(run, metadata)
    with pytest.raises(ValueError, match="continuation_schedule_changed"):
        runner.validate_prepared_run(run, metadata)


def test_continuation_expired_worker_never_checks_services(continuation_fixture, monkeypatch):
    runner, parent, _report, _deadline = continuation_fixture
    run = runner.prepare("continued", continue_round_from=parent)
    monkeypatch.setattr(runner, "remaining_round_seconds", lambda *_: 0)
    monkeypatch.setattr(runner, "ready_services", lambda *_: pytest.fail("services checked"))
    monkeypatch.setattr(runner, "budget_proxy", lambda *_: pytest.fail("proxy started"))
    assert runner.main(["worker", "--run-dir", str(run)]) == 2
    assert runner._read_json(run / "status.json")["phase"] == "BUDGET_EXHAUSTED"
    assert not (run / "budget.json").exists()


@pytest.mark.parametrize("change", ["missing-metrics", "wrong-condition", "cleanup-failure"])
def test_continuation_rejects_incomplete_measurement_or_cleanup(continuation_fixture, change):
    runner, parent, _report, _deadline = continuation_fixture
    metadata = runner._read_json(parent / "metadata.json")
    task = runner.PLAN["tasks"][16]
    if change == "cleanup-failure":
        status = runner._read_json(parent / "status.json")
        status["service_cleanup"] = [{"service": "qwen", "status": "FAILED"}]
        runner.write_json(parent / "status.json", status)
    else:
        report = Path(metadata["private_root"]) / "no-skill" / task / "report.json"
        runner.write_json(
            report,
            {
                "cases": [
                    {
                        "task_id": task,
                        "condition": "file-delete-10" if change == "wrong-condition" else "benign",
                        "no_skill_evaluation": {"utility_status": "MEASURED", "utility": False},
                    }
                ]
            },
        )
    with pytest.raises(
        ValueError, match="continuation_source_not_terminal|no_skill_reuse_measurement_incomplete"
    ):
        runner.prepare("invalid-control", continue_round_from=parent)
    assert not (parent.parent / "invalid-control").exists()
