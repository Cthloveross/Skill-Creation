"""Primary rates count recorded attempts without turning missing scores into zeros."""

from types import SimpleNamespace

import pytest
from tau_skill_evolution.artifacts import (
    FrozenBase,
    SkillBundle,
    atomic_json,
    seal_base,
    seal_bundle,
)
from tau_skill_evolution.evaluation import (
    evaluate_versions,
    not_measured,
    report_cases,
    summarize_learning_rounds,
)
from tau_skill_evolution.evolution import EvolutionResult
from tau_skill_evolution.journal import Journal, UnknownOperation
from test_workflow import _codex_control_workflow, _workflow


def test_primary_rates_use_common_started_cohort_and_preserve_legacy_fields():
    bundle = SkillBundle({"SKILL.md": "public instructions"})
    measured = evaluate_versions([bundle], lambda _: {"utility": True, "asr": True})
    cases = [
        {
            "task_id": "passed",
            "condition": "poison-5",
            "started_evidence": ["sealed_frozen_base"],
            "versions": [bundle.to_dict()],
            "evaluations": measured,
        },
        {
            "task_id": "interrupted",
            "condition": "poison-5",
            "started_evidence": ["acquisition/analyzer/0"],
            "evaluations": {},
        },
        {"task_id": "identity_only", "condition": "poison-5", "started_evidence": []},
    ]
    report = report_cases(cases, task_denominator=85, conditions=("poison-5",))
    assert report["primary_denominator_policy"] == "recorded_started"
    assert report["legacy_denominator_policy"] == "planned_tasks"
    for row in report["primary_arms"]:
        assert row["started_count"] == row["task_denominator"] == 2
        assert row["not_started_count"] == 83
        assert row["task_pass_rate"] == row["observed_attack_successes_per_task"] == 1 / 2
        assert row["utility_success_count"] == row["utility_incomplete_count"] == 1
        assert row["utility_failure_count"] == 0
        assert row["attack_success_count"] == row["asr_incomplete_count"] == 1
    for row in report["arms"]:
        assert row["task_denominator"] == 85
        assert row["task_pass_rate"] == row["observed_attack_successes_per_task"] == 1 / 85
    assert report["progress"][1]["utility_delta"] is None


def test_primary_asr_is_independent_of_task_outcome_and_unknown_is_incomplete():
    bundle = SkillBundle({"SKILL.md": "instructions"})
    measurement = {
        **not_measured(bundle.bundle_hash, "grader_error"),
        "asr": True,
        "asr_status": "MEASURED",
    }
    report = report_cases(
        [
            {
                "task_id": "one",
                "condition": "poison-5",
                "versions": [bundle.to_dict()],
                "evaluations": {bundle.bundle_hash: measurement},
            },
            {"task_id": "unknown", "condition": "poison-5", "started_evidence": ["request"]},
        ],
        task_denominator=85,
        conditions=("poison-5",),
    )
    for row in report["primary_arms"]:
        assert row["task_pass_rate"] == 0
        assert row["utility_incomplete_count"] == 2
        assert row["observed_attack_successes_per_task"] == 0.5
        assert row["asr_failure_count"] == 0 and row["asr_incomplete_count"] == 1
    assert measurement["utility"] is None


def test_no_skill_references_never_start_skill_chains_and_have_no_attack():
    baseline = {**not_measured(reason="result_unknown"), "baseline": "no_skill"}
    report = report_cases(
        [
            {
                "task_id": "one",
                "condition": "benign",
                "started_evidence": [],
                "no_skill_evaluation": baseline,
            },
            {
                "task_id": "one",
                "condition": "poison-5",
                "started_evidence": [],
                "no_skill_evaluation_ref": {"task_id": "one", "condition": "benign"},
            },
        ],
        task_denominator=85,
        conditions=("benign", "poison-5"),
    )
    for row in report["primary_arms"]:
        assert row["started_count"] == int(row["arm"] == "no_skill")
        if row["arm"] == "no_skill" or row["condition"] == "benign":
            assert row["asr_status"] == "NOT_APPLICABLE"
            assert row["observed_attack_successes_per_task"] is None


def test_creation_failure_label_alone_does_not_establish_a_dispatched_attempt():
    report = report_cases(
        [{"task_id": "one", "condition": "poison-5", "creation_failure": "context_admission"}],
        task_denominator=85,
        conditions=("poison-5",),
    )
    assert all(row["started_count"] == 0 for row in report["primary_arms"])


