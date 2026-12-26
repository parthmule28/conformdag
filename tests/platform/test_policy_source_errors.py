"""Saving a policy whose source document is not UTF-8 is invalid input."""

from pathlib import Path
from typing import cast

import httpx
from fastapi.testclient import TestClient
from platform_api_support import as_httpx, register_org_pack


def test_the_save_is_refused_with_422_and_the_pack_is_not_written(client: TestClient, tmp_path: Path) -> None:
    pack_path = register_org_pack(client, tmp_path)
    (tmp_path / "standards" / "binary.md").write_bytes(b"\xff\xfe\x00")
    before = pack_path.read_bytes()

    response: httpx.Response = as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={
            "title": "t",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "source_document": "standards/binary.md",
            "source_section": "Ownership and metadata",
            "invariant": "i",
        },
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422, response.text
    assert cast("str", response.json()["detail"]).startswith("cannot read source document standards/binary.md: ")
    assert pack_path.read_bytes() == before
