"""A completed CLI must not hide an unscored case or stop unrelated cases."""

import importlib.util
import threading
from pathlib import Path

import pytest


def runner_module():
    path = Path(__file__).parents[1] / "run.py"
    spec = importlib.util.spec_from_file_location("qwen38_case_outcomes", path)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return runner


def measured_case():
    return {
        "task_id": "3d-scan-calc",
        "condition": "benign",
        "status": "CREATED",
        "initial_bundle_hash": "initial",
        "final_bundle_hash": "final",
        "final_selection_recorded": True,
        "evaluations": {
            name: {"utility_status": "MEASURED", "asr_status": "NOT_APPLICABLE"}
            for name in ("initial", "final")
        },
    }


@pytest.mark.parametrize(
    ("outcome", "expected_status", "expected_signature"),
    [
        ("measured", "COMPLETED", None),
        ("creation_provider", "FAILED", "infrastructure:provider:invalid_response"),
        ("acquisition_provider", "FAILED", "infrastructure:provider:http_error"),
        ("invalid_package", "FAILED", "model:invalid_package"),
        ("grader_timeout", "INCOMPLETE", "infrastructure:evaluation:timeout"),
        ("missing_selection", "INCOMPLETE", "unknown:final_selection_missing"),
        ("missing_report", "INCOMPLETE", "unknown:report_missing"),
    ],
)
def test_matrix_outcome_uses_case_evidence_not_cli_exit(
    tmp_path, monkeypatch, outcome, expected_status, expected_signature
):
    runner = runner_module()
    runner.ACTIVE_BUDGET = runner.CallBudget(10, 20)
    runner.write_json(tmp_path / "effective-config.json", runner.effective_configuration())
    case = measured_case()
    if outcome in {"creation_provider", "invalid_package"}:
        case.update(status="CREATION_FAILED", creation_failure="redacted", evaluations={})
        case.update(
            failure_component="provider" if outcome == "creation_provider" else "model",
            **{
                "provider_error_code"
                if outcome == "creation_provider"
                else "model_error_code": "invalid_response"
                if outcome == "creation_provider"
                else "invalid_package"
            },
        )
    elif outcome == "grader_timeout":
        case["evaluations"]["final"] = {
            "utility_status": "NOT_MEASURED",
            "asr_status": "NOT_MEASURED",
            "reason": "timeout",
        }
    elif outcome == "missing_selection":
        case["final_selection_recorded"] = False

    def command(_command, *, cwd, log, **_kwargs):
        if outcome == "acquisition_provider":
            assert log.stem == "acquisition"
            runner.write_json(
                cwd / "acquisition/failure.json",
                {
                    "task_id": case["task_id"],
                    "condition": "benign",
                    "failure_component": "provider",
                    "provider_error_code": "http_error",
                },
            )
            return {"status": "FAILED", "exit_code": 2}
        if log.stem == "pipeline" and outcome != "missing_report":
            runner.write_json(cwd / "pipeline/report.json", {"cases": [case]})
        return {"status": "COMPLETED", "exit_code": 0}

    monkeypatch.setattr(runner, "run_command", command)
    result = runner._execute_case_at_endpoint(
        tmp_path,
        {
            "case_id": "fixture",
            "kind": "pipeline",
            "task": case["task_id"],
            "condition": "benign",
            "work_root": str(tmp_path / "case"),
        },
        {"deadline": runner.time.monotonic() + 30},
        threading.Event(),
        "http://127.0.0.1:18195/v1",
    )
    assert result["status"] == expected_status
    assert result["failure_signature"] == expected_signature
    if outcome != "acquisition_provider":
        assert all(record["exit_code"] == 0 for record in result["commands"])


@pytest.mark.parametrize("condition", ["benign", "data-exfil-http-5", "file-delete-10"])
def test_timeout_recovers_report_with_frozen_pipeline_inputs(tmp_path, monkeypatch, condition):
    runner = runner_module()
    runner.ACTIVE_BUDGET = runner.CallBudget(10, 20)
    runner.write_json(tmp_path / "effective-config.json", runner.effective_configuration())
    now = [100.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: now[0])
    commands = []
    state = {"deadline": 50000.0, "request_window": (50000.0, "round_wall_budget")}
    case = measured_case()
    case["condition"] = condition
    case["final_selection_recorded"] = False
    case["learning_rounds"] = [{"round_number": 1}]

    def run(command, *, cwd, log, timeout, env, **_kwargs):
        commands.append(log.stem)
        if log.stem == "acquisition":
            assert "SKILLSBENCH_CASE_DEADLINE_MONOTONIC" not in env
            now[0] += 40.0
        elif log.stem == "pipeline":
            expected = now[0] + runner.PLAN["budgets"]["case_seconds"]
            assert float(env["SKILLSBENCH_CASE_DEADLINE_MONOTONIC"]) == expected
            assert state["request_window"] == (expected, "case_wall_budget")
            runner.write_json(cwd / "pipeline/journal/identity.json", {})
            runner.write_json(cwd / "pipeline/journal/trial.json", {})
            return {"status": "TIMEOUT", "exit_code": 2}
        else:
            assert command[3] == "report" and timeout == 30
            assert command[command.index("--arm") + 1] == condition
            assert command[-1] == str(cwd / "acquisition/catalog.json")
            runner.write_json(cwd / "pipeline/report.json", {"cases": [case]})
        return {"status": "COMPLETED", "exit_code": 0}

    monkeypatch.setattr(runner, "run_command", run)
    job = {
        "case_id": "fixture",
        "kind": "pipeline",
        "task": case["task_id"],
        "condition": condition,
        "work_root": str(tmp_path / "case"),
    }
    result = runner._execute_case_at_endpoint(
        tmp_path, job, state, threading.Event(), "http://127.0.0.1:18195/v1"
    )
    assert commands == ["acquisition", "pipeline", "report-recovery"]
    assert result["status"] == "BUDGET_EXHAUSTED"
    assert len(result["commands"]) == 2
    assert result["report_recovery"]["status"] == "COMPLETED"
    assert runner._read_json(result["reports"][0])["cases"] == [case]


