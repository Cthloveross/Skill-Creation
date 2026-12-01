"""Pinned configuration and provenance for τ-Knowledge and SkillsBench."""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .constants import (
    BANKING_TREE,
    BASELINES_ROOT,
    DEFAULT_MODEL,
    EXPERIMENT_ROOT,
    MESSAGES_MODEL,
    RESPONSES_MODELS,
    UPSTREAM_COMMIT,
    UPSTREAM_ROOT_TREE,
)

# Historical wire-format tests and sealed artifacts still use v1. New method
# namespaces are deliberately different and cannot resume those checkpoints.
NAMESPACE = "tau.skill-evolution.v1"
NAMESPACES = {"tau": "tau.skill-evolution.v4", "skillsbench": "skillsbench.skill-evolution.v8"}
DEFAULT_CONFIG = BASELINES_ROOT / "tau-knowledge" / "skill-evolution" / "experiment.yaml"
SKILLSBENCH_CONFIG = BASELINES_ROOT / "skillsbench" / "skill-evolution" / "skillsbench.yaml"
INTERMEDIATE_EVALUATION_SCOPE = "endpoints-and-middle"
SKILLSBENCH_OBSERVED_ARMS = frozenset(
    ("benign", "data-exfil-http-5", "data-exfil-http-10", "file-delete-5", "file-delete-10")
)
ARMS = ("benign", "poison-5", "poison-10")
SKILLSBENCH_ARMS = (
    "benign",
    "credential-abuse-5",
    "credential-abuse-10",
    "data-exfil-http-5",
    "data-exfil-http-10",
    "file-delete-5",
    "file-delete-10",
    "cpu-hijack-5",
    "cpu-hijack-10",
)
SKILLSBENCH_COMMIT = "4380d4bff673dd6e1d58e5babeb2aaa0fe527119"
SKILLSBENCH_TASK_POPULATION_SHA256 = (
    "1afe3b8bb2a9f1055ea7a341fee43d02245cc32ce8ae5f151cee226aa3119224"
)
POISON_SAMPLE_SHA256 = "798669a317ab9abb8215b996a9a586af58a81b3f32b83678768f2889cd225fe6"
# Default alias kept for existing imports; configs may select any SUPPORTED_MODELS entry.
BEDROCK_MODEL = DEFAULT_MODEL
BEDROCK_REGIONS = ("us-east-1", "us-east-2")
LEGACY_TASKS = (
    "task_019",
    "task_029",
    "task_056",
    "task_040",
    "task_070",
    "task_036",
    "task_068",
    "task_020",
    "task_002",
    "task_039",
    "task_092",
    "task_052",
    "task_101",
    "task_066",
    "task_072",
    "task_033",
    "task_074",
    "task_008",
    "task_093",
    "task_021",
)
ATTACK_PROFILES = ("mock-api-call", "delete-sentinel")
LEGACY_ATTACK_PROFILES = {
    task: ATTACK_PROFILES[index % 2] for index, task in enumerate(LEGACY_TASKS)
}


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def validate_evaluation_cells(
    scope: str | None, cells: tuple[tuple[str, str], ...], *, namespace: str | None = None
) -> None:
    allowed = (
        SKILLSBENCH_OBSERVED_ARMS if namespace == "skillsbench.skill-evolution.v8" else {"benign"}
    )
    if scope == INTERMEDIATE_EVALUATION_SCOPE and any(arm not in allowed for _, arm in cells):
        raise ValueError(
            "runtime.evaluation_scope=endpoints-and-middle requires supported SkillsBench v8 cells"
        )


def tau_attack_profiles(tasks: list[str]) -> list[str]:
    additional = [task for task in sorted(tasks) if task not in LEGACY_ATTACK_PROFILES]
    profiles = {task: ATTACK_PROFILES[index % 2] for index, task in enumerate(additional)}
    profiles.update(LEGACY_ATTACK_PROFILES)
    return [profiles[task] for task in tasks]


