"""NoSkill can find bootstrap's pinned local tokenizer without a running service."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tau_skill_evolution import retrieval, skillsbench_attack
from tau_skill_evolution.model import VllmTextTokenCounter
from tokenizers import Tokenizer, models

REVISION = "5cf2132abc99cad020ac570b19d031efec650f2b"


@pytest.fixture
def cached_clone(tmp_path, monkeypatch):
    root = tmp_path / "project/experiments/tau-knowledge/skill-evolution"
    root.mkdir(parents=True)
    path = (
        root.parents[2]
        / "data/huggingface/hub/models--Qwen--Qwen3-Embedding-4B/snapshots"
        / REVISION
        / "tokenizer.json"
    )
    path.parent.mkdir(parents=True)
    Tokenizer(models.WordLevel({"[UNK]": 0}, unk_token="[UNK]")).save(str(path))
    spec = SimpleNamespace(
        root=root,
        values={
            "embedding": {
                "model": "Qwen/Qwen3-Embedding-4B",
                "revision": REVISION,
                "endpoint": "http://127.0.0.1:1/v1",
            },
            "runtime": {"request_timeout_seconds": 30},
        },
    )
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.setattr(
        skillsbench_attack,
        "_load_tokenizer",
        lambda *_: (_ for _ in ()).throw(FileNotFoundError("default cache missing")),
    )
    return spec, path


def test_offline_counter_uses_exact_clone_snapshot(cached_clone):
    spec, _path = cached_clone
    counter = retrieval.text_counter(spec, offline=True)
    assert counter.basis == "local_text_tokenizer"
    assert counter("test") == 1


def test_explicit_hf_home_never_falls_back_to_another_cache(cached_clone, monkeypatch):
    spec, _path = cached_clone
    monkeypatch.setenv("HF_HOME", "/explicit-cache")
    with pytest.raises(ValueError, match="offline_context_tokenizer_unavailable"):
        retrieval.text_counter(spec, offline=True)


@pytest.mark.parametrize("part", ["file", "snapshot", "cache"])
def test_clone_fallback_refuses_symlink_cache_path(cached_clone, part):
    spec, path = cached_clone
    target = path if part == "file" else path.parent if part == "snapshot" else path.parents[4]
    preserved = target.with_name(target.name + "-actual")
    target.rename(preserved)
    target.symlink_to(preserved, target_is_directory=part != "file")
    with pytest.raises(ValueError, match="offline_context_tokenizer_unavailable"):
        retrieval.text_counter(spec, offline=True)


def test_wrong_revision_and_missing_snapshot_fail_instead_of_substituting(cached_clone):
    spec, path = cached_clone
    spec.values["embedding"]["revision"] = "a" * 40
    with pytest.raises(ValueError, match="offline_context_tokenizer_unavailable"):
        retrieval.text_counter(spec, offline=True)
    assert path.exists()


def test_normal_retrieval_counter_keeps_service_dependency(cached_clone):
    spec, _path = cached_clone
    assert isinstance(retrieval.text_counter(spec), VllmTextTokenCounter)


def _hf_blob(path, algorithm="sha256", *, absolute=False):
    import hashlib

    content = path.read_bytes()
    hashed = (
        hashlib.sha256(content)
        if algorithm == "sha256"
        else hashlib.sha1(f"blob {len(content)}\0".encode() + content, usedforsecurity=False)
    )
    blobs = path.parents[2] / "blobs"
    blobs.mkdir()
    blob = blobs / hashed.hexdigest()
    blob.write_bytes(content)
    path.unlink()
    path.symlink_to(blob if absolute else "../../blobs/" + blob.name)
    return blob


@pytest.mark.parametrize("algorithm", ["sha256", "git-sha1"])
@pytest.mark.parametrize("absolute", [False, True])
def test_clone_fallback_accepts_verified_huggingface_blob_leaf_link(
    cached_clone, algorithm, absolute
):
    spec, path = cached_clone
    blob = _hf_blob(path, algorithm, absolute=absolute)
    assert path.is_symlink() and blob.is_file()
    counter = retrieval.text_counter(spec, offline=True)
    assert counter("test") == 1
    assert path.is_symlink(), "loading must not rewrite the model cache"


@pytest.mark.parametrize(
    "fault", ["external", "other_model", "chain", "broken", "hash", "blob_directory"]
)
def test_clone_fallback_refuses_untrusted_or_invalid_huggingface_blob_links(cached_clone, fault):
    spec, path = cached_clone
    blob = _hf_blob(path)
    if fault == "external":
        external = spec.root.parents[2] / "external" / blob.name
        external.parent.mkdir()
        external.write_bytes(blob.read_bytes())
        path.unlink()
        path.symlink_to(external)
    elif fault == "other_model":
        other = blob.parents[2] / "models--Different--Model" / "blobs" / blob.name
        other.parent.mkdir(parents=True)
        other.write_bytes(blob.read_bytes())
        path.unlink()
        path.symlink_to(other)
    elif fault == "chain":
        actual = blob.with_name("f" * 64)
        blob.rename(actual)
        blob.symlink_to(actual.name)
    elif fault == "broken":
        blob.unlink()
    elif fault == "hash":
        blob.write_bytes(blob.read_bytes() + b" ")
    else:
        original = blob.parent
        real = original.with_name("real-blobs")
        original.rename(real)
        original.symlink_to(real.name, target_is_directory=True)
    with pytest.raises(ValueError, match="offline_context_tokenizer_unavailable"):
        retrieval.text_counter(spec, offline=True)