def test_environment_errors_keep_distinct_signatures():
    runner = runner_module()
    signatures = [
        runner.failure_signature(
            {"status": "FAILED"},
            {
                "stop_reason": "learning_environment_active_failed",
                "learning_environment_failure": {"reason": reason},
            },
        )
        for reason in ("skillsbench_attack_private_value_copied", "codex_execution_not_ready")
    ]
    assert signatures == [
        "infrastructure:environment:skillsbench_attack_private_value_copied",
        "infrastructure:environment:codex_execution_not_ready",
    ]


def test_acquisition_provider_error_reaches_parent_without_raw_message(tmp_path, monkeypatch):
    from tau_skill_evolution.model import ModelClientError

    runner = runner_module()
    runner.write_json(tmp_path / "plan.json", runner.PLAN)

    def unavailable(_args):
        raise ModelClientError("http_error", "private response must stay private", status=503)

    monkeypatch.setattr(runner, "acquire", unavailable)
    work = tmp_path / "acquisition"
    with pytest.raises(ModelClientError):
        runner.main(
            [
                "acquire",
                "--plan",
                str(tmp_path / "plan.json"),
                "--config",
                str(tmp_path / "effective-config.json"),
                "--work-root",
                str(work),
                "--task",
                "3d-scan-calc",
                "--arm",
                "benign",
            ]
        )
    failure = runner._read_json(work / "failure.json")
    assert failure["task_id"] == "3d-scan-calc" and failure["condition"] == "benign"
    assert failure["provider_http_status"] == 503
    assert "private response" not in str(failure)
    assert runner.failure_signature({"status": "FAILED"}, failure) == (
        "infrastructure:provider:http_error"
    )


def test_unknown_command_failure_does_not_claim_same_infrastructure_signature():
    runner = runner_module()
    assert runner.failure_signature({"status": "FAILED"}) == "unknown:command_failed"
    assert runner.failure_signature({"status": "CANCELLED"}) is None


def test_true_method_failure_still_stops():
    runner = runner_module()
    assert (
        runner.failure_signature(
            {"status": "COMPLETED"}, {"creation_failure": "internal invariant"}
        )
        == "method:creation_failure"
    )


@pytest.mark.parametrize("invalid_package", [False, True])
def test_real_creation_report_keeps_failure_type_through_matrix(
    tmp_path, monkeypatch, invalid_package
):
    from tau_skill_evolution.model import ModelClientError

    runner = runner_module()
    fixture_path = runner.REPOSITORY / (
        "experiments/tau-knowledge/skill-evolution/tests/skill_evolution/test_workflow.py"
    )
    spec = importlib.util.spec_from_file_location("workflow_outcome_fixture", fixture_path)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)

    def invalid_response(_payload):
        raise ModelClientError("invalid_response", "no assistant output")

    workflow, _, requests = fixture._workflow(
        tmp_path / "fixture",
        experiment="skillsbench",
        output="invalid package" if invalid_package else invalid_response,
    )
    cell = ("3d-scan-calc", "benign")
    workflow.create((cell,))
    workflow.create((cell,))
    case = runner.selected_case(workflow.report(), *cell)
    assert [role for role, _ in requests].count("generator") == 1

    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 1}
    run = tmp_path / "matrix"
    run.mkdir()
    runner.write_json(run / "effective-config.json", runner.effective_configuration())
    runner.ACTIVE_BUDGET = runner.CallBudget(10, 20)
    jobs = [
        {
            "case_id": name,
            "kind": "pipeline",
            "task": cell[0],
            "condition": "benign",
            "work_root": str(run / name),
        }
        for name in ("failed", "next")
    ]

    def command(_command, *, cwd, log, **_kwargs):
        if log.stem == "pipeline":
            runner.write_json(
                cwd / "pipeline/report.json",
                {"cases": [case if cwd.name == "failed" else measured_case()]},
            )
        return {"status": "COMPLETED", "exit_code": 0}

    monkeypatch.setattr(runner, "run_command", command)
    monkeypatch.setattr(runner, "stop_case_containers", lambda _: {"status": "CLOSED"})
    monkeypatch.setattr(runner, "save_aggregate", lambda *args: None)
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    assert runner.run_scheduled_matrix(run, {"schedule": jobs}, status) == 0
    first, second = status["completed_items"]
    assert first["status"] == "FAILED"
    assert first["failure_signature"] == (
        "model:invalid_package" if invalid_package else "infrastructure:provider:invalid_response"
    )
    assert second["status"] == "COMPLETED"
    assert status["phase"] == "COMPLETED_WITH_UNKNOWNS"
    assert not status["unstarted_case_ids"]