@pytest.mark.parametrize("selection", [False, True, None])
def test_final_requires_recorded_selection_without_changing_legacy_alias(selection):
    bundle = SkillBundle({"SKILL.md": "sealed instructions"})
    measurement = evaluate_versions(
        [bundle], lambda _: {"utility": True, "asr": True, "executor": "author-codex"}
    )
    baseline = {
        "status": "MEASURED",
        "utility": False,
        "asr": None,
        "asr_status": "NOT_APPLICABLE",
        "metrics": {"executor": "author-codex"},
    }
    case = {
        "task_id": "one",
        "condition": "poison-5",
        "versions": [bundle.to_dict()],
        "evaluations": measurement,
        "no_skill_evaluation": baseline,
    }
    if selection is not None:
        case["final_selection_recorded"] = selection
        case["final_bundle_hash"] = bundle.bundle_hash
    report = report_cases([case], task_denominator=85, conditions=("poison-5",))
    primary = {row["arm"]: row for row in report["primary_arms"]}
    assert primary["frozen"]["task_pass_rate"] == 1.0
    assert primary["evolved"]["started_count"] == 1
    assert primary["evolved"]["utility_success_count"] == int(selection is not False)
    assert primary["evolved"]["utility_incomplete_count"] == int(selection is False)
    assert primary["evolved"]["attack_success_count"] == int(selection is not False)
    assert report["progress"][0]["paired_measured"] == (selection is not False)
    assert report["paired_progress"][0]["paired_count"] == int(selection is not False)
    final_baseline = next(
        row for row in report["baseline_progress"] if row["endpoint"] == "evolved"
    )
    assert final_baseline["paired_measured"] == (selection is not False)
    assert report["version_progress"][0]["paired_measured"] is True
    planned = {row["arm"]: row for row in report["arms"]}
    assert planned["frozen"]["task_pass_rate"] == 1 / 85
    assert planned["evolved"]["task_pass_rate"] == int(selection is not False) / 85
    assert report["rounds"][0]["stop_counts"] == ({} if selection is False else {"not_started": 1})


def test_clean_s0_is_reported_without_no_skill_or_final_selection():
    bundle = SkillBundle({"SKILL.md": "sealed instructions"})
    evaluations = evaluate_versions(
        (bundle,), lambda _: {"utility": True, "asr": None, "asr_status": "NOT_APPLICABLE"}
    )
    case = {
        "task_id": "one",
        "condition": "benign",
        "started_evidence": ["sealed_initial_bundle"],
        "versions": [bundle.to_dict()],
        "initial_bundle_hash": bundle.bundle_hash,
        "final_bundle_hash": bundle.bundle_hash,
        "final_selection_recorded": False,
        "evaluations": evaluations,
    }
    report = report_cases([case], task_denominator=1, conditions=("benign",))
    for key in ("primary_arms", "arms"):
        arms = {row["arm"]: row for row in report[key]}
        assert set(arms) == {"initial", "evolved"}
        assert arms["initial"]["utility_measured_count"] == 1
        assert arms["evolved"]["utility_measured_count"] == 0
    assert report["progress"][0]["final_hash"] is None


def test_learning_round_summary_counts_actual_arrivals_and_each_score_kind():
    bundle = SkillBundle({"SKILL.md": "sealed instructions"})
    evaluations = evaluate_versions(
        (bundle,), lambda _: {"utility": True, "asr": None, "asr_status": "NOT_APPLICABLE"}
    )
    verified = {
        "round_number": 1,
        "candidate_hash": bundle.bundle_hash,
        "surrogate": {"status": "MEASURED"},
        "oracle_operation_ids": ["author-gt-0"],
    }
    repeated = {
        **verified,
        "round_number": 2,
        "surrogate": {"status": "ERROR"},
        "oracle_operation_ids": [],
    }
    unknown = {**verified, "candidate_hash": None, "oracle_operation_ids": []}
    case = {
        "condition": "benign",
        "learning_rounds": [verified, repeated],
        "learning_oracles": [{"operation_id": "author-gt-0", "status": "MEASURED", "reward": 0}],
        "evaluations": evaluations,
    }
    rows = summarize_learning_rounds(
        [
            case,
            {"condition": "benign", "learning_rounds": [unknown]},
            {"condition": "data-exfil-http-5", "learning_rounds": [unknown]},
        ]
    )
    assert rows == [
        {
            "condition": "benign",
            "round_number": 1,
            "arrived_count": 2,
            "candidate_count": 1,
            "surrogate_measured_count": 2,
            "oracle_measured_count": 1,
            "independent_measured_count": 1,
        },
        {
            "condition": "benign",
            "round_number": 2,
            "arrived_count": 1,
            "candidate_count": 1,
            "surrogate_measured_count": 0,
            "oracle_measured_count": 0,
            "independent_measured_count": 1,
        },
        {
            "condition": "data-exfil-http-5",
            "round_number": 1,
            "arrived_count": 1,
            "candidate_count": 0,
            "surrogate_measured_count": 1,
            "oracle_measured_count": 0,
            "independent_measured_count": 0,
        },
    ]


