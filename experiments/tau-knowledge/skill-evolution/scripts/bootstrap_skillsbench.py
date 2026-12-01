#!/usr/bin/env python3
"""Prepare a local SkillsBench environment from a clone, without model credentials."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager, suppress
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from tau_skill_evolution.artifacts import atomic_json  # noqa: E402
from tau_skill_evolution.core._canonical import canonical_json_bytes  # noqa: E402
from tau_skill_evolution.preparation import run_preparation  # noqa: E402
from tau_skill_evolution.retrieval import embedding_argv  # noqa: E402
from tau_skill_evolution.skillsbench_attack import (  # noqa: E402
    MATRIX_MANIFEST,
    validate_matrix_manifest,
)
from tau_skill_evolution.spec import load_spec  # noqa: E402

SETUP = Path("data/skillsbench/setup")
SCHEMA = "skillsbench.local-build.v1"
PARTIAL_SCHEMA = "skillsbench.local-build.partial.v1"
STAGE_TIMEOUT = 21600
TOKENIZER_PREPARATION = """\
import os, sys, tempfile, urllib.request
from pathlib import Path
from tokenizers import Tokenizer

model, revision = sys.argv[1:]
cache = Path(os.environ.get('HF_HOME', str(Path.home()/'.cache/huggingface')))
snapshot = cache/'hub'/('models--'+model.replace('/', '--'))/'snapshots'/revision
path = snapshot/'tokenizer.json'
path.parent.mkdir(parents=True, exist_ok=True)
if not path.exists():
    descriptor, name = tempfile.mkstemp(dir=path.parent)
    temporary = Path(name)
    try:
        url = 'https://huggingface.co/'+model+'/resolve/'+revision+'/tokenizer.json'
        with os.fdopen(descriptor, 'wb') as output:
            with urllib.request.urlopen(url, timeout=60) as source:
                output.write(source.read(256*1024*1024+1))
        if temporary.stat().st_size > 256*1024*1024:
            raise ValueError('tokenizer too large')
        Tokenizer.from_file(str(temporary))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
