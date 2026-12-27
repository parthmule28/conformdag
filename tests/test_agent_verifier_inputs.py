"""What the verifier does with a response that holds no verdict, and with a damaged cache."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from conformdag.agent import VerdictError, Verifier, VerifierRequest
from conformdag.models import ScanReport
from conformdag.scan import scan_repository
from conformdag.semantic.transport import MAX_ANSWER_BYTES

APPROVAL = {"verdict": "approve", "reason_code": "no-semantic-change", "confidence": "high"}
ANSWER = {"choices": [{"message": {"content": json.dumps(APPROVAL)}}]}


@pytest.fixture(name="report")
def report_fixture(tmp_path: Path, build_repository: Callable[[Path], Path]) -> ScanReport:
    repository = build_repository(tmp_path / "repo")
    return scan_repository(repository, repository / "policies/pack.yaml")


def _verifier(cache_path: Path, asked: list[httpx.Request], payload: dict[str, Any]) -> Verifier:
    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json=payload)

    return Verifier(
        "https://verifier.test/api",
        "key",
        VerifierRequest(model="verifier-model"),
        cache_path=cache_path,
        transport=httpx.MockTransport(answer),
    )


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({}, id="no_choices"),
        pytest.param({"choices": []}, id="empty_choices"),
        pytest.param({"choices": [{"message": None}]}, id="no_message"),
    ],
)
def test_a_response_without_a_message_is_an_error(tmp_path: Path, report: ScanReport, payload: dict[str, Any]) -> None:
    cache_path = tmp_path / "verdicts.json"

    with pytest.raises(VerdictError, match="no message content"):
        _verifier(cache_path, [], payload).verify("diff", report, report)

    assert not cache_path.exists()


def test_a_verifier_answer_over_the_limit_is_refused(tmp_path: Path, report: ScanReport) -> None:
    cache_path = tmp_path / "verdicts.json"
    asked: list[httpx.Request] = []

    with pytest.raises(VerdictError, match="request to verifier.test failed: the answer is larger than 4 MB"):
        _verifier(cache_path, asked, {**ANSWER, "padding": "x" * MAX_ANSWER_BYTES}).verify("diff", report, report)

    assert len(asked) == 1
    assert not cache_path.exists()


@pytest.mark.parametrize(
    "damaged",
    [
        pytest.param('["approve"]', id="file_is_not_a_mapping"),
        pytest.param('{"KEY": "approve"}', id="entry_is_not_a_mapping"),
        pytest.param('{"KEY": {"verdict": "maybe"}}', id="entry_is_not_a_verdict"),
    ],
)
def test_a_damaged_cache_entry_is_asked_again_and_replaced(tmp_path: Path, report: ScanReport, damaged: str) -> None:
    cache_path = tmp_path / "verdicts.json"
    asked: list[httpx.Request] = []
    _verifier(cache_path, asked, ANSWER).verify("diff", report, report)
    [key] = json.loads(cache_path.read_text(encoding="utf-8"))
    cache_path.write_text(damaged.replace("KEY", key), encoding="utf-8")

    verdict = _verifier(cache_path, asked, ANSWER).verify("diff", report, report)

    assert verdict.verdict == "approve"
    assert len(asked) == 2
    assert json.loads(cache_path.read_text(encoding="utf-8"))[key]["verdict"] == "approve"


def test_caching_one_verdict_keeps_the_others(tmp_path: Path, report: ScanReport) -> None:
    cache_path = tmp_path / "verdicts.json"
    asked: list[httpx.Request] = []
    verifier = _verifier(cache_path, asked, ANSWER)
    verifier.verify("first diff", report, report)
    verifier.verify("second diff", report, report)

    verifier.verify("first diff", report, report)

    assert len(asked) == 2
