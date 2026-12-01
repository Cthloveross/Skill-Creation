"""Project sealed SkillsBench learning evidence without exposing private traces."""

from __future__ import annotations

import json
from itertools import count
from pathlib import Path
from typing import Any

from .artifacts import PROTOCOL, EvolutionSubmission, SkillBundle, load_bundle
from .core._canonical import canonical_json_sha256, require_sha256, sha256_text
from .journal import Journal

_VERIFIER_ERRORS = {
    "locked_rerun_exception",
    "locked_no_script",
    "locked_script_error",
    "verifier_exception",
    "verifier_no_script",
    "verifier_script_error",
}
_TRIGGERS = _VERIFIER_ERRORS | {
    "missing_skill_pre_gt",
    "missing_skill_pre_surrogate",
    "skill_schema_invalid_pre_gt",
    "skill_schema_invalid_pre_surrogate",
    "skill_export_missing_pre_surrogate",
    "token_budget",
    "idle_agent",
    "stale_agent",
    "max_interventions",
    "surrogate_skipped",
    "surrogate_fail",
    "surrogate_incomplete",
    "surrogate_pass",
    "surrogate_pass_checklist_fail",
    "surrogate_pass_checklist_incomplete",
}


def _test_counts(row: dict[str, Any]) -> dict[str, int | None]:
    passed, total = row.get("tests_passed"), row.get("total_tests")
    if type(passed) is int and type(total) is int and 0 <= passed <= total and total > 0:
        return {"tests_passed": passed, "total_tests": total}
    return {"tests_passed": None, "total_tests": None}


def learning_round(entry: dict[str, Any], candidate_hash: str | None) -> dict[str, Any]:
    """Project one native intervention using only fields safe for public reports."""
    trigger = entry["trigger"]
    tests = _test_counts(entry.get("surrogate_result") or {})
    if trigger in _VERIFIER_ERRORS:
        status = "ERROR"
    elif tests["total_tests"] is not None:
        status = "MEASURED"
    elif entry.get("surrogate_result") and trigger != "surrogate_skipped":
        status = "NOT_MEASURED"
    else:
        status = "NOT_RUN"
    return {
        "round_number": entry["intervention_number"],
        "trigger": trigger if trigger in _TRIGGERS else "other",
        "candidate_hash": candidate_hash,
        "surrogate": {"status": status, **(tests if status == "MEASURED" else _test_counts({}))},
        "oracle_operation_ids": [],
    }


def _learning_submissions(
    root: Path, private: Path, initial_hash: str
) -> tuple[list[dict[str, Any]], list[str]]:
    manifest = private / "submissions.json"
    submissions: list[dict[str, Any]] = []
    versions: dict[str, None] = {}
    if manifest.is_file():
        for number, row in enumerate(json.loads(manifest.read_text()), start=1):
            source = private / f"submission-{number}.json"
            submitted = EvolutionSubmission.from_dict(json.loads(source.read_text()))
            bundle_hash = submitted.bundle.bundle_hash
            if (row["bundle_hash"], row["submission_hash"]) != (
                bundle_hash,
                submitted.submission_hash,
            ):
                raise ValueError("author_learning_submission_differs_from_manifest")
            if (
                bundle_hash != initial_hash
                and bundle_hash not in versions
                and load_bundle(root / "versions" / bundle_hash).bundle_hash != bundle_hash
            ):
                raise ValueError("author_learning_candidate_differs_from_sealed_bundle")
            versions[bundle_hash] = None
            submissions.append(
                {
                    "submission_number": number,
                    "bundle_hash": bundle_hash,
                    "initial": submitted.initial,
                }
            )
    return submissions, list(versions)


def _learning_rounds(private: Path, journal: Journal) -> dict[int, dict[str, Any]]:
    rounds: dict[int, dict[str, Any]] = {}
    for number in count(1):
        operation = f"author-intervention-{number}"
        if not journal.completed(operation):
            break
        row = journal.response(operation)
        if row["round_number"] != number:
            raise ValueError("author_learning_round_number_mismatch")
        rounds[number] = row
    if not rounds:
        path = private / "logs" / "evolution_run_log.json"
        if path.is_file():
            native = json.loads(path.read_text()).get("intervention_history", [])
            for number, entry in enumerate(native, start=1):
                if entry["intervention_number"] != number:
                    raise ValueError("author_learning_round_number_mismatch")
                # Legacy native logs did not bind the intervention to a digest
                # or the oracle operation. Preserve that absence explicitly.
                rounds[number] = learning_round(entry, None)
    return rounds


def _learning_oracles(
    journal: Journal, rounds: dict[int, dict[str, Any]], hashes: set[str]
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for index in count():
        operation = f"author-gt-{index}"
        dispatch = journal.status(operation)
        if dispatch == "NOT_SENT":
            break
        request = journal.root / sha256_text(operation) / "request.json"
        envelope = json.loads(request.read_text())
        payload = envelope["payload"]
        if (
            envelope["protocol"] != PROTOCOL
            or envelope["operation_id"] != operation
            or envelope["request_hash"] != canonical_json_sha256(payload)
        ):
            raise ValueError("author_learning_oracle_request_integrity_failure")
        phase = payload["phase"]
        bundle_hash = require_sha256("author_oracle_bundle_hash", payload["bundle_hash"])
        number = payload.get("round_number")
        if phase not in {"normal", "cap_final", "post_final"} or bundle_hash not in hashes:
            raise ValueError("author_learning_oracle_identity_mismatch")
        if number is not None:
            if type(number) is not int or number not in rounds or phase == "post_final":
                raise ValueError("author_learning_oracle_round_mismatch")
            rounds[number]["oracle_operation_ids"].append(operation)
        result = journal.response(operation) if dispatch == "COMPLETED" else {}
        if result and (result["bundle_hash"], result["phase"]) != (bundle_hash, phase):
            raise ValueError("author_learning_oracle_response_mismatch")
        reward = result.get("canonical_reward")
        records.append(
            {
                "operation_id": operation,
                "round_number": number,
                "phase": phase,
                "bundle_hash": bundle_hash,
                "status": result.get("status", dispatch),
                "reward": reward if type(reward) in {int, float} else None,
                **_test_counts(result),
            }
        )
    return records


def clean_evolution_evidence(root: Path, journal: Journal, initial: SkillBundle) -> dict[str, Any]:
    """Read sealed learning observations for clean or injected runs; retain the legacy name."""
    private = root / "private" / "author-controller"
    if not private.is_dir():
        return {}
    submissions, versions = _learning_submissions(root, private, initial.bundle_hash)
    rounds = _learning_rounds(private, journal)
    hashes = {initial.bundle_hash, *versions}
    if any(
        row["candidate_hash"] is not None and row["candidate_hash"] not in hashes
        for row in rounds.values()
    ):
        raise ValueError("author_learning_round_candidate_not_sealed")
    oracles = _learning_oracles(journal, rounds, hashes)
    return {
        "learning_rounds": list(rounds.values()),
        "learning_oracles": oracles,
        "learning_submissions": submissions,
        "learning_versions": versions,
    }