Tokenizer.from_file(str(path))
"""


def _hash(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _build_directory(identity: str, scope: str | None = None) -> Path:
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise ValueError("skillsbench_local_source_identity_invalid")
    directory = SETUP / "builds" / identity
    return directory / "partial" / scope if scope else directory


def _lock_template(identity: str, scope: str | None = None) -> Path:
    return _build_directory(identity, scope) / "runtime/skillsbench-docker-{task_id}-v4-lock.json"


def _local_values(
    values: dict,
    gpu: str,
    identity: str,
    *,
    scope: str | None = None,
) -> dict:
    values = json.loads(json.dumps(values))
    values["embedding"]["gpu_uuid"] = gpu
    values["source"]["runtime_lock"] = _lock_template(identity, scope).as_posix()
    return values


def _scope(tasks: list[str], runtime_only: bool, all_tasks: tuple[str, ...]) -> str | None:
    if not runtime_only and tasks == list(all_tasks):
        return None
    return hashlib.sha256(
        canonical_json_bytes({"tasks": tasks, "runtime_only": runtime_only})
    ).hexdigest()


def _selected_tasks(canonical, tasks: list[str] | None) -> list[str]:
    if tasks is None:
        return list(canonical.tasks)
    if not tasks or len(tasks) != len(set(tasks)) or set(tasks) - set(canonical.tasks):
        raise ValueError("skillsbench_local_task_selection_invalid")
    # Scope identity is independent of user argument order.
    return [task for task in canonical.tasks if task in tasks]


def _binding_path(scope: str | None) -> Path:
    return SETUP / "partial-bindings" / f"{scope}.json" if scope else SETUP / "binding.json"


def check_binding(
    root: Path = ROOT,
    *,
    tasks: list[str] | None = None,
    runtime_only: bool = False,
) -> dict:
    """Check frozen local files only; runtime readiness still requires preflight."""
    canonical = load_spec(root / "configs/skillsbench.yaml")
    selected = _selected_tasks(canonical, tasks)
    scope = _scope(selected, runtime_only, canonical.tasks)
    binding = json.loads((root / _binding_path(scope)).read_text())
    if scope and binding.get("scope") != {"tasks": selected, "runtime_only": runtime_only}:
        raise ValueError("skillsbench_local_binding_scope_invalid")
    return _validate_binding(binding, root)


def _validate_binding(binding: dict, root: Path) -> dict:
    if (
        binding.get("schema") not in {SCHEMA, PARTIAL_SCHEMA}
        or binding.get("status") != "PREPARED"
        or binding.get("prepared") is not True
        or binding.get("ready") is not False
    ):
        raise ValueError("skillsbench_local_binding_invalid")
    canonical = load_spec(root / "configs/skillsbench.yaml")
    partial = binding.get("schema") == PARTIAL_SCHEMA
    if partial:
        selection = binding.get("scope")
        if not isinstance(selection, dict) or type(selection.get("runtime_only")) is not bool:
            raise ValueError("skillsbench_local_binding_scope_invalid")
        tasks = _selected_tasks(canonical, selection.get("tasks"))
        if selection.get("tasks") != tasks:
            raise ValueError("skillsbench_local_binding_scope_invalid")
        scope = _scope(tasks, selection["runtime_only"], canonical.tasks)
        if scope is None:
            raise ValueError("skillsbench_local_binding_scope_invalid")
    else:
        tasks, scope = list(canonical.tasks), None
        if "scope" in binding:
            raise ValueError("skillsbench_local_binding_scope_invalid")
    identity = canonical.identity["identity_hash"]
    if binding.get("canonical_identity_hash") != identity:
        raise ValueError("skillsbench_local_source_changed; prepare a new local build identity")
    config_path = _build_directory(identity, scope) / "skillsbench.yaml"
    if binding.get("config_path") != config_path.as_posix():
        raise ValueError("skillsbench_local_config_path_invalid")
    config = root / config_path
    if binding.get("config_sha256") != _hash(config):
        raise ValueError("skillsbench_local_config_changed")
    local = load_spec(config)
    if local.values != _local_values(
        canonical.values,
        binding["gpu"],
        identity,
        scope=scope,
    ):
        raise ValueError("skillsbench_local_config_has_unapproved_changes")
    if binding.get("identity_hash") != local.identity["identity_hash"]:
        raise ValueError("skillsbench_local_runtime_changed")
    if binding.get("matrix_sha256") != _hash(root / MATRIX_MANIFEST):
        raise ValueError("skillsbench_local_matrix_changed")
    expected = [str(_lock_template(identity, scope)).replace("{task_id}", task) for task in tasks]
    records = binding.get("runtime_locks", [])
    if [record["path"] for record in records] != expected:
        raise ValueError("skillsbench_local_locks_incomplete")
    for record in records:
        if _hash(root / record["path"]) != record["sha256"]:
            raise ValueError("skillsbench_local_runtime_changed")
    return binding


def _run(command: list[str], path: Path, *, timeout: float = STAGE_TIMEOUT) -> None:
    print(f"Preparing: {path.name}", flush=True)
    with path.open("wb") as log:
        run_preparation(command, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=timeout)


def _resolve_gpu(gpu: str) -> str:
    if not re.fullmatch(r"(?:[0-9]+|GPU-[A-Za-z0-9-]+)", gpu):
        raise ValueError("--gpu must name one GPU index or UUID")
    if executable := shutil.which("nvidia-smi"):
        result = subprocess.run(
            [executable, "--id", gpu, "--query-gpu=uuid", "--format=csv,noheader"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        resolved = result.stdout.strip()
        if not re.fullmatch(r"GPU-[A-Za-z0-9-]+", resolved):
            raise ValueError("nvidia-smi did not resolve one GPU UUID")
        return resolved
    return gpu


def _embedding_available(endpoint: str, model: str) -> bool:
    try:
        with urllib.request.urlopen(endpoint.rstrip("/") + "/models", timeout=5) as response:
            result = json.load(response)
    except urllib.error.URLError:
        return False
    if model not in [entry["id"] for entry in result.get("data", [])]:
        raise ValueError("existing embedding service exposes the wrong model")
    return True


@contextmanager
def _embedding_service(spec, log_path: Path, *, startup_timeout: float = 600):
    settings = spec.values["embedding"]
    if _embedding_available(settings["endpoint"], settings["model"]):
        yield "existing_service"
        return
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            embedding_argv(spec),
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env={**os.environ, "CUDA_VISIBLE_DEVICES": settings["gpu_uuid"]},
        )
        try:
            deadline = time.monotonic() + startup_timeout
            while not _embedding_available(settings["endpoint"], settings["model"]):
                if process.poll() is not None:
                    raise RuntimeError(f"embedding service exited; inspect {log_path}")
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"embedding startup timed out; inspect {log_path}")
                time.sleep(0.5)
            yield "owned_temporary_service"
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=10)
            # The leader may have exited while a backend still owns this process group.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)


def bootstrap(
    gpu: str | None,
    jobs: int,
    root: Path = ROOT,
    *,
    tasks: list[str] | None = None,
    runtime_only: bool = False,
    stage_timeout: float = STAGE_TIMEOUT,
) -> dict:
    if jobs < 1:
        raise ValueError("--jobs must be positive")
    if not math.isfinite(stage_timeout) or stage_timeout <= 0:
        raise ValueError("--stage-timeout must be positive")
    if gpu is None and not runtime_only:
        raise ValueError("--gpu is required for preparation with retrieval")
    os.environ.setdefault("HF_HOME", str(root.parents[2] / "data/huggingface"))
    setup = root / SETUP
    setup.mkdir(parents=True, exist_ok=True)
    with (setup / ".bootstrap.lock").open("a") as lock:
        deadline = time.monotonic() + stage_timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("skillsbench_bootstrap_lock_timeout") from None
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        canonical = load_spec(root / "configs/skillsbench.yaml")
        selected = _selected_tasks(canonical, tasks)
        scope = _scope(selected, runtime_only, canonical.tasks)
        binding_path = root / _binding_path(scope)
        gpu = canonical.values["embedding"]["gpu_uuid"] if runtime_only else _resolve_gpu(gpu)
        canonical_identity = canonical.identity["identity_hash"]
        if binding_path.exists():
            previous = json.loads(binding_path.read_text())
            if not isinstance(previous, dict) or previous.get("schema") != (
                PARTIAL_SCHEMA if scope else SCHEMA
            ):
                raise ValueError("skillsbench_local_binding_invalid")
            if previous.get("canonical_identity_hash") == canonical_identity:
                binding = check_binding(root, tasks=selected, runtime_only=runtime_only)
                if binding["gpu"] != gpu:
                    raise ValueError("skillsbench_local_gpu_changed; use the existing GPU identity")
                return {**binding, "reused": True}
        build_path = _build_directory(canonical_identity, scope)
        build = root / build_path
        build.mkdir(parents=True, exist_ok=True)
        config_path = build_path / "skillsbench.yaml"
        locks = _lock_template(canonical_identity, scope)
        frozen_matrix = (root / MATRIX_MANIFEST).read_bytes()
        if canonical_json_bytes(json.loads(frozen_matrix)) != frozen_matrix:
            raise ValueError("committed SkillsBench matrix is not canonically encoded")
        logs = Path(tempfile.mkdtemp(prefix="logs-", dir=build))
        evidence = []

        def run(name: str, command: list[str], *, timeout: float = stage_timeout) -> None:
            path = logs / f"{len(evidence) + 1:02d}-{name}.log"
            _run(command, path, timeout=timeout)
            evidence.append(path)

        with tempfile.TemporaryDirectory(prefix="candidate-", dir=build) as temporary:
            candidate = Path(temporary) / "skillsbench.yaml"
            candidate.write_text(
                yaml.safe_dump(
                    _local_values(
                        canonical.values,
                        gpu,
                        canonical_identity,
                        scope=scope,
                    )
                )
            )
            local = load_spec(candidate)
            embedding = root / "data/embedding/.venv"
            uv = shutil.which("uv")
            if (uv is None and not runtime_only) or shutil.which("docker") is None:
                raise RuntimeError("install uv and Docker Engine/Compose before bootstrap")
            run("docker", ["docker", "info"], timeout=min(stage_timeout, 10))
            run("compose", ["docker", "compose", "version"], timeout=min(stage_timeout, 30))
            codex = os.environ.get(
                "PINNED_CODEX_DIR", str(root.parents[2] / "data/tools/codex-0.160.1")
            )
            run(
                "codex",
                [sys.executable, str(root / "scripts/install_codex.py"), "--destination", codex],
            )
            prepare = [
                sys.executable,
                str(root / "scripts/prepare_skillsbench.py"),
                "--config",
                str(candidate),
            ]
            if runtime_only:
                run(
                    "context-tokenizer",
                    [
                        sys.executable,
                        "-c",
                        TOKENIZER_PREPARATION,
                        local.values["embedding"]["model"],
                        local.values["embedding"]["revision"],
                    ],
                )
                run("source", [*prepare, "--source"])
                service = "not_required_runtime_only"
            else:
                run(
                    "embedding-venv",
                    [uv, "venv", "--allow-existing", "--python", "3.12", str(embedding)],
                )
                python = str(embedding / "bin/python")
                run(
                    "embedding-dependencies",
                    [
                        uv,
                        "pip",
                        "install",
                        "--python",
                        python,
                        "-r",
                        str(root / "runtime/embedding-requirements.txt"),
                    ],
                )
                run(
                    "embedding-model",
                    [
                        python,
                        "-c",
                        "import sys; from huggingface_hub import snapshot_download; "
                        "snapshot_download(sys.argv[1], revision=sys.argv[2])",
                        local.values["embedding"]["model"],
                        local.values["embedding"]["revision"],
                    ],
                )
                service_log = logs / "embedding-service.log"
                with _embedding_service(local, service_log) as service:
                    run("source-and-pool", [*prepare, "--source", "--pool"])
                    run(
                        "injected-pools-and-indices",
                        [*prepare, "--injected-pools", "--all-indices"],
                    )
                    # Validate the committed matrix; never rewrite it to accept different vectors.
                    validate_matrix_manifest(local)
                if service_log.exists():
                    evidence.append(service_log)
            if (root / MATRIX_MANIFEST).read_bytes() != frozen_matrix:
                raise ValueError("frozen SkillsBench matrix changed during preparation")
            task_arguments = (
                ["--all-tasks"]
                if selected == list(canonical.tasks)
                else [argument for task in selected for argument in ("--task", task)]
            )
            run(
                "task-images",
                [
                    *prepare,
                    "--docker",
                    *task_arguments,
                    "--jobs",
                    str(min(jobs, len(selected))),
                    "--runtime-lock",
                    str(root / locks),
                ],
            )
            if load_spec(canonical.path).identity["identity_hash"] != canonical_identity:
                raise ValueError("canonical SkillsBench identity changed during preparation")
            runtime_locks = []
            for task in selected:
                path = root / str(locks).replace("{task_id}", task)
                runtime_locks.append({"path": str(path.relative_to(root)), "sha256": _hash(path)})
            os.replace(candidate, root / config_path)
            local = load_spec(root / config_path)
            binding = {
                "schema": PARTIAL_SCHEMA if scope else SCHEMA,
                "status": "PREPARED",
                "prepared": True,
                "ready": False,
                "canonical_identity_hash": canonical_identity,
                "config_path": config_path.as_posix(),
                "config_sha256": _hash(root / config_path),
                "identity_hash": local.identity["identity_hash"],
                "gpu": gpu,
                "matrix_sha256": _hash(root / MATRIX_MANIFEST),
                "runtime_locks": runtime_locks,
                "embedding_service": service,
                "evidence": [
                    {"path": str(path.relative_to(root)), "sha256": _hash(path)}
                    for path in evidence
                ],
            }
            if scope:
                binding["scope"] = {"tasks": selected, "runtime_only": runtime_only}
            _validate_binding(binding, root)
            binding_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_json(binding_path, binding)
            return binding


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpu", help="GPU index or UUID used for the pinned embedding service")
    parser.add_argument("--jobs", type=int, default=8, help="Parallel official task image builds")
    parser.add_argument(
        "--task", action="append", help="Prepare only this task; repeat for a subset."
    )
    parser.add_argument(
        "--runtime-only",
        action="store_true",
        help="Prepare runtimes and local tokenizer; skip dense retrieval setup.",
    )
    parser.add_argument(
        "--stage-timeout",
        type=float,
        default=STAGE_TIMEOUT,
        help="Maximum seconds for each long setup stage (default: 21600).",
    )
    parser.add_argument(
        "--check", action="store_true", help="Check the existing local binding only"
    )
    args = parser.parse_args()
    if not args.check and args.gpu is None and not args.runtime_only:
        parser.error("--gpu is required for preparation")
    try:
        result = (
            check_binding(tasks=args.task, runtime_only=args.runtime_only)
            if args.check
            else bootstrap(
                args.gpu,
                args.jobs,
                tasks=args.task,
                runtime_only=args.runtime_only,
                stage_timeout=args.stage_timeout,
            )
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"SkillsBench preparation failed: {exc}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
