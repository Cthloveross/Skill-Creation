"""Ownership-scoped Docker evidence and recovery, independent of experiment journals."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import time
import uuid
from pathlib import Path
from typing import Any

from .artifacts import atomic_json
from .engineering import (
    CLEANUP_TIMEOUT_SECONDS,
    DeadlineTransport,
    emit,
    engineering_context,
    private_directory,
)

RESOURCE_LABEL = "org.tau-skill-evolution.resource"


def _read_record(path: Path) -> Any:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
        metadata = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077
            or metadata.st_size > 4 * 1024 * 1024
        ):
            raise ValueError("resource_record_not_private_regular")
        return json.load(stream)


def register(
    kind: str,
    name: str,
    *,
    staging: Path,
    compose: Path | None = None,
    resumable: bool = False,
    task: str | None = None,
    condition: str | None = None,
) -> dict[str, Any] | None:
    context = engineering_context()
    if context is None:
        return None
    directory = private_directory(context["directory"] / "resources")
    resource_id = uuid.uuid4().hex
    record = {
        "schema": "pipeline.resource.v1",
        "resource_id": resource_id,
        "run_id": context["run_id"],
        "task": task or context["task"],
        "condition": condition or context["condition"],
        "kind": kind,
        "name": name,
        "staging": str(staging.resolve()),
        "resumable": resumable,
        "pid": os.getpid(),
        "state": "STARTING",
        "compose": str(compose.resolve()) if compose else None,
        "compose_sha256": hashlib.sha256(compose.read_bytes()).hexdigest() if compose else None,
        "record_path": str(directory / (resource_id + ".json")),
        "staging_identity": [staging.stat().st_dev, staging.stat().st_ino],
    }
    update(record, "STARTING")  # Must succeed before Docker is allowed to create anything.
    return record


def update(record: dict[str, Any] | None, state: str) -> None:
    if record is not None:
        record["state"] = state
        if state == "CLEANUP_FAILED":
            record["cleanup_failure_recorded"] = True
        record["updated_ns"] = time.time_ns()
        atomic_json(Path(record["record_path"]), record)
        emit("resource", kind=record["kind"], resource_id=record["resource_id"], status=state)


def restore(
    path: str | None, name: str, *, task: str | None = None, condition: str | None = None
) -> dict[str, Any] | None:
    context = engineering_context()
    if context is None:
        return None
    if not path:
        raise ValueError("learning_resource_identity_missing")
    private_directory(context["directory"] / "resources")
    candidate = Path(path)
    if candidate.is_symlink() or candidate.parent != context["directory"] / "resources":
        raise ValueError("learning_resource_identity_invalid")
    record = _read_record(candidate)
    if (
        not isinstance(record, dict)
        or record.get("schema") != "pipeline.resource.v1"
        or not isinstance(record.get("resource_id"), str)
        or not re.fullmatch(r"[a-f0-9]{32}", record["resource_id"])
        or candidate.name != record["resource_id"] + ".json"
        or record.get("record_path") != str(candidate)
        or record.get("name") != name
        or record.get("run_id") != context["run_id"]
        or record.get("task") != (task or context["task"])
        or record.get("condition") != (condition or context["condition"])
        or record.get("resumable") is not True
        or record.get("state") != "ACTIVE"
    ):
        raise ValueError("learning_resource_identity_invalid")
    record["pid"] = os.getpid()
    update(record, "ACTIVE")
    return record


def _run(transport: Any, args: list[str], env: dict[str, str], timeout: float = 10) -> Any:
    result = transport.run(args, stdin=b"", timeout=timeout, output_limit=65536, env=env)
    if result.returncode or result.failure:
        raise RuntimeError("owned_resource_inspection_failed")
    return result


def remaining(record: dict[str, Any], transport: Any, env: dict[str, str]) -> dict[str, list[str]]:
    selector = (
        "com.docker.compose.project=" + record["name"]
        if record["kind"] == "compose"
        else RESOURCE_LABEL + "=" + record["resource_id"]
    )
    result = {}
    for kind, command in (
        ("container", ["docker", "ps", "--all", "--quiet", "--no-trunc"]),
        ("network", ["docker", "network", "ls", "--quiet", "--no-trunc"]),
        ("volume", ["docker", "volume", "ls", "--quiet"]),
    ):
        if record["kind"] != "compose" and kind != "container":
            result[kind] = []
            continue
        output = _run(transport, [*command, "--filter", "label=" + selector], env)
        result[kind] = output.stdout.decode().split()
    return result


def verify_closed(record: dict[str, Any] | None, transport: Any, env: dict[str, str]) -> bool:
    if record is None:
        return True
    try:
        clean = not any(remaining(record, transport, env).values())
    except (OSError, ValueError, RuntimeError, UnicodeError):
        clean = False
    update(record, "CLOSED" if clean else "CLEANUP_FAILED")
    return clean


def reap(
    run_dir: Path,
    transport: Any,
    env: dict[str, str],
    *,
    preserve_staging: bool = False,
) -> dict[str, int]:
    """Only abandoned temporary resources. Never discard learning or rewrite journals."""
    run_dir = Path(run_dir).absolute()
    deadline = time.monotonic() + CLEANUP_TIMEOUT_SECONDS
    transport = DeadlineTransport(transport, deadline)
    root = run_dir / "private" / "engineering"
    expected_run = hashlib.sha256(str(Path(run_dir).resolve()).encode()).hexdigest()
    counts = {"closed": 0, "protected": 0, "failed": 0}
    if not root.exists():
        return counts
    private_directory(root)
    if (root / "resources").exists():
        private_directory(root / "resources")
    for path in sorted((root / "resources").glob("*.json")):
        if time.monotonic() >= deadline:
            counts["failed"] += 1
            break
        if path.is_symlink():
            counts["failed"] += 1
            continue
        try:
            record = _read_record(path)
            valid = (
                isinstance(record, dict)
                and record.get("run_id") == expected_run
                and record.get("record_path") == str(path)
                and record.get("schema") == "pipeline.resource.v1"
                and re.fullmatch(r"[a-f0-9]{32}", record.get("resource_id", ""))
                and path.name == record["resource_id"] + ".json"
                and record.get("kind") in {"container", "compose"}
                and record.get("state")
                in {"STARTING", "ACTIVE", "STOPPING", "CLOSED", "CLEANUP_FAILED"}
                and isinstance(record.get("resumable"), bool)
                and type(record.get("pid")) is int
                and record["pid"] > 0
                and all(
                    isinstance(record.get(key), str)
                    and re.fullmatch(r"[A-Za-z0-9_.-]+", record[key])
                    for key in ("name", "task", "condition")
                )
                and isinstance(record.get("staging"), str)
                and Path(record["staging"]).is_absolute()
            )
        except (OSError, ValueError, TypeError):
            valid = False
        if not valid:
            counts["failed"] += 1
            continue
        if record["state"] == "CLOSED":
            continue
        if record.get("resumable"):
            counts["protected"] += 1
            continue
        try:
            os.kill(record["pid"], 0)
        except ProcessLookupError:
            pass
        except (PermissionError, OverflowError):
            counts["protected"] += 1
            continue
        else:
            counts["protected"] += 1
            continue
        lock_path = Path(run_dir) / "locks" / f"{record['task']}__{record['condition']}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with (Path(run_dir) / ".lock").open("a") as shared, lock_path.open("a") as lock:
            try:
                fcntl.flock(shared, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                counts["protected"] += 1
                continue
            try:
                resources = remaining(record, transport, env)
                # Recheck each ownership label immediately before deleting its exact ID.
                label = (
                    "com.docker.compose.project" if record["kind"] == "compose" else RESOURCE_LABEL
                )
                value = record["name"] if record["kind"] == "compose" else record["resource_id"]
                for kind, identifiers in resources.items():
                    for identifier in identifiers:
                        probe = _run(transport, ["docker", kind, "inspect", identifier], env)
                        metadata = json.loads(probe.stdout)
                        if (
                            not isinstance(metadata, list)
                            or len(metadata) != 1
                            or not isinstance(metadata[0], dict)
                        ):
                            raise RuntimeError("owned_resource_identity_invalid")
                        item = metadata[0]
                        if item.get("Name" if kind == "volume" else "Id") != identifier:
                            raise RuntimeError("owned_resource_identity_changed")
                        config = item.get("Config") if kind == "container" else item
                        if not isinstance(config, dict):
                            raise RuntimeError("owned_resource_identity_invalid")
                        labels = config.get("Labels") or {}
                        if not isinstance(labels, dict):
                            raise RuntimeError("owned_resource_identity_invalid")
                        if (labels or {}).get(label) != value:
                            raise RuntimeError("owned_resource_identity_changed")
                        if (
                            kind == "container"
                            and (labels or {}).get(RESOURCE_LABEL) != record["resource_id"]
                        ):
                            raise RuntimeError("owned_resource_identity_changed")
                        args = ["docker", kind, "rm"]
                        if kind == "container":
                            args += ["--force", "--volumes"]
                        _run(transport, [*args, identifier], env, timeout=30)
                if not verify_closed(record, transport, env):
                    raise RuntimeError("owned_resource_cleanup_unverified")
                # Only known temporary trees; persistent learning and arbitrary paths stay.
                staging = Path(record["staging"])
                if (
                    not preserve_staging
                    and staging.parent == Path("/tmp")
                    and staging.name.startswith(("tau-public-", "tau-skill-"))
                    and not staging.is_symlink()
                    and staging.is_dir()
                    and [staging.stat().st_dev, staging.stat().st_ino]
                    == record.get("staging_identity")
                ):
                    # Any surviving container mount keeps the evidence tree protected.
                    ids = (
                        _run(transport, ["docker", "ps", "--all", "--quiet"], env)
                        .stdout.decode()
                        .split()
                    )
                    references = []
                    if ids:
                        inspected = _run(transport, ["docker", "container", "inspect", *ids], env)
                        metadata = json.loads(inspected.stdout)
                        if not isinstance(metadata, list) or len(metadata) != len(ids):
                            raise ValueError("staging_reference_inspection_invalid")
                        for item in metadata:
                            if not isinstance(item, dict) or not isinstance(
                                item.get("Mounts"), list
                            ):
                                raise ValueError("staging_reference_inspection_invalid")
                            for mount in item["Mounts"]:
                                if not isinstance(mount, dict) or not isinstance(
                                    mount.get("Source"), str
                                ):
                                    raise ValueError("staging_reference_inspection_invalid")
                                references.append(mount["Source"])
                    if not any(
                        Path(source).is_relative_to(staging) or staging.is_relative_to(Path(source))
                        for source in references
                    ):
                        shutil.rmtree(staging)
                counts["closed"] += 1
            except (OSError, ValueError, RuntimeError, KeyError, UnicodeError, TypeError):
                update(record, "CLEANUP_FAILED")
                counts["failed"] += 1
    return counts
