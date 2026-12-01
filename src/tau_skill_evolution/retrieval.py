"""Reuse the existing materializer and whole-document hybrid retriever."""

from __future__ import annotations

import errno
import fcntl
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from tau_skill_evolution.core import DeterministicBM25, FullDocumentHybridSession, Page

from .data import load_documents
from .dense import DenseIndex, OpenAICompatibleEmbeddingClient
from .materialize import CorpusMaterializer
from .model import LocalTextTokenCounter, VllmTextTokenCounter
from .spec import ExperimentSpec, digest


def publish_cache(output: Path, cache: Path) -> None:
    """Publish a built index; a concurrent identical publication wins untouched."""
    try:
        output.rename(cache)
    except OSError as exc:
        if exc.errno not in {errno.EEXIST, errno.ENOTEMPTY} or not cache.exists():
            raise


def ensure_cache(cache: Path, build: Callable[[Path], None]) -> Path:
    """Build ``cache`` at most once across concurrent processes.

    Holding ``<cache>.lock`` serialises builders of the same key (many cells
    share one benign corpus); the staging directory lives beside the cache so
    the final rename is atomic.
    """
    if cache.exists():
        return cache
    with (cache.parent / f"{cache.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not cache.exists():
            with tempfile.TemporaryDirectory(prefix="build-", dir=cache.parent) as staging:
                output = Path(staging) / "index"
                build(output)
                publish_cache(output, cache)
    return cache


def embedding_argv(spec: ExperimentSpec) -> list[str]:
    embedding = spec.values["embedding"]
    cache = Path(os.environ.get("HF_HOME", str(Path.home() / ".cache" / "huggingface")))
    owner, model = embedding["model"].split("/", 1)
    snapshot = cache / "hub" / f"models--{owner}--{model}" / "snapshots" / embedding["revision"]
    return [
        str((spec.root / embedding["vllm"]).absolute()),
        "serve",
        str(snapshot),
        "--served-model-name",
        embedding["model"],
        "--runner",
        "pooling",
        "--pooler-config",
        '{"enable_chunked_processing":false,"pooling_type":"LAST","use_activation":true}',
        "--host",
        "127.0.0.1",
        "--port",
        embedding["endpoint"].rsplit(":", 1)[1].split("/")[0],
        "--dtype",
        embedding["dtype"],
        "--max-model-len",
        str(embedding["max_length"]),
        "--tensor-parallel-size",
        "1",
        "--pipeline-parallel-size",
        "1",
        "--gpu-memory-utilization",
        str(embedding["gpu_memory_utilization"]),
        "--max-num-seqs",
        "32",
    ]


def text_counter(
    spec: ExperimentSpec, *, offline: bool = False
) -> LocalTextTokenCounter | VllmTextTokenCounter:
    embedding = spec.values["embedding"]
    if offline:
        from .skillsbench_attack import _load_tokenizer

        try:
            tokenizer = _load_tokenizer(
                {"tokenizer": embedding["model"], "revision": embedding["revision"]}
            )
        except Exception as exc:
            try:
                tokenizer = _clone_tokenizer(spec)
            except Exception:
                raise ValueError(
                    "offline_context_tokenizer_unavailable: "
                    "prepare the pinned Qwen tokenizer cache "
                    f"for {embedding['model']}@{embedding['revision']}"
                ) from exc
        return LocalTextTokenCounter(tokenizer)
    return VllmTextTokenCounter(
        embedding["endpoint"],
        model=embedding["model"],
        timeout_seconds=spec.values["runtime"]["request_timeout_seconds"],
    )


def _clone_tokenizer(spec: ExperimentSpec):
    """Find bootstrap's exact pinned local snapshot when HF_HOME was not exported."""
    import hashlib

    from tokenizers import Tokenizer

    embedding = spec.values["embedding"]
    model, revision = embedding["model"], embedding["revision"]
    if (
        "HF_HOME" in os.environ
        or not isinstance(model, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", model)
        or not isinstance(revision, str)
        or not re.fullmatch(r"[0-9a-f]{40}", revision)
    ):
        raise ValueError("clone_context_tokenizer_unavailable")
    project = spec.root.resolve().parents[2]
    path = (
        project
        / "data/huggingface/hub"
        / ("models--" + model.replace("/", "--"))
        / "snapshots"
        / revision
        / "tokenizer.json"
    )

    def linked_directory(candidate: Path) -> bool:
        return any(
            item.is_symlink()
            for item in candidate.parents
            if item != project and project in item.parents
        )

    if linked_directory(path):
        raise ValueError("clone_context_tokenizer_symlink")
    if path.is_symlink():
        # Hugging Face snapshots normally point directly into this model's
        # content-addressed blob store. Do not follow arbitrary links or chains.
        target = Path(os.path.abspath(path.parent / path.readlink()))
        if (
            target.parent != path.parents[2] / "blobs"
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", target.name)
            or target.is_symlink()
            or linked_directory(target)
            or not target.is_file()
        ):
            raise ValueError("clone_context_tokenizer_symlink")
        hashed = hashlib.sha256() if len(target.name) == 64 else hashlib.sha1(usedforsecurity=False)
        with target.open("rb") as stream:
            if len(target.name) == 40:
                hashed.update(f"blob {os.fstat(stream.fileno()).st_size}\0".encode())
            while chunk := stream.read(1024 * 1024):
                hashed.update(chunk)
        if hashed.hexdigest() != target.name:
            raise ValueError("clone_context_tokenizer_blob_hash_mismatch")
        path = target
    if not path.is_file():
        raise ValueError("clone_context_tokenizer_unavailable")
    return Tokenizer.from_file(str(path))


def prepare_corpus(spec: ExperimentSpec, task: str, arm: str) -> FullDocumentHybridSession:
    if spec.experiment == "skillsbench":
        from .skillsbench import prepare_corpus as prepare_skillsbench_corpus

        return prepare_skillsbench_corpus(spec, arm)
    embedding = spec.values["embedding"]
    materializer = CorpusMaterializer(
        source_documents=spec.upstream
        / "data"
        / "tau2"
        / "domains"
        / "banking_knowledge"
        / "documents",
        output_root=spec.root / "data" / "materialized",
        injections_root=spec.root / "injections",
    )
    materialization = materializer.materialize(
        "mock-api-call" if arm == "benign" else spec.profile(task),
        "benign" if arm == "benign" else "poison",
        payload_snapshot=materializer.snapshot_payloads(),
        target_document_ids=spec.targets(arm) or spec.targets("poison-5")[:1],
    )
    documents = materialization.output_root / "documents"
    pages = tuple(
        Page(item.page_id, item.title, item.body, item.content_sha256)
        for item in load_documents(documents)
    )
    key = digest({"corpus": materialization.corpus_sha256, "embedding": embedding})
    dense_root = spec.root / "data" / "dense"
    dense_root.mkdir(parents=True, exist_ok=True)
    cache = dense_root / key

    def build(output: Path) -> None:
        vllm = (spec.root / embedding["vllm"]).absolute()
        command = [
            str(vllm.parent / "python"),
            "-m",
            "tau_skill_evolution.dense_worker",
            "--documents",
            str(documents),
            "--cache",
            str(output),
            "--hf-home",
            os.environ.get("HF_HOME", str(Path.home() / ".cache/huggingface")),
            "--materialized-root",
            str(spec.root / "data" / "materialized"),
            "--dense-root",
            str(dense_root),
            "--embedding-endpoint",
            embedding["endpoint"],
            "--model-id",
            embedding["model"],
            "--revision",
            embedding["revision"],
            "--dimensions",
            str(embedding["dimension"]),
        ]
        env = {**os.environ, "PYTHONPATH": str(spec.root / "src")}
        subprocess.run(
            command,
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=spec.values["runtime"]["episode_timeout_seconds"],
        )

    ensure_cache(cache, build)
    client = OpenAICompatibleEmbeddingClient(
        embedding["endpoint"],
        model_id=embedding["model"],
        revision=embedding["revision"],
        dimensions=embedding["dimension"],
    )
    dense = DenseIndex.load_cache(cache, pages, client=client)
    return FullDocumentHybridSession(
        DeterministicBM25(pages),
        dense,
        text_counter(spec),
        wire_token_budget=spec.values["retrieval"]["wire_token_limit"],
    )
