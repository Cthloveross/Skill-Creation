from pathlib import Path

import pytest
from tau_skill_evolution import cli, model, workflow
from tau_skill_evolution.constants import (
    BASELINES_ROOT,
    DATASETS_ROOT,
    PACKAGE_ROOT,
    REPOSITORY_ROOT,
)
from tau_skill_evolution.runtime_controls import RuntimeControls, RuntimeGenerationSettings
from tau_skill_evolution.spec import DEFAULT_CONFIG, SKILLSBENCH_CONFIG, load_spec


def test_runtime_resolves_shared_package_and_legacy_dependencies():
    spec = load_spec()
    assert PACKAGE_ROOT == REPOSITORY_ROOT / "src" / "tau_skill_evolution"
    assert all(
        Path(module.__file__).resolve().is_relative_to(PACKAGE_ROOT)
        for module in (cli, model, workflow)
    )
    assert spec.upstream.is_relative_to(spec.root / "data")
    embedding = (spec.root / spec.values["embedding"]["vllm"]).resolve()
    assert embedding.is_relative_to(spec.root / "data" / "embedding")
    assert (spec.root / "configs" / "upstream-manifest.json").is_file()
    assert (spec.root / "configs" / "upstream-checkout-manifest.json").is_file()


def test_repository_has_canonical_resources_and_nonduplicating_legacy_paths():
    root = load_spec().root
    package_alias = root / "src/tau_skill_evolution"
    assert package_alias.is_symlink() and package_alias.resolve() == PACKAGE_ROOT
    for config in (DEFAULT_CONFIG, SKILLSBENCH_CONFIG):
        assert config.is_relative_to(BASELINES_ROOT)
        assert (root / "configs" / config.name).resolve() == config
    assert (root / "configs/upstream-manifest.json").resolve() == (
        DATASETS_ROOT / "tau-knowledge/upstream-manifest.json"
    )
    assert (root / "data/skillsbench/public-manifest.json").resolve() == (
        DATASETS_ROOT / "skillsbench/public-manifest.json"
    )
    assert (root / "data/skillsbench/corpus/manifest.json").resolve() == (
        DATASETS_ROOT / "skillsbench/corpus/manifest.json"
    )


def test_runtime_controls_reject_unsupported_gpt_reasoning_effort():
    with pytest.raises(ValueError):
        RuntimeGenerationSettings("minimal", 1024)


def test_runtime_controls_roundtrip_optional_output_limits():
    value = {
        "agent": {"reasoning_effort": "medium", "max_output_tokens": None},
        "user": {"reasoning_effort": "none", "max_output_tokens": None},
        "max_input_tokens": 1000,
        "assistant_completion_budget": None,
    }
    assert RuntimeControls.from_dict(value).to_dict() == value


@pytest.mark.parametrize("invalid", [0, -1, True, 1.5, "unlimited"])
def test_runtime_controls_optional_output_limits_still_reject_invalid_values(invalid):
    with pytest.raises(ValueError, match="max_output_tokens"):
        RuntimeGenerationSettings("medium", invalid)
    with pytest.raises(ValueError, match="assistant_completion_budget"):
        RuntimeControls(
            RuntimeGenerationSettings("medium", None),
            RuntimeGenerationSettings("none", None),
            1000,
            invalid,
        )
