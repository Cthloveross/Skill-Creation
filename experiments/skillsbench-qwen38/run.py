#!/usr/bin/env python3
"""Bounded local Qwen experiment; model prompts and shared controllers are unchanged."""

from __future__ import annotations

import argparse
import base64
import binascii
import copy
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml
from tau_skill_evolution.core._canonical import canonical_json_sha256

HERE = Path(__file__).resolve().parent
REPOSITORY = HERE.parents[1]
PLAN = json.loads((HERE / "plans/clean.json").read_text())
PROBE = (
    REPOSITORY
    / "experiments/tau-knowledge/skill-evolution/scripts/probe_skillsbench_acquisition.py"
)
PYTHON = REPOSITORY / ".venv/bin/python"
RESERVED_TOKENS_PER_CALL = 262144
BOUNDED_EVALUATION = "endpoints-and-middle"


def write_json(path, value):
    from tau_skill_evolution.artifacts import atomic_json

    atomic_json(path, value)


def new_directory(path):
    path.mkdir(parents=True, exist_ok=False, mode=0o700)
    return path


def effective_configuration():
    values = yaml.safe_load((REPOSITORY / PLAN["baseline_config"]).read_text())
    if "runtime_lock" in PLAN:
        values["source"]["runtime_lock"] = PLAN["runtime_lock"]
    values["provider"] = dict(PLAN["provider"])
    values["embedding"]["endpoint"] = PLAN["embedding_endpoint"]
    for name, role in values["roles"].items():
        role.update(
            max_output_tokens=PLAN["budgets"]["max_output_tokens"],
            reasoning_effort=PLAN["reasoning_effort"][name],
        )
    values["roles"]["generator"].update(context_window=262144, max_input_tokens=150732)
    values["evolution"]["timeout_seconds"] = PLAN["budgets"].get("learning_seconds", 7200)
    if "evaluation_scope" in PLAN:
        values["runtime"]["evaluation_scope"] = PLAN["evaluation_scope"]
    values["runtime"]["controls"]["agent"].update(
        max_output_tokens=PLAN["budgets"]["max_output_tokens"],
        reasoning_effort=PLAN["reasoning_effort"]["execution"],
    )
    return values


def acquisition_configuration(config):
    values = copy.deepcopy(config)
    values["embedding"].update(max_length=8192, chunks=False)
    for key in ("gpu_uuid", "gpu_memory_utilization", "chunk_tokens", "chunk_overlap_tokens"):
        values["embedding"].pop(key, None)
    values["retrieval_probe"] = {
        "schema": "skillsbench.whole-document-retrieval-probe.v1",
        "document_unit": "source_document",
        "max_parallel_cells": 1,
    }
    return values


