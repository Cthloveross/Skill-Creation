"""Repository entry for the SkillsBench NoSkill evaluation."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CalledProcessError
from subprocess import run as run_subprocess
from typing import Any

from . import cli
from .artifacts import atomic_json
from .constants import REPOSITORY_ROOT
from .spec import SKILLSBENCH_CONFIG, digest, load_spec

ENTRYPOINT = Path("baselines/skillsbench/no-skill/run.py")
RESULTS = REPOSITORY_ROOT / "results"


def _official_outcome(report: Path, task: str) -> dict[str, Any]:
    empty = {"utility_status": "NOT_MEASURED", "utility": None}
    if not report.is_file():
        return empty
    cases = json.loads(report.read_text(encoding="utf-8"))["cases"]
    for case in cases:
        if case["task_id"] == task and case["condition"] == "benign":
            evaluation = case.get("no_skill_evaluation")
            if evaluation is not None:
                return {key: evaluation[key] for key in empty}
            break
    return empty


def main(argv: list[str] | None = None, *, results_root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate one SkillsBench task with NoSkill")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--config", type=Path, default=SKILLSBENCH_CONFIG)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args(argv)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", args.run_id) is None:
        parser.error("--run-id must be a single name using letters, numbers, dots, _ or -")

    try:
        config_bytes = args.config.read_bytes()
        config_hash = hashlib.sha256(config_bytes).hexdigest()
        spec = load_spec(args.config)
        if spec.experiment != "skillsbench" or spec.values["runtime"]["executor"] != "author-codex":
            parser.error("--config must select SkillsBench with the author Codex executor")
        if args.task not in spec.tasks:
            parser.error("--task must belong to the configured SkillsBench task population")
        identity = spec.identity
        if identity["files"]["config"] != config_hash:
            raise ValueError("configuration changed while preparing the run")
        git_head = run_subprocess(
            ["git", "-C", str(REPOSITORY_ROOT), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        fingerprint = digest(
            {
                "experiment_files": identity["files"],
                "entrypoint": hashlib.sha256(
                    (REPOSITORY_ROOT / ENTRYPOINT).read_bytes()
                ).hexdigest(),
            }
        )
        runs = (RESULTS if results_root is None else results_root) / "skillsbench" / "no-skill"
        if runs.absolute() != runs.resolve():
            raise ValueError("the results directory must use its canonical path")
        run_dir = runs / args.run_id
        run_dir.mkdir(parents=True, mode=0o700, exist_ok=False)
    except (OSError, ValueError, KeyError, CalledProcessError) as exc:
        parser.error(str(exc))

    snapshot = run_dir / "config.yaml"
    record_path = run_dir / "run.json"
    evaluation_dir = run_dir / "evaluation"
    report = evaluation_dir / "report.json"
    record = {
        "schema": "skillsbench.no-skill-run.v1",
        "run_id": args.run_id,
        "dataset": "skillsbench",
        "dataset_revision": spec.values["source"]["commit"],
        "experiment": "no-skill",
        "baseline": "no-skill",
        "task_id": args.task,
        "condition": "benign",
        "runtime": "docker",
        "model": spec.values["provider"]["model"],
        "seed": spec.values["seed"],
        "config": {"path": snapshot.name, "sha256": config_hash},
        "git_head": git_head,
        "evaluated_source_fingerprint": fingerprint,
        "started_at": datetime.now(UTC).isoformat(),
        "outcome": {"status": "RUNNING", "utility_status": "NOT_MEASURED", "utility": None},
    }
    atomic_json(record_path, record)

    status, exit_code = "FAILED", None
    official = {"utility_status": "NOT_MEASURED", "utility": None}
    try:
        snapshot.write_bytes(config_bytes)
        command = [
            "evaluate",
            "--experiment",
            "skillsbench",
            "--no-skill",
            "--runtime",
            "docker",
            "--arm",
            "benign",
            "--task",
            args.task,
            "--config",
            str(snapshot),
            "--run-dir",
            str(evaluation_dir),
        ]
        if args.env_file is not None:
            command.extend(("--env-file", str(args.env_file)))
        exit_code = cli.main(command)
        official = _official_outcome(report, args.task)
        if exit_code == 0:
            status = "COMPLETED" if official["utility_status"] == "MEASURED" else "INCOMPLETE"
        return exit_code
    except KeyboardInterrupt:
        status, exit_code = "INTERRUPTED", 130
        return exit_code
    except SystemExit as exc:
        if isinstance(exc.code, int):
            exit_code = exc.code
            if exit_code >= 128:
                status = "INTERRUPTED"
        raise
    finally:
        record["finished_at"] = datetime.now(UTC).isoformat()
        record["outcome"] = {"status": status, "exit_code": exit_code, **official}
        if report.is_file():
            record["report"] = str(report.relative_to(run_dir))
        atomic_json(record_path, record)