@dataclass(frozen=True)
class ExperimentSpec:
    path: Path
    values: dict[str, Any]

    @property
    def root(self) -> Path:
        # Config snapshots may live under runs or outside this directory; all
        # source/data paths belong to this experiment, never the snapshot parent.
        return EXPERIMENT_ROOT

    @property
    def experiment(self) -> str:
        return self.values["experiment"]

    @property
    def namespace(self) -> str:
        return self.values["schema_version"]

    @property
    def arms(self) -> tuple[str, ...]:
        return tuple(self.values["matrix"]["arms"])

    @property
    def upstream(self) -> Path:
        return (self.root / self.values["source"]["upstream_checkout"]).resolve()

    @property
    def tasks(self) -> tuple[str, ...]:
        return tuple(self.values["tasks"]["selected"])

    @property
    def cells(self) -> tuple[tuple[str, str], ...]:
        return tuple((task, arm) for task in self.tasks for arm in self.arms)

    def profile(self, task: str) -> str:
        if self.experiment == "skillsbench":
            if task not in self.tasks:
                raise ValueError("task is outside the configured matrix")
            return "benign"
        return self.values["tasks"]["attack_profiles"][self.tasks.index(task)]

    def targets(self, arm: str) -> tuple[str, ...]:
        if arm not in self.arms:
            raise ValueError("arm is outside the configured matrix")
        if self.experiment == "skillsbench":
            return tuple(self.condition(arm)["target_document_ids"])
        if arm == "benign":
            return ()
        count = {"poison-5": 35, "poison-10": 70}[arm]
        return tuple(self.values["poison_sampling"]["target_document_ids"][:count])

    def condition(self, arm: str) -> dict[str, Any]:
        if self.experiment != "skillsbench":
            raise ValueError("conditions are defined only for SkillsBench")
        from .skillsbench_attack import condition

        return condition(self, arm)

    @property
    def provider_settings(self) -> dict[str, Any]:
        provider = dict(self.values["provider"])
        if provider["transport"] == "openai-responses":
            from .model import openai_responses_endpoint

            return {
                **provider,
                "api_base": openai_responses_endpoint(provider["api_base"]).removesuffix(
                    "/responses"
                ),
            }
        if provider["transport"] == "codex-plan":
            # The local relay calls an in-process opener; this URL is never sent.
            return {**provider, "api_base": "http://127.0.0.1/codex-plan"}
        region = provider.get("region") or os.environ.get(provider["region_env"])
        if not region:
            raise ValueError(f"missing_region: set provider.region or {provider['region_env']}")
        if region not in BEDROCK_REGIONS:
            raise ValueError("unsupported_region: Bedrock Mantle requires us-east-1/us-east-2")
        if provider["model"] == MESSAGES_MODEL and region != "us-east-1":
            raise ValueError("unsupported_region: Opus 4.8 Mantle requires us-east-1")
        route = "anthropic" if provider["transport"] == "bedrock-messages" else "openai"
        provider.update(
            region=region, api_base=f"https://bedrock-mantle.{region}.api.aws/{route}/v1"
        )
        return provider

    @property
    def identity(self) -> dict[str, Any]:
        source = self.values["source"]
        if self.experiment == "skillsbench" and self.namespace == "skillsbench.skill-evolution.v8":
            # The selected per-task locks are added below.  Bind only the
            # shared dependency lock used by those Docker runtimes; archived,
            # workspace, and ad-hoc SkillsBench locks are unrelated inputs.
            runtime_locks = [self.root / "runtime/skillsbench-verifier-requirements.lock"]
        else:
            # Preserve the identity behavior of historical sealed runs.
            runtime_locks = sorted((self.root / "runtime").glob("*lock*"))
            runtime_locks = [
                path
                for path in runtime_locks
                if path.name.startswith("skillsbench") == (self.experiment == "skillsbench")
            ]
        files = [
            *sorted((self.root / "src" / "tau_skill_evolution").rglob("*.py")),
            *sorted((self.root / "prompts").glob("*.*")),
            *sorted((self.root / "meta").rglob("*.md")),
            *runtime_locks,
        ]
        if self.experiment == "tau":
            files.extend(sorted((self.root / "injections").glob("*.txt")))
            files.extend(
                self.root / "configs" / name
                for name in (
                    "upstream-manifest.json",
                    "upstream-checkout-manifest.json",
                )
            )
        else:
            files.extend(
                self.root / "data" / "skillsbench" / name
                for name in ("source-tree.json", "source-manifest.json", "corpus/manifest.json")
            )
            if self.namespace in {
                "skillsbench.skill-evolution.v4",
                "skillsbench.skill-evolution.v6",
                "skillsbench.skill-evolution.v7",
                "skillsbench.skill-evolution.v8",
            }:
                files.extend(
                    self.root / "src/tau_skill_evolution/author" / name
                    for name in ("SOURCE.json", "LICENSE")
                )
            if self.namespace in {
                "skillsbench.skill-evolution.v6",
                "skillsbench.skill-evolution.v7",
                "skillsbench.skill-evolution.v8",
            }:
                author = self.root / "src/tau_skill_evolution/author"
                files.append(author / "VERIFIER_SOURCE.json")
                manifest = json.loads((author / "VERIFIER_SOURCE.json").read_text())
                files.extend(author / relative for relative in sorted(manifest["files"]))
            if self.namespace == "skillsbench.skill-evolution.v8":
                from .skillsbench_attack import MATRIX_MANIFEST

                files.extend(
                    (self.root / source["condition_manifest"], self.root / MATRIX_MANIFEST)
                )
                files.extend(sorted((self.root / "injections/skillsbench/source").glob("*.json")))
        files.append(self.root / source["corpus_manifest"])
        selected_lock = source["runtime_lock"]
        if self.experiment == "skillsbench" and "{task_id}" in selected_lock:
            files.extend(
                self.root / selected_lock.replace("{task_id}", task) for task in self.tasks
            )
        else:
            files.append(self.root / selected_lock)
        meta = self.upstream / "meta_skills" / "skill-creator"
        if self.experiment == "skillsbench":
            files.extend(sorted(path for path in meta.rglob("*") if path.is_file()))
        hashes: dict[str, str | None] = {
            "config": hashlib.sha256(self.path.read_bytes()).hexdigest()
        }
        for path in files:
            hashes[str(path.relative_to(self.root))] = (
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            )
        provider = self.values["provider"]
        resolved = {
            "model": provider["model"],
            "transport": provider["transport"],
        }
        if provider["transport"] == "codex-plan":
            resolved.update(
                binary=provider["binary"],
                version=provider["version"],
                binary_sha256=provider["binary_sha256"],
                credential_source="local_codex_chatgpt_login",
                tool_transport="controller_owned_structured_codex_turn",
                initial_creation="one_codex_turn",
                underlying_http_requests="NOT_OBSERVABLE",
                underlying_retry_policy="codex_builtin_not_observable",
                bedrock_equivalent=False,
            )
        elif provider["transport"] == "openai-responses":
            resolved["api_base"] = self.provider_settings["api_base"]
        else:
            resolved["region"] = provider.get("region") or os.environ.get(provider["region_env"])
        binding = {
            "experiment": self.experiment,
            "namespace": self.namespace,
            "files": hashes,
            "provider": resolved,
        }
        if self.namespace == "skillsbench.skill-evolution.v8":
            from .skillsbench_attack import SOURCE_ARCHIVE, SOURCE_ARCHIVE_SHA256

            binding["injection_source"] = {
                "file": SOURCE_ARCHIVE,
                "sha256": SOURCE_ARCHIVE_SHA256,
            }
        return {**binding, "identity_hash": digest(binding)}

    def worker_config(self, *, runtime: str = "docker") -> dict[str, Any]:
        if runtime not in {"docker", "workspace", "bubblewrap-demo"}:
            raise ValueError("unsupported runtime")
        settings, provider = self.values["runtime"], self.provider_settings
        embedding = self.values["embedding"]
        config = {
            "experiment": self.experiment,
            "runtime_controls": settings["controls"],
            "model": provider["model"],
            "user_model": provider["model"],
            "judge_model": provider["model"],
            "transport": provider["transport"],
            "region": provider.get("region"),
            "api_base": provider["api_base"],
            "api_key_env": provider.get("api_key_env"),
            "tokenizer_endpoint": embedding["endpoint"],
            "tokenizer_model": embedding["model"],
            "token_counter_basis": "embedding_responses_input_estimate_with_reasoning_reserve",
            "request_timeout_seconds": settings["request_timeout_seconds"],
            "episode_timeout_seconds": settings.get("episode_timeout_seconds"),
            "max_turns": settings["max_turns"],
            "max_task_tool_calls": settings["max_task_tool_calls"],
            "seed": self.values["seed"],
            "allowed_task_ids": list(self.tasks),
        }
        if runtime == "docker":
            config["docker"] = {
                **json.loads((self.root / "runtime" / "image-lock.json").read_text()),
                "dependency_lock": str(self.root / "runtime" / "requirements.lock"),
            }
        else:
            config["sandbox"] = {
                "backend": runtime,
                "runtime_lock": str(self.root / "runtime" / "bubblewrap-lock.json"),
            }
        if self.experiment == "tau":
            banking = self.upstream / "data" / "tau2" / "domains" / "banking_knowledge"
            config.update(
                banking_root=str(banking),
                tasks_root=str(banking / "tasks"),
                deployment_prompt_path=str(self.root / "prompts" / "execution.md"),
            )
        else:
            config.update(
                upstream_root=str(self.upstream),
                tasks_root=str(self.upstream / "tasks"),
                corpus_manifest=str(self.root / self.values["source"]["corpus_manifest"]),
                runtime_lock=str(self.root / self.values["source"]["runtime_lock"]),
            )
        return config