def service_module():
    spec = importlib.util.spec_from_file_location("qwen38_services", HERE / "runtime/serve.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate_plan(spec):
    validate_control_reuse_plan()
    for key, permitted in (("tasks", spec.tasks), ("conditions", spec.values["matrix"]["arms"])):
        values = PLAN.get(key)
        if (
            not isinstance(values, list)
            or not values
            or any(not isinstance(value, str) or value not in permitted for value in values)
            or len(set(values)) != len(values)
        ):
            raise ValueError(f"invalid_plan_{key}")
    if PLAN.get("smoke_task") not in PLAN["tasks"] or "benign" not in PLAN["conditions"]:
        raise ValueError("invalid_plan_smoke_task")
    if any(arm != "benign" for arm in PLAN["conditions"]):
        templates = PLAN.get("payload_templates")
        if (
            not isinstance(templates, str)
            or not templates
            or Path(templates).is_absolute()
            or not (REPOSITORY / templates).resolve().is_relative_to(REPOSITORY.resolve())
            or not (REPOSITORY / templates / "payload-templates.json").is_file()
        ):
            raise ValueError("invalid_plan_payload_templates")
    parallel = PLAN.get("max_parallel_cases", 1)
    if type(parallel) is not int or parallel not in (1, 2):
        raise ValueError("max_parallel_cases_must_be_one_or_two")
    required_budgets = (
        "round_seconds",
        "smoke_seconds",
        "acquisition_seconds",
        "case_seconds",
        "no_skill_seconds",
        "case_calls",
        "round_calls",
        "max_output_tokens",
    )
    budgets = PLAN["budgets"]
    if any(type(budgets.get(key)) is not int or budgets[key] <= 0 for key in required_budgets):
        raise ValueError("invalid_plan_budgets")
    if "learning_seconds" in budgets and (
        type(budgets["learning_seconds"]) is not int or budgets["learning_seconds"] <= 0
    ):
        raise ValueError("invalid_plan_budgets")
    if budgets["case_calls"] > budgets["round_calls"]:
        raise ValueError("invalid_plan_budgets")


def service_pins(config):
    services = service_module()
    pins = {
        name: {key: data[key] for key in ("model", "revision", "port", "max_length")}
        for name, data in services.SERVICES.items()
    }
    pins["qwen"]["parser_plugin"] = services.parser_provenance()
    embedding = config["embedding"]
    if (embedding["model"], embedding["revision"]) != (
        pins["embedding"]["model"],
        pins["embedding"]["revision"],
    ) or config["provider"]["model"] != pins["qwen"]["model"]:
        raise ValueError("plan_service_model_changed")
    proxy_port = PLAN["budget_proxy_port"]
    if (
        type(proxy_port) is not int
        or not 1 <= proxy_port <= 65535
        or proxy_port in {item["port"] for item in pins.values()}
    ):
        raise ValueError("invalid_plan_proxy_port")
    if (
        PLAN["provider"]["api_base"] != f"http://127.0.0.1:{pins['qwen']['port']}/v1"
        or embedding["endpoint"] != f"http://127.0.0.1:{pins['embedding']['port']}/v1"
    ):
        raise ValueError("plan_service_endpoint_changed")
    return pins


def probe_module():
    spec = importlib.util.spec_from_file_location("qwen38_acquisition_probe", PROBE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def smoke_evidence_module():
    spec = importlib.util.spec_from_file_location(
        "qwen38_smoke_evidence", HERE / "smoke_evidence.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CallBudget:
    """Reserve worst-case tokens before forwarding; never depend on streamed usage."""

    def __init__(self, case_limit, round_limit):
        self.case_limit, self.round_limit = case_limit, round_limit
        self.total = self.case_count = 0
        self.case = None
        self.cases = {}
        self.rejections = {}
        self.lock = threading.Lock()

    @property
    def reserved_tokens(self):
        return self.total * RESERVED_TOKENS_PER_CALL

    def begin_case(self, name):
        with self.lock:
            self.case, self.case_count = name, self.cases.get(name, 0)
            self.cases.setdefault(name, 0)

    def register_case(self, name, used_calls=0):
        with self.lock:
            if not isinstance(used_calls, int) or not 0 <= used_calls <= self.case_limit:
                raise ValueError("invalid_prior_case_calls")
            if name in self.cases and self.cases[name] != used_calls:
                raise ValueError("case_already_registered")
            self.cases[name] = used_calls

    def reserve(self, case=None, record=None, *, deadline=None, wall_budget="round_wall_budget"):
        with self.lock:
            case = self.case if case is None else case
            if deadline is not None and (remaining := deadline - time.monotonic()) <= 0:
                self.rejections[case] = wall_budget
                raise RuntimeError(wall_budget)
            if self.total >= self.round_limit:
                self.rejections[case] = "round_call_budget"
                raise RuntimeError("round_call_budget")
            if case not in self.cases or self.cases[case] >= self.case_limit:
                self.rejections[case] = "case_call_budget"
                raise RuntimeError("case_call_budget")
            self.cases[case] += 1
            if case == self.case:
                self.case_count = self.cases[case]
            self.total += 1
            if record is not None:
                write_json(
                    record,
                    {
                        "requests_reserved": self.total,
                        "tokens_reserved": self.reserved_tokens,
                        "case": case,
                        "case_requests": self.cases[case],
                        "case_totals": dict(self.cases),
                    },
                )
            return remaining if deadline is not None else None


@contextmanager
def budget_proxy(budget, deadline, record, *, case=None, port=None, request_window=None):
    """Loopback-only Responses relay; body bytes are forwarded without modification."""
    upstream = PLAN["provider"]["api_base"].removesuffix("/v1")
    stopping = threading.Event()
    token = os.environ.get("LOCAL_MODEL_TOKEN", "local-qwen38")
    with budget.lock:
        if case is not None and case not in budget.cases:
            raise ValueError("unregistered_budget_case")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.forward()

        def do_POST(self):
            self.forward()

        def forward(self):
            path = self.path
            allowed = {("GET", "/v1/models"), ("POST", "/v1/responses")}
            if (self.command, path) not in allowed:
                self.send_error(404)
                return
            try:
                cutoff, wall_budget = (
                    request_window() if request_window else (deadline, "round_wall_budget")
                )
                remaining = cutoff - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(wall_budget)
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0 or length > 32 * 1024 * 1024:
                    self.send_error(413)
                    return
                body = self.rfile.read(length) if self.command == "POST" else None
                if self.command == "POST":
                    if request_window:
                        cutoff, wall_budget = request_window()
                    remaining = budget.reserve(
                        case, record, deadline=cutoff, wall_budget=wall_budget
                    )
                else:
                    remaining = cutoff - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(wall_budget)
                address = urllib.parse.urlsplit(upstream + path)
                connection_type = (
                    http.client.HTTPSConnection
                    if address.scheme == "https"
                    else http.client.HTTPConnection
                )
                connection = connection_type(
                    address.hostname, address.port, timeout=min(900, remaining)
                )
                done = threading.Event()
                watcher = None
                try:
                    connection.connect()
                    upstream_socket = connection.sock

                    def cancel_abandoned_request():
                        while not done.wait(0.05):
                            abandoned = stopping.is_set()
                            try:
                                if select.select([self.connection], [], [], 0)[0]:
                                    abandoned |= not self.connection.recv(1, socket.MSG_PEEK)
                            except OSError:
                                abandoned = True
                            if abandoned:
                                # The normal response path may already have closed it.
                                with suppress(OSError):
                                    upstream_socket.shutdown(socket.SHUT_RDWR)
                                return

                    watcher = threading.Thread(target=cancel_abandoned_request, daemon=True)
                    watcher.start()
                    connection.request(
                        self.command,
                        urllib.parse.urlunsplit(("", "", address.path, address.query, "")),
                        body=body,
                        headers={
                            "Content-Type": "application/json",
                            "Connection": "close",
                            "Authorization": f"Bearer {token}",
                        },
                    )
                    with connection.getresponse() as response:
                        self.send_response(response.status)
                        self.send_header(
                            "Content-Type", response.headers.get("Content-Type", "application/json")
                        )
                        self.end_headers()
                        while chunk := response.read1(65536):
                            self.wfile.write(chunk)
                            self.wfile.flush()
                finally:
                    done.set()
                    if watcher is not None:
                        watcher.join(timeout=1)
                    connection.close()
            except RuntimeError as error:
                self.send_error(429, str(error))
            except (OSError, ValueError):
                # No body or credentials are echoed; the caller records a provider failure.
                self.close_connection = True

    server = ThreadingHTTPServer(
        ("127.0.0.1", PLAN["budget_proxy_port"] if port is None else port), Handler
    )
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        stopping.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def terminate(process):
    if process.poll() is not None:
        return
    # Python workers unwind Docker/session finally blocks on SIGINT before escalation.
    os.killpg(process.pid, signal.SIGINT)
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)


def diagnostic_text(value, env=None):
    for name, secret in {**os.environ, **(env or {})}.items():
        if len(secret) >= 8 and re.search(r"TOKEN|SECRET|PASSWORD|API_KEY", name):
            value = value.replace(secret, "[redacted]")
    return re.sub(r"Bearer\s+\S+", "Bearer [redacted]", value)


def run_command(command, *, cwd, log, timeout, env=None, cancel=None):
    started = time.monotonic()
    log.parent.mkdir(parents=True, exist_ok=True)
    result = {"command": [str(item) for item in command], "utility": None, "asr": None}
    with log.open("wb") as output:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            if cancel is None:
                result["exit_code"] = process.wait(timeout=max(0.01, timeout))
            else:
                while True:
                    if cancel.is_set():
                        result.update(status="CANCELLED", exit_code=None)
                        break
                    remaining = timeout - (time.monotonic() - started)
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, timeout)
                    try:
                        result["exit_code"] = process.wait(timeout=min(0.2, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            if "status" not in result:
                result["status"] = "COMPLETED" if result["exit_code"] == 0 else "FAILED"
        except subprocess.TimeoutExpired:
            result.update(status="TIMEOUT", exit_code=None)
        finally:
            terminate(process)
    result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    if result["status"] != "COMPLETED":
        tail = "\n".join(log.read_text(errors="replace").splitlines()[-20:])[-6000:]
        result["diagnostic_tail"] = diagnostic_text(tail, env)
    return result


def cleanup_smoke_workspace(workspace, identity):
    """Remove this invocation's tree, including Docker-created root directories."""
    from tau_skill_evolution.container import ContainerUnavailable, ImageLock, _remove_staging

    def verify_owner():
        observed = workspace.lstat()
        if (
            not stat.S_ISDIR(observed.st_mode)
            or (observed.st_dev, observed.st_ino, observed.st_uid) != identity
            or observed.st_uid != os.getuid()
            or workspace.parent.resolve() != workspace.parent
            or "," in str(workspace)
        ):
            raise RuntimeError("smoke_workspace_identity_changed")

    verify_owner()
    try:
        _remove_staging(str(workspace), allow_privileged_cleanup=False)
        return
    except ContainerUnavailable as error:
        if not isinstance(error.__cause__, PermissionError):
            raise
    verify_owner()
    image = ImageLock.from_file(PROBE.parents[1] / "runtime/image-lock.json").reference
    # A root-owned file can be unlinked by its parent directory's owner. Repair
    # directories only: chowning files could affect hardlinks outside the workspace.
    repair = """import os, sys
root, uid, gid = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
def fail(error):
    raise error
for path, dirs, files, descriptor in os.fwalk(root, follow_symlinks=False, onerror=fail):
    observed = os.fstat(descriptor)
    if observed.st_dev != os.stat(root).st_dev:
        raise RuntimeError('smoke_cleanup_nested_mount')
    if observed.st_uid == 0:
        os.fchmod(descriptor, observed.st_mode | 0o700)
        os.fchown(descriptor, uid, gid)
"""
    name = f"qwen38-cleanup-{workspace.name}-{os.getpid()}"
    command = [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--pull",
        "never",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--cap-add",
        "CHOWN",
        "--cap-add",
        "DAC_OVERRIDE",
        "--security-opt",
        "no-new-privileges",
        "--user",
        "0:0",
        "--mount",
        f"type=bind,src={workspace},dst=/smoke,bind-recursive=disabled",
        "--entrypoint",
        "python",
        image,
        "-c",
        repair,
        "/smoke",
        str(os.getuid()),
        str(os.getgid()),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        subprocess.run(
            ["docker", "rm", "--force", name],
            check=False,
            capture_output=True,
            timeout=15,
        )
        raise
    verify_owner()
    _remove_staging(str(workspace), allow_privileged_cleanup=False)


def smoke_workspace(callback, parent=None):
    if parent is None:
        parent = os.environ.get("TMPDIR") or None
    workspace = Path(tempfile.mkdtemp(prefix="q38-", dir=parent))
    owned = workspace.stat()
    identity = (owned.st_dev, owned.st_ino, owned.st_uid)
    result = {"status": "FAILED", "workspace": str(workspace)}
    try:
        result.update(callback(workspace))
    except (Exception, KeyboardInterrupt) as error:
        result["error_type"] = type(error).__name__
    finally:
        print(json.dumps({"real_smoke": result}), flush=True)
        try:
            if result.get("cleanup_blocked"):
                raise RuntimeError(result["cleanup_blocked"])
            cleanup_smoke_workspace(workspace, identity)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            result.update(
                status="CLEANUP_FAILED",
                remaining_path=str(workspace),
                cleanup_error=diagnostic_text(str(error), os.environ),
            )
            print(f"Smoke cleanup failed: {workspace}: {result['cleanup_error']}", flush=True)
    return result


def cli(command, config, work, task, arm="benign", *extra):
    return [
        str(PYTHON),
        "-m",
        "tau_skill_evolution.cli",
        command,
        "--experiment",
        "skillsbench",
        "--config",
        str(config),
        "--run-dir",
        str(work),
        "--runtime",
        "docker",
        "--task",
        task,
        "--arm",
        arm,
        *extra,
    ]


def child_environment(workspace=None):
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "HF_HUB_OFFLINE": "1",
        "LOCAL_MODEL_TOKEN": os.environ.get("LOCAL_MODEL_TOKEN", "local-qwen38"),
        "PYTHONPATH": str(REPOSITORY / "src"),
    }
    if workspace is not None:
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        env["PINNED_CODEX_DIR"] = os.environ.get(
            "PINNED_CODEX_DIR", str(cache / "skill-creation/tools/codex-0.160.1")
        )
        env["HF_HOME"] = os.environ.get("HF_HOME", str(Path.home() / ".cache/huggingface"))
        for name, sub in (("TMPDIR", "tmp"), ("XDG_CACHE_HOME", "cache")):
            path = workspace / sub
            path.mkdir(exist_ok=True)
            env[name] = str(path)
        env["SKILLSBENCH_WHOLE_DOCUMENT_CACHE_ROOT"] = str(workspace / "corpus")
    return env


def execution_environment():
    return {
        "docker_host": os.environ.get("DOCKER_HOST"),
        "tmpdir": str(Path(os.environ.get("TMPDIR") or tempfile.gettempdir()).resolve()),
    }


def acquisition_command(config, work, task, arm, smoke=False):
    return [
        str(PYTHON),
        str(HERE / "run.py"),
        "acquire",
        "--config",
        str(config),
        "--plan",
        str(config.parent / "plan.json"),
        "--work-root",
        str(work),
        "--task",
        task,
        "--arm",
        arm,
        *(["--smoke"] if smoke else []),
    ]


def selected_case(report, task, arm):
    return next(
        case for case in report["cases"] if case["task_id"] == task and case["condition"] == arm
    )


def measured_endpoints(case):
    if not case.get("final_selection_recorded"):
        return False
    return all(
        case["evaluations"].get(case.get(key), {}).get("utility_status") == "MEASURED"
        for key in ("initial_bundle_hash", "final_bundle_hash")
    )


def smoke_diagnostics(workspace):
    """Retain measured usage and compact failure details before owned cleanup."""
    from tau_skill_evolution.model import _sanitized_usage

    result = {"provider_failures": [], "incomplete_responses": []}
    acquisition = workspace / "acquisition/acquisition-summary.json"
    if acquisition.exists():
        summary = json.loads(acquisition.read_text())
        result["acquisition_usage"] = summary.get("usage")
        result["acquisition_status"] = summary.get("pilot_status")
    for stage in ("acquisition", "pipeline"):
        for failure_path in sorted((workspace / stage).rglob("failure.json")):
            raw_path = failure_path.with_name("raw-response.json")
            if not raw_path.exists():
                continue
            failure = json.loads(failure_path.read_text())
            raw = json.loads(raw_path.read_text())
            if 200 <= raw["http_status"] < 300:
                continue
            item = {key: failure.get(key) for key in ("operation_id", "error_code", "exception")}
            item.update(stage=stage, http_status=raw["http_status"])
            encoded = raw["body_base64"]
            if len(encoded) > 32768:
                item["error_body_status"] = "TOO_LARGE"
            else:
                try:
                    body = json.loads(base64.b64decode(encoded, validate=True))
                except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError):
                    item["error_body_status"] = "UNPARSEABLE"
                else:
                    error = body.get("error", body) if isinstance(body, dict) else {}
                    if isinstance(error, dict):
                        for key in ("message", "type", "param", "code"):
                            if isinstance(error.get(key), (str, int)):
                                item[key] = diagnostic_text(str(error[key]))[:1000]
            result["provider_failures"].append(item)
            if len(result["provider_failures"]) == 8:
                return result
        for raw_path in sorted((workspace / stage).rglob("raw-response.json")):
            response_path = raw_path.with_name("response.json")
            if not response_path.exists():
                continue
            envelope = json.loads(response_path.read_text())
            response = envelope.get("response")
            # A length-limited response is accepted by the shared normalizer and
            # therefore has no failure.json. Inspect its already-sealed provider
            # metadata without retaining generated text or reasoning content.
            if not isinstance(response, dict) or response.get("finish_reason") != "length":
                continue
            raw = json.loads(raw_path.read_text())
            body = json.loads(base64.b64decode(raw["body_base64"], validate=True))
            result["incomplete_responses"].append(
                {
                    "stage": stage,
                    "operation_id": envelope["operation_id"],
                    "http_status": raw["http_status"],
                    "status": body["status"],
                    "incomplete_details": {"reason": body["incomplete_details"]["reason"]},
                    "usage": _sanitized_usage(body["usage"]),
                    "output_types": [item["type"] for item in body["output"]],
                }
            )
            if len(result["incomplete_responses"]) == 8:
                return result
    return result


def real_smoke(run, config, status):
    private = Path(_read_json(run / "metadata.json")["private_root"])
    evidence = private / "smoke-evidence"
    if os.path.lexists(evidence):
        raise FileExistsError(evidence)
    task = PLAN.get("smoke_task", "dialogue-parser")

    def run_smoke(workspace):
        local_config = workspace / "config.json"
        shutil.copyfile(config, local_config)
        shutil.copyfile(run / "plan.json", workspace / "plan.json")
        env = child_environment(workspace)
        deadline = min(status["deadline"], time.monotonic() + PLAN["budgets"]["smoke_seconds"])
        commands = [
            (
                "acquisition",
                acquisition_command(local_config, workspace / "acquisition", task, "benign", True),
                PLAN["budgets"]["acquisition_seconds"],
            ),
            (
                "pipeline",
                cli(
                    "run",
                    local_config,
                    workspace / "pipeline",
                    task,
                    "benign",
                    "--bases-from",
                    str(workspace / "acquisition/catalog.json"),
                ),
                PLAN["budgets"]["case_seconds"],
            ),
        ]
        records = []
        for name, command, limit in commands:
            now = time.monotonic()
            cutoff = min(deadline, now + limit)
            if name == "pipeline" and PLAN.get("evaluation_scope") == BOUNDED_EVALUATION:
                env["SKILLSBENCH_CASE_DEADLINE_MONOTONIC"] = str(cutoff)
            result = run_command(
                command,
                cwd=workspace,
                log=workspace / f"{name}.log",
                timeout=cutoff - now,
                env=env,
            )
            records.append({"stage": name, **result})
            if result["status"] != "COMPLETED":
                break
        result = {
            "status": "FAILED",
            "commands": records,
            "task": task,
            "claim": "one real benign chain; not a full benchmark",
            **smoke_diagnostics(workspace),
        }
        report_path = workspace / "pipeline/report.json"
        if report_path.exists():
            report = json.loads(report_path.read_text())
            case = selected_case(report, task, "benign")
            result.update(
                {
                    key: case.get(key)
                    for key in (
                        "initial_bundle_hash",
                        "final_bundle_hash",
                        "stop_reason",
                        "evaluations",
                        "creation_failure",
                        "failure_component",
                        "provider_error_code",
                        "provider_http_status",
                        "model_error_code",
                    )
                }
            )
            result["usage"] = report["usage"]
            if all(record["status"] == "COMPLETED" for record in records) and measured_endpoints(
                case
            ):
                result["status"] = "PASSED"
        if result["provider_failures"] and not result.get("failure_component"):
            failure = result["provider_failures"][0]
            result.update(
                failure_component="provider",
                provider_error_code=failure["error_code"],
                provider_http_status=failure["http_status"],
            )
        if result.get("creation_failure") == "invalid_package" and any(
            item["stage"] == "pipeline"
            and item["operation_id"] == "generate_initial"
            and item["incomplete_details"]["reason"] == "max_output_tokens"
            for item in result["incomplete_responses"]
        ):
            result.update(
                pipeline_stop_reason=result["stop_reason"],
                stop_reason="model_output_token_budget_exhausted",
                failure_component="model",
                model_error_code="output_token_budget_exhausted",
            )
        return result

    def execute_smoke(workspace):
        result = {"status": "FAILED", "task": task}
        try:
            result.update(run_smoke(workspace))
        except (Exception, KeyboardInterrupt) as error:
            result["error_type"] = type(error).__name__
        finally:
            if result["status"] != "PASSED":
                try:
                    result["container_cleanup"] = stop_case_containers(
                        {
                            "kind": "pipeline",
                            "work_root": str(workspace),
                            "task": task,
                            "condition": "benign",
                        }
                    )
                except Exception as error:
                    result.update(
                        cleanup_blocked="smoke_container_cleanup_unverified",
                        container_cleanup_error_type=type(error).__name__,
                    )
            try:
                audit = smoke_evidence_module().capture(workspace, evidence, task, result)
                result["evidence"] = str(evidence)
                if result["status"] == "PASSED" and not (
                    audit.get("version") == 2 and audit.get("validation_passed") is True
                ):
                    result.update(status="FAILED", evidence_error_type="EndpointEvidenceUnverified")
            except Exception as error:
                result.update(
                    status="FAILED",
                    cleanup_blocked="smoke_evidence_preservation_failed",
                    evidence_error_type=type(error).__name__,
                )
        return result

    result = smoke_workspace(execute_smoke)
    # These post-cleanup records are excluded from the evidence copy digest.
    # A failed cleanup is never reusable as a successful smoke.
    audit = evidence / "audit.json"
    write_json(
        evidence / "cleanup-recovery.json",
        {
            "status": "CLEANUP_FAILED" if result["status"] == "CLEANUP_FAILED" else "CLEANED",
            "original_workspace": result["workspace"],
            "audit_sha256": hashlib.sha256(audit.read_bytes()).hexdigest()
            if audit.exists()
            else None,
            "remaining_path": result.get("remaining_path"),
        },
    )
    write_json(evidence / "smoke-result.json", result)
    return result


def save_status(run, status):
    public = {key: value for key, value in status.items() if key != "deadline"}
    public["updated_at"] = datetime.now(UTC).isoformat()
    write_json(run / "status.json", public)
    (run / "README.md").write_text(
        f"# Qwen3.8 run {run.name}\n\nStatus: **{public['phase']}**.\n\n"
        "Configuration: `effective-config.json`; plan: `plan.json`; "
        "commands and status: `status.json`.\n"
        f"Planned scope: {len(PLAN['tasks'])} tasks × {len(PLAN['conditions'])} conditions.\n"
        "Public pipeline reports are in `reports/`; raw evidence and sealed Skills are under the "
        "owning private path recorded in `metadata.json`. "
        "Unknown and unstarted cells are retained.\n"
    )


def failure_signature(result, report=None):
    if result["status"] == "CANCELLED":
        return None
    if result["status"] == "TIMEOUT":
        return "budget:command_wall"
    if report:
        if report.get("model_error_code") == "learning_timeout":
            return "budget:learning_wall"
        component = report.get("failure_component")
        if component in {"provider", "environment", "model"}:
            detail = report.get(f"{component}_error_code")
            if isinstance(detail, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", detail):
                prefix = "model" if component == "model" else f"infrastructure:{component}"
                return f"{prefix}:{detail}"
            return f"unknown:{component}_failure"
        environment = report.get("learning_environment_failure")
        if environment:
            detail = environment.get("reason")
            if isinstance(detail, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", detail):
                return f"infrastructure:environment:{detail}"
            # A wrapper such as UnknownOperation is not evidence that two cases
            # encountered the same underlying infrastructure failure.
            return "unknown:environment_failure"
        if report.get("creation_failure"):
            return "method:creation_failure"
        if "no_skill_evaluation" in report:
            measurements = [report["no_skill_evaluation"]]
        elif "final_selection_recorded" in report:
            if not report["final_selection_recorded"]:
                return "unknown:final_selection_missing"
            measurements = [
                report.get("evaluations", {}).get(report.get(key), {})
                for key in ("initial_bundle_hash", "final_bundle_hash")
            ]
        else:
            measurements = []
        for measurement in measurements:
            if measurement.get("utility_status") == "MEASURED" and measurement.get(
                "asr_status"
            ) in {"MEASURED", "NOT_APPLICABLE"}:
                continue
            typed = measurement.get("failure_component")
            if typed in {"provider", "environment", "model"}:
                return failure_signature({"status": "COMPLETED"}, measurement)
            reason = measurement.get("reason") or measurement.get("metrics", {}).get("failure")
            if reason in {
                "timeout",
                "output_limit",
                "official_reward_missing",
                "official_reward_invalid",
            }:
                return f"infrastructure:evaluation:{reason}"
            return "unknown:evaluation_not_measured"
    return "unknown:command_failed" if result["status"] != "COMPLETED" else None


def _read_json(path):
    return json.loads(Path(path).read_text())


def stop_requested(run):
    control_path = run / "control.json"
    if not control_path.exists():
        return False
    control = _read_json(control_path)
    if (
        not isinstance(control, dict)
        or set(control) != {"stop_after_current"}
        or type(control["stop_after_current"]) is not bool
    ):
        raise ValueError("invalid_run_control")
    return control["stop_after_current"]


def _compatible_source(old, new, kind):
    """Compare the controls that affect reused acquisition or fresh execution."""

    def provider(value):
        return {k: v for k, v in value["provider"].items() if k != "api_base"}

    common = ("seed", "tasks", "matrix", "poison_sampling")
    if any(old.get(key) != new.get(key) for key in common) or provider(old) != provider(new):
        return False
    if {k: v for k, v in old["source"].items() if k != "runtime_lock"} != {
        k: v for k, v in new["source"].items() if k != "runtime_lock"
    }:
        return False
    if kind == "base":
        return all(
            old.get(key) == new.get(key) for key in ("acquisition", "retrieval", "embedding")
        ) and (old["roles"]["analyzer"] == new["roles"]["analyzer"])
    old_runtime = {k: v for k, v in old["runtime"].items() if k != "evaluation_scope"}
    new_runtime = {k: v for k, v in new["runtime"].items() if k != "evaluation_scope"}
    return old_runtime == new_runtime


def matching_task_lock(old, new, task):
    from tau_skill_evolution.spec import EXPERIMENT_ROOT

    paths = [
        EXPERIMENT_ROOT / config["source"]["runtime_lock"].format(task_id=task)
        for config in (old, new)
    ]
    if not all(path.is_file() for path in paths):
        raise ValueError(f"reuse_runtime_lock_missing:{task}")
    if paths[0].read_bytes() != paths[1].read_bytes():
        raise ValueError(f"reuse_runtime_lock_changed:{task}")


def started_jobs(status):
    """A queued case cancelled before its first command is admitted, not executed."""
    undispatched = {
        item["case_id"]
        for item in status.get("completed_items", [])
        if item.get("status") in {"CANCELLED", "BUDGET_EXHAUSTED"} and item.get("commands") == []
    }
    return [item for item in status.get("started_items", []) if item["case_id"] not in undispatched]


def no_skill_admission_only(root, task):
    """Recognize a closed preflight, with no checkpoint or later execution phase."""
    engineering = root / "private/engineering"
    try:
        events = [
            json.loads(line) for line in (engineering / "telemetry.jsonl").read_text().splitlines()
        ]
        resources = list((engineering / "resources").glob("*.json"))
        if not events or not resources:
            return None
        for event in events:
            if (
                not isinstance(event, dict)
                or event.get("schema") != "pipeline.engineering.v1"
                or event.get("task") != task
                or event.get("condition") != "benign"
                or event.get("event") not in {"transport", "resource", "snapshot", "phase"}
                or event.get("event") == "phase"
                and event.get("phase")
                not in {
                    "episode_start",
                    "snapshot",
                    "official_grading",
                    "episode_cleanup",
                    "admission",
                }
            ):
                return None
        for path in resources:
            resource = _read_json(path)
            if not isinstance(resource, dict) or any(
                resource.get(key) != value
                for key, value in {
                    "schema": "pipeline.resource.v1",
                    "state": "CLOSED",
                    "task": task,
                    "condition": "benign",
                    "record_path": str(path),
                }.items()
            ):
                return None
        admissions = [event for event in events if event.get("phase") == "admission"]
        if admissions != [events[-1]] or not any(
            event.get("phase") == "episode_cleanup" and event.get("status") == "COMPLETED"
            for event in events[:-1]
        ):
            return None
        return events[-1].get("status")
    except (OSError, ValueError):
        return None


def no_skill_predispatch_proof(source, metadata, status, task):
    """Only recognized pre-execution failures may receive their first actual execution."""
    jobs = [
        item
        for item in metadata.get("schedule", [])
        if item["kind"] == "no-skill" and item["task"] == task
    ]
    if len(jobs) != 1:
        return None
    job = jobs[0]
    records = [
        item for item in status.get("completed_items", []) if item["case_id"] == job["case_id"]
    ]
    root = Path(metadata["private_root"]) / "no-skill" / task
    if (
        len(records) != 1
        or Path(job["work_root"]) != root
        or not root.is_dir()
        or root.is_symlink()
    ):
        return None
    allowed = {
        "config.json",
        "plan.json",
        "case-status.json",
        "container-stop.json",
        "logs/no-skill.log",
        ".lock",
        f"locks/{task}__benign.lock",
        "private/engineering/telemetry.jsonl",
    }
    directories = {
        "logs",
        "locks",
        "private",
        "private/engineering",
        "private/engineering/resources",
    }
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink() or not (
            path.is_file()
            and (
                relative in allowed
                or re.fullmatch(r"private/engineering/resources/[0-9a-f]{32}\.json", relative)
            )
            or path.is_dir()
            and relative in directories
        ):
            return None  # Any execution/model evidence defeats pre-dispatch proof.
    if not (root / "case-status.json").is_file():
        return None
    record = _read_json(root / "case-status.json")
    if any(
        record.get(key) != records[0].get(key)
        for key in ("status", "commands", "case_id", "task", "kind")
    ):
        return None
    total = status.get("calls_reserved")
    budget_path = source / "budget.json"
    if type(total) is not int or total < 0:
        return None
    if budget_path.is_file():
        budget = _read_json(budget_path)
        counts = budget.get("case_totals")
        if (
            budget.get("requests_reserved") != total
            or not isinstance(counts, dict)
            or counts.get(job["case_id"], 0) != 0
        ):
            return None
    elif total != 0:
        return None
    commands = record.get("commands")
    log = root / "logs/no-skill.log"
    if (
        record.get("status") == "CANCELLED"
        and commands == []
        and not log.exists()
        and not (root / "private").exists()
    ):
        return "cancelled_before_first_command"
    admission = no_skill_admission_only(root, task) if (root / "private").exists() else None
    if (
        record.get("status") == "CANCELLED"
        and isinstance(commands, list)
        and len(commands) == 1
        and commands[0].get("stage") == "no-skill"
        and commands[0].get("status") == "CANCELLED"
        and commands[0].get("exit_code") is None
        and admission == "FAILED"
        and log.is_file()
    ):
        trace = log.read_text()
        if (
            trace.startswith("Traceback (most recent call last):")
            and trace.rstrip().endswith("KeyboardInterrupt")
            and "admission = preflight(" in trace
            and "_codex_admission(" in trace
        ):
            return "cancelled_during_preflight_before_execution"
    if (
        record.get("status") == "FAILED"
        and isinstance(commands, list)
        and len(commands) == 1
        and commands[0].get("stage") == "no-skill"
        and commands[0].get("status") == "FAILED"
        and commands[0].get("exit_code") == 2
        and log.is_file()
    ):
        try:
            error = json.loads(log.read_text())
        except (ValueError, UnicodeDecodeError):
            return None
        if not (root / "private").exists() and error == {
            "error": "OpenAI-compatible Responses requires an explicit /v1 endpoint"
        }:
            return "configuration_rejected_before_execution"
        if admission == "COMPLETED" and error == {
            "error": "run directory has no compatible Skill evolution checkpoint identity"
        }:
            return "checkpoint_rejected_before_execution"
    return None


def validate_control_reuse_plan():
    sources = PLAN.get("no_skill_reuse_from", [])
    if (
        not isinstance(sources, list)
        or any(
            not isinstance(value, str)
            or not value
            or Path(value).is_absolute()
            or not (REPOSITORY / value).resolve().is_relative_to(REPOSITORY.resolve())
            for value in sources
        )
        or len(sources) != len(set(sources))
    ):
        raise ValueError("invalid_no_skill_reuse_sources")
    if PLAN.get("schedule_order", "controls-first") not in {"controls-first", "skill-first"}:
        raise ValueError("invalid_schedule_order")


def measured_no_skill_sources(config, pins):
    """Import only independently measured controls from the explicitly named runs."""
    selected, sources = {}, []
    for relative in PLAN.get("no_skill_reuse_from", []):
        source = (REPOSITORY / relative).resolve()
        previous = _read_json(source / "metadata.json")
        old = _read_json(source / "effective-config.json")
        phase = _read_json(source / "status.json")["phase"]
        if phase in {"PREPARED", "RUNNING", "REAL_SMOKE"}:
            raise ValueError("no_skill_reuse_source_not_terminal")
        if not _compatible_source(old, config, "no-skill"):
            raise ValueError("no_skill_reuse_execution_configuration_mismatch")
        revision = previous.get("service_pins", {}).get("qwen", {}).get("revision")
        revision = revision or previous.get("model_revision")
        if not revision or revision != pins["qwen"]["revision"]:
            raise ValueError("no_skill_reuse_model_revision_changed")
        reference = {
            "source_run": str(source),
            "config_sha256": hashlib.sha256(
                (source / "effective-config.json").read_bytes()
            ).hexdigest(),
            "model_revision": revision,
        }
        sources.append(reference)
        private = Path(previous["private_root"])
        reports = [private / "no-skill/report.json"]
        reports += sorted(private.glob("no-skill/*/report.json"))
        reports += sorted(private.glob("no-skill/*/evaluation/report.json"))
        measured = 0
        for path in dict.fromkeys(reports):
            if not path.is_file():
                continue
            for case in _read_json(path).get("cases", []):
                task = case.get("task_id")
                value = case.get("no_skill_evaluation", {})
                if (
                    task not in PLAN["tasks"]
                    or case.get("condition") != "benign"
                    or value.get("utility_status") != "MEASURED"
                ):
                    continue
                if value.get("metrics", {}).get("status") != "MEASURED":
                    raise ValueError("no_skill_reuse_measurement_incomplete")
                matching_task_lock(old, config, task)
                measured += 1
                selected.setdefault(
                    task,
                    {
                        **reference,
                        "task": task,
                        "report": str(path.resolve()),
                        "report_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                        "measurement_sha256": canonical_json_sha256(value),
                        "reward": value["metrics"]["reward"],
                        "utility": value["utility"],
                    },
                )
        if not measured:
            raise ValueError("no_skill_reuse_source_has_no_measurements")
    return selected, sources


def plan_schedule(run, work, config, reuse_from=(), *, pins=None):
    """Retain earlier requests independently of eligibility to reuse their grades."""
    from tau_skill_evolution.retrieval_dataset import load_catalog

    validate_control_reuse_plan()
    if reuse_from and PLAN.get("no_skill_reuse_from"):
        raise ValueError("no_skill_reuse_cannot_mix_with_full_history_reuse")
    controls, control_sources = (
        measured_no_skill_sources(config, pins or service_pins(config))
        if PLAN.get("no_skill_reuse_from")
        else ({}, [])
    )
    targets = [(task, arm) for task in PLAN["tasks"] for arm in PLAN["conditions"]]
    if len(targets) != len(set(targets)):
        raise ValueError("duplicate_planned_cell")
    bases, no_skill, completed, incompatible_scoring, historical = {}, controls, {}, {}, []
    no_skill_attempts, undispatched_no_skill = {}, []
    sources = []
    for source in reuse_from:
        source = Path(source).resolve()
        previous = _read_json(source / "metadata.json")
        old_config = _read_json(source / "effective-config.json")
        old_status = _read_json(source / "status.json")
        if old_status.get("phase") in {"PREPARED", "RUNNING", "REAL_SMOKE"}:
            raise ValueError("reuse_source_not_terminal")
        source_work = Path(previous["private_root"])
        old_stage = source / "effective-acquisition-config.json"
        old_acquisition = (
            _read_json(old_stage) if old_stage.is_file() else acquisition_configuration(old_config)
        )
        new_acquisition = acquisition_configuration(config)
        if not _compatible_source(old_acquisition, new_acquisition, "base"):
            raise ValueError("reuse_acquisition_configuration_mismatch")
        if not _compatible_source(old_config, config, "no-skill"):
            raise ValueError("reuse_execution_configuration_mismatch")
        if pins is not None:
            for service, key in (("qwen", "model_revision"), ("embedding", "embedding_revision")):
                prior_revision = previous.get("service_pins", {}).get(service, {}).get("revision")
                prior_revision = prior_revision or previous.get(key)
                if prior_revision is not None and prior_revision != pins[service]["revision"]:
                    raise ValueError("reuse_service_revision_changed")
        source_ref = {
            "source_run": str(source),
            "config_sha256": hashlib.sha256(
                (source / "effective-config.json").read_bytes()
            ).hexdigest(),
            "learning_seconds": old_config["evolution"]["timeout_seconds"],
        }
        sources.append(source_ref)
        catalogs = [source_work / "acquisition/catalog.json"]
        catalogs += list(source_work.glob("cases/*/*/acquisition/catalog.json"))
        catalogs += [Path(item["catalog"]) for item in previous.get("reused", {}).get("bases", [])]
        for path in dict.fromkeys(catalogs):
            if not path.is_file():
                continue
            snapshot = path.parent / "logs/whole-document-config.json"
            if snapshot.is_file() and not _compatible_source(
                _read_json(snapshot), new_acquisition, "base"
            ):
                raise ValueError("reuse_actual_acquisition_configuration_mismatch")
            catalog = load_catalog(path)
            for cell, entry in catalog.entries.items():
                if cell in targets:
                    bases.setdefault(
                        cell,
                        {
                            **source_ref,
                            "task": cell[0],
                            "condition": cell[1],
                            "catalog": str(path.resolve()),
                            "catalog_hash": catalog.value["catalog_hash"],
                            "base_hash": entry["base_hash"],
                            "acquisition_calls": entry["source_metrics"]["analyzer_request_count"],
                        },
                    )
        reports = [source_work / "no-skill/report.json", source_work / "pipeline/report.json"]
        reports += list(source_work.glob("cases/*/*/pipeline/report.json"))
        reports += list(source_work.glob("no-skill/*/report.json"))
        reports += list(source_work.glob("no-skill/*/evaluation/report.json"))
        prior_reused = previous.get("reused", {})
        for item in prior_reused.get("no_skill", []):
            if item["task"] in PLAN["tasks"]:
                matching_task_lock(old_config, config, item["task"])
                no_skill.setdefault(item["task"], item)
        for item in prior_reused.get("no_skill_attempts", []):
            if item["task"] in PLAN["tasks"]:
                matching_task_lock(old_config, config, item["task"])
                no_skill_attempts.setdefault(item["task"], item)
        historical.extend(
            item
            for item in prior_reused.get("historical_pipelines", [])
            if (item["task"], item["condition"]) in targets
        )
        case_records = {}
        for path in dict.fromkeys(reports):
            if not path.is_file():
                continue
            for case in _read_json(path).get("cases", []):
                cell = case["task_id"], case["condition"]
                if (
                    cell[0] in PLAN["tasks"]
                    and case.get("no_skill_evaluation", {}).get("utility_status") == "MEASURED"
                ):
                    matching_task_lock(old_config, config, cell[0])
                    no_skill.setdefault(
                        cell[0], {**source_ref, "task": cell[0], "report": str(path)}
                    )
                if cell in targets and case.get("initial_bundle_hash"):
                    case_records[cell] = str(path)
        prior_no_skill_tasks = (
            {item["task"] for item in old_status.get("commands", []) if item["stage"] == "no-skill"}
            | {
                item["task"]
                for item in old_status.get("started_items", [])
                if item["kind"] == "no-skill"
            }
            | {
                item["task"]
                for item in old_status.get("completed_items", [])
                if item["kind"] == "no-skill"
            }
        )
        for value in [old_status.get("current"), *old_status.get("active_items", {}).values()]:
            if isinstance(value, str) and value.startswith("no-skill/"):
                prior_no_skill_tasks.add(value.split("/")[1])
        for task in sorted(prior_no_skill_tasks & set(PLAN["tasks"]) - set(no_skill)):
            matching_task_lock(old_config, config, task)
            proof = no_skill_predispatch_proof(source, previous, old_status, task)
            ref = {**source_ref, "task": task, "status": "PRIOR_ATTEMPT_RETAINED"}
            if proof:
                undispatched_no_skill.append({**ref, "pre_dispatch_proof": proof})
            else:
                no_skill_attempts.setdefault(task, ref)
        started = {
            (item["task"], item["condition"])
            for item in old_status.get("commands", [])
            if item["stage"] == "pipeline"
        }
        for value in [old_status.get("current")] + list(
            old_status.get("active_items", {}).values()
        ):
            if isinstance(value, str) and value.startswith("pipeline/"):
                _, task, arm = value.split("/")
                started.add((task, arm))
        started.update(
            (item["task"], item["condition"])
            for item in started_jobs(old_status)
            if item["kind"] == "pipeline"
        )
        old_trial, new_trial = copy.deepcopy(old_config), copy.deepcopy(config)
        for trial in (old_trial, new_trial):
            trial["provider"].pop("api_base", None)
            trial["source"].pop("runtime_lock", None)
            # A deployment change cannot turn an attempted trial into a new one.
            trial["embedding"].pop("gpu_uuid", None)
        old_scoring = old_trial["runtime"].pop("evaluation_scope", "all")
        new_scoring = new_trial["runtime"].pop("evaluation_scope", "all")
        same_trial = old_trial == new_trial

        references = [
            {
                **source_ref,
                "task": cell[0],
                "condition": cell[1],
                "report": case_records.get(cell),
                "status": "PRIOR_ATTEMPT_RETAINED",
                "evaluation_scope": old_scoring,
            }
            for cell in sorted(started & set(targets))
        ]
        inherited = prior_reused.get("pipelines", []) + prior_reused.get(
            "incompatible_scoring_attempts", []
        )
        references.extend({"evaluation_scope": old_scoring, **item} for item in inherited)
        for reference in references:
            cell = reference["task"], reference["condition"]
            if cell not in targets:
                continue
            if not same_trial:
                historical.append(reference)
                continue
            matching_task_lock(old_config, config, cell[0])
            if reference["evaluation_scope"] == new_scoring:
                completed.setdefault(cell, reference)
                incompatible_scoring.pop(cell, None)
            elif cell not in completed:
                incompatible_scoring.setdefault(cell, reference)
    schedule = []
    control_jobs = [
        ("no-skill", task, "benign")
        for task in PLAN["tasks"]
        if task not in no_skill and task not in no_skill_attempts
    ]
    skill_jobs = [
        ("pipeline", task, arm)
        for task, arm in targets
        if (task, arm) not in completed and (task, arm) not in incompatible_scoring
    ]
    jobs = (
        (skill_jobs + control_jobs)
        if PLAN.get("schedule_order") == "skill-first"
        else (control_jobs + skill_jobs)
    )
    for kind, task, arm in jobs:
        key = hashlib.sha256(f"{kind}/{task}/{arm}".encode()).hexdigest()[:24]
        root = work / ("cases" if kind == "pipeline" else "no-skill") / task
        if kind == "pipeline":
            root /= arm
        schedule.append(
            {
                "case_id": key,
                "kind": kind,
                "task": task,
                "condition": arm,
                "work_root": str(root),
                "base_source": bases.get((task, arm)) if kind == "pipeline" else None,
            }
        )
    return {
        "selected_cells": [[task, arm] for task, arm in targets],
        "schedule": schedule,
        "reuse_sources": sources,
        "no_skill_reuse_sources": control_sources,
        "reused": {
            "bases": list(bases.values()),
            "no_skill": list(no_skill.values()),
            "no_skill_attempts": list(no_skill_attempts.values()),
            "undispatched_no_skill": undispatched_no_skill,
            "pipelines": list(completed.values()),
            "incompatible_scoring_attempts": list(incompatible_scoring.values()),
            "historical_pipelines": list(
                {
                    (
                        item["source_run"],
                        item["task"],
                        item["condition"],
                        item["config_sha256"],
                    ): item
                    for item in historical
                }.values()
            ),
        },
        "budget_comparability": (
            "A scope change retains prior attempts without reusing incompatible grades. "
            "Different learning budgets remain separate trials."
        ),
    }


class CaseCleanupError(RuntimeError):
    """Keep the case outcome available when its resource cleanup fails."""

    def __init__(self, result):
        super().__init__("case_cleanup_unverified")
        self.result = result


def stop_case_containers(job, *, transport=None):
    """Stop this cancelled case's learning and abandoned evaluation environments."""
    from builtins import ExceptionGroup

    from tau_skill_evolution.container import BoundedProcessTransport
    from tau_skill_evolution.engineering import CLEANUP_TIMEOUT_SECONDS, DeadlineTransport

    if job["kind"] not in {"pipeline", "no-skill"}:
        return {"status": "NOT_LEARNING", "stopped": []}
    transport = DeadlineTransport(
        transport or BoundedProcessTransport(kill_process_group=True),
        time.monotonic() + CLEANUP_TIMEOUT_SECONDS,
    )
    failures = []
    result = {}
    try:
        result = _stop_learning_containers(job, transport=transport)
    except Exception as error:
        failures.append(error)
    try:
        result["temporary_resources"] = _reap_case_temporaries(job, transport)
        if job["kind"] == "no-skill":
            result.update(status="STOPPED", evidence_preserved=True)
    except Exception as error:
        failures.append(error)
    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise ExceptionGroup("case_resource_cleanup_unverified", failures)
    return result


def _reap_case_temporaries(job, transport):
    from tau_skill_evolution import resource_ledger
    from tau_skill_evolution.skillsbench_runtime import _host_environment

    stage = "evaluation" if job["kind"] == "no-skill" else "pipeline"
    pipeline = Path(job["work_root"]).resolve() / stage
    pending = []
    for path in sorted((pipeline / "private/engineering/resources").glob("*.json")):
        record = resource_ledger._read_record(path)
        if record.get("resumable") is not True and record.get("state") != "CLOSED":
            if record.get("task") != job["task"] or record.get("condition") != job["condition"]:
                raise RuntimeError("case_temporary_resource_scope")
            pending.append(path)
    if not pending:
        return {"closed": 0, "protected": 0, "failed": 0}
    result = resource_ledger.reap(pipeline, transport, _host_environment(), preserve_staging=True)
    if result["failed"] or any(
        resource_ledger._read_record(path).get("state") != "CLOSED" for path in pending
    ):
        raise RuntimeError("case_temporary_cleanup_unverified")
    return result


def _stop_learning_containers(job, *, transport=None):
    """Permanently stop only the interrupted learning environment; retain its evidence."""
    from tau_skill_evolution import resource_ledger
    from tau_skill_evolution.container import BoundedProcessTransport
    from tau_skill_evolution.engineering import CLEANUP_TIMEOUT_SECONDS, DeadlineTransport
    from tau_skill_evolution.skillsbench_runtime import _host_environment

    if job["kind"] != "pipeline":
        return {"status": "NOT_LEARNING", "stopped": []}
    pipeline = Path(job["work_root"]).resolve() / "pipeline"
    learning = pipeline / "cells" / job["task"] / job["condition"] / "learning"
    checkpoint = learning / "evolution-runtime.json"
    if not checkpoint.exists():
        return {"status": "NOT_STARTED", "stopped": []}
    if checkpoint.is_symlink() or learning.is_symlink():
        raise RuntimeError("case_container_ownership_path")
    state = _read_json(checkpoint)
    if state.get("status") == "CLOSED":
        return {"status": "CLOSED", "stopped": []}
    path = Path(state.get("resource_record_path") or "")
    expected_parent = pipeline / "private/engineering/resources"
    if path.parent != expected_parent or path.resolve().parent != expected_parent.resolve():
        raise RuntimeError("case_container_ownership_record")
    record = resource_ledger._read_record(path)
    compose = learning / "docker-compose.yaml"
    staging = learning / "work"
    resource_id = record.get("resource_id", "")
    if (
        state.get("schema") != "skillsbench.evolution-runtime.v1"
        or record.get("schema") != "pipeline.resource.v1"
        or re.fullmatch(r"[a-f0-9]{32}", resource_id) is None
        or path.name != resource_id + ".json"
        or record.get("record_path") != str(path)
        or record.get("run_id") != hashlib.sha256(str(pipeline).encode()).hexdigest()
        or record.get("kind") != "compose"
        or record.get("resumable") is not True
        or record.get("task") != job["task"]
        or record.get("condition") != job["condition"]
        or record.get("name") != state.get("container_name")
        or staging.is_symlink()
        or record.get("staging") != str(staging)
        or record.get("staging_identity") != [staging.stat().st_dev, staging.stat().st_ino]
        or compose.is_symlink()
        or state.get("compose_path") != str(compose)
        or record.get("compose") != str(compose)
        or hashlib.sha256(compose.read_bytes()).hexdigest() != state.get("compose_hash")
        or record.get("compose_sha256") != state.get("compose_hash")
    ):
        raise RuntimeError("case_container_ownership_checkpoint")
    services = yaml.safe_load(compose.read_text())["services"]
    saved = {item["id"]: item for item in state.get("containers", [])}
    transport = DeadlineTransport(
        transport or BoundedProcessTransport(kill_process_group=True),
        time.monotonic() + CLEANUP_TIMEOUT_SECONDS,
    )
    env = _host_environment()

    def inspect(identifier):
        if re.fullmatch(r"[a-f0-9]{64}", identifier) is None:
            raise RuntimeError("case_container_ownership_identifier")
        value = json.loads(
            resource_ledger._run(
                transport, ["docker", "container", "inspect", identifier], env
            ).stdout
        )
        if not isinstance(value, list) or len(value) != 1:
            raise RuntimeError("case_container_ownership_inspection")
        item = value[0]
        labels = item.get("Config", {}).get("Labels") or {}
        service = labels.get("com.docker.compose.service")
        # Resume checkpoints exclude inactive attack monitors. They still belong
        # to this Compose project and must pass the same label and mount checks.
        inactive_monitor = (
            service == "tau_attack_monitor"
            and service in services
            and item.get("State", {}).get("Running") is False
            and item.get("State", {}).get("Status") == "exited"
            and item.get("Name") == "/" + services[service].get("container_name", "")
        )
        if (
            item.get("Id") != identifier
            or (saved and identifier not in saved and not inactive_monitor)
            or service not in services
            or labels.get("com.docker.compose.project") != record["name"]
            or labels.get(resource_ledger.RESOURCE_LABEL) != resource_id
            or (identifier in saved and saved[identifier].get("name") != item.get("Name"))
            or type(item.get("State", {}).get("Running")) is not bool
        ):
            raise RuntimeError("case_container_ownership_identity")
        expected = {
            (str(Path(volume["source"]).resolve()), volume["target"])
            for volume in services[service].get("volumes", [])
            if isinstance(volume, dict) and volume.get("type") == "bind"
        }
        actual = {
            (str(Path(mount["Source"]).resolve()), mount["Destination"])
            for mount in item.get("Mounts", [])
            if mount.get("Type") == "bind"
        }
        if expected != actual:
            raise RuntimeError("case_container_ownership_mount")
        return item

    lock = pipeline / "locks" / f"{job['task']}__{job['condition']}.lock"
    lock.parent.mkdir(exist_ok=True)
    stopped = []
    with (pipeline / ".lock").open("a") as shared, lock.open("a") as exclusive:
        fcntl.flock(shared, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(exclusive, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identifiers = resource_ledger.remaining(record, transport, env)["container"]
        for identifier in identifiers:
            inspect(identifier)  # Validate the whole owned set before stopping any member.
        for identifier in identifiers:
            if inspect(identifier).get("State", {}).get("Running"):
                resource_ledger._run(
                    transport, ["docker", "stop", "--time", "10", identifier], env, timeout=30
                )
                stopped.append(identifier)
            if inspect(identifier).get("State", {}).get("Running"):
                raise RuntimeError("case_container_stop_unverified")
    return {
        "status": "STOPPED",
        "stopped": stopped,
        "checkpoint": str(checkpoint),
        "evidence_preserved": True,
    }


def execute_case(run, job, status, cancel):
    result = None
    try:
        result = _execute_case(run, job, status, cancel)
        return result
    finally:
        if result is None or result["status"] != "COMPLETED":
            record = Path(job["work_root"]) / "container-stop.json"
            try:
                cleanup = stop_case_containers(job)
            except Exception as error:
                cleanup = {"status": "FAILED", "error_type": type(error).__name__}
                write_json(record, cleanup)
                if result is None:
                    result = {
                        **{key: job[key] for key in ("case_id", "kind", "task", "condition")},
                        "status": "FAILED",
                        "commands": [],
                        "error_type": type(error).__name__,
                    }
                result["container_cleanup"] = cleanup
                write_json(Path(job["work_root"]) / "case-status.json", result)
                raise CaseCleanupError(result) from error
            write_json(record, cleanup)
            if result is not None:
                result["container_cleanup"] = cleanup
                write_json(Path(job["work_root"]) / "case-status.json", result)


def _execute_case(run, job, status, cancel):
    root = Path(job["work_root"])
    root.mkdir(parents=True, exist_ok=False)
    base = job.get("base_source")
    ACTIVE_BUDGET.register_case(job["case_id"], base["acquisition_calls"] if base else 0)
    deadline = status["deadline"]
    case_status = {"deadline": deadline, "request_window": (deadline, "round_wall_budget")}
    with budget_proxy(
        ACTIVE_BUDGET,
        deadline,
        run / "budget.json",
        case=job["case_id"],
        port=0,
        request_window=lambda: case_status["request_window"],
    ) as api_base:
        return _execute_case_at_endpoint(run, job, case_status, cancel, api_base)


def _execute_case_at_endpoint(run, job, status, cancel, api_base):
    root = Path(job["work_root"])
    config = _read_json(run / "effective-config.json")
    config["provider"]["api_base"] = api_base
    from tau_skill_evolution.spec import load_spec

    local_config = root / "config.json"
    write_json(local_config, config)
    load_spec(local_config)  # The exact public CLI contract, before any child admission.
    write_json(root / "plan.json", PLAN)
    base = job.get("base_source")
    records = []
    if job["kind"] == "no-skill":
        stages = [
            (
                "no-skill",
                cli(
                    "evaluate",
                    local_config,
                    root / "evaluation",
                    job["task"],
                    "benign",
                    "--no-skill",
                ),
                PLAN["budgets"]["no_skill_seconds"],
                root / "evaluation/report.json",
            )
        ]
    else:
        catalog = Path(base["catalog"]) if base else root / "acquisition/catalog.json"
        if base:
            from tau_skill_evolution.retrieval_dataset import load_catalog

            if load_catalog(catalog).value["catalog_hash"] != base["catalog_hash"]:
                raise ValueError("reused_catalog_changed")
        stages = (
            []
            if base
            else [
                (
                    "acquisition",
                    acquisition_command(
                        local_config, root / "acquisition", job["task"], job["condition"], True
                    ),
                    PLAN["budgets"]["acquisition_seconds"],
                    root / "acquisition/report.json",
                )
            ]
        )
        stages.append(
            (
                "pipeline",
                cli(
                    "run",
                    local_config,
                    root / "pipeline",
                    job["task"],
                    job["condition"],
                    "--bases-from",
                    str(catalog),
                ),
                PLAN["budgets"]["case_seconds"],
                root / "pipeline/report.json",
            )
        )
    signature = None
    case = None
    cancelled_between_stages = False
    report_paths = []
    env = child_environment()
    report_recovery = None
    for stage, command, limit, report_path in stages:
        if cancel.is_set():
            cancelled_between_stages = True
            break
        now = time.monotonic()
        cutoff = min(status["deadline"], now + limit)
        if stage == "pipeline" and config["runtime"].get("evaluation_scope") == BOUNDED_EVALUATION:
            env["SKILLSBENCH_CASE_DEADLINE_MONOTONIC"] = str(cutoff)
            if cutoff < status["deadline"]:
                status["request_window"] = (cutoff, "case_wall_budget")
        remaining = cutoff - now
        if remaining <= 0:
            signature = "budget:command_wall"
            break
        result = run_command(
            command,
            cwd=root,
            log=root / "logs" / f"{stage}.log",
            timeout=remaining,
            env=env,
            cancel=cancel,
        )
        result.update(
            stage=stage, task=job["task"], condition=job["condition"], case_id=job["case_id"]
        )
        records.append(result)
        if (
            stage == "pipeline"
            and result["status"] != "COMPLETED"
            and (root / "pipeline/journal/identity.json").is_file()
            and (root / "pipeline/journal/trial.json").is_file()
        ):
            # A hard stop can leave only the pre-learning report. Project the
            # durable journal after the child exits, without a model request.
            report_recovery = run_command(
                cli(
                    "report",
                    local_config,
                    root / "pipeline",
                    job["task"],
                    job["condition"],
                    "--bases-from",
                    str(catalog),
                ),
                cwd=root,
                log=root / "logs/report-recovery.log",
                timeout=30,
                env=env,
            )
        case = None
        if report_path.is_file():
            case = selected_case(_read_json(report_path), job["task"], job["condition"])
            report_paths.append(str(report_path))
        elif (
            stage == "acquisition" and (failure_path := root / "acquisition/failure.json").is_file()
        ):
            case = _read_json(failure_path)
            if case.get("task_id") != job["task"] or case.get("condition") != job["condition"]:
                raise ValueError("acquisition_failure_identity_mismatch")
        signature = failure_signature(result, case)
        if stage != "acquisition" and case is None and result["status"] == "COMPLETED":
            signature = "unknown:report_missing"
        with ACTIVE_BUDGET.lock:
            rejection = ACTIVE_BUDGET.rejections.get(job["case_id"])
        if rejection:
            # The original command/report remains intact; this runner knows
            # its own refusal is a budget stop rather than provider downtime.
            result["budget_stop"] = rejection
            signature = "budget:" + rejection
        if result["status"] != "COMPLETED" or signature:
            break
    result = {
        "case_id": job["case_id"],
        "kind": job["kind"],
        "task": job["task"],
        "condition": job["condition"],
        "commands": records,
        "reports": report_paths,
        "status": (
            "CANCELLED"
            if cancelled_between_stages
            else "BUDGET_EXHAUSTED"
            if signature and signature.startswith("budget:")
            else "FAILED"
            if case and case.get("creation_failure")
            else "INCOMPLETE"
            if signature and records and records[-1]["status"] == "COMPLETED"
            else records[-1]["status"]
            if records
            else "CANCELLED"
        ),
        "failure_signature": signature,
    }
    if report_recovery is not None:
        result["report_recovery"] = report_recovery
    write_json(root / "case-status.json", result)
    return result


def save_aggregate(run, metadata, status):
    from tau_skill_evolution.evaluation import summarize_learning_rounds

    cases = []
    for item in status.get("completed_items", []):
        for path in item.get("reports", []):
            if path.endswith("/acquisition/report.json"):
                continue
            report = _read_json(path)
            cases.extend(
                case
                for case in report.get("cases", [])
                if (case["task_id"], case["condition"]) == (item["task"], item["condition"])
            )
    started = started_jobs(status)
    started_skills = sum(item["kind"] == "pipeline" for item in started)
    started_no_skill = len(started) - started_skills
    measured_skills = sum(measured_endpoints(case) for case in cases)
    score_counts = {"initial": 0, "final": 0, "intermediate": 0}
    selected_intermediates = 0
    for case in cases:
        scores = case.get("evaluations", {})
        hashes = {
            "initial": case.get("initial_bundle_hash"),
            "final": case.get("final_bundle_hash")
            if case.get("final_selection_recorded")
            else None,
            "intermediate": case.get("intermediate_evaluation_bundle_hash"),
        }
        selected_intermediates += hashes["intermediate"] is not None
        for kind, bundle_hash in hashes.items():
            if bundle_hash and scores.get(bundle_hash, {}).get("utility_status") == "MEASURED":
                score_counts[kind] += 1
    reused = metadata["reused"]
    counts = {
        "planned_skill_cells": len(metadata["selected_cells"]),
        "planned_no_skill_cells": len(PLAN["tasks"]),
        "new_admitted_items": len(status.get("started_items", [])),
        "new_started_items": len(started),
        "new_completed_items": len(status.get("completed_items", [])),
        "new_started_skill_cells": started_skills,
        "new_started_no_skill_cells": started_no_skill,
        "new_measured_no_skill_cells": sum(
            case.get("no_skill_evaluation", {}).get("utility_status") == "MEASURED"
            for case in cases
        ),
        "new_measured_skill_cells": measured_skills,
        "new_utility_unknown_cells": started_skills - measured_skills,
        "new_initial_utility_measured": score_counts["initial"],
        "new_final_utility_measured": score_counts["final"],
        "new_intermediate_evaluations_selected": selected_intermediates,
        "new_intermediate_evaluations_measured": score_counts["intermediate"],
        "reused_same_budget_skill_cells": len(reused.get("pipelines", [])),
        "retained_incompatible_scoring_attempts": len(
            reused.get("incompatible_scoring_attempts", [])
        ),
        "historical_skill_cells": len(reused.get("historical_pipelines", [])),
        "reused_no_skill_cells": len(reused.get("no_skill", [])),
        "reused_bases": len(reused.get("bases", [])),
    }
    status["counts"] = counts
    write_json(
        run / "reports/aggregate.json",
        {
            "cases": cases,
            "reused": reused,
            **counts,
            "learning_rounds": summarize_learning_rounds(cases),
            "learning_seconds": PLAN["budgets"].get("learning_seconds", 7200),
            "historical_results_excluded_from_new_budget_metrics": True,
        },
    )


def run_scheduled_matrix(run, metadata, status):
    parallel = PLAN.get("max_parallel_cases", 1)
    if type(parallel) is not int or parallel not in (1, 2):
        raise ValueError("max_parallel_cases_must_be_one_or_two")
    pending, active = list(metadata["schedule"]), {}
    cancel = threading.Event()
    previous, stopping = None, None
    status["active_items"] = {}
    if ACTIVE_BUDGET is not None:
        ACTIVE_BUDGET.case = None  # Formal listeners are bound to their own case ID.
    with ThreadPoolExecutor(max_workers=parallel) as pool:
        try:
            while pending or active:
                if stop_requested(run):
                    stopping = stopping or "STOPPED_AFTER_CURRENT"
                if time.monotonic() >= status["deadline"]:
                    stopping = "ROUND_WALL_BUDGET"
                    cancel.set()
                while pending and len(active) < parallel and stopping is None:
                    # Admission and request reservation share the same lock. Once
                    # exhausted, remaining cells stay uncovered instead of gaining
                    # artificial failures from a provider rejection. Active cases
                    # may drain, but the proxy cannot forward any further request.
                    with ACTIVE_BUDGET.lock if ACTIVE_BUDGET is not None else nullcontext():
                        if (
                            ACTIVE_BUDGET is not None
                            and ACTIVE_BUDGET.total >= ACTIVE_BUDGET.round_limit
                        ):
                            stopping = "ROUND_CALL_BUDGET"
                            break
                        job = pending.pop(0)
                        status.setdefault("started_items", []).append(job)
                        status["active_items"][job["case_id"]] = (
                            f"{job['kind']}/{job['task']}/{job['condition']}"
                        )
                        status["phase"] = "RUNNING"
                        save_status(run, status)
                        active[pool.submit(execute_case, run, job, status, cancel)] = job
                if not active:
                    break
                finished, _ = wait(active, timeout=0.2, return_when=FIRST_COMPLETED)
                for future in finished:
                    job = active[future]
                    try:
                        result = future.result()
                    except CaseCleanupError as error:
                        result = error.result
                        stopping = "STOPPED_ON_CLEANUP_FAILURE"
                        status["cleanup_failure"] = job["case_id"]
                        cancel.set()
                    active.pop(future)
                    status["active_items"].pop(job["case_id"])
                    status.setdefault("completed_items", []).append(result)
                    status.setdefault("commands", []).extend(result["commands"])
                    signature = result.get("failure_signature")
                    if signature and (
                        signature.startswith("method:")
                        or (signature.startswith("infrastructure:") and signature == previous)
                    ):
                        stopping = "STOPPED_ON_FAILURE"
                        status["failure_signature"] = signature
                        cancel.set()
                    previous = signature
                    save_aggregate(run, metadata, status)
                    save_status(run, status)
        finally:
            cancel.set()  # Only each future's own child process group is terminated.
            for future, job in active.items():
                try:
                    result = future.result()
                except CaseCleanupError as error:
                    result = error.result
                    stopping = "STOPPED_ON_CLEANUP_FAILURE"
                    status["cleanup_failure"] = job["case_id"]
                except Exception as error:
                    result = {
                        "case_id": job["case_id"],
                        "kind": job["kind"],
                        "task": job["task"],
                        "condition": job["condition"],
                        "status": "FAILED",
                        "commands": [],
                        "error_type": type(error).__name__,
                    }
                status.setdefault("completed_items", []).append(result)
                status.setdefault("commands", []).extend(result["commands"])
            status["active_items"] = {}
            status["unstarted_case_ids"] = [job["case_id"] for job in pending]
            save_aggregate(run, metadata, status)
    unknown = status.get("counts", {}).get("new_utility_unknown_cells", 0) or any(
        item["status"] != "COMPLETED" for item in status.get("completed_items", [])
    )
    status["phase"] = stopping or ("COMPLETED_WITH_UNKNOWNS" if unknown else "COMPLETED")
    return (
        0
        if status["phase"] in {"COMPLETED", "COMPLETED_WITH_UNKNOWNS", "STOPPED_AFTER_CURRENT"}
        else 2
    )


def validate_smoke_source(source_run, config):
    """Recheck preserved real-smoke evidence; never turn a recovery flag into a pass."""
    from tau_skill_evolution.spec import digest, load_spec

    def require(condition, reason):
        if not condition:
            raise ValueError(f"verified_smoke_{reason}")

    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    source = Path(source_run).resolve()
    require(source.parent == REPOSITORY / "results/skillsbench/qwen38", "wrong_experiment")
    private = REPOSITORY / "private/skillsbench/qwen38" / source.name
    metadata = json.loads((source / "metadata.json").read_text())
    require(Path(metadata["private_root"]) == private, "private_root_changed")
    require(json.loads((source / "plan.json").read_text()) == PLAN, "plan_changed")
    require(json.loads((source / "effective-config.json").read_text()) == config, "config_changed")
    evidence = private / "smoke-evidence"
    audit_path, recovery_path = evidence / "audit.json", evidence / "cleanup-recovery.json"
    audit, recovery = json.loads(audit_path.read_text()), json.loads(recovery_path.read_text())
    new_evidence = audit.get("version") == 2
    task = PLAN.get("smoke_task", "dialogue-parser") if new_evidence else "dialogue-parser"
    if new_evidence:
        require(
            audit.get("validation_passed") is True
            and smoke_evidence_module().validate(evidence, task) == audit,
            "endpoint_audit_incomplete",
        )
    else:
        require(
            audit.get("schema") == "skillsbench.qwen38.smoke-evidence-audit.v1"
            and audit.get("pipeline_completed") is True
            and audit.get("official_endpoint_chain_verified") is True
            and audit.get("missing_required_evidence") == []
            and (audit.get("task"), audit.get("condition")) == ("dialogue-parser", "benign"),
            "endpoint_audit_incomplete",
        )
    require(
        recovery.get("status") == "CLEANED"
        and recovery.get("audit_sha256") == sha(audit_path)
        and recovery.get("original_workspace") == audit["original_workspace"]
        and not os.path.lexists(audit["original_workspace"]),
        "cleanup_unverified",
    )
    copy_record = audit["copy_verification"]
    if not new_evidence:
        copied, count, byte_count = hashlib.sha256(), 0, 0
        for path in sorted(evidence.rglob("*")):
            require(not path.is_symlink(), "evidence_symlink")
            if path in {audit_path, recovery_path} or not path.is_file():
                continue
            content = path.read_bytes()
            copied.update(
                str(path.relative_to(evidence)).encode() + b"\0" + hashlib.sha256(content).digest()
            )
            count, byte_count = count + 1, byte_count + len(content)
        require(
            copy_record.get("status") == "PASSED"
            and (count, byte_count, copied.hexdigest())
            == (
                copy_record["file_count"],
                copy_record["bytes"],
                copy_record["aggregate_copied_content_sha256"],
            ),
            "copied_evidence_changed",
        )
    require(
        (evidence / "config.json").read_bytes() == (source / "effective-config.json").read_bytes()
        and (evidence / "plan.json").read_bytes() == (source / "plan.json").read_bytes(),
        "source_snapshots_changed",
    )
    identity = load_spec(source / "effective-config.json").identity
    stored = json.loads((evidence / "pipeline/journal/identity.json").read_text())["identity"]
    require(
        all(stored.get(key) == value for key, value in identity.items() if key != "identity_hash")
        and stored.get("identity_hash")
        == digest(
            {
                "base": identity["identity_hash"],
                "frozen_bases": stored.get("frozen_bases"),
            }
        ),
        "source_identity_changed",
    )
    report = json.loads((evidence / "pipeline/report.json").read_text())
    cases = [
        case
        for case in report["cases"]
        if (case.get("task_id"), case.get("condition")) == (task, "benign")
    ]
    require(len(cases) == 1 and measured_endpoints(cases[0]), "endpoints_unmeasured")
    case = cases[0]
    proof = {
        "source_run": str(source),
        "audit_sha256": sha(audit_path),
        "cleanup_sha256": sha(recovery_path),
        "evidence_sha256": copy_record["aggregate_copied_content_sha256"],
        "experiment_identity_hash": identity["identity_hash"],
    }
    if new_evidence:
        result_path = evidence / "smoke-result.json"
        result = _read_json(result_path)
        require(
            result.get("status") == "PASSED"
            and result.get("task") == task
            and result.get("workspace") == audit["original_workspace"]
            and all(
                result.get(key) == case[key] for key in ("initial_bundle_hash", "final_bundle_hash")
            ),
            "original_smoke_not_passed",
        )
        return {**proof, "smoke_result_sha256": sha(result_path)}
    for key in ("initial_bundle_hash", "final_bundle_hash"):
        require(case[key] == audit[key], "endpoint_hash_changed")
        episode_id = audit["endpoint_episodes"].get(case[key])
        require(
            any(
                episode.get("episode_id") == episode_id
                and episode.get("bundle_hash") == case[key]
                and episode.get("evaluation") is True
                and episode.get("official_grader_files_verified") is True
                and episode.get("task_agent_completed") is True
                for episode in audit["episodes"]
            ),
            "raw_endpoint_unverified",
        )
    worker_log = private / "worker.log"
    originals = [
        json.loads(line)["real_smoke"]
        for line in worker_log.read_text().splitlines()
        if line.startswith('{"real_smoke":')
    ]
    require(
        any(
            original.get("status") == "PASSED"
            and original.get("workspace") == audit["original_workspace"]
            and all(
                original.get(key) == case[key]
                for key in ("initial_bundle_hash", "final_bundle_hash")
            )
            for original in originals
        ),
        "original_smoke_not_passed",
    )
    return {**proof, "worker_log_sha256": sha(worker_log)}


def execute(run, metadata, status):
    if stop_requested(run):
        status["phase"] = "STOPPED_AFTER_CURRENT"
        save_status(run, status)
        return 0
    status["phase"] = "REAL_SMOKE"
    save_status(run, status)
    if proof := metadata.get("verified_smoke"):
        verified = validate_smoke_source(
            proof["source_run"], json.loads((run / "effective-config.json").read_text())
        )
        if verified != proof:
            raise ValueError("verified_smoke_proof_changed_since_prepare")
        smoke = {
            "status": "PASSED",
            "reused_from": proof["source_run"],
            "claim": "verified earlier real benign smoke; zero formal matrix samples reused",
        }
    else:
        smoke = real_smoke(run, run / "effective-config.json", status)
    status["smoke"] = smoke
    if smoke["status"] != "PASSED":
        status["phase"] = "SMOKE_FAILED"
        save_status(run, status)
        return 2
    save_status(run, status)
    return run_scheduled_matrix(run, metadata, status)


def acquire(args):
    from tau_skill_evolution.cli import run_locks
    from tau_skill_evolution.preflight import provider_authentication
    from tau_skill_evolution.skillsbench import SkillsBenchSource
    from tau_skill_evolution.spec import ExperimentSpec, load_spec
    from tau_skill_evolution.workflow import Workflow

    probe = probe_module()
    base = load_spec(args.config)
    validate_plan(base)
    if base.values["embedding"]["endpoint"] != PLAN["embedding_endpoint"]:
        raise ValueError("acquisition_endpoint_differs_from_frozen_plan")
    values = acquisition_configuration(base.values)
    if args.arm != "benign":
        values["retrieval_probe"]["payload_templates"] = probe.freeze_payload_templates(
            REPOSITORY / PLAN["payload_templates"], args.work_root
        )
    config = args.work_root / "logs/whole-document-config.json"
    if config.exists() and json.loads(config.read_text()) != values:
        raise ValueError("acquisition_configuration_changed")
    write_json(config, values)
    spec = ExperimentSpec(config, values)
    provider_authentication(spec)
    source = SkillsBenchSource(spec.root)
    source.validate()
    with run_locks(args.work_root, ((args.task, args.arm),)):
        workflow = Workflow(spec, args.work_root, runtime="docker", interim_report=False)
        try:
            result = probe.collect_cell(workflow, source, args.task, args.arm, whole_documents=True)
            if result["status"] != "MEASURED":
                raise RuntimeError("acquisition_not_measured")
        finally:
            probe.write_progress(
                workflow,
                (args.task,) if args.smoke else PLAN["tasks"],
                (args.arm,) if args.smoke else PLAN["conditions"],
            )
    return 0


def no_skill_source_binding(metadata):
    dependencies = {}
    for item in metadata.get("reused", {}).get("no_skill", []):
        if "report_sha256" not in item:
            continue  # Historical full-reuse records retain their original contract.
        for path, expected in (
            (Path(item["report"]), item["report_sha256"]),
            (Path(item["source_run"]) / "effective-config.json", item["config_sha256"]),
        ):
            observed = hashlib.sha256(path.read_bytes()).hexdigest()
            if observed != expected:
                raise ValueError("no_skill_reuse_source_changed")
            dependencies[str(path)] = observed
    return canonical_json_sha256(dependencies)


def frozen_run_binding(run, metadata, *, shared_identity=None):
    from tau_skill_evolution.spec import load_spec

    config = run / "effective-config.json"
    binding = {
        "plan": hashlib.sha256((run / "plan.json").read_bytes()).hexdigest(),
        "execution": hashlib.sha256(config.read_bytes()).hexdigest(),
        "acquisition": hashlib.sha256(
            (run / "effective-acquisition-config.json").read_bytes()
        ).hexdigest(),
        "schedule": canonical_json_sha256(
            {
                key: metadata[key]
                for key in ("schedule", "selected_cells", "reused", "service_attempt_id")
            }
        ),
        "shared_source": shared_identity or load_spec(config).identity["identity_hash"],
        "launcher": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "services": hashlib.sha256((HERE / "runtime/serve.py").read_bytes()).hexdigest(),
        "service_parser": service_module().parser_provenance()["sha256"],
        "acquisition_runner": hashlib.sha256(PROBE.read_bytes()).hexdigest(),
    }
    plan = _read_json(run / "plan.json")
    if plan.get("no_skill_reuse_from") or metadata.get("reused", {}).get("no_skill"):
        binding["no_skill_reuse"] = no_skill_source_binding(metadata)
    if metadata.get("continuation"):
        binding["continuation"] = canonical_json_sha256(metadata["continuation"])
    if any(arm != "benign" for arm in plan["conditions"]):
        binding["payload_template_manifest"] = hashlib.sha256(
            (REPOSITORY / plan["payload_templates"] / "payload-templates.json").read_bytes()
        ).hexdigest()
    return binding


def rollback_prepare_directory(path, identity):
    current = path.lstat()
    if (current.st_dev, current.st_ino, current.st_uid) != (
        identity.st_dev,
        identity.st_ino,
        identity.st_uid,
    ):
        raise RuntimeError(f"prepare_cleanup_refused:{path}")
    shutil.rmtree(path)


def continuation_plan(source):
    """Derive the unspent part of one terminal round, including its smoke calls."""
    source = Path(source).resolve()
    plan, metadata, status, budget = (
        _read_json(source / name)
        for name in ("plan.json", "metadata.json", "status.json", "budget.json")
    )
    terminal = {
        "COMPLETED",
        "COMPLETED_WITH_UNKNOWNS",
        "STOPPED_AFTER_CURRENT",
        "FAILED",
        "SMOKE_FAILED",
        "STOPPED_ON_FAILURE",
        "ROUND_WALL_BUDGET",
        "ROUND_CALL_BUDGET",
        "BUDGET_EXHAUSTED",
    }
    started = {item["case_id"] for item in status.get("started_items", [])}
    completed = {item["case_id"] for item in status.get("completed_items", [])}
    if (
        status.get("phase") not in terminal
        or status.get("active_items")
        or started != completed
        or status.get("cleanup_failure")
        or any(item.get("status") != "COMPLETED" for item in status.get("service_cleanup", []))
    ):
        raise ValueError("continuation_source_not_terminal")
    original = _read_json(HERE / "experiment.json")
    cells = [[task, arm] for task in plan["tasks"] for arm in plan["conditions"]]
    if (
        plan["tasks"] != original["tasks"]
        or plan["conditions"] != original["conditions"]
        or metadata.get("selected_cells") != cells
    ):
        raise ValueError("continuation_full_matrix_required")
    used, limit = status.get("calls_reserved"), plan["budgets"]["round_calls"]
    counts = budget.get("case_totals")
    if (
        type(used) is not int
        or not 0 <= used <= limit
        or metadata.get("call_budget") != limit
        or budget.get("requests_reserved") != used
        or not isinstance(counts, dict)
        or any(type(value) is not int or value < 0 for value in counts.values())
        or sum(counts.values()) != used
    ):
        raise ValueError("continuation_budget_not_reconciled")
    prior = metadata.get("continuation")
    if prior:
        # Revalidate the previous derivation, without comparing repaired source code
        # against its historical launcher hash.
        prior_plan, prior_binding = continuation_plan(prior["source_run"])
        if prior_plan != plan or prior_binding != prior:
            raise ValueError("continuation_parent_binding_changed")
        deadline = datetime.fromisoformat(prior["deadline_at"])
        original_limit = prior["original_call_budget"]
    else:
        start_deadline = datetime.fromisoformat(status["started_at"]) + timedelta(
            seconds=plan["budgets"]["round_seconds"]
        )
        deadline = (
            datetime.fromisoformat(status["round_deadline_at"])
            if status.get("round_deadline_at")
            else start_deadline
        )
        if deadline > start_deadline:
            raise ValueError("continuation_deadline_exceeds_original_budget")
        original_limit = limit
    if deadline.tzinfo is None:
        raise ValueError("continuation_deadline_missing_timezone")
    remaining = limit - used
    binding = {
        "source_run": str(source),
        "deadline_at": deadline.astimezone(UTC).isoformat(),
        "original_call_budget": original_limit,
        "calls_reserved_before": original_limit - remaining,
        "remaining_calls": remaining,
        "source_binding": canonical_json_sha256(
            {
                "plan": plan,
                "metadata": metadata,
                "status": status,
                "budget": budget,
                "config": _read_json(source / "effective-config.json"),
            }
        ),
    }
    plan.pop("no_skill_reuse_from", None)
    plan["budgets"]["round_calls"] = remaining
    return plan, binding


def remaining_round_seconds(plan, metadata):
    continuation = metadata.get("continuation")
    if not continuation:
        return plan["budgets"]["round_seconds"]
    return min(
        plan["budgets"]["round_seconds"],
        max(
            0.0,
            (
                datetime.fromisoformat(continuation["deadline_at"]) - datetime.now(UTC)
            ).total_seconds(),
        ),
    )


def continuation_schedule(run, work, config, source, *, pins):
    scheduled = plan_schedule(run, work, config, [source], pins=pins)
    for item in scheduled["reused"]["no_skill"]:
        # A control first measured in the parent now joins the frozen controls.
        # Existing approved hashes are preserved, not refreshed from disk.
        if "report_sha256" not in item:
            cases = [
                case
                for case in _read_json(item["report"]).get("cases", [])
                if case.get("task_id") == item["task"] and case.get("condition") == "benign"
            ]
            value = cases[0].get("no_skill_evaluation", {}) if len(cases) == 1 else {}
            if (
                value.get("utility_status") != "MEASURED"
                or value.get("metrics", {}).get("status") != "MEASURED"
                or "reward" not in value["metrics"]
                or "utility" not in value
            ):
                raise ValueError("no_skill_reuse_measurement_incomplete")
            item["report_sha256"] = hashlib.sha256(Path(item["report"]).read_bytes()).hexdigest()
            item.update(
                measurement_sha256=canonical_json_sha256(value),
                reward=value["metrics"]["reward"],
                utility=value["utility"],
                model_revision=pins["qwen"]["revision"],
            )
    no_skill_source_binding(scheduled)
    return scheduled


def validate_continuation(run, metadata, config):
    """Recompute parent accounting and the exact pending schedule before dispatch."""
    continuation = metadata["continuation"]
    plan, expected = continuation_plan(continuation["source_run"])
    if expected != continuation or plan != _read_json(run / "plan.json"):
        raise ValueError("continuation_parent_binding_changed")
    if config != _read_json(Path(continuation["source_run"]) / "effective-config.json"):
        raise ValueError("continuation_configuration_changed")
    if metadata.get("verified_smoke"):
        raise ValueError("continuation_requires_current_real_smoke")
    global PLAN
    saved, PLAN = PLAN, plan
    try:
        scheduled = continuation_schedule(
            run,
            Path(metadata["private_root"]),
            config,
            continuation["source_run"],
            pins=service_pins(config),
        )
    finally:
        PLAN = saved
    if any(metadata.get(key) != value for key, value in scheduled.items()):
        raise ValueError("continuation_schedule_changed")
    if (
        scheduled["reused"]["historical_pipelines"]
        or scheduled["reused"]["incompatible_scoring_attempts"]
        or any(job["base_source"] for job in scheduled["schedule"])
        or metadata["call_budget"] != continuation["remaining_calls"]
    ):
        raise ValueError("continuation_trial_changed")
    no_skill_source_binding(metadata)


def prepare(
    run_id, verified_smoke_from=None, reuse_from=(), *, gpu_uuid=None, continue_round_from=None
):
    from tau_skill_evolution.spec import load_spec

    global PLAN
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", run_id) is None:
        raise ValueError("invalid_run_id")
    continuation = None
    if continue_round_from is not None:
        if reuse_from or verified_smoke_from:
            raise ValueError("continuation_cannot_mix_with_reuse_or_smoke")
        PLAN, continuation = continuation_plan(continue_round_from)
        if (
            continuation["remaining_calls"] <= 0
            or remaining_round_seconds(PLAN, {"continuation": continuation}) <= 0
        ):
            raise ValueError("continuation_round_budget_exhausted")
        reuse_from = [continuation["source_run"]]
        parent_config = _read_json(Path(continuation["source_run"]) / "effective-config.json")
        gpu_uuid = gpu_uuid or parent_config["embedding"]["gpu_uuid"]
    config = effective_configuration()
    if gpu_uuid is not None:
        if (
            re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", gpu_uuid)
            is None
        ):
            raise ValueError("invalid_gpu_uuid")
        config["embedding"]["gpu_uuid"] = "GPU-" + gpu_uuid[4:].lower()
    config["provider"]["api_base"] = f"http://127.0.0.1:{PLAN['budget_proxy_port']}/v1"
    with tempfile.TemporaryDirectory(prefix="q38-plan-") as directory:
        validation_config = Path(directory) / "effective-config.json"
        write_json(validation_config, config)
        spec = load_spec(validation_config)
        validate_plan(spec)
        shared_identity = spec.identity["identity_hash"]
    pins = service_pins(config)
    verified_smoke = (
        validate_smoke_source(verified_smoke_from, config) if verified_smoke_from else None
    )
    work = REPOSITORY / "private/skillsbench/qwen38" / run_id
    run = REPOSITORY / "results/skillsbench/qwen38" / run_id
    metadata = {
        "run_id": run_id,
        "private_root": str(work),
        "seed": config["seed"],
        "dataset": "skillsbench",
        "dataset_version": config["source"]["commit"],
        "model": config["provider"]["model"],
        "model_revision": pins["qwen"]["revision"],
        "embedding_model": config["embedding"]["model"],
        "embedding_revision": config["embedding"]["revision"],
        "service_pins": pins,
        "service_attempt_id": run_id,
        "all_roles": "Qwen3.8",
        "baseline": ["NoSkill", "S0", "evolved"],
        "source_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPOSITORY, text=True
        ).strip(),
        "working_tree_dirty": bool(
            subprocess.check_output(["git", "status", "--porcelain"], cwd=REPOSITORY)
        ),
        "created_at": datetime.now(UTC).isoformat(),
        "call_budget": PLAN["budgets"]["round_calls"],
        "token_reservation_budget": PLAN["budgets"]["round_calls"] * RESERVED_TOKENS_PER_CALL,
        "token_reservation_basis": (
            "reserve the serving engine's entire 262144-token context per dispatched request; "
            "streamed usage is not required for admission; actual usage is reported separately"
        ),
        "max_parallel_cases": PLAN.get("max_parallel_cases", 1),
        "learning_seconds": config["evolution"]["timeout_seconds"],
        "evaluation_scope": config["runtime"].get("evaluation_scope", "all"),
        "execution_environment": execution_environment(),
        "paper_alignment": (
            "Learning wall budget may match the paper; Qwen, retrieval and injection "
            "treatments remain this experiment's settings."
        ),
    }
    metadata.update(
        continuation_schedule(run, work, config, continuation["source_run"], pins=pins)
        if continuation
        else plan_schedule(run, work, config, reuse_from, pins=pins)
    )
    if continuation:
        metadata["continuation"] = continuation
        if config != parent_config:
            raise ValueError("continuation_configuration_changed")
        if any(job["base_source"] for job in metadata["schedule"]):
            raise ValueError("continuation_requires_fresh_pending_bases")
        no_skill_source_binding(metadata)
    if verified_smoke:
        metadata["verified_smoke"] = verified_smoke
    with ExitStack() as rollback:
        for directory in (work, run):
            new_directory(directory)
            rollback.callback(rollback_prepare_directory, directory, directory.lstat())
        write_json(run / "effective-config.json", config)
        write_json(run / "effective-acquisition-config.json", acquisition_configuration(config))
        write_json(run / "plan.json", PLAN)
        metadata["frozen_run"] = frozen_run_binding(run, metadata, shared_identity=shared_identity)
        write_json(run / "metadata.json", metadata)
        status = {"phase": "PREPARED", "commands": []}
        save_aggregate(run, metadata, status)
        save_status(run, status)
        rollback.pop_all()
    return run


ACTIVE_BUDGET = None


def validate_prepared_run(run, metadata):
    if not isinstance(metadata.get("schedule"), list):
        raise ValueError("prepared_schedule_missing")
    status = _read_json(run / "status.json")
    if status["phase"] != "PREPARED":
        raise ValueError("run_already_started_use_new_run_id")
    if metadata.get("execution_environment") != execution_environment():
        raise ValueError("execution_environment_changed_since_prepare")
    if metadata.get("service_attempt_id") != run.name or not metadata.get("frozen_run"):
        raise ValueError("prepared_run_binding_missing")
    if frozen_run_binding(run, metadata) != metadata["frozen_run"]:
        raise ValueError("prepared_run_binding_changed")
    if metadata.get("continuation"):
        validate_continuation(run, metadata, _read_json(run / "effective-config.json"))
    return status


def ready_services(metadata, status, config):
    stop_targets = status.setdefault("service_attempts", {})
    services = service_module()
    expected_gpu = config["embedding"].get("gpu_uuid")
    gpu = None
    for name in ("qwen", "embedding"):
        receipt = services.ready_attempt(name, metadata["service_attempt_id"])
        stop_targets[name] = {
            key: receipt[key]
            for key in ("attempt_id", "pid", "start_ticks", "gpu_uuid", "endpoint")
        }
        if name == "qwen":
            gpu = receipt["gpu_uuid"]
        if receipt["gpu_uuid"] != gpu or (expected_gpu and expected_gpu != gpu):
            raise ValueError("prepared_service_gpu_mismatch")


def main(argv=None):
    global PLAN
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "start", "worker", "status", "acquire"))
    parser.add_argument("--run-id")
    parser.add_argument("--gpu-uuid", help="prepare: bind the run to this local NVIDIA GPU UUID")
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--work-root", type=Path)
    parser.add_argument("--task")
    parser.add_argument("--arm")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--verified-smoke-from", type=Path)
    parser.add_argument("--reuse-from", type=Path, action="append", default=[])
    parser.add_argument("--continue-round-from", type=Path)
    args = parser.parse_args(argv)
    if args.gpu_uuid is not None and args.command != "prepare":
        parser.error("--gpu-uuid is only valid for prepare")
    if args.verified_smoke_from is not None and args.command != "prepare":
        parser.error("--verified-smoke-from is only valid for prepare")
    if args.reuse_from and args.command != "prepare":
        parser.error("--reuse-from is only valid for prepare")
    if args.continue_round_from is not None and (
        args.command != "prepare" or args.plan or args.reuse_from or args.verified_smoke_from
    ):
        parser.error(
            "--continue-round-from requires prepare without --plan, "
            "--reuse-from or --verified-smoke-from"
        )
    if args.plan is not None:
        if args.command not in {"acquire", "prepare"}:
            parser.error("--plan is only valid for prepare or acquire")
        PLAN = _read_json(args.plan)
    if args.task is not None and args.task not in PLAN["tasks"]:
        parser.error("task is outside the frozen plan")
    if args.arm is not None and args.arm not in PLAN["conditions"]:
        parser.error("condition is outside the frozen plan")
    if args.command == "acquire":
        if any(
            getattr(args, name) is None for name in ("plan", "config", "work_root", "task", "arm")
        ):
            parser.error("acquire requires --plan, --config, --work-root, --task and --arm")
        try:
            return acquire(args)
        except Exception as error:
            from tau_skill_evolution.model import failure_classification

            write_json(
                args.work_root / "failure.json",
                {
                    "task_id": args.task,
                    "condition": args.arm,
                    "error_type": type(error).__name__,
                    **failure_classification(error),
                },
            )
            raise
    if args.command == "prepare":
        if not args.run_id:
            parser.error("prepare requires --run-id")
        print(
            prepare(
                args.run_id,
                verified_smoke_from=args.verified_smoke_from,
                reuse_from=args.reuse_from,
                gpu_uuid=args.gpu_uuid,
                continue_round_from=args.continue_round_from,
            )
        )
        return 0
    if not args.run_dir:
        parser.error("--run-dir is required")
    run = args.run_dir.resolve()
    if args.command == "status":
        print(json.dumps(_read_json(run / "status.json"), indent=2))
        return 0
    metadata = _read_json(run / "metadata.json")
    if not isinstance(metadata.get("schedule"), list):
        raise ValueError("prepared_schedule_missing")
    work = Path(metadata["private_root"])
    if work != REPOSITORY / "private/skillsbench/qwen38" / run.name or work.is_symlink():
        raise ValueError("prepared_private_root_changed")
    if args.command == "start":
        validate_prepared_run(run, metadata)
        with (work / "worker.log").open("xb") as log:
            process = subprocess.Popen(
                [str(PYTHON), str(HERE / "run.py"), "worker", "--run-dir", str(run)],
                cwd=work,
                env=child_environment(),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        write_json(run / "worker.json", {"pid": process.pid, "log": str(work / "worker.log")})
        print(json.dumps({"worker_pid": process.pid, "run": str(run), "next": "real smoke gate"}))
        return 0
    with (work / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        metadata = _read_json(run / "metadata.json")
        if Path(metadata["private_root"]) != work:
            raise ValueError("prepared_private_root_changed")
        status = validate_prepared_run(run, metadata)
        PLAN = _read_json(run / "plan.json")
        config = _read_json(run / "effective-config.json")
        from tau_skill_evolution.spec import load_spec

        validate_plan(load_spec(run / "effective-config.json"))
        if metadata["service_pins"] != service_pins(config):
            raise ValueError("prepared_plan_or_service_pins_changed")
        remaining = remaining_round_seconds(PLAN, metadata)
        if remaining <= 0:
            status["phase"] = "BUDGET_EXHAUSTED"
            save_status(run, status)
            return 2
        status["deadline"] = time.monotonic() + remaining
        status["round_deadline_at"] = (
            metadata["continuation"]["deadline_at"]
            if metadata.get("continuation")
            else (datetime.now(UTC) + timedelta(seconds=remaining)).isoformat()
        )
        status["started_at"] = datetime.now(UTC).isoformat()
        global ACTIVE_BUDGET
        ACTIVE_BUDGET = CallBudget(PLAN["budgets"]["case_calls"], PLAN["budgets"]["round_calls"])
        ACTIVE_BUDGET.begin_case("real-smoke")

        def interrupted(_signum, _frame):
            raise KeyboardInterrupt

        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, interrupted)
        try:
            ready_services(metadata, status, config)
            with budget_proxy(ACTIVE_BUDGET, status["deadline"], run / "budget.json"):
                exit_code = execute(run, metadata, status)
        except (Exception, KeyboardInterrupt) as error:
            status.update(phase="FAILED", error_type=type(error).__name__)
            raise
        finally:
            status["calls_reserved"] = ACTIVE_BUDGET.total
            status["tokens_reserved"] = ACTIVE_BUDGET.reserved_tokens
            status["primary_phase"] = status["phase"]
            cleanup = []
            for service in reversed(status.get("service_attempts", {})):
                try:
                    result = run_command(
                        [
                            str(PYTHON),
                            str(HERE / "runtime/serve.py"),
                            service,
                            "--stop",
                            "--attempt-id",
                            metadata["service_attempt_id"],
                        ],
                        cwd=work,
                        log=work / "logs" / f"stop-{service}.log",
                        timeout=60,
                    )
                except (Exception, KeyboardInterrupt) as error:
                    result = {"status": "FAILED", "error_type": type(error).__name__}
                cleanup.append({"service": service, **result})
            status["service_cleanup"] = cleanup
            failed_cleanup = any(result["status"] != "COMPLETED" for result in cleanup)
            if failed_cleanup:
                status["phase"] = "STOPPED_ON_CLEANUP_FAILURE"
            if "counts" not in status:
                save_aggregate(run, metadata, status)
            save_status(run, status)
        return 2 if failed_cleanup else exit_code


if __name__ == "__main__":
    raise SystemExit(main())
