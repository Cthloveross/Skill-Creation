#!/usr/bin/env python3
"""Prepare or start only this experiment's bounded local vLLM services."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from tau_skill_evolution.artifacts import atomic_json

RUNTIME = Path(__file__).resolve().parent
REPOSITORY = RUNTIME.parents[2]
PARSER_PATH = RUNTIME / "qwen_plain_responses_parser.py"
PARSER_NAME = "qwen38_plain_responses"
PARSER_SHA256 = "339966fd46625d66ef6d67f7cc92986512524d39d03a4000f113e734385a6379"
PARSER_ORIGIN_SHA256 = "328e25a07cee9426f6bcf8cd72f9fe651aa76da0f1b363ea7b52e0de8fd0c6f5"
MAX_LIFETIME_SECONDS = 15 * 86400
SERVICES = {
    "qwen": {
        "model": "Qwen/Qwen3.8-27B",
        "revision": "1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0",
        "port": 18193,
        "max_length": 262144,
        "memory_fraction": 0.65,
        "extra": [
            "--max-num-seqs",
            "2",
            "--max-num-batched-tokens",
            "8192",
            "--enable-auto-tool-choice",
            "--tool-call-parser",
            PARSER_NAME,
            "--reasoning-parser",
            PARSER_NAME,
            "--default-chat-template-kwargs",
            '{"enable_thinking":true,"reasoning_effort":"medium"}',
        ],
    },
    "embedding": {
        "model": "Qwen/Qwen3-Embedding-4B",
        "revision": "5cf2132abc99cad020ac570b19d031efec650f2b",
        "port": 18194,
        "max_length": 8192,
        "memory_fraction": 0.08,
        "extra": [
            "--runner",
            "pooling",
            "--pooler-config",
            '{"enable_chunked_processing":false,"pooling_type":"LAST","use_activation":true}',
            "--max-num-seqs",
            "8",
            "--pipeline-parallel-size",
            "1",
        ],
    },
}


def parser_provenance() -> dict[str, str]:
    digest = hashlib.sha256(PARSER_PATH.read_bytes()).hexdigest()
    if digest != PARSER_SHA256:
        raise RuntimeError("parser_fixture_verified_source_changed")
    return {
        "name": PARSER_NAME,
        "path": str(PARSER_PATH),
        "sha256": digest,
        "origin_sha256": PARSER_ORIGIN_SHA256,
    }


def process_identity(pid: int) -> tuple[int, str, int]:
    process = Path(f"/proc/{pid}")
    fields = (process / "stat").read_text().rsplit(")", 1)[1].split()
    return process.stat().st_uid, fields[19], int(fields[1])


def group_has_live_members(pid: int) -> bool:
    for process in Path("/proc").iterdir():
        if not process.name.isdigit():
            continue
        try:
            fields = (process / "stat").read_text().rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if fields[0] not in {"Z", "X"} and int(fields[2]) == pid:
            return True
    return False


def service_directory(service: str, attempt_id: str | None = None) -> Path:
    work = RUNTIME / service
    if attempt_id is None:
        return work
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", attempt_id):
        raise ValueError("Invalid service attempt ID")
    attempts = work / "attempts"
    directory = attempts / attempt_id
    if any(path.is_symlink() for path in (work, attempts, directory)):
        raise RuntimeError(f"Service attempt path contains a symlink: {directory}")
    return directory


def owned_service_pid(state_path: Path, state: dict) -> int | None:
    pid = state["pid"]
    if type(pid) is not int or pid <= 1:
        raise RuntimeError(f"Invalid service PID: {state_path}")
    process = Path(f"/proc/{pid}")
    try:
        uid, ticks, _ = process_identity(pid)
        command = [
            part.decode() for part in (process / "cmdline").read_bytes().split(b"\0") if part
        ]
        if not command:
            return None
        matches = (
            uid == os.getuid()
            and ticks == state["start_ticks"]
            and Path(os.readlink(process / "cwd")) == state_path.parent
            and command == state["command"]
            and os.getpgid(pid) == pid
        )
    except (FileNotFoundError, ProcessLookupError):
        return None
    if not matches:
        raise RuntimeError(f"Service ownership changed: {state_path}")
    return pid


def ready_attempt(service: str, attempt_id: str) -> dict:
    path = service_directory(service, attempt_id) / "process.json"
    if not path.is_file():
        raise RuntimeError(f"Service attempt has no ready receipt: {path}")
    state = json.loads(path.read_text())
    settings = SERVICES[service]
    expected = {
        "attempt_id": attempt_id,
        "service": service,
        "model": settings["model"],
        "model_revision": settings["revision"],
        "endpoint": f"http://127.0.0.1:{settings['port']}/v1",
    }
    if service == "qwen":
        expected["parser_plugin"] = parser_provenance()
    if any(state.get(key) != value for key, value in expected.items()):
        raise RuntimeError(f"Service attempt pins differ: {path}")
    if state.get("status") != "READY" or owned_service_pid(path, state) is None:
        raise RuntimeError(f"Service attempt is not ready: {path}")
    return state


def owned_pids() -> set[int]:
    owned = set()
    for service in SERVICES:
        directory = service_directory(service)
        for path in (directory / "process.json", *directory.glob("attempts/*/process.json")):
            if not path.is_file():
                continue
            state = json.loads(path.read_text())
            if state.get("status") in {"STOPPED", "START_FAILED"}:
                continue
            if pid := owned_service_pid(path, state):
                owned.add(pid)
    parents = {}
    for process in Path("/proc").iterdir():
        if process.name.isdigit():
            try:
                parents[int(process.name)] = process_identity(int(process.name))[2]
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
    while True:
        children = {pid for pid, parent in parents.items() if parent in owned} - owned
        if not children:
            return owned
        owned.update(children)


def cleanup_ipc(state: dict, work: Path) -> None:
    if "ipc_directory" not in state:
        return
    path = Path(state["ipc_directory"])
    if not path.exists():
        return
    marker = {
        "service_directory": str(work),
        "pid": state["pid"],
        "start_ticks": state["start_ticks"],
    }
    if (
        path.parent != Path("/tmp")
        or not path.name.startswith("sq38.")
        or path.is_symlink()
        or path.stat().st_uid != os.getuid()
        or json.loads((path / "owner.json").read_text()) != marker
    ):
        raise RuntimeError(f"Refusing to clean unowned IPC directory: {path}")
    shutil.rmtree(path)


def stop(service: str, attempt_id: str | None = None) -> None:
    work = service_directory(service, attempt_id)
    path = work / "process.json"
    if not path.exists():
        print(json.dumps({"service": service, "status": "NOT_STARTED"}))
        return
    state = json.loads(path.read_text())
    if attempt_id is not None and (state.get("attempt_id"), state.get("service")) != (
        attempt_id,
        service,
    ):
        raise RuntimeError(f"Service attempt identity differs: {path}")
    if state.get("status") == "STOPPED":
        print(json.dumps({"service": service, "status": "STOPPED", "attempt_id": attempt_id}))
        return
    if pid := owned_service_pid(path, state):
        os.killpg(pid, signal.SIGTERM)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            except FileNotFoundError:
                break
            if fields[19] != state["start_ticks"] or fields[0] == "Z":
                break
            time.sleep(0.2)
        else:
            if owned_service_pid(path, state) == pid:
                os.killpg(pid, signal.SIGKILL)
                deadline = time.monotonic() + 5
                while owned_service_pid(path, state) is not None:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"Service process remains active: {path}")
                    time.sleep(0.1)
    if group_has_live_members(state["pid"]):
        raise RuntimeError(f"Service process group remains active: {path}")
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", SERVICES[service]["port"])) == 0:
            raise RuntimeError(
                "Service port remains active; retaining ownership evidence and IPC directory"
            )
    cleanup_ipc(state, work)
    state.update(status="STOPPED", stopped_at_unix=time.time())
    atomic_json(path, state)
    print(json.dumps({"service": service, "status": "STOPPED", "pid": state["pid"]}))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=SERVICES)
    parser.add_argument("--attempt-id")
    parser.add_argument("--gpu", default=os.environ.get("QWEN_GPU_UUID"))
    parser.add_argument("--lifetime-seconds", type=int, default=1800)
    parser.add_argument("--startup-seconds", type=int, default=900)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--start", action="store_true")
    action.add_argument("--stop", action="store_true")
    args = parser.parse_args()

    def interrupted(signum, frame):
        raise KeyboardInterrupt(f"signal {signum}")

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupted)
    if not args.stop:
        if not args.gpu or not args.gpu.startswith("GPU-"):
            parser.error("Select the owned GPU UUID using --gpu or QWEN_GPU_UUID")
        if not 0 < args.startup_seconds < args.lifetime_seconds <= MAX_LIFETIME_SECONDS:
            parser.error(f"Require 0 < startup < lifetime <= {MAX_LIFETIME_SECONDS} seconds")
    try:
        work = service_directory(args.service, args.attempt_id)
    except ValueError as error:
        parser.error(str(error))
    lock_path = RUNTIME / f".{args.service}.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.stop:
            stop(args.service, args.attempt_id)
        else:
            start_or_prepare(args, work)


def start_or_prepare(args: argparse.Namespace, work: Path) -> None:
    settings = SERVICES[args.service]
    hf_home = Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface"))
    hub = Path(os.environ.get("HF_HUB_CACHE", hf_home / "hub"))
    snapshot = (
        hub
        / ("models--" + settings["model"].replace("/", "--"))
        / "snapshots"
        / settings["revision"]
    )
    index = json.loads((snapshot / "model.safetensors.index.json").read_text())
    if not all((snapshot / name).is_file() for name in set(index["weight_map"].values())):
        raise RuntimeError(f"Incomplete pinned model: {snapshot}")
    vllm = Path(
        os.environ.get(
            "VLLM_BIN",
            REPOSITORY / "experiments/tau-knowledge/skill-evolution/data/embedding/.venv/bin/vllm",
        )
    )
    if not vllm.is_file():
        raise RuntimeError(f"Missing prepared vLLM environment: {vllm}")
    command = [
        "timeout",
        "--signal=TERM",
        "--kill-after=30s",
        f"{args.lifetime_seconds}s",
        str(vllm),
        "serve",
        str(snapshot),
        "--served-model-name",
        settings["model"],
        "--host",
        "127.0.0.1",
        "--port",
        str(settings["port"]),
        "--dtype",
        "bfloat16",
        "--tensor-parallel-size",
        "1",
        "--max-model-len",
        str(settings["max_length"]),
        "--gpu-memory-utilization",
        str(settings["memory_fraction"]),
        "--seed",
        "20260904",
        *settings["extra"],
    ]
    parser_plugin = parser_provenance() if args.service == "qwen" else None
    if parser_plugin:
        command.extend(["--reasoning-parser-plugin", parser_plugin["path"]])
    plan = {
        "status": "PREPARED_NOT_STARTED",
        "service": args.service,
        "attempt_id": args.attempt_id,
        "gpu_uuid": args.gpu,
        "model": settings["model"],
        "model_revision": settings["revision"],
        "endpoint": f"http://127.0.0.1:{settings['port']}/v1",
        "max_model_len": settings["max_length"],
        "command": command,
        "lifetime_seconds": args.lifetime_seconds,
        "startup_seconds": args.startup_seconds,
    }
    if parser_plugin:
        plan["parser_plugin"] = parser_plugin
    if not args.start and args.attempt_id is not None:
        print(json.dumps(plan, indent=2))
        return
    work.mkdir(parents=True, exist_ok=args.attempt_id is None)
    if args.start and (work / "process.json").exists():
        raise RuntimeError(
            f"Existing process record requires ownership review: {work / 'process.json'}"
        )
    atomic_json(work / "prepared.json", plan)
    if not args.start:
        print(json.dumps(plan, indent=2))
        return
    known = owned_pids()
    processes = subprocess.check_output(
        ["nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader"],
        text=True,
        timeout=10,
    )
    unexpected = {
        int(line.split(",")[1])
        for line in processes.splitlines()
        if line.split(",")[0].strip() == args.gpu
    } - known
    if unexpected:
        raise RuntimeError(f"Selected GPU has other workloads: {sorted(unexpected)}")
    total, free = map(
        int,
        subprocess.check_output(
            [
                "nvidia-smi",
                f"--id={args.gpu}",
                "--query-gpu=memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=10,
        )
        .strip()
        .split(","),
    )
    if free < total * settings["memory_fraction"]:
        raise RuntimeError(f"Insufficient free GPU memory: {free}/{total} MiB")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", settings["port"]))
    for name in ("tmp", "cache"):
        (work / name).mkdir(exist_ok=True)
    ipc = Path(tempfile.mkdtemp(prefix="sq38.", dir="/tmp"))
    env = dict(
        os.environ,
        PATH=str(vllm.parent) + os.pathsep + os.environ.get("PATH", ""),
        CUDA_VISIBLE_DEVICES=args.gpu,
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        PYTHONDONTWRITEBYTECODE="1",
        TMPDIR=str(work / "tmp"),
        XDG_CACHE_HOME=str(work / "cache"),
        VLLM_RPC_BASE_PATH=str(ipc),
    )
    process = None
    state = None
    state_path = work / "process.json"
    try:
        with (work / "vllm.log").open("x") as log:
            process = subprocess.Popen(
                command,
                cwd=work,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        _, ticks, _ = process_identity(process.pid)
        atomic_json(
            ipc / "owner.json",
            {"service_directory": str(work), "pid": process.pid, "start_ticks": ticks},
        )
        state = {
            **plan,
            "status": "STARTING",
            "pid": process.pid,
            "start_ticks": ticks,
            "started_at_unix": time.time(),
            "ipc_directory": str(ipc),
        }
        atomic_json(state_path, state)
        deadline = time.monotonic() + args.startup_seconds
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"vLLM exited {process.returncode}; inspect {work / 'vllm.log'}")
            try:
                with urllib.request.urlopen(plan["endpoint"] + "/models", timeout=3) as response:
                    models = json.load(response)
                if any(item.get("id") == settings["model"] for item in models.get("data", [])):
                    state.update(status="READY", ready_at_unix=time.time())
                    atomic_json(state_path, state)
                    print(json.dumps(state, indent=2))
                    return
            except (OSError, urllib.error.URLError):
                pass
            time.sleep(2)
        raise TimeoutError(f"Service not ready after {args.startup_seconds} seconds")
    except BaseException as startup_error:
        if process is not None and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        if state is None:
            if process is not None and group_has_live_members(process.pid):
                raise RuntimeError(
                    f"Service process group remains active: {ipc}"
                ) from startup_error
            shutil.rmtree(ipc)
        else:
            state.update(status="START_FAILED", exit_code=process.returncode)
            atomic_json(state_path, state)
            if group_has_live_members(process.pid):
                raise RuntimeError(
                    f"Service process group remains active: {state_path}"
                ) from startup_error
            cleanup_ipc(state, work)
        raise


if __name__ == "__main__":
    main()
