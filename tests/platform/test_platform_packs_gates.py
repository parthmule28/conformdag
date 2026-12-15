"""Platform pack, policy, and gate editing tests."""

import hashlib
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from shutil import copyfile
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from platform_api_support import as_httpx as _as_httpx
from platform_api_support import get as _get
from platform_api_support import post as _post
from platform_api_support import register as _register
from platform_api_support import register_org_pack as _register_org_pack
from platform_api_support import write_unknown_check_pack as _write_unknown_check_pack
from platform_api_support import write_yaml as _write_yaml
from ruamel.yaml import YAML

import conformdag.platform.packs as packs_module
import conformdag.policy.editing as editing_module
from conformdag.models import (
    PolicyPack,
)
from conformdag.platform.app import PlatformSettings, PolicyUpsertRequest, create_app
from conformdag.platform.db import (
    initialize_session_factory,
)
from conformdag.policy import load_policy_pack

_write_pack = cast("Callable[[PolicyPack, Path], None]", editing_module.__dict__["_write_pack"])


def test_pack_crud_endpoints(client: TestClient, tmp_path: Path) -> None:
    from shutil import copyfile

    (tmp_path / "pack-repo" / "standards").mkdir(parents=True)
    (tmp_path / "pack-repo" / "policies").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "pack-repo" / "policies" / "pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "pack-repo" / "standards" / "dag-authoring.md")

    listed = _get(client, "/api/v1/packs")
    assert listed.status_code == 200

    repo_id = _register(client, tmp_path)
    scan_resp = _post(
        client,
        f"/api/v1/repos/{repo_id}/scans",
        headers={"Authorization": "Bearer soak-demo-token"},
    )
    _ = scan_resp
    _ = listed


def test_write_pack_is_atomic_on_replace_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = tmp_path / "pack.yaml"
    pack_path.write_text("original content\n", encoding="utf-8")
    pack = PolicyPack.model_validate({"schema_version": "1", "id": "x", "version": "1", "policies": []})

    def boom(source: Path, target: Path) -> None:
        raise OSError("simulated crash mid-write")

    monkeypatch.setattr(editing_module.os, "replace", boom)

    with pytest.raises(OSError):
        _write_pack(pack, pack_path)

    assert pack_path.read_text(encoding="utf-8") == "original content\n"
    assert not list(tmp_path.glob(".pack.yaml.*"))


def test_write_pack_replaces_atomically_and_leaves_no_tmp(tmp_path: Path) -> None:
    pack_path = tmp_path / "pack.yaml"
    pack_path.write_text("stale\n", encoding="utf-8")
    pack = PolicyPack.model_validate({"schema_version": "1", "id": "x", "version": "1", "policies": []})

    _write_pack(pack, pack_path)

    assert not list(tmp_path.glob(".pack.yaml.*"))
    reloaded = load_policy_pack(pack_path, tmp_path)
    assert reloaded.id == "x"


def test_write_pack_cleans_tmp_on_validation_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = tmp_path / "pack.yaml"
    unrelated = tmp_path / "pack.yaml.tmp"
    pack_path.write_text("original content\n", encoding="utf-8")
    unrelated.write_text("unrelated pre-existing file\n", encoding="utf-8")
    pack = PolicyPack.model_validate({"schema_version": "1", "id": "x", "version": "1", "policies": []})

    def invalid_dump(self: PolicyPack, **kwargs: Any) -> dict[str, Any]:
        raise ValueError("simulated validation failure")

    monkeypatch.setattr(PolicyPack, "model_dump", invalid_dump)

    with pytest.raises(ValueError, match="validation failure"):
        _write_pack(pack, pack_path)

    assert pack_path.read_text(encoding="utf-8") == "original content\n"
    assert unrelated.exists()
    assert not list(tmp_path.glob(".pack.yaml.*"))


def test_write_pack_uses_unique_same_directory_temp_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = tmp_path / "pack.yaml"
    pack = PolicyPack.model_validate({"schema_version": "1", "id": "x", "version": "1", "policies": []})
    seen: list[Path] = []
    real_replace = os.replace

    def spy_replace(src: Path, dst: Path) -> None:
        seen.append(Path(src))
        real_replace(src, dst)

    monkeypatch.setattr(editing_module.os, "replace", spy_replace)

    _write_pack(pack, pack_path)
    _write_pack(pack, pack_path)

    assert len({entry.name for entry in seen}) == 2
    assert all(entry.parent == tmp_path for entry in seen)
    assert all(entry.name.startswith(".pack.yaml.") for entry in seen)
    assert not list(tmp_path.glob(".pack.yaml.*"))


def test_write_pack_cleans_temp_when_temp_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = tmp_path / "pack.yaml"
    pack_path.write_text("original content\n", encoding="utf-8")
    pack = PolicyPack.model_validate({"schema_version": "1", "id": "x", "version": "1", "policies": []})
    created: list[Path] = []
    real_temp_file = cast("Callable[..., Any]", editing_module.tempfile.NamedTemporaryFile)

    def failing_temp_file(*args: Any, **kwargs: Any) -> Any:
        handle = real_temp_file(*args, **kwargs)
        created.append(Path(cast(str, handle.name)))

        def broken_write(data: str) -> int:
            raise OSError("simulated temporary write failure")

        handle.write = broken_write
        return handle

    monkeypatch.setattr(editing_module.tempfile, "NamedTemporaryFile", failing_temp_file)

    with pytest.raises(OSError, match="simulated temporary write failure"):
        _write_pack(pack, pack_path)

    assert pack_path.read_text(encoding="utf-8") == "original content\n"
    assert all(entry.parent == tmp_path for entry in created)
    assert not list(tmp_path.glob(".pack.yaml.*"))


