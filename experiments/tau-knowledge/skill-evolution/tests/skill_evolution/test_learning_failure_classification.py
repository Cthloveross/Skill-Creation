"""Learning failures distinguish typed model evidence without changing dispatch semantics."""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from tau_skill_evolution.container import ContainerUnavailable
from tau_skill_evolution.journal import UnknownOperation
from tau_skill_evolution.model import InputTokenBudgetExceeded, ModelClientError
from tau_skill_evolution.workflow import _learning_failure_classification
from test_workflow import _workflow


@pytest.mark.parametrize(
    "code,status,expected",
    [
        (
            "http_error",
            400,
            {
                "failure_component": "provider",
                "provider_error_code": "http_error",
                "provider_http_status": 400,
            },
        ),
        (
            "provider_http_error",
            503,
            {
                "failure_component": "provider",
                "provider_error_code": "provider_http_error",
                "provider_http_status": 503,
            },
        ),
        (
            "provider_stream_failed",
            None,
            {"failure_component": "provider", "provider_error_code": "provider_stream_failed"},
        ),
        (
            "transport_error",
            None,
            {"failure_component": "provider", "provider_error_code": "transport_error"},
        ),
        (
            "codex_plan_quota_unavailable",
            403,
            {"failure_component": "model", "model_error_code": "codex_plan_quota_unavailable"},
        ),
        (
            "input_token_budget_exceeded",
            None,
            {"failure_component": "model", "model_error_code": "input_token_budget_exceeded"},
        ),
    ],
)
def test_typed_classification_uses_only_machine_metadata(code, status, expected):
    error = ModelClientError(code, "PRIVATE_PROMPT_AND_PROVIDER_BODY", status=status)
    assert _learning_failure_classification(error) == expected


@pytest.mark.parametrize("status", [True, "400", 0, 600, None])
def test_provider_http_status_requires_a_valid_integer(status):
    result = _learning_failure_classification(
        ModelClientError("http_error", "private", status=status)
    )
    assert result == {"failure_component": "provider", "provider_error_code": "http_error"}


def test_untrusted_text_attributes_and_masked_context_do_not_implicate_provider():
    error = RuntimeError("provider_http_error 400 PRIVATE_PROMPT")
    error.code = "provider_http_error"
    error.status = 400
    assert _learning_failure_classification(error) == {}
    unsafe = ModelClientError("provider_error: PRIVATE_PROMPT", "private", status=400)
    assert _learning_failure_classification(unsafe) == {"failure_component": "model"}
    environment = ContainerUnavailable("private environment cleanup diagnostic")
    environment.__context__ = ModelClientError("provider_http_error", "private", status=400)
    assert _learning_failure_classification(environment) == {}
    suppressed = UnknownOperation("private wrapper")
    suppressed.__context__ = environment.__context__
    suppressed.__suppress_context__ = True
    assert _learning_failure_classification(suppressed) == {}
    cycle = RuntimeError("private wrapper")
    cycle.__cause__ = cycle
    assert _learning_failure_classification(cycle) == {}


@pytest.mark.parametrize(
    "error,component,code,status",
    [
        (
            ModelClientError("http_error", "PRIVATE_PROVIDER_BODY", status=400),
            "provider",
            "http_error",
            400,
        ),
        (
            ModelClientError("provider_stream_failed", "PRIVATE_PROVIDER_BODY"),
            "provider",
            "provider_stream_failed",
            None,
        ),
        (InputTokenBudgetExceeded(200, 100), "model", "input_token_budget_exceeded", None),
        (
            ContainerUnavailable("skillsbench_episode_cleanup_failed"),
            "environment",
            "skillsbench_episode_cleanup_failed",
            None,
        ),
    ],
)
def test_workflow_classifies_wrapped_failure_without_retry_or_selection(
    tmp_path, monkeypatch, error, component, code, status
):
    workflow, _log, _requests = _workflow(tmp_path, experiment="skillsbench")
    cell = (workflow.spec.tasks[0], "benign")
    workflow.create((cell,))
    _root, journal = workflow._cell(*cell)
    calls = []

    class Adapter:
        @contextmanager
        def evolution_session(self, *args, **kwargs):
            yield SimpleNamespace()

    def fail():
        calls.append("model")
        raise error

    def execute(*args, **kwargs):
        return kwargs["journal"].dispatch(
            "published-author-controller",
            {},
            lambda: journal.dispatch("fixture-model-request", {}, fail),
        )

    workflow.bank_factory = lambda _: Adapter()
    monkeypatch.setattr("tau_skill_evolution.skillsbench_evolution.run_author_evolution", execute)
    with pytest.raises(UnknownOperation) as raised:
        workflow.evolve((cell,))
    assert raised.value.__cause__.__cause__ is error
    assert calls == ["model"]
    assert journal.status("fixture-model-request") == "UNKNOWN"
    assert journal.status("published-author-controller") == "UNKNOWN"
    assert not journal.dispatched("evolution-result")
    failure = journal.response("learning-environment-failure-0")
    assert failure["stage"] == "active"
    assert failure["error_type"] == failure["reason"] == "UnknownOperation"
    assert failure["failure_component"] == component
    assert failure[f"{component}_error_code"] == code
    if status is None:
        assert "provider_http_status" not in failure
    else:
        assert failure["provider_http_status"] == status
    report = workflow.report()
    case = next(row for row in report["cases"] if (row["task_id"], row["condition"]) == cell)
    assert case["stop_reason"] == f"learning_{component}_active_failed"
    assert case["evolution_stop_reason"] == "evolution_not_started"
    assert case["learning_failure"] == case["learning_environment_failure"] == failure
    assert case["failure_component"] == component
    assert case[f"{component}_error_code"] == code
    assert not case["final_selection_recorded"]
    assert len(case["versions"]) == 1
    assert case["evaluations"][case["initial_bundle_hash"]]["utility"] is None
    assert "PRIVATE_PROVIDER_BODY" not in json.dumps(report)
    assert calls == ["model"]
    assert journal.status("fixture-model-request") == "UNKNOWN"
    assert journal.status("published-author-controller") == "UNKNOWN"