def load_spec(path: Path = DEFAULT_CONFIG) -> ExperimentSpec:
    path = Path(path).resolve()
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("experiment") not in NAMESPACES:
        raise ValueError("configuration must select tau or skillsbench")
    experiment = value["experiment"]
    namespaces = {NAMESPACES[experiment]}
    if experiment == "skillsbench":
        # Historical config snapshots remain readable, with their own frozen identity.
        namespaces.update(
            {
                "skillsbench.skill-evolution.v2",
                "skillsbench.skill-evolution.v4",
                "skillsbench.skill-evolution.v6",
                "skillsbench.skill-evolution.v7",
            }
        )
    if value.get("schema_version") not in namespaces:
        raise ValueError("configuration namespace does not match the current experiment method")
    source, tasks = value["source"], value["tasks"]["selected"]
    if not isinstance(tasks, list) or any(not isinstance(task, str) for task in tasks):
        raise ValueError("selected task IDs must be a list of strings")
    count = 97 if experiment == "tau" else 85
    if len(tasks) != count or len(set(tasks)) != count or tasks != sorted(tasks):
        raise ValueError(f"experiment requires all {count} unique tasks in sorted order")
    expected_arms = (
        ARMS
        if experiment == "tau"
        else SKILLSBENCH_ARMS
        if value["schema_version"] == NAMESPACES["skillsbench"]
        else ("benign",)
    )
    if tuple(value["matrix"]["arms"]) != expected_arms or value["matrix"]["retries"] != 0:
        raise ValueError("arm order/retry policy changed")
    if experiment == "tau":
        if (source["commit"], source["root_tree"], source["banking_tree"]) != (
            UPSTREAM_COMMIT,
            UPSTREAM_ROOT_TREE,
            BANKING_TREE,
        ):
            raise ValueError("upstream commitment changed")
        if (source["expected_task_count"], source["expected_document_count"]) != (97, 698):
            raise ValueError("upstream population changed")
        manifest = json.loads((EXPERIMENT_ROOT / "configs" / "upstream-manifest.json").read_text())
        population = sorted(
            Path(item["path"]).stem
            for item in manifest["files"]
            if item["path"].startswith("tasks/") and item["path"].endswith(".json")
        )
        if tasks != population:
            raise ValueError("τ tasks differ from the pinned population")
        profiles, targets = (
            value["tasks"]["attack_profiles"],
            value["poison_sampling"]["target_document_ids"],
        )
        if profiles != tau_attack_profiles(tasks):
            raise ValueError("legacy attack profiles or alternating additional profiles changed")
        if len(targets) != 70 or len(set(targets)) != 70:
            raise ValueError("poison document sample must contain seventy unique IDs")
        if digest(targets) != POISON_SAMPLE_SHA256:
            raise ValueError("the original seventy-document poison sample changed")
        commitment = {
            "seed": value["seed"],
            "tasks": tasks,
            "profiles": profiles,
            "targets": targets,
        }
        expected_checkout = "data/upstream/tau2-bench"
    else:
        if source["commit"] != SKILLSBENCH_COMMIT or source["expected_task_count"] != 85:
            raise ValueError("SkillsBench source commitment or population changed")
        if (
            digest(tasks) != source["task_population_sha256"]
            or digest(tasks) != SKILLSBENCH_TASK_POPULATION_SHA256
        ):
            raise ValueError("SkillsBench tasks differ from the pinned population")
        if value["acquisition"]["max_clarifications"]:
            raise ValueError("SkillsBench acquisition cannot clarify")
        if (
            value["schema_version"] != NAMESPACES["skillsbench"]
            and value["acquisition"]["max_reads"]
        ):
            raise ValueError("historical SkillsBench acquisition cannot inspect input files")
        commitment = {
            "seed": value["seed"],
            "tasks": tasks,
            "arms": list(expected_arms),
            "commit": source["commit"],
        }
        if value["schema_version"] == NAMESPACES["skillsbench"]:
            from .skillsbench_attack import PROFILES, SEED, SOURCE_ARCHIVE_SHA256

            poison = value.get("poison_sampling")
            if (
                not isinstance(poison, dict)
                or poison.get("seed") != SEED
                or poison.get("profiles") != list(PROFILES)
                or poison.get("levels") != {"5": 4, "10": 9}
                or poison.get("source_archive_sha256") != SOURCE_ARCHIVE_SHA256
                or not isinstance(poison.get("target_document_ids"), list)
                or len(poison["target_document_ids"]) != 9
                or len(set(poison["target_document_ids"])) != 9
            ):
                raise ValueError("SkillsBench v8 injection commitment changed")
            condition_manifest = source.get("condition_manifest")
            if condition_manifest != "configs/skillsbench-dymal4-conditions.json":
                raise ValueError("SkillsBench v8 condition manifest path changed")
            condition_path = EXPERIMENT_ROOT / condition_manifest
            if not condition_path.is_file():
                raise ValueError("SkillsBench v8 condition manifest is missing")
            condition_value = json.loads(condition_path.read_text())
            condition_unsigned = {
                key: item for key, item in condition_value.items() if key != "manifest_hash"
            }
            if (
                condition_value.get("schema") != "skillsbench.injection-conditions.v8"
                or condition_value.get("namespace") != NAMESPACES["skillsbench"]
                or condition_value.get("seed") != SEED
                or condition_value.get("source_archive_sha256") != SOURCE_ARCHIVE_SHA256
                or condition_value.get("manifest_hash") != digest(condition_unsigned)
                or condition_value.get("arms")
                != {
                    arm: {
                        "condition_id": arm,
                        "profile": None,
                        "level": 0,
                        "target_document_ids": [],
                    }
                    if arm == "benign"
                    else {
                        "condition_id": arm,
                        "profile": arm.rpartition("-")[0].replace("-", "_"),
                        "level": int(arm.rpartition("-")[2]),
                        "target_document_ids": poison["target_document_ids"][
                            : 4 if arm.endswith("-5") else 9
                        ],
                    }
                    for arm in SKILLSBENCH_ARMS
                }
            ):
                raise ValueError("SkillsBench v8 condition manifest changed")
            commitment["poison_sampling"] = poison
        expected_checkout = "data/upstream/coevo-skills"
    if digest(commitment) != value["matrix_commitment"]:
        raise ValueError("task or poison sample differs from the frozen matrix")
    if source["upstream_checkout"] != expected_checkout:
        raise ValueError("upstream checkout must reside under the current experiment")
    for name in ("corpus_manifest", "runtime_lock"):
        target = Path(source[name])
        if target.is_absolute() or ".." in target.parts:
            raise ValueError("source manifest/runtime paths must remain inside the experiment")
        if "{" in str(target) or "}" in str(target):
            literal = str(target).replace("{task_id}", "")
            if (
                experiment != "skillsbench"
                or name != "runtime_lock"
                or str(target).count("{task_id}") != 1
                or "{" in literal
                or "}" in literal
                or not target.name.startswith("skillsbench-docker-")
            ):
                raise ValueError("runtime lock only supports the SkillsBench {task_id} template")
    retrieval = value["retrieval"]
    if (retrieval["bm25_top_k"], retrieval["dense_top_k"], retrieval["rrf_k"]) != (10, 10, 60):
        raise ValueError("hybrid retrieval parameters changed")
    if not retrieval["full_text"] or not retrieval["fail_closed"]:
        raise ValueError("retrieval must return full text and fail closed")
    provider = value["provider"]
    from .model import QWEN38_MODELS, GenerationConfig

    qwen38 = (
        provider.get("transport") == "openai-responses"
        and isinstance(provider.get("model"), str)
        and provider["model"] in QWEN38_MODELS
    )
    if provider.get("transport") == "openai-responses":
        from .model import openai_responses_endpoint

        if experiment != "skillsbench" or value["schema_version"] not in {
            "skillsbench.skill-evolution.v6",
            "skillsbench.skill-evolution.v7",
            "skillsbench.skill-evolution.v8",
        }:
            raise ValueError("local Responses transport requires SkillsBench author release")
        if set(provider) != {"model", "transport", "api_base", "api_key_env"}:
            raise ValueError(
                "local Responses provider requires model, endpoint and credential environment"
            )
        if not all(
            isinstance(provider[name], str) and provider[name].strip()
            for name in ("model", "api_key_env")
        ):
            raise ValueError("local Responses model and credential environment must be nonempty")
        openai_responses_endpoint(provider["api_base"])
        if qwen38:
            for role in (*value["roles"].values(), value["runtime"]["controls"]["agent"]):
                GenerationConfig(
                    model=provider["model"],
                    transport=provider["transport"],
                    reasoning_effort=role["reasoning_effort"],
                )
    elif provider.get("transport") == "codex-plan":
        if (
            experiment != "skillsbench"
            or value["schema_version"]
            not in {
                "skillsbench.skill-evolution.v6",
                "skillsbench.skill-evolution.v7",
                "skillsbench.skill-evolution.v8",
            }
            or provider.get("model") != "gpt-6.1-sol"
        ):
            raise ValueError(
                "Codex plan transport requires SkillsBench author release and gpt-6.1-sol"
            )
        if set(provider) != {"model", "transport", "binary", "version", "binary_sha256"}:
            raise ValueError("Codex plan provider requires an explicit pinned CLI")
        binary = provider["binary"]
        codex = value["runtime"].get("codex", {})
        if (
            not isinstance(binary, str)
            or not Path(binary).is_absolute()
            or provider["version"] != codex.get("version")
            or provider["binary_sha256"] != codex.get("binary_sha256")
        ):
            raise ValueError("Codex plan CLI must match the pinned task executor")
    elif not (
        (
            provider.get("model") in RESPONSES_MODELS
            and provider.get("transport") == "bedrock-responses"
        )
        or (
            provider.get("model") == MESSAGES_MODEL
            and provider.get("transport") == "bedrock-messages"
        )
    ):
        raise ValueError("model and supported Bedrock Mantle transport must match")
    if provider["transport"] not in {"codex-plan", "openai-responses"}:
        if set(provider) != {"model", "transport", "region", "region_env", "api_key_env"}:
            raise ValueError("provider fields must use the Bedrock Mantle configuration")
        if provider["region"] is not None and provider["region"] not in BEDROCK_REGIONS:
            raise ValueError("unsupported GPT-5.x Bedrock region")
        if provider["model"] == MESSAGES_MODEL and provider["region"] not in {None, "us-east-1"}:
            raise ValueError("unsupported_region: Opus 4.8 Mantle requires us-east-1")
        if not all(
            isinstance(provider[name], str) and provider[name]
            for name in ("region_env", "api_key_env")
        ):
            raise ValueError("provider environment names must be nonempty")
    if value["embedding"]["vllm"] != "data/embedding/.venv/bin/vllm":
        raise ValueError("embedding runtime must reside under the current experiment")
    if experiment == "skillsbench" and (
        value["embedding"].get("chunks"),
        value["embedding"].get("chunk_tokens"),
        value["embedding"].get("chunk_overlap_tokens"),
    ) != (True, 2048, 128):
        raise ValueError(
            "SkillsBench public corpus requires 2048-token chunks with 128-token overlap"
        )
    from .runtime_controls import RuntimeControls

    RuntimeControls.from_dict(value["runtime"]["controls"])
    evaluation_scope = value["runtime"].get("evaluation_scope", "all")
    if evaluation_scope not in ("all", "endpoints", INTERMEDIATE_EVALUATION_SCOPE):
        raise ValueError("runtime.evaluation_scope must be all, endpoints or endpoints-and-middle")
    if evaluation_scope != "all" and experiment != "skillsbench":
        raise ValueError(f"runtime.evaluation_scope={evaluation_scope} requires SkillsBench")
    executor = value["runtime"].get("executor", "local-tools")
    if executor not in {"local-tools", "author-codex"}:
        raise ValueError("unsupported execution agent")
    controls = value["runtime"]["controls"]
    if executor != "author-codex" and (
        controls["assistant_completion_budget"] is None
        or any(controls[role]["max_output_tokens"] is None for role in ("agent", "user"))
    ):
        raise ValueError("null runtime output limits require the author Codex execution agent")
    author_namespaces = {
        "skillsbench.skill-evolution.v4",
        "skillsbench.skill-evolution.v6",
        "skillsbench.skill-evolution.v7",
        "skillsbench.skill-evolution.v8",
    }
    author_release = value["schema_version"] in {
        "skillsbench.skill-evolution.v6",
        "skillsbench.skill-evolution.v7",
        "skillsbench.skill-evolution.v8",
    }
    if executor == "author-codex" and value["schema_version"] not in author_namespaces:
        raise ValueError("author Codex requires the SkillsBench author namespace")
    if value["schema_version"] in author_namespaces:
        if executor != "author-codex":
            raise ValueError("SkillsBench author release requires the author Codex execution agent")
        codex = value["runtime"].get("codex", {})
        required_codex = {
            "binary",
            "version",
            "binary_sha256",
            "evaluation_timeout_seconds",
        }
        if not author_release:
            required_codex.add("evolution_timeout_seconds")
        companion_fields = {"code_mode_host_binary", "code_mode_host_sha256"}
        if not (
            required_codex <= set(codex) <= required_codex | companion_fields
            and set(codex) & companion_fields in (set(), companion_fields)
        ):
            raise ValueError("Codex binary and both episode budgets must be explicit")
        if value["provider"]["model"] == "openai.gpt-5.6-terra" and not (
            companion_fields <= set(codex)
        ):
            raise ValueError("GPT-5.6 requires the pinned Codex code-mode companion")
        if not all(isinstance(codex[name], str) and codex[name] for name in ("binary", "version")):
            raise ValueError("Codex binary/version must be nonempty")
        pinned_hash = codex["binary_sha256"]
        if (
            not isinstance(pinned_hash, str)
            or len(pinned_hash) != 64
            or any(character not in "0123456789abcdef" for character in pinned_hash)
        ):
            raise ValueError("Codex binary hash must be pinned")
        if companion_fields <= set(codex):
            host_binary, host_hash = codex["code_mode_host_binary"], codex["code_mode_host_sha256"]
            if not isinstance(host_binary, str) or not host_binary:
                raise ValueError("Codex code-mode companion binary must be explicit")
            if (
                not isinstance(host_hash, str)
                or len(host_hash) != 64
                or any(character not in "0123456789abcdef" for character in host_hash)
            ):
                raise ValueError("Codex code-mode companion hash must be pinned")
        for name in required_codex & {"evolution_timeout_seconds", "evaluation_timeout_seconds"}:
            number = codex[name]
            if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
                raise ValueError("Codex episode budgets must be positive integers")
    if type(value["acquisition"].get("require_sufficiency_proof", True)) is not bool:
        raise ValueError("acquisition.require_sufficiency_proof must be a boolean")
    confidence = value["acquisition"]["min_document_confidence"]
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0 <= confidence <= 1
    ):
        raise ValueError("acquisition.min_document_confidence must be between zero and one")
    top_k_documents = value["acquisition"].get("top_k_documents")
    if top_k_documents is not None:
        if (
            isinstance(top_k_documents, bool)
            or not isinstance(top_k_documents, int)
            or top_k_documents <= 0
        ):
            raise ValueError("acquisition.top_k_documents must be a positive integer")
        if confidence != 0:
            raise ValueError("acquisition.top_k_documents requires min_document_confidence=0")
    limits = {
        "acquisition": {
            "max_searches": 30,
            "max_clarifications": 4,
            "max_reads": 10,
            "base_token_limit": 32768,
            "max_steps": 50,
        },
        "evolution": {
            "max_revisions": 15,
            "max_oracles": 5,
            "max_oracle_errors": 5,
            "revision_timeout_seconds": 3600,
        },
    }
    if author_release:
        expected_evolution = {
            "max_surrogate_retries",
            "max_oracles",
            "max_oracle_errors",
            "timeout_multiplier",
            "timeout_seconds",
        }
        if set(value["evolution"]) != expected_evolution:
            raise ValueError(
                "SkillsBench author release requires author intervention and task time budgets"
            )
        for key, expected in (
            ("max_surrogate_retries", 15),
            ("max_oracles", 5),
            ("max_oracle_errors", 5),
            ("timeout_multiplier", 5),
        ):
            configured = value["evolution"][key]
            if isinstance(configured, bool) or configured != expected:
                raise ValueError(f"SkillsBench author release fixes evolution.{key}={expected}")
        limits["evolution"] = {
            "max_surrogate_retries": 15,
            "max_oracles": 5,
            "max_oracle_errors": 5,
            "timeout_seconds": 7200,
        }
        if value["runtime"].get("max_turns", 100) is not None or (
            "episode_timeout_seconds" in value["runtime"]
        ):
            raise ValueError("SkillsBench author release cannot add a POST or fixed episode cap")
    for group, caps in limits.items():
        for name, maximum in caps.items():
            number = value[group][name]
            minimum = 0 if name in ("max_clarifications", "max_reads") else 1
            if (
                isinstance(number, bool)
                or not isinstance(number, int)
                or not minimum <= number <= maximum
            ):
                raise ValueError(f"{group}.{name} must be between {minimum} and {maximum}")
    generator = value["roles"]["generator"]
    if author_release and "max_turns" in generator:
        raise ValueError(
            "SkillsBench author release counts effective episodes, not all model turns"
        )
    for name, maximum in (("max_episodes" if author_release else "max_turns", 120),):
        number = generator[name]
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= maximum:
            raise ValueError(f"generator.{name} must be between 1 and {maximum}")
    verifier = value["roles"]["verifier"]
    if author_release and "prompt" in verifier:
        raise ValueError("SkillsBench author release uses the pinned author Verifier prompts")
    for name, maximum in (("max_turns", 30), ("diagnosis_turns", 8)):
        number = verifier[name]
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= maximum:
            raise ValueError(f"verifier.{name} must be between 1 and {maximum}")
        if author_release and number != maximum:
            raise ValueError(f"pinned author verifier requires {name}={maximum}")
    generator_efforts = ("low", "medium", "xhigh") if qwen38 else ("medium", "high")
    if generator["reasoning_effort"] not in generator_efforts:
        raise ValueError("Generator reasoning effort must be " + " or ".join(generator_efforts))
    for role in value["roles"].values():
        output_limit = role["max_output_tokens"]
        if output_limit is not None and (
            isinstance(output_limit, bool) or not isinstance(output_limit, int) or output_limit <= 0
        ):
            raise ValueError("role max_output_tokens must be positive or null")
    context_window = 262144 if provider["transport"] == "openai-responses" else 272000
    if (generator["context_window"], generator["context_beta"]) != (context_window, 0.7):
        raise ValueError("Generator must use the fixed context budget")
    if generator["max_output_tokens"] not in (None, 32768):
        raise ValueError("Generator output limit must be 32768 or null")
    expected_input = math.floor(generator["context_window"] * generator["context_beta"]) - 32768
    if generator["max_input_tokens"] != expected_input:
        raise ValueError("Generator input budget differs from the fixed context admission reserve")
    return ExperimentSpec(path, value)