def test_pack_service_serializes_snapshot_reads_with_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.packs import PackService

    pack_path = tmp_path / "pack.yaml"
    pack_path.write_text("schema_version: '1'\nid: x\nversion: '1'\npolicies: []\n", encoding="utf-8")
    service = PackService({"test": pack_path})
    entered = threading.Event()
    release = threading.Event()
    read_done = threading.Event()
    real_write = _write_pack

    def blocked_write(pack: PolicyPack, path: Path) -> None:
        entered.set()
        assert release.wait(timeout=5)
        real_write(pack, path)

    monkeypatch.setattr(editing_module, "_write_pack", blocked_write)

    writer = threading.Thread(
        target=service.upsert_gate,
        args=("test", "release", {"rules": [{"type": "no-new-findings"}]}),
    )
    writer.start()
    assert entered.wait(timeout=5)

    def read() -> None:
        service.list_gates("test")
        read_done.set()

    reader = threading.Thread(target=read)
    reader.start()
    assert not read_done.wait(timeout=0.2)
    release.set()
    writer.join(timeout=5)
    reader.join(timeout=5)

    assert not writer.is_alive()
    assert not reader.is_alive()
    assert read_done.is_set()


def test_pack_service_delegates_mutations_and_maps_editing_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.models import NoNewFindingsRule
    from conformdag.platform.packs import PackError, PackNotFoundError, PackService
    from conformdag.policy import editing
    from conformdag.policy.editing import (
        GateMutation,
        PolicyEditingError,
        PolicyMemberNotFoundError,
        PolicyMutation,
    )

    standards = tmp_path / "standards"
    policies = tmp_path / "policies"
    standards.mkdir()
    policies.mkdir()
    pack_path = policies / "pack.yaml"
    copyfile("policies/pack.yaml", pack_path)
    copyfile("standards/dag-authoring.md", standards / "dag-authoring.md")
    raw_pack = YAML(typ="safe").load(pack_path.read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType]
    pack_data = cast("dict[str, Any]", raw_pack)
    pack_data["quality_gates"] = [{"id": "release", "rules": [{"type": "no-new-findings"}]}]
    _write_yaml(pack_path, pack_data)

    service = PackService({"test": pack_path})
    returned_pack = PolicyPack(id="adapter-test", version="1", policies=[])
    calls: list[str] = []

    def upsert_policy(pack: Path, policy_id: str, mutation: PolicyMutation) -> PolicyPack:
        assert pack == pack_path
        assert policy_id == "AIR-DET-001"
        assert mutation["title"] == "Updated policy"
        calls.append("upsert_policy")
        return returned_pack

    def delete_policy(pack: Path, policy_id: str) -> PolicyPack:
        assert pack == pack_path
        assert policy_id == "AIR-DET-001"
        calls.append("delete_policy")
        return returned_pack

    def upsert_gate(pack: Path, gate_id: str, mutation: GateMutation) -> PolicyPack:
        assert pack == pack_path
        assert gate_id == "release"
        assert mutation["rules"] == [NoNewFindingsRule()]
        calls.append("upsert_gate")
        return returned_pack

    def delete_gate(pack: Path, gate_id: str) -> PolicyPack:
        assert pack == pack_path
        assert gate_id == "release"
        calls.append("delete_gate")
        return returned_pack

    monkeypatch.setattr(editing, "upsert_policy", upsert_policy)
    monkeypatch.setattr(editing, "delete_policy", delete_policy)
    monkeypatch.setattr(editing, "upsert_gate", upsert_gate)
    monkeypatch.setattr(editing, "delete_gate", delete_gate)

    service.upsert_policy(
        "test",
        "AIR-DET-001",
        {
            "title": "Updated policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
            "invariant": "Every DAG declares an approved owner.",
        },
    )
    service.delete_policy("test", "AIR-DET-001")
    service.upsert_gate("test", "release", {"rules": [NoNewFindingsRule()]})
    service.delete_gate("test", "release")

    assert calls == ["upsert_policy", "delete_policy", "upsert_gate", "delete_gate"]

    def invalid_policy(pack: Path, policy_id: str, mutation: PolicyMutation) -> PolicyPack:
        raise PolicyEditingError("invalid policy edit")

    monkeypatch.setattr(editing, "upsert_policy", invalid_policy)
    with pytest.raises(PackError, match="invalid policy edit"):
        service.upsert_policy(
            "test",
            "AIR-DET-001",
            {
                "title": "Updated policy",
                "version": "2.0.0",
                "status": "ACTIVE",
                "severity": "high",
                "source_document": "standards/dag-authoring.md",
                "source_section": "Ownership and metadata",
                "invariant": "Every DAG declares an approved owner.",
            },
        )

    def missing_policy(pack: Path, policy_id: str) -> PolicyPack:
        raise PolicyMemberNotFoundError("policy missing")

    monkeypatch.setattr(editing, "delete_policy", missing_policy)
    with pytest.raises(PackNotFoundError, match="policy AIR-NOPE-001 not found in test"):
        service.delete_policy("test", "AIR-NOPE-001")


def test_pack_service_upsert_and_delete(tmp_path: Path) -> None:
    from shutil import copyfile

    from conformdag.models import Policy
    from conformdag.platform.packs import PackError, PackService, PackSummaryData

    (tmp_path / "standards").mkdir()
    (tmp_path / "policies").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies" / "pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards" / "dag-authoring.md")

    service = PackService({"test": tmp_path / "policies" / "pack.yaml"})
    packs = service.list_packs()
    assert len(packs) == 1 and isinstance(packs[0], PackSummaryData) and packs[0].error is None

    policies = service.list_policies("test")
    assert all(isinstance(policy, Policy) for policy in policies)
    original_count = len(policies)

    service.upsert_policy(
        "test",
        "AIR-DET-001",
        {
            "id": "AIR-DET-001",
            "title": "Updated owner policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "airflow_profiles": ["3.3.0"],
            "ownership": {"owner": "platform"},
            "invariant": "Every DAG has an owner.",
            "enforcement": {
                "type": "deterministic",
                "deterministic_checks": ["effective-owner"],
            },
            "configuration": {
                "kind": "required-owner",
                "allowed_values": ["platform"],
            },
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
        },
    )
    updated = service.list_policies("test")
    assert len(updated) == original_count
    owner = next(p for p in updated if p.id == "AIR-DET-001")
    assert owner.version == "2.0.0"

    service.delete_policy("test", "AIR-DET-001")
    after = service.list_policies("test")
    assert len(after) == original_count - 1

    with pytest.raises(PackError):
        service.delete_policy("test", "AIR-DET-001")