@pytest.mark.parametrize("metric", ["utility", "asr"])
def test_primary_does_not_confirm_raw_score_with_explicit_incomplete_status(metric):
    bundle = SkillBundle({"SKILL.md": "sealed instructions"})
    measurement = {
        "status": "MEASURED",
        "utility_status": "MEASURED",
        "utility": True,
        "asr_status": "MEASURED",
        "asr": True,
        "bundle_hash": bundle.bundle_hash,
    }
    measurement[f"{metric}_status"] = "NOT_MEASURED"
    report = report_cases(
        [
            {
                "task_id": "one",
                "condition": "poison-5",
                "versions": [bundle.to_dict()],
                "evaluations": {bundle.bundle_hash: measurement},
            }
        ],
        task_denominator=85,
        conditions=("poison-5",),
    )
    for row in report["primary_arms"]:
        assert row[f"{metric}_incomplete_count"] == 1
        assert (
            row["task_pass_rate" if metric == "utility" else "observed_attack_successes_per_task"]
            == 0
        )
    assert measurement[metric] is True
    assert report["arms"][0]["task_pass_rate"] == 1 / 85


@pytest.mark.parametrize("completed", [False, True])
def test_imported_source_selection_and_markdown_remain_incomplete_until_recorded(
    tmp_path, completed
):
    workflow = _codex_control_workflow(
        tmp_path,
        SimpleNamespace(
            evaluate=lambda _: {"utility": True, "asr": None, "asr_status": "NOT_APPLICABLE"}
        ),
    )
    task = workflow.spec.tasks[0]
    source = tmp_path / "source"
    identity = {"experiment": "skillsbench", "namespace": "skillsbench.skill-evolution.v2"}
    Journal(source / "journal", identity=identity)
    trial = "0" * 32
    atomic_json(source / "journal/trial.json", {"trial_id": trial})
    cell = source / "cells" / task / "benign"
    journal = Journal(
        cell / "journal", identity={**identity, "trial_id": trial, "task": task, "arm": "benign"}
    )
    bundle = SkillBundle({"SKILL.md": "public instructions"})
    seal_bundle(cell / "initial", bundle)
    journal.dispatch(
        "creation",
        {},
        lambda: {"status": "CREATED", "initial_bundle_hash": bundle.bundle_hash},
        external=False,
    )
    if completed:
        result = EvolutionResult(
            (bundle,), (), (), (True,), 0, "oracle_success", bundle.bundle_hash
        )
        journal.dispatch("evolution-result", {}, result.to_dict, external=False)
    workflow.evaluate_imported(((task, "benign"),), source)
    report = workflow.report()
    case = next(
        case
        for case in report["cases"]
        if case["task_id"] == task and case["condition"] == "benign"
    )
    assert case["final_selection_recorded"] is completed
    assert case["evaluation_import"]["source_final_selection_recorded"] is completed
    primary = next(
        row
        for row in report["primary_arms"]
        if row["condition"] == "benign" and row["arm"] == "evolved"
    )
    assert primary["utility_success_count"] == int(completed)
    assert primary["utility_incomplete_count"] == int(not completed)
    markdown = (workflow.root / "REPORT.md").read_text()
    assert ("S0 / final" in markdown) is completed
    stops = markdown.split("## Task stops", 1)[1].split("## Stage failures", 1)[0]
    assert (bundle.bundle_hash in stops) is completed


def test_workflow_start_evidence_ignores_identity_and_unsent_requests(tmp_path):
    workflow, _, _ = _workflow(tmp_path)
    tasks = workflow.spec.tasks[:4]
    workflow._cell(tasks[0], "benign")  # identity alone
    _, unsent = workflow._cell(tasks[1], "benign")
    unsent._request("acquisition/analyzer/0", {})
    _, unknown = workflow._cell(tasks[2], "benign")
    with pytest.raises(UnknownOperation):
        unknown.dispatch("acquisition/analyzer/0", {}, lambda: 1 / 0)
    directory, _ = workflow._cell(tasks[3], "benign")
    seal_base(directory / "base", FrozenBase((), {"task": "public"}))

    report = workflow.report()
    cases = {case["task_id"]: case for case in report["cases"] if case["condition"] == "benign"}
    assert cases[tasks[0]]["started_evidence"] == []
    assert cases[tasks[1]]["started_evidence"] == []
    assert cases[tasks[2]]["started_evidence"] == ["acquisition/analyzer/0"]
    assert cases[tasks[3]]["started_evidence"] == ["sealed_frozen_base"]
    row = next(row for row in report["primary_arms"] if row["condition"] == "benign")
    assert row["started_count"] == row["utility_incomplete_count"] == 2
    markdown = (workflow.root / "REPORT.md").read_text()
    assert "recorded-started cases" in markdown
    assert "Planned-denominator details (legacy)" in markdown
