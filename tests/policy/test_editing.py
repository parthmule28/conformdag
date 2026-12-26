"""Tests for transport-independent policy and gate editing."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from shutil import copyfile
from typing import Any, cast

import pytest
from ruamel.yaml import YAML

import conformdag.policy.editing as editing_module
from conformdag.models import Policy, PolicyPack
from conformdag.policy import PolicyValidationError, load_policy_pack
from conformdag.policy.editing import (
    PolicyEditingError,
    PolicyMemberNotFoundError,
    PolicyMutation,
    delete_gate,
    delete_policy,
    upsert_gate,
    upsert_policy,
)
from conformdag.policy.loading import StaleSourcesError


def _write_fixture_pack(tmp_path: Path) -> tuple[Path, Path]:
    pack_path = tmp_path / "policies" / "pack.yaml"
    pack_path.parent.mkdir(parents=True)
    source_path = tmp_path / "standards" / "dag-authoring.md"
    source_path.parent.mkdir(parents=True)
    copyfile("policies/pack.yaml", pack_path)
    copyfile("standards/dag-authoring.md", source_path)
    return pack_path, source_path


def _set_gates(pack_path: Path, gates: list[dict[str, Any]]) -> None:
    yaml = YAML(typ="safe")
    raw = yaml.load(pack_path.read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType]
    pack_data = cast("dict[str, Any]", raw)
    pack_data["quality_gates"] = gates
    with pack_path.open("w", encoding="utf-8") as stream:
        yaml.dump(pack_data, stream)  # pyright: ignore[reportUnknownMemberType]


def _policy_mutation(source_document: str = "standards/dag-authoring.md") -> PolicyMutation:
    return {
        "title": "Updated owner policy",
        "version": "2.0.0",
        "status": "ACTIVE",
        "severity": "high",
        "source_document": source_document,
        "source_section": "Ownership and metadata",
        "invariant": "Every DAG declares an approved owner.",
    }


def _policies(pack: PolicyPack) -> dict[str, Policy]:
    return {policy.id: policy for policy in pack.policies}


# Differs from what the fixture pack stores for AIR-DET-001, so an ignored field is visible.
_NEW_OWNERS: dict[str, object] = {"kind": "required-owner", "allowed_values": ["data-platform"]}
_OWNERS_CHANGED: dict[str, object] = {"allowed_values": ["data-platform"]}

# Every value differs from the model default, so a dropped field is visible.
_CONTRACT_METADATA: dict[str, object] = {
    "ownership": {"owner": "data-team"},
    "scope": {"files": ["dags/new/**/*.py"], "operators": []},
    "exceptions": {"require_reason": False, "require_expiry": False},
    "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"], "blocking": True},
}


@pytest.mark.parametrize(
    ("vocabulary", "configuration_changes", "enforcement_changes"),
    [
        pytest.param(
            {"configuration": _NEW_OWNERS, "deterministic_checks": []},
            _OWNERS_CHANGED,
            {"deterministic_checks": []},
            id="canonical-only",
        ),
        pytest.param(
            {"check_kind": "required-owner", "check_config": {"allowed_values": ["data-platform"]}},
            _OWNERS_CHANGED,
            {},
            id="legacy-only",
        ),
        pytest.param(
            {
                "configuration": _NEW_OWNERS,
                "check_kind": "required-owner",
                "check_config": _NEW_OWNERS,
                "deterministic_checks": [],
                "enforcement": {"type": "deterministic", "deterministic_checks": [], "blocking": True},
            },
            _OWNERS_CHANGED,
            {"deterministic_checks": []},
            id="canonical-equals-legacy",
        ),
        pytest.param({}, {}, {}, id="omitted"),
        pytest.param({"deterministic_checks": []}, {}, {"deterministic_checks": []}, id="checks-only"),
        pytest.param(
            {"deterministic_checks": ["effective-owner"], "enforcement": {"type": "deterministic"}},
            {},
            {"blocking": False},
            id="checks-merged-into-supplied-enforcement",
        ),
        pytest.param({"configuration": None}, {}, {}, id="null-configuration"),
        pytest.param({"check_kind": None, "check_config": None}, {}, {}, id="null-legacy-pair"),
        pytest.param(
            {"configuration": None, "deterministic_checks": None, "check_kind": None, "check_config": None},
            {},
            {},
            id="null-all-vocabulary",
        ),
    ],
)
def test_upsert_policy_resolves_vocabulary(
    tmp_path: Path,
    vocabulary: dict[str, object],
    configuration_changes: dict[str, object],
    enforcement_changes: dict[str, object],
) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    stored = _policies(load_policy_pack(pack_path, tmp_path))["AIR-DET-001"]

    upsert_policy(pack_path, "AIR-DET-001", cast("PolicyMutation", {**_policy_mutation(), **vocabulary}))

    saved = _policies(load_policy_pack(pack_path, tmp_path))["AIR-DET-001"]
    assert saved.configuration.model_dump(mode="json") == {
        **stored.configuration.model_dump(mode="json"),
        **configuration_changes,
    }
    assert saved.enforcement.model_dump(mode="json") == {
        **stored.enforcement.model_dump(mode="json"),
        **enforcement_changes,
    }


@pytest.mark.parametrize(
    ("vocabulary", "message"),
    [
        pytest.param(
            {"check_kind": "required-tags", "check_config": _NEW_OWNERS},
            "check_kind does not match check_config.kind",
            id="kind",
        ),
        pytest.param(
            {
                "configuration": _NEW_OWNERS,
                "check_kind": "required-owner",
                "check_config": {"kind": "required-owner", "allowed_values": ["different"]},
            },
            "configuration vocabulary conflicts between configuration and legacy fields",
            id="config",
        ),
        pytest.param(
            {
                "deterministic_checks": ["effective-owner"],
                "enforcement": {"type": "deterministic", "deterministic_checks": ["tags"]},
            },
            "deterministic check vocabulary conflicts",
            id="nested-checks",
        ),
    ],
)
def test_upsert_policy_rejects_conflicting_vocabulary_without_write(
    tmp_path: Path, vocabulary: dict[str, object], message: str
) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    before = pack_path.read_bytes()

    with pytest.raises(PolicyEditingError, match=message):
        upsert_policy(pack_path, "AIR-DET-001", cast("PolicyMutation", {**_policy_mutation(), **vocabulary}))

    assert pack_path.read_bytes() == before


def test_upsert_policy_refreshes_source_hash_and_preserves_omitted_metadata(tmp_path: Path) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    before = _policies(load_policy_pack(pack_path, tmp_path))["AIR-DET-001"]
    new_source = tmp_path / "standards" / "new-standard.md"
    new_source.write_text("# New Standard\n\n## Owner Policy\nOwners are recorded.\n", encoding="utf-8")
    mutation = _policy_mutation("standards/new-standard.md")
    mutation["source_section"] = "Owner Policy"

    saved = upsert_policy(pack_path, "AIR-DET-001", mutation)

    assert isinstance(saved, PolicyPack)
    updated = _policies(load_policy_pack(pack_path, tmp_path))["AIR-DET-001"]
    assert updated.title == "Updated owner policy"
    assert str(updated.source.document) == "standards/new-standard.md"
    assert updated.source.section == "Owner Policy"
    assert updated.source.content_hash == hashlib.sha256(new_source.read_bytes()).hexdigest()
    assert updated.source.version == before.source.version
    for field in ("ownership", "scope", "exceptions", "enforcement", "configuration", "tags", "safe_path"):
        assert getattr(updated, field) == getattr(before, field)


@pytest.mark.parametrize("missing", list(_CONTRACT_METADATA))
def test_upsert_policy_requires_complete_metadata_for_new_policy(tmp_path: Path, missing: str) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    before = pack_path.read_bytes()
    metadata = {key: value for key, value in _CONTRACT_METADATA.items() if key != missing}
    mutation = cast("PolicyMutation", {**_policy_mutation(), **metadata, "configuration": _NEW_OWNERS})

    with pytest.raises(PolicyEditingError, match=f"requires complete contract metadata; missing: {missing}$"):
        upsert_policy(pack_path, "AIR-NEW-001", mutation)

    assert pack_path.read_bytes() == before


@pytest.mark.parametrize(
    "vocabulary",
    [
        pytest.param({"configuration": _NEW_OWNERS, "deterministic_checks": ["effective-owner"]}, id="canonical"),
        pytest.param({"check_kind": "required-owner", "check_config": _NEW_OWNERS}, id="legacy"),
    ],
)
def test_upsert_policy_creates_policy_from_either_vocabulary(tmp_path: Path, vocabulary: dict[str, object]) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    mutation = cast("PolicyMutation", {**_policy_mutation(), **_CONTRACT_METADATA, **vocabulary})

    upsert_policy(pack_path, "AIR-NEW-001", mutation)

    created = _policies(load_policy_pack(pack_path, tmp_path))["AIR-NEW-001"]
    assert created.configuration.model_dump(mode="json") == {**_NEW_OWNERS, "allowed_pattern": None}
    assert created.enforcement.deterministic_checks == ["effective-owner"]
    assert created.enforcement.blocking is True
    assert created.ownership.owner == "data-team"
    assert created.scope.files == ["dags/new/**/*.py"]
    assert created.exceptions.require_reason is False
    assert created.exceptions.require_expiry is False


def test_upsert_policy_rejects_missing_source_section_without_write(tmp_path: Path) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    before = pack_path.read_bytes()
    mutation = _policy_mutation()
    mutation["source_section"] = "No such section"

    with pytest.raises(PolicyEditingError, match="source section 'No such section' was not found"):
        upsert_policy(pack_path, "AIR-DET-001", mutation)

    assert pack_path.read_bytes() == before


def test_upsert_policy_rejects_missing_source_document_without_write(tmp_path: Path) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    before = pack_path.read_bytes()

    with pytest.raises(PolicyEditingError, match="source document not found"):
        upsert_policy(pack_path, "AIR-DET-001", _policy_mutation("standards/missing.md"))

    assert pack_path.read_bytes() == before


def test_upsert_policy_rejects_unreadable_source_without_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    before = pack_path.read_bytes()
    unreadable = tmp_path / "standards" / "unreadable.md"
    unreadable.write_text("## Ownership and metadata\n", encoding="utf-8")
    mutation = _policy_mutation("standards/unreadable.md")
    real_read_text = Path.read_text

    def read_with_failure(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.resolve() == unreadable.resolve():
            raise OSError("simulated source read failure")
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_with_failure)

    with pytest.raises(OSError, match="simulated source read failure"):
        upsert_policy(pack_path, "AIR-DET-001", mutation)

    assert pack_path.read_bytes() == before


def test_upsert_policy_rejects_invalid_whole_pack_without_write(tmp_path: Path) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    before = pack_path.read_bytes()
    mutation: PolicyMutation = {
        **_policy_mutation(),
        "enforcement": {"type": "deterministic", "deterministic_checks": ["time-travel"]},
        "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
    }

    with pytest.raises(PolicyEditingError, match="unknown deterministic check"):
        upsert_policy(pack_path, "AIR-DET-001", mutation)

    assert pack_path.read_bytes() == before


def test_delete_policy_rejects_gate_reference_without_write(tmp_path: Path) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    _set_gates(pack_path, [{"id": "release", "rules": [{"type": "always-block", "policy_ids": ["AIR-DET-001"]}]}])
    before = pack_path.read_bytes()

    with pytest.raises(PolicyEditingError, match="references unknown policy ids"):
        delete_policy(pack_path, "AIR-DET-001")

    assert pack_path.read_bytes() == before


def test_gate_upsert_replaces_or_appends_without_reordering_other_gates(tmp_path: Path) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    _set_gates(
        pack_path,
        [
            {"id": "release", "rules": [{"type": "no-new-findings"}]},
            {"id": "sandbox", "rules": [{"type": "failure-rate", "max_percent": 50.0}]},
        ],
    )
    release_rules: list[dict[str, object]] = [
        {"type": "always-block", "policy_ids": ["AIR-DET-001"]},
        {"type": "max-findings", "count": 5},
        {"type": "max-severity", "severity": "critical"},
    ]

    replaced = upsert_gate(pack_path, "release", {"rules": [*release_rules]})
    appended = upsert_gate(pack_path, "audit", {"rules": [{"type": "no-new-findings"}]})

    assert isinstance(replaced, PolicyPack)
    saved = load_policy_pack(pack_path, tmp_path).quality_gates
    assert saved == appended.quality_gates
    assert [gate.id for gate in saved] == ["release", "sandbox", "audit"]
    assert [rule.model_dump(mode="json") for rule in saved[0].rules] == release_rules
    assert [rule.model_dump(mode="json") for rule in saved[1].rules] == [{"type": "failure-rate", "max_percent": 50.0}]


def test_delete_gate_removes_only_the_named_gate(tmp_path: Path) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    _set_gates(
        pack_path,
        [{"id": gate_id, "rules": [{"type": "no-new-findings"}]} for gate_id in ("release", "sandbox", "audit")],
    )

    delete_gate(pack_path, "sandbox")

    assert [gate.id for gate in load_policy_pack(pack_path, tmp_path).quality_gates] == ["release", "audit"]


def test_gate_upsert_rejects_invalid_gate_without_write(tmp_path: Path) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)
    _set_gates(pack_path, [{"id": "release", "rules": [{"type": "no-new-findings"}]}])
    before = pack_path.read_bytes()

    with pytest.raises(PolicyEditingError, match="does not match"):
        upsert_gate(
            pack_path,
            "release",
            {"id": "audit", "rules": [{"type": "no-new-findings"}]},
        )
    assert pack_path.read_bytes() == before

    with pytest.raises(PolicyEditingError, match="references unknown policy ids"):
        upsert_gate(
            pack_path,
            "release",
            {"rules": [{"type": "always-block", "policy_ids": ["AIR-NOPE-001"]}]},
        )
    assert pack_path.read_bytes() == before

    with pytest.raises(PolicyEditingError, match="count"):
        upsert_gate(pack_path, "release", {"rules": [{"type": "max-findings"}]})
    assert pack_path.read_bytes() == before


def test_delete_missing_policy_or_gate_raises_typed_error(tmp_path: Path) -> None:
    pack_path, _ = _write_fixture_pack(tmp_path)

    with pytest.raises(PolicyMemberNotFoundError, match="policy.*not found"):
        delete_policy(pack_path, "AIR-NOPE-001")

    with pytest.raises(PolicyMemberNotFoundError, match="gate.*not found"):
        delete_gate(pack_path, "no-such-gate")


def _change_document(source_path: Path) -> None:
    """Change a standards document, so every hash recorded for it is out of date."""
    source_path.write_text(source_path.read_text(encoding="utf-8") + "\nA new paragraph.\n", encoding="utf-8")


def _recorded_hashes(pack_path: Path) -> dict[str, str]:
    yaml = YAML(typ="safe")
    raw = cast("dict[str, Any]", yaml.load(pack_path.read_text(encoding="utf-8")))  # pyright: ignore[reportUnknownMemberType]
    return {policy["id"]: policy["source"]["content_hash"] for policy in raw["policies"]}


def _refused_ids(pack_path: Path, root: Path) -> list[str]:
    """The policies that keep the pack from loading strictly, in order."""
    with pytest.raises(PolicyValidationError) as refused:
        load_policy_pack(pack_path, root)
    assert all("source hash mismatch" in issue for issue in refused.value.issues), refused.value.issues
    return [issue.split(":", 1)[0] for issue in refused.value.issues]


def _delete_a_policy(pack_path: Path) -> None:
    delete_policy(pack_path, "AIR-DET-002")


def _add_a_gate(pack_path: Path) -> None:
    upsert_gate(pack_path, "audit", {"rules": [{"type": "no-new-findings"}]})


def _delete_the_release_gate(pack_path: Path) -> None:
    delete_gate(pack_path, "release")


def test_the_loader_carries_the_pack_only_when_stale_hashes_are_all_it_refuses(tmp_path: Path) -> None:
    pack_path, source_path = _write_fixture_pack(tmp_path)
    _change_document(source_path)

    with pytest.raises(StaleSourcesError) as stale:
        load_policy_pack(pack_path, tmp_path)

    assert [policy.id for policy in stale.value.pack.policies] == _refused_ids(pack_path, tmp_path)
    assert str(stale.value) == "; ".join(stale.value.issues)

    pack_path.write_text(
        pack_path.read_text(encoding="utf-8").replace('"Ownership and metadata"', '"Gone"', 1), encoding="utf-8"
    )
    with pytest.raises(PolicyValidationError, match="source section 'Gone' was not found") as other:
        load_policy_pack(pack_path, tmp_path)
    assert not isinstance(other.value, StaleSourcesError)


def test_saving_a_policy_refreshes_its_own_stale_hash_and_no_other(tmp_path: Path) -> None:
    pack_path, source_path = _write_fixture_pack(tmp_path)
    _change_document(source_path)
    before = _recorded_hashes(pack_path)
    current = hashlib.sha256(source_path.read_bytes()).hexdigest()

    upsert_policy(pack_path, "AIR-DET-001", _policy_mutation())

    assert _recorded_hashes(pack_path) == {**before, "AIR-DET-001": current}
    # Saving one policy is not a review of the others: the pack is still not valid.
    assert _refused_ids(pack_path, tmp_path) == [policy_id for policy_id in before if policy_id != "AIR-DET-001"]


def test_adding_a_policy_to_a_stale_pack_records_the_current_hash(tmp_path: Path) -> None:
    pack_path, source_path = _write_fixture_pack(tmp_path)
    _change_document(source_path)
    before = _recorded_hashes(pack_path)
    mutation = cast("PolicyMutation", {**_policy_mutation(), **_CONTRACT_METADATA, "configuration": _NEW_OWNERS})

    upsert_policy(pack_path, "AIR-NEW-001", mutation)

    assert _recorded_hashes(pack_path) == {
        **before,
        "AIR-NEW-001": hashlib.sha256(source_path.read_bytes()).hexdigest(),
    }


@pytest.mark.parametrize(
    "edit",
    [_delete_a_policy, _add_a_gate, _delete_the_release_gate],
    ids=["delete-policy", "upsert-gate", "delete-gate"],
)
def test_other_edits_of_a_stale_pack_leave_its_hashes_as_they_are(tmp_path: Path, edit: Callable[[Path], None]) -> None:
    pack_path, source_path = _write_fixture_pack(tmp_path)
    _set_gates(pack_path, [{"id": "release", "rules": [{"type": "no-new-findings"}]}])
    _change_document(source_path)
    before = _recorded_hashes(pack_path)

    edit(pack_path)

    after = _recorded_hashes(pack_path)
    assert after == {policy_id: before[policy_id] for policy_id in after}
    assert _refused_ids(pack_path, tmp_path) == list(after)


@pytest.mark.parametrize(
    "edit",
    [_delete_a_policy, _add_a_gate, _delete_the_release_gate],
    ids=["delete-policy", "upsert-gate", "delete-gate"],
)
def test_a_stale_pack_with_another_problem_cannot_be_edited(tmp_path: Path, edit: Callable[[Path], None]) -> None:
    pack_path, source_path = _write_fixture_pack(tmp_path)
    _set_gates(pack_path, [{"id": "release", "rules": [{"type": "no-new-findings"}]}])
    pack_path.write_text(
        pack_path.read_text(encoding="utf-8").replace("section: Ownership and metadata", "section: Gone", 1),
        encoding="utf-8",
    )
    _change_document(source_path)
    before = pack_path.read_bytes()

    with pytest.raises(PolicyValidationError, match="source section 'Gone' was not found"):
        edit(pack_path)
    with pytest.raises(PolicyValidationError, match="source section 'Gone' was not found"):
        upsert_policy(pack_path, "AIR-DET-002", _policy_mutation())

    assert pack_path.read_bytes() == before


def test_a_stale_pack_refuses_an_edit_that_adds_another_problem(tmp_path: Path) -> None:
    pack_path, source_path = _write_fixture_pack(tmp_path)
    _set_gates(pack_path, [{"id": "release", "rules": [{"type": "always-block", "policy_ids": ["AIR-DET-001"]}]}])
    _change_document(source_path)
    before = pack_path.read_bytes()
    unknown_check: PolicyMutation = {
        **_policy_mutation(),
        "enforcement": {"type": "deterministic", "deterministic_checks": ["time-travel"]},
    }

    with pytest.raises(PolicyEditingError, match="references unknown policy ids") as deleting:
        delete_policy(pack_path, "AIR-DET-001")
    with pytest.raises(PolicyEditingError, match="unknown deterministic check") as saving:
        upsert_policy(pack_path, "AIR-DET-001", unknown_check)

    # The refusal names what refused the edit, not the stale hashes it would have left.
    assert "hash mismatch" not in f"{deleting.value} {saving.value}"
    assert pack_path.read_bytes() == before


def test_an_edit_never_adds_a_stale_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path, source_path = _write_fixture_pack(tmp_path)
    before = pack_path.read_bytes()
    validate = cast("Callable[..., list[str]]", editing_module.__dict__["validate_policy_provenance"])

    def change_the_document_first(pack: PolicyPack, **paths: Path) -> list[str]:
        _change_document(source_path)
        return validate(pack, **paths)

    monkeypatch.setattr(editing_module, "validate_policy_provenance", change_the_document_first)

    with pytest.raises(PolicyEditingError, match="AIR-DET-001: source hash mismatch"):
        _add_a_gate(pack_path)

    assert pack_path.read_bytes() == before
