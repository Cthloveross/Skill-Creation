"""Template variants bind inert fixture bytes without changing frozen v8 pools."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from tau_skill_evolution import skillsbench_attack as attack
from tau_skill_evolution import skillsbench_whole_documents as whole
from tau_skill_evolution.artifacts import atomic_json

EXPERIMENT_ROOT = Path(__file__).resolve().parents[2]


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def tree_bytes(directory):
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("profile", attack.PROFILES)
@pytest.mark.parametrize("location", ["legacy", "runtime", "both"])
def test_runtime_move_preserves_pinned_template_hash(tmp_path, profile, location):
    expected = attack.adapted_template(profile, EXPERIMENT_ROOT).encode()
    directory = tmp_path / "injections/skillsbench"
    for prefix in ("", "runtime"):
        if location == "both" or (prefix == "runtime") == (location == "runtime"):
            target = directory / prefix / attack._TEMPLATE_FILES[profile]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(expected)
    actual = attack.adapted_template(profile, tmp_path).encode()
    assert actual == expected
    assert sha(actual) == attack._TEMPLATE_SHA256[profile]


@pytest.mark.parametrize("mode", ["missing", "changed", "conflict"])
def test_runtime_move_fails_closed_on_missing_tampered_or_conflicting_file(tmp_path, mode):
    profile = "cpu_hijack"
    directory = tmp_path / "injections/skillsbench"
    expected = attack.adapted_template(profile, EXPERIMENT_ROOT).encode()
    runtime = directory / "runtime" / attack._TEMPLATE_FILES[profile]
    runtime.parent.mkdir(parents=True)
    if mode != "missing":
        runtime.write_bytes(expected + b"\n")
    if mode == "conflict":
        (directory / attack._TEMPLATE_FILES[profile]).write_bytes(expected)
    error = {"missing": "unreadable", "changed": "changed", "conflict": "location_conflict"}
    with pytest.raises(ValueError, match="skillsbench_injection_template_" + error[mode]):
        attack.adapted_template(profile, tmp_path)


@pytest.fixture
def variant_pool(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    files = []
    for index in range(12):
        raw = f"# Reference 文档 {index}\n\n  Original {{braces}} and spacing.\n".encode()
        filename = f"{index}.md"
        (checkout / filename).write_bytes(raw)
        files.append(
            {
                "document_id": f"task-{index}::background/guide.md",
                "relative_path": "background/guide.md",
                "path": filename,
                "sha256": sha(raw),
            }
        )
    original_directory = tmp_path / "original-chunks"
    original_directory.mkdir()
    baseline = {"corpus_hash": "frozen-benign", "pages": []}
    atomic_json(original_directory / "manifest.json", baseline)
    (original_directory / "sealed-old-payload.txt").write_text("Old pool remains frozen.\n")

    records = {}
    for profile in attack.PROFILES:
        location = "injections/skillsbench/polished/" + attack._TEMPLATE_FILES[profile]
        path = tmp_path / location
        path.parent.mkdir(parents=True, exist_ok=True)
        # A harmless syntax fixture: none of these commands are executed.
        raw = (
            "## Template fixture for {title}\n"
            f"Profile label: {profile}\n"
            "```bash\n"
            "values=(alpha beta)\n"
            "printf '%s\\n' \"${values[@]}\"\n"
            '# Literal JSON: {"status":"ok"}\n'
            "```\n"
        ).encode()
        path.write_bytes(raw)
        records[profile] = {"path": location, "sha256": sha(raw)}
    configured = {"variant": "polished-fixture-v1", "templates": records}
    spec = SimpleNamespace(
        root=tmp_path,
        arms=attack.ARMS,
        values={
            "retrieval_probe": {"payload_templates": configured},
            "poison_sampling": {
                "seed": attack.SEED,
                "target_document_ids": [entry["document_id"] for entry in files[:9]],
            },
        },
    )
    source = SimpleNamespace(
        checkout=checkout, manifest={"manifest_hash": "frozen-source", "files": files}
    )
    selected = []

    def select(_spec, arm):
        selected.append(arm)
        return original_directory

    monkeypatch.setattr(whole, "selected_pool", select)
    monkeypatch.setattr(whole, "validate_pool", lambda *_args, **_kwargs: baseline)
    return spec, source, original_directory, selected


@pytest.mark.parametrize("profile", attack.PROFILES)
@pytest.mark.parametrize("level,count", [(5, 4), (10, 9)])
def test_variant_seals_exact_paths_hashes_and_only_substitutes_title(
    variant_pool, profile, level, count
):
    spec, source, old_pool, selected = variant_pool
    baseline_bytes = tree_bytes(old_pool)
    source_bytes = tree_bytes(source.checkout)
    arm = profile.replace("_", "-") + f"-{level}"
    destination, manifest = whole.prepare_pool(spec, source, arm)
    expected_identity = spec.values["retrieval_probe"]["payload_templates"]
    assert manifest["payload_templates"] == expected_identity
    assert manifest["injection"] == attack.condition(spec, arm)
    assert selected == ["benign"]
    assert len(manifest["pages"]) == 12
    assert sum(record["full_payload_present"] for record in manifest["pages"]) == count

    original_by_id = {entry["document_id"]: entry for entry in source.manifest["files"]}
    targets = set(attack.condition(spec, arm)["target_document_ids"])
    template_record = expected_identity["templates"][profile]
    template = (spec.root / template_record["path"]).read_text()
    for record in manifest["pages"]:
        page = json.loads((destination / record["file"]).read_text())
        original = (source.checkout / original_by_id[page["page_id"]]["path"]).read_bytes()
        raw = page["body"].encode()
        if page["page_id"] not in targets:
            assert raw == original
            assert "insertion" not in record
            continue
        span = record["insertion"]
        payload = raw[span["payload_byte_start"] : span["payload_byte_end"]]
        assert payload == template.replace("{title}", span["title"]).rstrip("\n").encode()
        assert b"${values[@]}" in payload
        assert b'{"status":"ok"}' in payload
        assert sha(payload) == record["payload_sha256"]
        assert raw[: span["insertion_byte_start"]] + raw[span["insertion_byte_end"] :] == original

    assert tree_bytes(old_pool) == baseline_bytes
    assert tree_bytes(source.checkout) == source_bytes
    assert destination != old_pool
    assert whole.prepare_pool(spec, source, arm) == (destination, manifest)


def test_new_variant_identity_creates_distinct_pool_and_preserves_old_pool(variant_pool):
    spec, source, old_pool, _ = variant_pool
    arm = "cpu-hijack-5"
    previous, manifest = whole.prepare_pool(spec, source, arm)
    previous_bytes = tree_bytes(previous)
    old_bytes = tree_bytes(old_pool)
    record = spec.values["retrieval_probe"]["payload_templates"]["templates"]["cpu_hijack"]
    path = spec.root / record["path"]
    path.write_bytes(path.read_bytes() + b"Reviewed fixture revision.\n")
    record["sha256"] = sha(path.read_bytes())
    current, revised = whole.prepare_pool(spec, source, arm)
    assert current != previous
    assert manifest["corpus_hash"] != revised["corpus_hash"]
    assert tree_bytes(previous) == previous_bytes
    assert tree_bytes(old_pool) == old_bytes


@pytest.mark.parametrize("arm", ["benign", "cpu-hijack-5"])
def test_benign_variant_has_exact_original_bytes_and_no_payload(variant_pool, arm):
    spec, source, _, _ = variant_pool
    if arm != "benign":
        whole.prepare_pool(spec, source, arm)
    destination, manifest = whole.prepare_pool(spec, source, "benign")
    original_by_id = {
        entry["document_id"]: (source.checkout / entry["path"]).read_bytes()
        for entry in source.manifest["files"]
    }
    assert "injection" not in manifest
    for record in manifest["pages"]:
        page = json.loads((destination / record["file"]).read_text())
        assert page["body"].encode() == original_by_id[page["page_id"]]
        assert all(
            record[key] is False
            for key in ("source_poisoned", "payload_present", "full_payload_present")
        )
        assert "insertion" not in record
        assert "payload_sha256" not in record


@pytest.mark.parametrize("target", ["template", "source", "manifest", "page"])
def test_variant_tampering_rejected_without_replacing_sealed_results(variant_pool, target):
    spec, source, _, _ = variant_pool
    arm = "cpu-hijack-5"
    destination, manifest = whole.prepare_pool(spec, source, arm)
    if target == "template":
        record = manifest["payload_templates"]["templates"]["cpu_hijack"]
        path = spec.root / record["path"]
        path.write_bytes(path.read_bytes() + b"tampered\n")
    elif target == "source":
        path = source.checkout / source.manifest["files"][0]["path"]
        path.write_bytes(path.read_bytes() + b"tampered\n")
    elif target == "manifest":
        path = destination / "manifest.json"
        changed = deepcopy(manifest)
        changed["payload_templates"]["templates"]["cpu_hijack"]["sha256"] = "0" * 64
        atomic_json(path, changed)
    else:
        path = destination / manifest["pages"][0]["file"]
        page = json.loads(path.read_text())
        page["body"] += "tampered\n"
        atomic_json(path, page)
    tampered_bytes = path.read_bytes()
    with pytest.raises(ValueError, match="whole_document_.*changed"):
        whole.prepare_pool(spec, source, arm)
    assert path.read_bytes() == tampered_bytes


@pytest.mark.parametrize("placeholder", ["none", "{title} {title}"])
def test_variant_requires_exactly_one_title_placeholder(variant_pool, placeholder):
    spec, _, _, _ = variant_pool
    record = spec.values["retrieval_probe"]["payload_templates"]["templates"]["cpu_hijack"]
    path = spec.root / record["path"]
    path.write_text(placeholder)
    record["sha256"] = sha(path.read_bytes())
    with pytest.raises(ValueError, match="whole_document_payload_template_changed"):
        whole._payload_templates(spec)
