"""A full rerun must neither seize a busy GPU nor silently queue one smoke."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def load_queue():
    path = Path(__file__).resolve().parents[1] / "gpu_queue.py"
    spec = importlib.util.spec_from_file_location("skillsbench_gpu_queue", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def full_scope():
    plan = json.loads((Path(__file__).resolve().parents[1] / "experiment.json").read_text())
    jobs = [
        {"kind": "no-skill", "task": task, "condition": "benign", "base_source": None}
        for task in plan["tasks"]
    ] + [
        {"kind": "pipeline", "task": task, "condition": arm, "base_source": None}
        for task in plan["tasks"]
        for arm in plan["conditions"]
    ]
    return plan, {"schedule": jobs, "reuse_sources": [], "reused": {}}


@pytest.mark.parametrize("change", ["one_task", "missing_job", "duplicate", "reused_base", "reuse"])
def test_full_queue_rejects_silent_scope_loss_or_reuse(change):
    module = load_queue()
    plan, metadata = full_scope()
    module.validate_scope(plan, metadata)
    if change == "one_task":
        plan["tasks"] = plan["tasks"][:1]
    elif change == "missing_job":
        metadata["schedule"].pop()
    elif change == "duplicate":
        metadata["schedule"][-1] = metadata["schedule"][0]
    elif change == "reused_base":
        metadata["schedule"][-1]["base_source"] = {"catalog": "old"}
    else:
        metadata["reuse_sources"] = ["old"]
    with pytest.raises(ValueError, match="fresh_full_matrix_required"):
        module.validate_scope(plan, metadata)


def test_queue_accepts_only_declared_controls_and_all_fresh_skills():
    module = load_queue()
    plan, metadata = full_scope()
    source = "results/skillsbench/qwen38/old-controls"
    plan["no_skill_reuse_from"] = [source]
    plan["schedule_order"] = "skill-first"
    refs = [
        {"task": task, "source_run": str(module.REPOSITORY / source), "report_sha256": "a" * 64}
        for task in plan["tasks"][:16]
    ]
    metadata["reused"]["no_skill"] = refs
    metadata["no_skill_reuse_sources"] = [{"source_run": str(module.REPOSITORY / source)}]
    metadata["schedule"] = [j for j in metadata["schedule"] if j["kind"] == "pipeline"] + [
        j
        for j in metadata["schedule"]
        if j["kind"] == "no-skill" and j["task"] not in plan["tasks"][:16]
    ]
    module.validate_scope(plan, metadata)
    assert len(metadata["schedule"]) == 104
    metadata["reused"]["bases"] = [{"old": "retrieval"}]
    with pytest.raises(ValueError, match="fresh_full_matrix_required"):
        module.validate_scope(plan, metadata)
    metadata["reused"]["bases"] = []
    metadata["reused"]["no_skill"].append(refs[0])
    with pytest.raises(ValueError, match="fresh_full_matrix_required"):
        module.validate_scope(plan, metadata)


@pytest.mark.parametrize("change", ["compute", "busy", "memory", "port"])
def test_queue_never_admits_busy_gpu(change, monkeypatch):
    module = load_queue()
    state = {"pids": [], "utilization": 0, "free_mib": 143000, "total_mib": 143771}
    monkeypatch.setattr(module, "ports_free", lambda: change != "port")
    if change == "compute":
        state["pids"] = [1234]
    elif change == "busy":
        state["utilization"] = 100
    elif change == "memory":
        state["free_mib"] = 40000
    assert not module.idle(state)


def test_queue_requires_two_consecutive_idle_observations():
    module = load_queue()
    streak = 0
    for is_idle, expected in [(True, 1), (False, 0), (True, 1), (True, 2)]:
        streak = module.idle_streak(streak, is_idle)
        assert streak == expected


def test_gpu_query_binds_physical_index_and_uuid(monkeypatch):
    module = load_queue()
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *args, **kwargs: "0, GPU-wrong, 143000, 143771, 0\n",
    )
    with pytest.raises(ValueError, match="gpu_index_or_uuid_changed"):
        module.gpu_state(1, "GPU-expected")


@pytest.mark.parametrize("cause", ["timeout", "interrupt", "normal", "forced"])
def test_matrix_worker_gets_cleanup_grace_and_reports_forced_shutdown(tmp_path, monkeypatch, cause):
    module = load_queue()
    waits = []
    signals = []

    class Process:
        pid = 12345
        returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            waits.append(timeout)
            if cause == "normal":
                self.returncode = 0
                return 0
            if len(waits) == 1 and cause == "interrupt":
                raise KeyboardInterrupt("signal 15")
            if len(waits) == 1 or (cause == "forced" and len(waits) < 4):
                raise module.subprocess.TimeoutExpired("fixture", timeout)
            self.returncode = 2
            return 2

    monkeypatch.setattr(module.subprocess, "Popen", lambda *args, **kwargs: Process())
    monkeypatch.setattr(module.os, "killpg", lambda pid, signum: signals.append((pid, signum)))
    runner = SimpleNamespace(
        run_command=lambda *args, **kwargs: pytest.fail("short cleanup grace used for matrix"),
        child_environment=lambda: {},
        diagnostic_text=lambda text, *args: text,
    )
    result = module.logged(runner, tmp_path, "matrix-worker", ["run.py", "worker"], 100)
    assert (
        result["status"]
        == {
            "timeout": "TIMEOUT",
            "interrupt": "INTERRUPTED",
            "normal": "COMPLETED",
            "forced": "TIMEOUT",
        }[cause]
    )
    assert json.loads((tmp_path / "queue/matrix-worker-exit.json").read_text()) == result
    if cause == "normal":
        assert signals == []
    else:
        if cause == "interrupt":
            assert result["interruption"] == "signal 15"
        assert waits[1] == 300
        assert signals[0] == (12345, module.signal.SIGINT)
        assert result["shutdown"]["container_cleanup"] == "UNKNOWN"
        assert result["shutdown"]["escalated"] is (cause == "forced")
        if cause == "forced":
            assert signals == [
                (12345, module.signal.SIGINT),
                (12345, module.signal.SIGTERM),
                (12345, module.signal.SIGKILL),
            ]
        else:
            assert len(signals) == 1


def test_cleanup_failure_still_stops_other_service_and_keeps_diagnostics(tmp_path, monkeypatch):
    module = load_queue()
    runner = module.runner_module()
    monkeypatch.setattr(module, "HERE", tmp_path)
    run = tmp_path / "formal"
    run.mkdir()
    (run / "status.json").write_text('{"phase":"COMPLETED"}')
    stopped = []
    for name in ("qwen", "embedding"):
        receipt = tmp_path / "runtime" / name / "attempts/formal/process.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text("{}")

    def logged(runner, work, label, command, timeout):
        if label.startswith("stop-"):
            stopped.append(label)
        if label == "stop-embedding":
            raise OSError("fixture stop failure")
        return {"status": "COMPLETED"}

    monkeypatch.setattr(module, "logged", logged)
    assert (
        module.execute(
            run,
            runner,
            {"budgets": {"round_seconds": 3600}},
            {"private_root": str(tmp_path)},
            "GPU-test",
        )
        == 2
    )
    assert stopped == ["stop-embedding", "stop-qwen"]
    record = json.loads((run / "queue.json").read_text())
    assert record["phase"] == "CLEANUP_FAILED"
    assert record["service_cleanup"]["embedding"]["error_type"] == "OSError"


def test_stop_control_prevents_real_smoke_dispatch(tmp_path, monkeypatch):
    module = load_queue()
    runner = module.runner_module()
    (tmp_path / "control.json").write_text('{"stop_after_current":true}')
    state = {"phase": "PREPARED"}
    monkeypatch.setattr(runner, "save_status", lambda *_args: None)
    monkeypatch.setattr(runner, "real_smoke", lambda *_args: pytest.fail("smoke dispatched"))
    monkeypatch.setattr(
        runner, "run_scheduled_matrix", lambda *_args: pytest.fail("matrix dispatched")
    )
    assert runner.execute(tmp_path, {}, state) == 0
    assert state["phase"] == "STOPPED_AFTER_CURRENT"


def test_waiting_queue_honors_stop_before_gpu_query(tmp_path, monkeypatch):
    module = load_queue()
    runner = module.runner_module()
    run = tmp_path / "run"
    work = tmp_path / "work"
    run.mkdir()
    (work / "queue").mkdir(parents=True)
    (tmp_path / "private/skillsbench/qwen38/queue").mkdir(parents=True)
    (run / "control.json").write_text('{"stop_after_current":true}')
    (run / "status.json").write_text('{"phase":"PREPARED"}')
    (run / "effective-config.json").write_text('{"embedding":{"gpu_uuid":"GPU-test"}}')
    monkeypatch.setattr(module, "REPOSITORY", tmp_path)
    monkeypatch.setattr(
        module, "validate_release", lambda *_args: ({}, {"private_root": str(work)})
    )
    monkeypatch.setattr(module, "gpu_state", lambda *_args: pytest.fail("GPU queried after stop"))
    monkeypatch.setattr(module, "execute", lambda *_args: pytest.fail("services dispatched"))
    assert module.worker(run, runner, 60, 1) == 0
    assert json.loads((run / "queue.json").read_text())["phase"] == "STOPPED_AFTER_CURRENT"
    assert json.loads((run / "status.json").read_text())["phase"] == "STOPPED_AFTER_CURRENT"


@pytest.mark.parametrize("when", ["initial", "after-first-service"])
def test_stop_before_services_or_between_services_never_dispatches_worker(
    tmp_path, monkeypatch, when
):
    module = load_queue()
    runner = module.runner_module()
    run = tmp_path / "run"
    run.mkdir()
    (run / "status.json").write_text('{"phase":"PREPARED"}')
    if when == "initial":
        (run / "control.json").write_text('{"stop_after_current":true}')
    monkeypatch.setattr(module, "HERE", tmp_path)
    commands = []

    def logged(_runner, _work, label, _command, _timeout):
        commands.append(label)
        assert when == "after-first-service" and label in {"start-qwen", "stop-qwen"}
        if label == "start-qwen":
            receipt = tmp_path / "runtime/qwen/attempts/run/process.json"
            receipt.parent.mkdir(parents=True)
            receipt.write_text("{}")
            (run / "control.json").write_text('{"stop_after_current":true}')
        return {"status": "COMPLETED"}

    monkeypatch.setattr(module, "logged", logged)
    assert (
        module.execute(
            run,
            runner,
            {"budgets": {"round_seconds": 3600}},
            {"private_root": str(tmp_path)},
            "GPU-test",
        )
        == 0
    )
    assert commands == ([] if when == "initial" else ["start-qwen", "stop-qwen"])
    record = json.loads((run / "queue.json").read_text())
    assert record["phase"] == record["run_phase"] == "STOPPED_AFTER_CURRENT"


@pytest.mark.parametrize("control", [{"stop_after_current": "false"}, {"pause": True}])
def test_pre_smoke_control_validation_is_not_silently_ignored(tmp_path, monkeypatch, control):
    module = load_queue()
    runner = module.runner_module()
    (tmp_path / "control.json").write_text(json.dumps(control))
    monkeypatch.setattr(runner, "save_status", lambda *_args: None)
    monkeypatch.setattr(runner, "real_smoke", lambda *_args: pytest.fail("smoke dispatched"))
    with pytest.raises(ValueError, match="invalid_run_control"):
        runner.execute(tmp_path, {}, {"phase": "PREPARED"})


def test_queue_accepts_continuation_partition_without_replaying_unknowns():
    module = load_queue()
    plan, metadata = full_scope()
    plan["schedule_order"] = "skill-first"
    pipelines = [j for j in metadata["schedule"] if j["kind"] == "pipeline"]
    metadata["reused"] = {
        "pipelines": [{**j, "status": "PRIOR_ATTEMPT_RETAINED"} for j in pipelines[:6]],
        "bases": [{"task": j["task"], "condition": j["condition"]} for j in pipelines[:6]],
        "no_skill": [{"task": t, "report_sha256": "a" * 64} for t in plan["tasks"][:16]],
    }
    metadata["continuation"] = {"source_run": "/terminal"}
    metadata["reuse_sources"] = [{"source_run": "/terminal"}]
    metadata["schedule"] = pipelines[6:] + [
        j
        for j in metadata["schedule"]
        if j["kind"] == "no-skill" and j["task"] not in plan["tasks"][:16]
    ]
    module.validate_scope(plan, metadata)
    metadata["schedule"].insert(0, pipelines[0])
    with pytest.raises(ValueError, match="continuation_full_matrix_required"):
        module.validate_scope(plan, metadata)
    metadata["schedule"].pop(0)
    metadata["reused"]["bases"].append(
        {"task": pipelines[6]["task"], "condition": pipelines[6]["condition"]}
    )
    with pytest.raises(ValueError, match="continuation_full_matrix_required"):
        module.validate_scope(plan, metadata)


@pytest.mark.parametrize("when", ["waiting", "after-first-service"])
def test_continuation_deadline_expires_without_dispatch_or_leaking_service(
    tmp_path, monkeypatch, when
):
    module = load_queue()
    runner = module.runner_module()
    monkeypatch.setattr(module, "REPOSITORY", tmp_path)
    monkeypatch.setattr(module, "HERE", tmp_path)
    run = tmp_path / "run"
    work = tmp_path / "private/skillsbench/qwen38/run"
    (work / "queue").mkdir(parents=True)
    run.mkdir()
    runner.write_json(run / "status.json", {"phase": "PREPARED"})
    runner.write_json(run / "effective-config.json", {"embedding": {"gpu_uuid": "GPU-fixture"}})
    plan = {"budgets": {"round_seconds": 1209600}}
    metadata = {"private_root": str(work), "continuation": {"deadline_at": "expired"}}
    monkeypatch.setattr(module, "validate_release", lambda *_: (plan, metadata))
    remaining = [0 if when == "waiting" else 10]
    monkeypatch.setattr(runner, "remaining_round_seconds", lambda *_: remaining[0])
    monkeypatch.setattr(module, "gpu_state", lambda *_: pytest.fail("GPU queried after deadline"))
    commands = []

    def logged(_runner, _work, label, _command, timeout):
        commands.append(label)
        if label == "start-qwen":
            assert timeout <= 10
            receipt = tmp_path / "runtime/qwen/attempts/run/process.json"
            receipt.parent.mkdir(parents=True)
            receipt.write_text("{}")
            remaining[0] = 0
        return {"status": "COMPLETED"}

    monkeypatch.setattr(module, "logged", logged)
    code = (
        module.worker(run, runner, 60, 1)
        if when == "waiting"
        else module.execute(run, runner, plan, metadata, "GPU-fixture")
    )
    assert code == 2
    assert commands == ([] if when == "waiting" else ["start-qwen", "stop-qwen"])
    assert runner._read_json(run / "status.json")["phase"] == "BUDGET_EXHAUSTED"
    assert runner._read_json(run / "queue.json")["phase"] == "BUDGET_EXHAUSTED"