def test_upsert_policy_rejects_unknown_evaluator_and_keeps_pack_usable(tmp_path: Path) -> None:
    from conformdag.platform.packs import PackError, PackService

    (tmp_path / "standards").mkdir()
    (tmp_path / "policies").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies" / "pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards" / "dag-authoring.md")
    pack_path = tmp_path / "policies" / "pack.yaml"
    before = pack_path.read_bytes()
    service = PackService({"test": pack_path})

    with pytest.raises(PackError, match="unknown deterministic check"):
        service.upsert_policy(
            "test",
            "AIR-DET-001",
            {
                "title": "Broken owner policy",
                "version": "2.0.0",
                "status": "ACTIVE",
                "severity": "high",
                "ownership": {"owner": "platform"},
                "invariant": "Every DAG has an owner.",
                "check_kind": "required-owner",
                "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
                "enforcement": {"type": "deterministic", "deterministic_checks": ["time-travel"]},
                "source_document": "standards/dag-authoring.md",
                "source_section": "Ownership and metadata",
            },
        )

    assert pack_path.read_bytes() == before
    assert load_policy_pack(pack_path, tmp_path) is not None

    service.upsert_policy(
        "test",
        "AIR-DET-001",
        {
            "title": "Recovered owner policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "ownership": {"owner": "platform"},
            "invariant": "Every DAG has an owner.",
            "check_kind": "required-owner",
            "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
        },
    )
    saved = load_policy_pack(pack_path, tmp_path)
    policy = next(item for item in saved.policies if item.id == "AIR-DET-001")
    assert policy.title == "Recovered owner policy"


def test_pack_service_delete_rejects_gate_reference_and_preserves_bytes(tmp_path: Path) -> None:
    from conformdag.platform.packs import PackError, PackService

    (tmp_path / "standards").mkdir()
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "boundary",
        "version": "1",
        "quality_gates": [{"id": "always", "rules": [{"type": "always-block", "policy_ids": ["AIR-TST-001"]}]}],
        "policies": [
            {
                "id": "AIR-TST-001",
                "title": "Owner policy",
                "version": "1.0.0",
                "status": "ACTIVE",
                "severity": "high",
                "airflow_profiles": ["3.3.0"],
                "ownership": {"owner": "platform"},
                "source": {
                    "document": "standards/dag-authoring.md",
                    "section": "Ownership and metadata",
                    "content_hash": content_hash,
                },
                "invariant": "Every DAG declares an owner.",
                "safe_path": "An owner is present.",
                "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"]},
                "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
            }
        ],
    }
    pack_path = tmp_path / "pack.yaml"
    _write_yaml(pack_path, pack)
    service = PackService({"test": pack_path})
    before = pack_path.read_bytes()

    with pytest.raises(PackError, match="references unknown policy ids"):
        service.delete_policy("test", "AIR-TST-001")

    assert pack_path.read_bytes() == before


def _write_gate_pack(tmp_path: Path, gates: list[dict[str, Any]]) -> Path:
    """Write a valid one-policy pack with the given quality gates and return its path."""
    (tmp_path / "standards").mkdir(parents=True, exist_ok=True)
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "gates",
        "version": "1",
        "quality_gates": gates,
        "policies": [
            {
                "id": "AIR-TST-001",
                "title": "Owner policy",
                "version": "1.0.0",
                "status": "ACTIVE",
                "severity": "high",
                "airflow_profiles": ["3.3.0"],
                "ownership": {"owner": "platform"},
                "source": {
                    "document": "standards/dag-authoring.md",
                    "section": "Ownership and metadata",
                    "content_hash": content_hash,
                },
                "invariant": "Every DAG declares an owner.",
                "safe_path": "An owner is present.",
                "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"]},
                "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
            }
        ],
    }
    pack_path = tmp_path / "pack.yaml"
    _write_yaml(pack_path, pack)
    return pack_path


def test_pack_service_gate_crud_preserves_order_and_round_trips(tmp_path: Path) -> None:
    from conformdag.models import QualityGate
    from conformdag.platform.packs import PackError, PackService

    pack_path = _write_gate_pack(
        tmp_path,
        [
            {
                "id": "release",
                "rules": [
                    {"type": "no-new-findings"},
                    {"type": "max-severity", "severity": "high"},
                ],
            },
            {"id": "sandbox", "rules": [{"type": "failure-rate", "max_percent": 50.0}]},
        ],
    )
    service = PackService({"test": pack_path})
    gates = service.list_gates("test")
    assert all(isinstance(gate, QualityGate) for gate in gates)
    assert [gate.id for gate in gates] == ["release", "sandbox"]

    service.upsert_gate(
        "test",
        "release",
        {
            "rules": [
                {"type": "always-block", "policy_ids": ["AIR-TST-001"]},
                {"type": "max-findings", "count": 5},
                {"type": "max-severity", "severity": "critical"},
            ]
        },
    )
    service.upsert_gate("test", "audit", {"rules": [{"type": "no-new-findings"}]})

    reloaded = load_policy_pack(pack_path, tmp_path)
    assert [gate.id for gate in reloaded.quality_gates] == ["release", "sandbox", "audit"]
    assert reloaded.quality_gates[0].model_dump(mode="json")["rules"] == [
        {"type": "always-block", "policy_ids": ["AIR-TST-001"]},
        {"type": "max-findings", "count": 5},
        {"type": "max-severity", "severity": "critical"},
    ]
    assert reloaded.quality_gates[1].model_dump(mode="json")["rules"] == [{"type": "failure-rate", "max_percent": 50.0}]

    service.delete_gate("test", "sandbox")

    final = load_policy_pack(pack_path, tmp_path)
    assert [gate.id for gate in final.quality_gates] == ["release", "audit"]
    assert [gate.id for gate in service.list_gates("test")] == ["release", "audit"]

    with pytest.raises(PackError):
        service.list_gates("missing")
    with pytest.raises(PackError):
        service.delete_gate("test", "no-such-gate")