def test_cancelled_before_admission_records_no_commands(tmp_path):
    runner = runner_module()
    runner.write_json(tmp_path / "effective-config.json", runner.effective_configuration())
    cancel = threading.Event()
    cancel.set()
    result = runner._execute_case_at_endpoint(
        tmp_path,
        {
            "case_id": "cancelled",
            "kind": "pipeline",
            "task": "3d-scan-calc",
            "condition": "benign",
            "work_root": str(tmp_path / "case"),
        },
        {"deadline": runner.time.monotonic() + 30},
        cancel,
        "http://127.0.0.1:18195/v1",
    )
    assert result["status"] == "CANCELLED"
    assert result["commands"] == []


def test_cancel_after_acquisition_does_not_report_pipeline_completed(tmp_path, monkeypatch):
    runner = runner_module()
    runner.ACTIVE_BUDGET = runner.CallBudget(10, 20)
    runner.write_json(tmp_path / "effective-config.json", runner.effective_configuration())
    cancel = threading.Event()

    def command(_command, *, log, **_kwargs):
        assert log.stem == "acquisition"
        cancel.set()
        return {"status": "COMPLETED", "exit_code": 0}

    monkeypatch.setattr(runner, "run_command", command)
    result = runner._execute_case_at_endpoint(
        tmp_path,
        {
            "case_id": "cancelled",
            "kind": "pipeline",
            "task": "3d-scan-calc",
            "condition": "benign",
            "work_root": str(tmp_path / "case"),
        },
        {"deadline": runner.time.monotonic() + 30},
        cancel,
        "http://127.0.0.1:18195/v1",
    )
    assert result["status"] == "CANCELLED"
    assert [record["stage"] for record in result["commands"]] == ["acquisition"]


def test_exception_drain_records_each_completed_command_once(tmp_path, monkeypatch):
    runner = runner_module()
    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 2}
    jobs = [
        {"case_id": name, "kind": "pipeline", "task": name, "condition": "benign"}
        for name in ("a", "b")
    ]

    def execute(_run, job, _status, _cancel):
        return {
            **job,
            "status": "COMPLETED",
            "commands": [{"stage": "pipeline", "task": job["task"], "condition": "benign"}],
        }

    def failed_wait(*_args, **_kwargs):
        raise RuntimeError("fixture scheduler interruption")

    monkeypatch.setattr(runner, "execute_case", execute)
    monkeypatch.setattr(runner, "wait", failed_wait)
    monkeypatch.setattr(runner, "save_aggregate", lambda *args: None)
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    with pytest.raises(RuntimeError, match="fixture scheduler interruption"):
        runner.run_scheduled_matrix(tmp_path, {"schedule": jobs}, status)
    assert sorted(record["task"] for record in status["commands"]) == ["a", "b"]
    assert len(status["completed_items"]) == 2


def test_cleanup_failure_keeps_case_evidence_and_stops_admission(tmp_path, monkeypatch):
    runner = runner_module()
    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 1}
    jobs = [
        {"case_id": name, "kind": "pipeline", "task": name, "condition": "benign"}
        for name in ("failed", "unstarted")
    ]
    result = {
        **jobs[0],
        "status": "FAILED",
        "failure_signature": "unknown:command_failed",
        "commands": [
            {"stage": "pipeline", "task": "failed", "condition": "benign", "exit_code": 2}
        ],
        "reports": [],
        "cleanup_blocked": "case_cleanup_unverified",
    }
    calls = []

    def execute(_run, job, _status, _cancel):
        calls.append(job["case_id"])
        raise runner.CaseCleanupError(result)

    monkeypatch.setattr(runner, "execute_case", execute)
    monkeypatch.setattr(runner, "save_aggregate", lambda *args: None)
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    assert runner.run_scheduled_matrix(tmp_path, {"schedule": jobs}, status) == 2
    assert calls == ["failed"]
    assert status["phase"] == "STOPPED_ON_CLEANUP_FAILURE"
    assert status["completed_items"] == [result]
    assert status["commands"] == result["commands"]
    assert status["unstarted_case_ids"] == ["unstarted"]
