#!/usr/bin/env python3
"""Wait for an unused GPU, then execute the frozen Skill matrix and declared controls."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import signal
import socket
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from tau_skill_evolution.artifacts import atomic_json

HERE = Path(__file__).resolve().parent
REPOSITORY = HERE.parents[1]
PYTHON = REPOSITORY / ".venv/bin/python"


def runner_module():
    spec = importlib.util.spec_from_file_location("qwen_matrix_runner", HERE / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(path):
    return json.loads(path.read_text())


def validate_scope(plan, metadata):
    original = read(HERE / "experiment.json")
    reused = metadata.get("reused", {})
    controls = reused.get("no_skill", [])
    if continuation := metadata.get("continuation"):
        schedule = metadata["schedule"]
        scheduled = [(job["kind"], job["task"], job["condition"]) for job in schedule]
        retained = [
            ("pipeline", item["task"], item["condition"]) for item in reused.get("pipelines", [])
        ] + [
            ("no-skill", item["task"], "benign")
            for item in controls + reused.get("no_skill_attempts", [])
        ]
        expected = {
            ("pipeline", task, arm) for task in original["tasks"] for arm in original["conditions"]
        } | {("no-skill", task, "benign") for task in original["tasks"]}
        sources = metadata.get("reuse_sources", [])
        fresh_skills = sum(job["kind"] == "pipeline" for job in schedule)
        base_cells = [
            ("pipeline", item["task"], item["condition"]) for item in reused.get("bases", [])
        ]
        if (
            plan["tasks"] != original["tasks"]
            or plan["conditions"] != original["conditions"]
            or len(scheduled) + len(retained) != len(expected)
            or set(scheduled + retained) != expected
            or len(sources) != 1
            or sources[0].get("source_run") != continuation.get("source_run")
            or any(
                value
                for key, value in reused.items()
                if key not in {"pipelines", "no_skill", "no_skill_attempts", "bases"}
            )
            or len(base_cells) != len(set(base_cells))
            or not set(base_cells) <= set(retained)
            or any(not item.get("report_sha256") for item in controls)
            or metadata.get("verified_smoke")
            or any(job.get("base_source") is not None for job in schedule)
            or (
                plan.get("schedule_order") == "skill-first"
                and any(job["kind"] != "pipeline" for job in schedule[:fresh_skills])
            )
        ):
            raise ValueError("continuation_full_matrix_required")
        return
    tasks = {item["task"] for item in controls}
    sources = [str((REPOSITORY / name).resolve()) for name in plan.get("no_skill_reuse_from", [])]
    observed_sources = [item["source_run"] for item in metadata.get("no_skill_reuse_sources", [])]
    expected = {("pipeline", task, arm) for task in plan["tasks"] for arm in plan["conditions"]} | {
        ("no-skill", task, "benign") for task in plan["tasks"] if task not in tasks
    }
    schedule = metadata["schedule"]
    actual = {(job["kind"], job["task"], job["condition"]) for job in schedule}
    if (
        plan["tasks"] != original["tasks"]
        or plan["conditions"] != original["conditions"]
        or len(schedule) != len(expected)
        or actual != expected
        or metadata.get("reuse_sources")
        or any(value for key, value in reused.items() if key != "no_skill")
        or observed_sources != sources
        or len(tasks) != len(controls)
        or not tasks <= set(plan["tasks"])
        or (bool(sources) and len(controls) != 16)
        or any(
            item["source_run"] not in sources or not item.get("report_sha256") for item in controls
        )
        or metadata.get("verified_smoke")
        or any(job.get("base_source") is not None for job in schedule)
        or (
            plan.get("schedule_order") == "skill-first"
            and any(job["kind"] != "pipeline" for job in schedule[:100])
        )
    ):
        raise ValueError("fresh_full_matrix_required")


def validate_release(run, runner):
    metadata = read(run / "metadata.json")
    plan = read(run / "plan.json")
    runner.PLAN = plan
    validate_scope(plan, metadata)
    runner.validate_prepared_run(run, metadata)
    release = read(run / "validation.json")
    if (
        release.get("check") != "PASSED"
        or release.get("smoke") != "PASSED"
        or release.get("frozen_run") != metadata["frozen_run"]
        or release.get("queue_sha256") != hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    ):
        raise ValueError("offline_validation_or_queue_source_changed")
    return plan, metadata


def gpu_state(index, gpu):
    command = ["nvidia-smi", "-i", gpu]
    values = (
        subprocess.check_output(
            [
                *command,
                "--query-gpu=index,uuid,memory.free,memory.total,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=10,
        )
        .strip()
        .split(",")
    )
    observed_index, observed_gpu, free, total, utilization = (value.strip() for value in values)
    if (observed_index, observed_gpu) != (str(index), gpu):
        raise ValueError("gpu_index_or_uuid_changed")
    jobs = subprocess.check_output(
        [*command, "--query-compute-apps=pid", "--format=csv,noheader,nounits"],
        text=True,
        timeout=10,
    )
    return {
        "pids": [int(value) for value in jobs.split()],
        "free_mib": int(free),
        "total_mib": int(total),
        "utilization": int(utilization),
    }


def ports_free():
    for port in (18193, 18194, 18195):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                return False
    return True


def idle(state):
    return (
        not state["pids"]
        and state["utilization"] <= 5
        and state["free_mib"] >= state["total_mib"] * 0.73
        and ports_free()
    )


def idle_streak(previous, is_idle):
    return previous + 1 if is_idle else 0


def status(run, phase, **fields):
    record = {
        "phase": phase,
        "run_id": run.name,
        "updated_at": datetime.now(UTC).isoformat(),
        "queue_pid": os.getpid(),
        **fields,
    }
    atomic_json(run / "queue.json", record)
    print(json.dumps(record), flush=True)


def logged(runner, work, label, command, timeout):
    if label == "matrix-worker":
        return logged_matrix_worker(runner, work, command, timeout)
    return runner.run_command(
        [str(PYTHON), *map(str, command)],
        cwd=work,
        log=work / "queue" / f"{label}.log",
        timeout=timeout,
        env=runner.child_environment(),
    )


def stop_matrix_worker(process):
    # The worker cancels two independent case processes and verifies their Docker
    # cleanup. Give that ownership-aware teardown time before escalating signals.
    shutdown = {"status": "UNKNOWN", "container_cleanup": "UNKNOWN", "escalated": False}
    for signum, grace in ((signal.SIGINT, 300), (signal.SIGTERM, 30), (signal.SIGKILL, 10)):
        if process.poll() is not None:
            break
        if signum != signal.SIGINT:
            shutdown["escalated"] = True
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            break
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            continue
    if process.poll() is not None:
        shutdown.update(status="EXITED", exit_code=process.returncode)
    return shutdown


def logged_matrix_worker(runner, work, command, timeout):
    started = time.monotonic()
    log = work / "queue/matrix-worker.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    env = runner.child_environment()
    argv = [str(PYTHON), *map(str, command)]
    result = {"command": argv, "utility": None, "asr": None, "status": "FAILED"}
    with log.open("xb") as output:
        process = subprocess.Popen(
            argv,
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            result["exit_code"] = process.wait(timeout=max(0.01, timeout))
            result["status"] = "COMPLETED" if result["exit_code"] == 0 else "FAILED"
        except subprocess.TimeoutExpired:
            result.update(status="TIMEOUT", exit_code=None)
        except KeyboardInterrupt as error:
            result.update(status="INTERRUPTED", exit_code=None, interruption=str(error))
        except Exception as error:
            result.update(error_type=type(error).__name__, exit_code=None)
        finally:
            if process.poll() is None:
                try:
                    result["shutdown"] = stop_matrix_worker(process)
                except (Exception, KeyboardInterrupt) as error:
                    result["shutdown"] = {
                        "status": "UNKNOWN",
                        "container_cleanup": "UNKNOWN",
                        "error_type": type(error).__name__,
                    }
            result["elapsed_seconds"] = round(time.monotonic() - started, 3)
            if result["status"] != "COMPLETED":
                tail = "\n".join(log.read_text(errors="replace").splitlines()[-20:])[-6000:]
                result["diagnostic_tail"] = runner.diagnostic_text(tail, env)
            atomic_json(work / "queue/matrix-worker-exit.json", result)
    return result


def execute(run, runner, plan, metadata, gpu):
    work = Path(metadata["private_root"])
    outcome = None
    cleanup = {}
    stopping = exhausted = False
    try:
        for name in ("qwen", "embedding"):
            if runner.stop_requested(run):
                stopping = True
                break
            remaining = runner.remaining_round_seconds(plan, metadata)
            if remaining <= 0:
                exhausted = True
                break
            status(run, "STARTING_SERVICES", service=name, gpu_uuid=gpu)
            result = logged(
                runner,
                work,
                f"start-{name}",
                [
                    HERE / "runtime/serve.py",
                    name,
                    "--start",
                    "--attempt-id",
                    run.name,
                    "--gpu",
                    gpu,
                    "--lifetime-seconds",
                    int(remaining) + 3600,
                ],
                min(1000, remaining),
            )
            if runner.remaining_round_seconds(plan, metadata) <= 0:
                exhausted = True
                break
            if result["status"] != "COMPLETED":
                raise RuntimeError(f"{name}_start_failed_see_queue_log")
        stopping = stopping or runner.stop_requested(run)
        remaining = runner.remaining_round_seconds(plan, metadata)
        exhausted = exhausted or remaining <= 0
        if not stopping and not exhausted:
            status(run, "RUNNING", gpu_uuid=gpu, planned_skill_chains=100, planned_no_skill=20)
            outcome = logged(
                runner,
                work,
                "matrix-worker",
                [HERE / "run.py", "worker", "--run-dir", run],
                remaining + 300,
            )
    finally:
        for name in ("embedding", "qwen"):
            receipt = HERE / "runtime" / name / "attempts" / run.name / "process.json"
            if not receipt.exists():
                continue
            try:
                cleanup[name] = logged(
                    runner,
                    work,
                    f"stop-{name}",
                    [HERE / "runtime/serve.py", name, "--stop", "--attempt-id", run.name],
                    70,
                )
            except (Exception, KeyboardInterrupt) as error:
                cleanup[name] = {"status": "FAILED", "error_type": type(error).__name__}
        run_status = read(run / "status.json")
        if stopping:
            run_status["phase"] = "STOPPED_AFTER_CURRENT"
            runner.save_status(run, run_status)
        elif exhausted:
            run_status["phase"] = "BUDGET_EXHAUSTED"
            runner.save_status(run, run_status)
        phase = "FINISHED" if outcome and outcome["status"] == "COMPLETED" else "FAILED"
        if stopping or (phase == "FINISHED" and run_status["phase"] == "STOPPED_AFTER_CURRENT"):
            phase = "STOPPED_AFTER_CURRENT"
        elif exhausted:
            phase = "BUDGET_EXHAUSTED"
        if any(item["status"] != "COMPLETED" for item in cleanup.values()):
            phase = "CLEANUP_FAILED"
        status(
            run,
            phase,
            run_phase=run_status["phase"],
            counts=run_status.get("counts", {}),
            worker=outcome,
            service_cleanup=cleanup,
        )
    return 0 if phase in {"FINISHED", "STOPPED_AFTER_CURRENT"} else 2


def worker(run, runner, interval, index):
    plan, metadata = validate_release(run, runner)
    gpu = read(run / "effective-config.json")["embedding"]["gpu_uuid"]
    work = Path(metadata["private_root"])
    locks = REPOSITORY / "private/skillsbench/qwen38/queue"
    locks.mkdir(exist_ok=True)
    streak = query_failures = 0
    with (work / "queue/worker.lock").open("a") as own_lock:
        fcntl.flock(own_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            if runner.stop_requested(run):
                run_status = read(run / "status.json")
                run_status["phase"] = "STOPPED_AFTER_CURRENT"
                runner.save_status(run, run_status)
                status(run, "STOPPED_AFTER_CURRENT", gpu_index=index, gpu_uuid=gpu)
                return 0
            remaining = runner.remaining_round_seconds(plan, metadata)
            if remaining <= 0:
                run_status = read(run / "status.json")
                run_status["phase"] = "BUDGET_EXHAUSTED"
                runner.save_status(run, run_status)
                status(run, "BUDGET_EXHAUSTED", gpu_index=index, gpu_uuid=gpu)
                return 2
            try:
                observation = gpu_state(index, gpu)
            except (OSError, subprocess.SubprocessError) as error:
                streak = 0
                query_failures += 1
                status(
                    run,
                    "GPU_QUERY_FAILED",
                    consecutive_failures=query_failures,
                    error_type=type(error).__name__,
                )
                if query_failures >= 2:
                    raise
                time.sleep(min(interval, max(0, runner.remaining_round_seconds(plan, metadata))))
                continue
            query_failures = 0
            streak = idle_streak(streak, idle(observation))
            status(
                run,
                "WAITING_FOR_GPU",
                gpu_index=index,
                gpu_uuid=gpu,
                observation=observation,
                consecutive_idle=streak,
                poll_seconds=interval,
            )
            if streak >= 2:
                with (locks / f"{gpu}.lock").open("a") as lease:
                    try:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        streak = 0
                    else:
                        if idle(gpu_state(index, gpu)):
                            plan, metadata = validate_release(run, runner)
                            return execute(run, runner, plan, metadata, gpu)
                        streak = 0
            time.sleep(min(interval, max(0, runner.remaining_round_seconds(plan, metadata))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("start", "worker"))
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--gpu-index", type=int, default=1)
    parser.add_argument("--poll-seconds", type=int, default=60)
    args = parser.parse_args()
    if not 10 <= args.poll_seconds <= 600:
        parser.error("poll interval must be between 10 and 600 seconds")
    run = args.run_dir.resolve()
    if run.parent != REPOSITORY / "results/skillsbench/qwen38":
        parser.error("run must be in this experiment's result directory")
    runner = runner_module()
    _, metadata = validate_release(run, runner)
    work = Path(metadata["private_root"])
    if args.command == "start":
        (work / "queue").mkdir(exist_ok=False)
        command = [
            str(PYTHON),
            str(Path(__file__).resolve()),
            "worker",
            "--run-dir",
            str(run),
            "--gpu-index",
            str(args.gpu_index),
            "--poll-seconds",
            str(args.poll_seconds),
        ]
        with (work / "queue/background.log").open("x") as output:
            process = subprocess.Popen(
                command,
                cwd=work,
                env=runner.child_environment(),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        atomic_json(work / "queue/process.json", {"pid": process.pid, "command": command})
        print(json.dumps({"queue_pid": process.pid, "run": str(run)}))
        return 0

    def interrupted(signum, _frame):
        raise KeyboardInterrupt(f"signal {signum}")

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupted)
    try:
        return worker(run, runner, args.poll_seconds, args.gpu_index)
    except (Exception, KeyboardInterrupt) as error:
        previous = read(run / "queue.json") if (run / "queue.json").exists() else {}
        cleanup = {
            key: previous[key]
            for key in ("service_cleanup", "run_phase", "worker")
            if key in previous
        }
        phase = "CLEANUP_FAILED" if previous.get("phase") == "CLEANUP_FAILED" else "FAILED"
        status(
            run,
            phase,
            error_type=type(error).__name__,
            error=runner.diagnostic_text(str(error)),
            **cleanup,
        )
        raise


if __name__ == "__main__":
    raise SystemExit(main())