def test_gate_mutation_rejects_invalid_reconstructed_pack_and_preserves_bytes(tmp_path: Path) -> None:
    from conformdag.platform.packs import PackError, PackService

    pack_path = _write_gate_pack(
        tmp_path,
        [
            {"id": "release", "rules": [{"type": "always-block", "policy_ids": ["AIR-TST-001"]}]},
            {"id": "audit", "rules": [{"type": "no-new-findings"}]},
        ],
    )
    service = PackService({"test": pack_path})
    before = pack_path.read_bytes()

    with pytest.raises(PackError, match="references unknown policy ids"):
        service.upsert_gate(
            "test",
            "release",
            {"rules": [{"type": "always-block", "policy_ids": ["AIR-NOPE-001"]}]},
        )
    assert pack_path.read_bytes() == before

    with pytest.raises(PackError, match="does not match"):
        service.upsert_gate(
            "test",
            "release",
            {"id": "audit", "rules": [{"type": "no-new-findings"}]},
        )
    assert pack_path.read_bytes() == before

    with pytest.raises(PackError):
        service.upsert_gate("test", "release", {"rules": [{"type": "max-findings"}]})
    assert pack_path.read_bytes() == before


def test_gate_routes_require_admin_and_return_validation_errors(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    before = pack_path.read_bytes()
    admin = {"Authorization": "Bearer secret-token"}

    unauth_get = _get(client, "/api/v1/packs/org/gates")
    assert unauth_get.status_code == 200
    assert unauth_get.json() == []

    unauth_put = _as_httpx(client).put(
        "/api/v1/packs/org/gates/release",
        json={"rules": [{"type": "no-new-findings"}]},
    )
    assert unauth_put.status_code == 401
    unauth_delete = _as_httpx(client).delete("/api/v1/packs/org/gates/release")
    assert unauth_delete.status_code == 401
    assert pack_path.read_bytes() == before

    bad_discriminator = _as_httpx(client).put(
        "/api/v1/packs/org/gates/broken",
        json={"rules": [{"type": "no-such-rule"}]},
        headers=admin,
    )
    assert bad_discriminator.status_code == 422
    missing_discriminator = _as_httpx(client).put(
        "/api/v1/packs/org/gates/missing-type",
        json={"rules": [{"severity": "high"}]},
        headers=admin,
    )
    assert missing_discriminator.status_code == 422
    missing_discriminator_detail = missing_discriminator.json()["detail"]
    assert missing_discriminator_detail[0]["type"] == "union_tag_not_found"
    missing_field = _as_httpx(client).put(
        "/api/v1/packs/org/gates/broken",
        json={"rules": [{"type": "max-findings"}]},
        headers=admin,
    )
    assert missing_field.status_code == 422
    empty_rules = _as_httpx(client).put(
        "/api/v1/packs/org/gates/broken",
        json={"rules": []},
        headers=admin,
    )
    assert empty_rules.status_code == 422
    assert pack_path.read_bytes() == before
    assert _get(client, "/api/v1/packs/org/gates").json() == []

    saved = _as_httpx(client).put(
        "/api/v1/packs/org/gates/release",
        json={"rules": [{"type": "max-severity", "severity": "critical"}]},
        headers=admin,
    )
    assert saved.status_code == 200
    appended = _as_httpx(client).put(
        "/api/v1/packs/org/gates/audit",
        json={"rules": [{"type": "failure-rate", "max_percent": 25.0}]},
        headers=admin,
    )
    assert appended.status_code == 200
    assert [gate["id"] for gate in _get(client, "/api/v1/packs/org/gates").json()] == ["release", "audit"]

    assert _get(client, "/api/v1/packs/missing/gates").status_code == 404
    unknown_pack_put = _as_httpx(client).put(
        "/api/v1/packs/missing/gates/release",
        json={"rules": [{"type": "no-new-findings"}]},
        headers=admin,
    )
    assert unknown_pack_put.status_code == 404
    unknown_pack_delete = _as_httpx(client).delete("/api/v1/packs/missing/gates/release", headers=admin)
    assert unknown_pack_delete.status_code == 404
    unknown_gate_delete = _as_httpx(client).delete("/api/v1/packs/org/gates/no-such-gate", headers=admin)
    assert unknown_gate_delete.status_code == 404

    removed = _as_httpx(client).delete("/api/v1/packs/org/gates/release", headers=admin)
    assert removed.status_code == 200
    assert [gate["id"] for gate in _get(client, "/api/v1/packs/org/gates").json()] == ["audit"]


def test_pack_policy_save_endpoint_persists_dashboard_check_fields(client: TestClient, tmp_path: Path) -> None:
    from conformdag.platform.packs import PackService

    (tmp_path / "standards").mkdir()
    pack_path = tmp_path / "pack.yaml"
    copyfile("policies/pack.yaml", pack_path)
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    app = cast("FastAPI", client.app)
    service = cast("PackService", app.state.pack_service)
    service.register("org", pack_path)

    payload = {
        "title": "Updated owner policy",
        "version": "2.0.0",
        "status": "ACTIVE",
        "severity": "high",
        "check_kind": "required-owner",
        "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
        "source_document": "standards/dag-authoring.md",
        "source_section": "Ownership and metadata",
        "invariant": "Every DAG has an owner.",
    }
    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200
    saved = load_policy_pack(pack_path, tmp_path)
    policy = next(item for item in saved.policies if item.id == "AIR-DET-001")
    assert policy.title == "Updated owner policy"
    assert policy.configuration.kind == "required-owner"
    assert policy.configuration.allowed_values == ["platform"]
    listed = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert listed["deterministic_checks"] == ["effective-owner"]
    assert listed["configuration"] == listed["check_config"]
    assert listed["check_kind"] == "required-owner"


def test_policy_upsert_endpoint_rejects_unknown_evaluator_with_422(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    before = pack_path.read_bytes()

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={
            "title": "Broken owner policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "check_kind": "required-owner",
            "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
            "invariant": "Every DAG has an owner.",
            "enforcement": {"type": "deterministic", "deterministic_checks": ["time-travel"]},
        },
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert "unknown deterministic check" in response.json()["detail"]
    assert pack_path.read_bytes() == before
    assert load_policy_pack(pack_path, tmp_path) is not None


def _load_dashboard_policy(client: TestClient, pack_name: str, policy_id: str) -> dict[str, Any]:
    """Return one policy row as the dashboard policy listing exposes it."""
    response = _get(client, f"/api/v1/packs/{pack_name}/policies")
    assert response.status_code == 200
    policies = cast("list[dict[str, Any]]", response.json())
    return next(policy for policy in policies if policy["id"] == policy_id)


def _policy_update_base(pack_path: Path, tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build the stable editable fields and canonical vocabulary for one fixture policy."""
    policy = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    editable = {
        "title": policy.title,
        "version": policy.version,
        "status": policy.status.value,
        "severity": policy.severity.value,
        "source_document": str(policy.source.document),
        "source_section": policy.source.section,
        "invariant": policy.invariant,
    }
    configuration = policy.configuration.model_dump(mode="json")
    enforcement = policy.enforcement.model_dump(mode="json")
    return editable, configuration, enforcement


def test_policy_upsert_accepts_new_vocabulary_and_persists_only_canonical_fields(
    client: TestClient, tmp_path: Path
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    payload = {
        **editable,
        "deterministic_checks": ["effective-owner"],
        "configuration": configuration,
        "enforcement": enforcement,
    }

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    assert saved.enforcement.deterministic_checks == ["effective-owner"]
    assert saved.configuration.model_dump(mode="json") == configuration

    raw_pack = YAML(typ="safe").load(pack_path.read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType]
    raw_policy = cast("dict[str, Any]", raw_pack["policies"][0])
    assert "deterministic_checks" not in raw_policy
    assert "configuration" in raw_policy
    assert "check_kind" not in raw_policy
    assert "check_config" not in raw_policy

    listed = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert listed["deterministic_checks"] == ["effective-owner"]
    assert listed["configuration"] == configuration
    assert listed["check_kind"] == "required-owner"
    assert listed["check_config"] == configuration


def test_policy_upsert_creates_policy_with_new_vocabulary_only(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    source_policy = next(
        policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001"
    )
    payload = {
        **editable,
        "title": "New vocabulary policy",
        "deterministic_checks": ["effective-owner"],
        "configuration": configuration,
        "enforcement": enforcement,
        "ownership": source_policy.ownership.model_dump(mode="json"),
        "scope": source_policy.scope.model_dump(mode="json"),
        "exceptions": source_policy.exceptions.model_dump(mode="json"),
    }

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-NEW-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-NEW-001")
    assert saved.enforcement.deterministic_checks == ["effective-owner"]
    assert saved.configuration.model_dump(mode="json") == configuration


def test_policy_upsert_creates_policy_with_legacy_vocabulary_only(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    source_policy = next(
        policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001"
    )
    payload = {
        **editable,
        "title": "Legacy vocabulary policy",
        "check_kind": configuration["kind"],
        "check_config": configuration,
        "enforcement": enforcement,
        "ownership": source_policy.ownership.model_dump(mode="json"),
        "scope": source_policy.scope.model_dump(mode="json"),
        "exceptions": source_policy.exceptions.model_dump(mode="json"),
    }

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-LEGACY-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-LEGACY-001")
    assert saved.configuration.model_dump(mode="json") == configuration
    assert saved.enforcement.model_dump(mode="json") == enforcement
    assert saved.ownership.owner == source_policy.ownership.owner
    assert saved.scope.files == source_policy.scope.files
    assert saved.exceptions.require_reason == source_policy.exceptions.require_reason


def test_policy_upsert_new_checks_only_preserves_other_enforcement_fields(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={**editable, "deterministic_checks": [], "configuration": configuration},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    assert saved.enforcement.deterministic_checks == []
    assert saved.enforcement.type.value == enforcement["type"]
    assert saved.enforcement.blocking == enforcement["blocking"]
    assert saved.configuration.model_dump(mode="json") == configuration


def test_policy_upsert_omitted_vocabulary_preserves_existing_canonical_fields(
    client: TestClient, tmp_path: Path
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=editable,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    assert saved.configuration.model_dump(mode="json") == configuration
    assert saved.enforcement.model_dump(mode="json") == enforcement


@pytest.mark.parametrize(
    "null_fields",
    [
        pytest.param({"configuration": None}, id="canonical-null"),
        pytest.param({"check_kind": None, "check_config": None}, id="legacy-pair-null"),
        pytest.param(
            {"configuration": None, "check_kind": None, "check_config": None},
            id="all-vocabulary-null",
        ),
    ],
)
def test_policy_upsert_explicit_null_vocabulary_preserves_existing_fields(
    client: TestClient,
    tmp_path: Path,
    null_fields: dict[str, object],
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={**editable, **null_fields},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    assert saved.configuration.model_dump(mode="json") == configuration
    assert saved.enforcement.model_dump(mode="json") == enforcement


def test_policy_upsert_accepts_equal_new_and_legacy_vocabularies(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    payload = {
        **editable,
        "deterministic_checks": ["effective-owner"],
        "configuration": configuration,
        "check_kind": "required-owner",
        "check_config": configuration,
        "enforcement": enforcement,
    }

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200


def test_policy_upsert_schema_marks_legacy_fields_deprecated() -> None:
    schema = PolicyUpsertRequest.model_json_schema()
    properties = cast("dict[str, Any]", schema["properties"])

    assert properties["check_kind"]["deprecated"] is True
    assert properties["check_config"]["deprecated"] is True


@pytest.mark.parametrize(
    ("conflicting_fields", "message"),
    [
        (
            {"check_kind": "required-tags"},
            "configuration vocabulary conflicts",
        ),
        (
            {"check_config": {"kind": "required-owner", "allowed_values": ["different"]}},
            "configuration vocabulary conflicts",
        ),
        (
            {"enforcement": {"type": "deterministic", "deterministic_checks": ["tags"]}},
            "deterministic check vocabulary conflicts",
        ),
    ],
)
def test_policy_upsert_rejects_conflicting_vocabulary(
    client: TestClient,
    tmp_path: Path,
    conflicting_fields: dict[str, Any],
    message: str,
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    payload = {
        **editable,
        "deterministic_checks": ["effective-owner"],
        "configuration": configuration,
        "check_kind": "required-owner",
        "check_config": configuration,
        "enforcement": enforcement,
        **conflicting_fields,
    }
    before = pack_path.read_bytes()

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert message in response.json()["detail"]
    assert pack_path.read_bytes() == before


@pytest.mark.parametrize(
    ("updates", "expected_detail"),
    [
        pytest.param(
            {"check_kind": "required-owner"},
            "check_kind and check_config must be supplied together",
            id="missing-check-config",
        ),
        pytest.param(
            {"check_config": {"kind": "required-owner", "allowed_values": ["platform"]}},
            "check_kind and check_config must be supplied together",
            id="missing-check-kind",
        ),
        pytest.param(
            {"check_kind": None, "check_config": {"kind": "required-owner", "allowed_values": ["platform"]}},
            "check_kind and check_config must be supplied together",
            id="null-check-kind",
        ),
        pytest.param(
            {"check_kind": "required-owner", "check_config": None},
            "check_kind and check_config must be supplied together",
            id="null-check-config",
        ),
        pytest.param(
            {
                "check_kind": "required-owner",
                "check_config": {"kind": "required-tags", "required_keys": ["domain"]},
            },
            "configuration vocabulary conflicts: check_kind does not match check_config.kind",
            id="embedded-kind-conflict",
        ),
        pytest.param(
            {"configuration": {"kind": "required-owner", "allowed_values": "platform"}},
            (
                "invalid policy configuration: 1 validation error for "
                "tagged-union[RequiredOwnerConfig,RequiredTagsConfig,ExecutionTimeoutConfig,RetryBoundsConfig,"
                "TopLevelIOConfig,ForbiddenOperatorsConfig,IdempotenceConfig,OrchestrationBoundaryConfig,"
                "SensitiveLoggingConfig,ApprovedAbstractionsConfig,StartDateFreshnessConfig,CatchupPolicyConfig,"
                "ModuleScopeVariablesConfig,DynamicDagFactoryConfig,RuffAirConfig]\n"
                "required-owner.allowed_values\n"
                "  Input should be a valid list [type=list_type, input_value='platform', input_type=str]\n"
                "    For further information visit https://errors.pydantic.dev/2.13/v/list_type"
            ),
            id="invalid-configuration",
        ),
        pytest.param(
            {"status": "BROKEN"},
            (
                "1 validation error for Policy\n"
                "status\n"
                "  Input should be 'DRAFT', 'APPROVED', 'ACTIVE', 'CONFLICTED', 'DEPRECATED' or 'REJECTED' "
                "[type=enum, input_value='BROKEN', input_type=str]\n"
                "    For further information visit https://errors.pydantic.dev/2.13/v/enum"
            ),
            id="invalid-status",
        ),
    ],
)
def test_policy_upsert_rejects_invalid_compatibility_wire_without_writing(
    client: TestClient,
    tmp_path: Path,
    updates: dict[str, Any],
    expected_detail: str,
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, _configuration, _enforcement = _policy_update_base(pack_path, tmp_path)
    before = pack_path.read_bytes()

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={**editable, **updates},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert response.json() == {"detail": expected_detail}
    assert pack_path.read_bytes() == before


def test_dashboard_policy_update_preserves_contract_metadata(client: TestClient, tmp_path: Path) -> None:
    _register_org_pack(client, tmp_path)
    before = _load_dashboard_policy(client, "org", "AIR-DET-001")
    for key in ("invariant", "safe_path", "source_version", "ownership", "scope", "exceptions", "enforcement"):
        assert key in before, f"policy listing is missing contract field {key!r}"

    edit = {
        "title": "Updated title",
        "version": before["version"],
        "status": before["status"],
        "severity": before["severity"],
        "check_kind": before["check_kind"],
        "check_config": before["check_config"],
        "source_document": before["source_document"],
        "source_section": before["source_section"],
        "invariant": before["invariant"],
    }
    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=edit,
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 200

    after = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert after["title"] == "Updated title"
    assert after["source_version"] == before["source_version"]
    assert after["ownership"] == before["ownership"]
    assert after["scope"] == before["scope"]
    assert after["exceptions"] == before["exceptions"]
    assert after["enforcement"] == before["enforcement"]
    assert after["invariant"] == before["invariant"]
    assert after["safe_path"] == before["safe_path"]


def test_policy_upsert_round_trips_tags_and_preserves_contract_metadata(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    admin = {"Authorization": "Bearer secret-token"}
    url = "/api/v1/packs/org/policies/AIR-DET-001"
    before = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert before["tags"] == []
    source_hash_before = next(
        policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001"
    ).source.content_hash
    edit = {
        "title": "Tagged owner policy",
        "version": before["version"],
        "status": before["status"],
        "severity": before["severity"],
        "check_kind": before["check_kind"],
        "check_config": before["check_config"],
        "source_document": before["source_document"],
        "source_section": before["source_section"],
        "invariant": before["invariant"],
    }

    tagged = _as_httpx(client).put(url, json={**edit, "tags": ["data", "analytics-platform"]}, headers=admin)
    assert tagged.status_code == 200
    tagged_row = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert tagged_row["tags"] == ["data", "analytics-platform"]
    for key in ("source_version", "ownership", "scope", "exceptions", "enforcement", "invariant", "safe_path"):
        assert tagged_row[key] == before[key], f"tag update changed contract field {key!r}"

    omitted = _as_httpx(client).put(url, json=edit, headers=admin)
    assert omitted.status_code == 200
    assert _load_dashboard_policy(client, "org", "AIR-DET-001")["tags"] == ["data", "analytics-platform"]

    cleared = _as_httpx(client).put(url, json={**edit, "tags": []}, headers=admin)
    assert cleared.status_code == 200
    cleared_row = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert cleared_row["tags"] == []
    for key in ("source_version", "ownership", "scope", "exceptions", "enforcement", "invariant", "safe_path"):
        assert cleared_row[key] == before[key], f"tag clear changed contract field {key!r}"

    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    assert saved.source.content_hash == source_hash_before


@pytest.mark.parametrize("tags", [["Data"], ["data", "data"], ["bad_tag"]])
def test_policy_upsert_rejects_invalid_tags_and_preserves_bytes(
    client: TestClient, tmp_path: Path, tags: list[str]
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    before = pack_path.read_bytes()

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={
            "title": "Broken tag policy",
            "version": "1.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "check_kind": "required-owner",
            "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
            "invariant": "Every DAG has an owner.",
            "tags": tags,
        },
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert pack_path.read_bytes() == before


def test_concurrent_policy_updates_do_not_lose_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.packs import PackService
    from conformdag.policy.editing import PolicyMutation

    (tmp_path / "standards").mkdir()
    pack_path = tmp_path / "pack.yaml"
    copyfile("policies/pack.yaml", pack_path)
    copyfile("standards/dag-authoring.md", tmp_path / "standards" / "dag-authoring.md")
    service = PackService({"test": pack_path})
    entered_write = threading.Event()
    release_write = threading.Event()
    real_write = _write_pack

    def slow_write(pack: PolicyPack, path: Path) -> None:
        entered_write.set()
        release_write.wait(timeout=10)
        real_write(pack, path)

    monkeypatch.setattr(editing_module, "_write_pack", slow_write)
    payloads: dict[str, dict[str, Any]] = {
        "AIR-DET-001": {
            "title": "Updated owner policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "check_kind": "required-owner",
            "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
        },
        "AIR-DET-002": {
            "title": "Updated tags policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "medium",
            "check_kind": "required-tags",
            "check_config": {
                "kind": "required-tags",
                "required_keys": ["domain", "owner"],
                "allowed_values": {"domain": ["data", "analytics", "platform"]},
            },
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
        },
    }
    invariants = {"AIR-DET-001": "Owner invariant updated", "AIR-DET-002": "Tags invariant updated"}

    def apply_distinct_update(policy_id: str) -> None:
        mutation = cast("PolicyMutation", {**payloads[policy_id], "invariant": invariants[policy_id]})
        service.upsert_policy("test", policy_id, mutation)

    first = threading.Thread(target=apply_distinct_update, args=("AIR-DET-001",))
    second = threading.Thread(target=apply_distinct_update, args=("AIR-DET-002",))
    first.start()
    assert entered_write.wait(timeout=10)
    second.start()
    time.sleep(0.3)
    release_write.set()
    first.join(timeout=10)
    second.join(timeout=10)

    reloaded = load_policy_pack(pack_path, tmp_path)
    saved = {policy.id: policy.invariant for policy in reloaded.policies}
    assert saved["AIR-DET-001"] == "Owner invariant updated"
    assert saved["AIR-DET-002"] == "Tags invariant updated"


def test_pack_policy_save_rejects_invalid_source_section_before_write(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    before_text = pack_path.read_text(encoding="utf-8")
    payload = {
        "title": "Updated title",
        "version": "1.0.0",
        "status": "ACTIVE",
        "severity": "high",
        "check_kind": "required-owner",
        "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
        "source_document": "standards/dag-authoring.md",
        "source_section": "No Such Section",
        "invariant": "Every DAG declares an approved owner.",
    }

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert "No Such Section" in response.text
    assert pack_path.read_text(encoding="utf-8") == before_text


def test_pack_policy_upsert_requires_complete_data_for_new_policy(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    base = {
        "title": "Fresh policy",
        "version": "1.0.0",
        "status": "ACTIVE",
        "severity": "medium",
        "check_kind": "required-owner",
        "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
        "source_document": "standards/dag-authoring.md",
        "source_section": "Ownership and metadata",
        "invariant": "Fresh policies carry complete contracts.",
        "ownership": {"owner": "platform"},
        "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"]},
    }

    incomplete = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-NEW-001",
        json=base,
        headers={"Authorization": "Bearer secret-token"},
    )
    assert incomplete.status_code == 422

    complete = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-NEW-001",
        json={
            **base,
            "scope": {"files": ["dags/**/*.py"], "operators": []},
            "exceptions": {"require_reason": True, "require_expiry": True},
        },
        headers={"Authorization": "Bearer secret-token"},
    )
    assert complete.status_code == 200

    saved = load_policy_pack(pack_path, tmp_path)
    fresh = next(policy for policy in saved.policies if policy.id == "AIR-NEW-001")
    assert fresh.ownership.owner == "platform"
    assert fresh.scope.files == ["dags/**/*.py"]
    assert fresh.exceptions.require_reason is True


def test_pack_service_validate(tmp_path: Path) -> None:
    from shutil import copyfile

    from conformdag.platform.packs import PackService, PackValidationResult

    (tmp_path / "standards").mkdir()
    (tmp_path / "policies").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies" / "pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards" / "dag-authoring.md")

    service = PackService({"test": tmp_path / "policies" / "pack.yaml"})
    result = service.validate_pack("test")
    assert isinstance(result, PackValidationResult)
    assert result.valid is True


def test_pack_service_validate_rejects_unknown_check(tmp_path: Path) -> None:
    from conformdag.platform.packs import PackService, PackValidationResult

    pack_path = _write_unknown_check_pack(tmp_path)

    result = PackService({"test": pack_path}).validate_pack("test")

    assert isinstance(result, PackValidationResult)
    assert result.valid is False
    assert any("unknown deterministic check" in error for error in result.errors)


def _mutation_client(platform_env: str) -> TestClient:
    """Build a client that surfaces server errors as 500 responses instead of raising."""
    factory = initialize_session_factory(platform_env)
    settings = PlatformSettings(dsn=platform_env, admin_token="secret-token")
    return TestClient(create_app(factory, settings), raise_server_exceptions=False)


_UPSERT_PAYLOAD: dict[str, Any] = {
    "title": "Owner policy",
    "version": "2.0.0",
    "status": "ACTIVE",
    "severity": "high",
    "check_kind": "required-owner",
    "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
    "source_document": "standards/dag-authoring.md",
    "source_section": "Ownership and metadata",
    "invariant": "Every DAG declares an owner.",
}


def test_pack_policy_save_returns_422_for_malformed_pack(platform_env: str, tmp_path: Path) -> None:
    client = _mutation_client(platform_env)
    pack_path = _write_unknown_check_pack(tmp_path / "packs")
    cast("FastAPI", client.app).state.pack_service.register("bad", pack_path)

    response = _as_httpx(client).put(
        "/api/v1/packs/bad/policies/AIR-DET-001",
        json=_UPSERT_PAYLOAD,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert "unknown deterministic check" in response.text


def test_pack_policy_delete_returns_422_for_malformed_pack(platform_env: str, tmp_path: Path) -> None:
    client = _mutation_client(platform_env)
    pack_path = _write_unknown_check_pack(tmp_path / "packs")
    cast("FastAPI", client.app).state.pack_service.register("bad", pack_path)

    response = _as_httpx(client).delete(
        "/api/v1/packs/bad/policies/AIR-DET-001",
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert "unknown deterministic check" in response.text


def test_pack_policy_delete_returns_422_when_resulting_pack_is_invalid(client: TestClient, tmp_path: Path) -> None:
    pack_path = _write_gate_pack(
        tmp_path,
        [{"id": "release", "rules": [{"type": "always-block", "policy_ids": ["AIR-TST-001"]}]}],
    )
    cast("FastAPI", client.app).state.pack_service.register("org", pack_path)
    before = pack_path.read_bytes()

    response = _as_httpx(client).delete(
        "/api/v1/packs/org/policies/AIR-TST-001",
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert "references unknown policy ids" in response.text
    assert pack_path.read_bytes() == before


def test_pack_gate_delete_maps_pack_validation_to_422(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.platform.packs import PackService

    pack_path = _write_gate_pack(tmp_path, [{"id": "release", "rules": [{"type": "no-new-findings"}]}])
    service = cast("PackService", cast("FastAPI", client.app).state.pack_service)
    service.register("org", pack_path)

    def reject_delete(pack_name: str, gate_id: str) -> None:
        raise packs_module.PackError("gate validation failed")

    monkeypatch.setattr(service, "delete_gate", reject_delete)
    response = _as_httpx(client).delete(
        "/api/v1/packs/org/gates/release",
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "gate validation failed"


def test_pack_policy_list_returns_422_for_malformed_pack(client: TestClient, tmp_path: Path) -> None:
    pack_path = _write_unknown_check_pack(tmp_path / "packs")
    cast("FastAPI", client.app).state.pack_service.register("bad", pack_path)

    response = _get(client, "/api/v1/packs/bad/policies")

    assert response.status_code == 422
    assert "unknown deterministic check" in response.text


def test_pack_validate_reports_gate_errors(tmp_path: Path) -> None:
    from conformdag.platform.packs import PackService, PackValidationResult

    pack_path = tmp_path / "pack.yaml"
    pack_path.write_text(
        "schema_version: '1'\n"
        "id: x\n"
        "version: '1'\n"
        "policies: []\n"
        "quality_gates:\n"
        "  - id: a\n"
        "    rules:\n"
        "      - type: max-findings\n"
        "        count: 1\n"
        "  - id: a\n"
        "    rules:\n"
        "      - type: max-findings\n"
        "        count: 2\n",
        encoding="utf-8",
    )
    service = PackService({"test": pack_path})

    result = service.validate_pack("test")

    assert isinstance(result, PackValidationResult)
    assert not result.valid
    assert any("unique" in error for error in result.errors)


def test_pack_list_endpoint_returns_empty_when_no_packs(client: TestClient) -> None:
    result = _get(client, "/api/v1/packs")
    assert result.status_code == 200
    assert result.json() == []


def test_pack_delete_endpoint_returns_404_for_unknown(client: TestClient) -> None:
    """Verify the delete endpoint returns 404 for a nonexistent policy."""
    result = _as_httpx(client).delete(
        "/api/v1/packs/nonexistent/policies/AIR-DET-001",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert result.status_code == 404


def test_pack_validate_endpoint_returns_404_for_unknown_pack(client: TestClient) -> None:
    result = _post(
        client,
        "/api/v1/packs/nonexistent/validate",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert result.status_code == 404


def test_pack_policy_delete_endpoint_returns_404_for_unknown_policy(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    result = _as_httpx(client).delete(
        "/api/v1/packs/org/policies/AIR-NOPE-001",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert result.status_code == 404
    assert pack_path.is_file()
