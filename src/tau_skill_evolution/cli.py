"""Six stages shared by the bank and pooled SkillsBench experiments."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shlex
from collections.abc import Iterator
from pathlib import Path

from .preflight import preflight
from .spec import (
    ARMS,
    DEFAULT_CONFIG,
    SKILLSBENCH_ARMS,
    SKILLSBENCH_CONFIG,
    load_spec,
    validate_evaluation_cells,
)
from .workflow import Workflow


def load_env(path: Path) -> None:
    """Load literal env assignments without executing shell code or logging values."""
    lines = path.read_text(encoding="utf-8").splitlines()
    meaningful = [
        line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")
    ]
    if len(meaningful) == 1:
        raw = meaningful[0]
        name = raw.partition("=")[0]
        if "=" not in raw or not re.fullmatch(r"(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*", name):
            try:
                parsed = shlex.split(raw, comments=True)
            except ValueError:
                raise ValueError("invalid env value at line 1") from None
            if len(parsed) == 1 and re.fullmatch(r"[A-Za-z0-9_+/=:.\-]{32,}", parsed[0]):
                os.environ.setdefault("AWS_BEARER_TOKEN_BEDROCK", parsed[0])
                return
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"invalid env assignment at line {number}")
        try:
            parsed = shlex.split(value, comments=True)
        except ValueError:
            raise ValueError(f"invalid env value at line {number}") from None
        if len(parsed) > 1:
            raise ValueError(f"invalid env value at line {number}")
        os.environ.setdefault(name, parsed[0] if parsed else "")


def lock_path(run_dir: Path, cells: tuple[tuple[str, str], ...]) -> Path:
    """Exactly one selected cell locks only itself so cells can run in parallel.

    Any other selection (several cells, or report over the whole matrix) keeps
    the run-dir-wide ``.lock``.
    """
    if len(cells) == 1:
        task, arm = cells[0]
        return Path(run_dir) / "locks" / f"{task}__{arm}.lock"
    return Path(run_dir) / ".lock"


@contextlib.contextmanager
def run_locks(run_dir: Path, cells: tuple[tuple[str, str], ...]) -> Iterator[Path]:
    """Hold the locks for one invocation; yields the lock the caller owns.

    Whole-run and report invocations take ``.lock`` exclusively. A single-cell
    invocation takes its own ``locks/<task>__<arm>.lock`` exclusively plus a
    SHARED ``.lock``, so per-cell processes run side by side but never together
    with a whole-run or report process on the same run directory.
    """
    run_dir = Path(run_dir)
    selected = lock_path(run_dir, cells)
    selected.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        if selected.name != ".lock":
            shared = stack.enter_context((run_dir / ".lock").open("a"))
            try:
                fcntl.flock(shared, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("another process owns this run directory") from None
        owned = stack.enter_context(selected.open("a"))
        try:
            fcntl.flock(owned, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(
                "another process owns this run directory"
                if selected.name == ".lock"
                else "another process owns this cell"
            ) from None
        yield selected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Frozen retrieval, one-shot Skill creation and CoEvo evolution"
    )
    parser.add_argument(
        "command", choices=("preflight", "create", "evolve", "evaluate", "report", "run")
    )
    parser.add_argument("--experiment", choices=("tau", "skillsbench"))
    parser.add_argument("--config", type=Path)
    parser.add_argument(
        "--env-file", type=Path, help="load literal env values; never execute the file"
    )
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument(
        "--demo",
        action="store_true",
        help="one benign task in Bubblewrap; no aggregate cgroup limits",
    )
    parser.add_argument(
        "--runtime",
        choices=("workspace", "docker"),
        help="execution backend; defaults to Docker for tau and author Codex",
    )
    parser.add_argument("--task", action="append", help="restrict to selected task IDs")
    parser.add_argument(
        "--arm",
        choices=tuple(dict.fromkeys((*ARMS, *SKILLSBENCH_ARMS))),
        action="append",
        help="restrict to selected conditions",
    )
    parser.add_argument(
        "--no-interim-report",
        action="store_true",
        help="run: do not rewrite report.json after each cell (parallel launcher mode)",
    )
    parser.add_argument(
        "--no-skill",
        action="store_true",
        help="evaluate: SkillsBench control with no package or learning stages",
    )
    parser.add_argument(
        "--bundles-from",
        type=Path,
        help="evaluate: rescore sealed SkillsBench versions from a separate run",
    )
    parser.add_argument(
        "--bases-from",
        type=Path,
        help="create/run: reuse sealed SkillsBench acquisitions from a retrieval catalog",
    )
    parser.add_argument("--admission-cache-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--admission-launch-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    contexts = contextlib.ExitStack()
    if args.bases_from and args.command not in {"create", "run", "report"}:
        parser.error("--bases-from requires create, run, or report")
    if args.no_skill and args.command != "evaluate":
        parser.error("--no-skill is only valid with evaluate")
    if args.bundles_from and (args.command != "evaluate" or args.no_skill):
        parser.error("--bundles-from requires evaluate and cannot accompany --no-skill")
    if args.demo and args.runtime is not None:
        parser.error("--demo and --runtime are mutually exclusive")
    runtime = "bubblewrap-demo" if args.demo else args.runtime or "workspace"
    try:
        if args.env_file is not None:
            load_env(args.env_file)
        config = args.config or (
            SKILLSBENCH_CONFIG if args.experiment == "skillsbench" else DEFAULT_CONFIG
        )
        spec = load_spec(config)
        if args.bases_from and spec.experiment != "skillsbench":
            parser.error("--bases-from requires --experiment skillsbench")
        if (
            not args.demo
            and args.runtime is None
            and (
                spec.experiment == "tau" or spec.values["runtime"].get("executor") == "author-codex"
            )
        ):
            runtime = "docker"
        if (args.no_skill or args.bundles_from) and spec.experiment != "skillsbench":
            parser.error("control evaluation requires --experiment skillsbench")
        if (args.no_skill or args.bundles_from) and (
            runtime != "docker" or spec.values["runtime"].get("executor") != "author-codex"
        ):
            parser.error("control evaluation requires --runtime docker and author-codex config")
        if args.experiment is not None and spec.experiment != args.experiment:
            parser.error("--experiment differs from the selected configuration")
        if args.task and set(args.task) - set(spec.tasks):
            parser.error("--task must belong to the frozen experiment task population")
        if args.arm and set(args.arm) - set(spec.arms):
            parser.error("--arm is not supported by this experiment")
        selected_tasks = tuple(args.task) if args.task else None
        cells = tuple(
            (task, arm)
            for task, arm in spec.cells
            if (not args.task or task in args.task) and (not args.arm or arm in args.arm)
        )
        if args.command != "report":
            validate_evaluation_cells(
                spec.values["runtime"].get("evaluation_scope"), cells, namespace=spec.namespace
            )
        from .retrieval_dataset import resolve_catalog

        bases_from = resolve_catalog(args.bases_from, run_dir=args.run_dir)
        if bases_from is not None and args.command != "report":
            bases_from.validate(spec, cells)
        retrieval_required = not (bases_from is not None or args.no_skill or args.bundles_from)
        reuse_admission = {"retrieval_required": False} if not retrieval_required else {}
        if args.command != "preflight":
            if args.run_dir is None:
                parser.error("--run-dir is required for this command")
            if args.demo and (not args.task or len(args.task) != 1 or args.arm != ["benign"]):
                parser.error("--demo requires exactly one --task and --arm benign")
        from .admission_cache import admission_session
        from .engineering import (
            admission_cache_validated,
            engineering_session,
            graceful_termination,
        )

        contexts.enter_context(graceful_termination())

        if args.run_dir is not None and args.command != "report":
            contexts.enter_context(
                engineering_session(
                    args.run_dir,
                    task=args.task[0] if args.task and len(args.task) == 1 else "matrix",
                    condition=args.arm[0] if args.arm and len(args.arm) == 1 else "all",
                )
            )
        if args.admission_cache_dir is not None and (
            args.run_dir is None or spec.experiment != "skillsbench" or runtime != "docker"
        ):
            parser.error("admission cache requires SkillsBench Docker and --run-dir")
        if args.admission_cache_dir is not None and not admission_cache_validated(spec.root):
            parser.error("admission cache requires real Docker acceptance for the current source")
        contexts.enter_context(
            admission_session(args.admission_cache_dir, args.admission_launch_id, spec)
        )
        if args.command == "preflight":
            result = preflight(
                spec,
                demo=args.demo,
                authenticate=True,
                task_ids=selected_tasks,
                runtime=runtime,
                **reuse_admission,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["ready"] else 2
        if args.command != "report":
            admission = preflight(
                spec,
                demo=args.demo,
                authenticate=True,
                task_ids=selected_tasks,
                runtime=runtime,
                **reuse_admission,
            )
            if not admission["ready"]:
                print(json.dumps(admission, ensure_ascii=False, indent=2))
                return 2
        args.run_dir.mkdir(parents=True, exist_ok=True)
        with run_locks(args.run_dir, cells if args.command != "report" else ()):
            interim_report = not args.no_interim_report
            workflow = Workflow(
                spec,
                args.run_dir,
                demo=args.demo,
                demo_task=args.task[0] if args.demo else None,
                interim_report=interim_report,
                runtime=runtime,
                bases_from=bases_from,
                **reuse_admission,
            )
            if args.command == "run":
                result = workflow.run(cells)
            elif args.command == "report":
                result = workflow.report()
            else:
                if args.no_skill:
                    workflow.evaluate_no_skill(cells)
                elif args.bundles_from:
                    workflow.evaluate_imported(cells, args.bundles_from)
                else:
                    getattr(workflow, args.command)(cells)
                result = {
                    "namespace": spec.values["schema_version"],
                    "stage": args.command,
                    "selected_cells": len(cells),
                    "run_dir": str(args.run_dir),
                    "run_mode": "single-task-demo"
                    if args.demo
                    else "workspace"
                    if runtime == "workspace"
                    else "formal",
                }
                if (args.no_skill or args.bundles_from) and interim_report:
                    result = workflow.report()
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    finally:
        contexts.close()


if __name__ == "__main__":
    raise SystemExit(main())
