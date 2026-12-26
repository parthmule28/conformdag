"""Which requests the semantic baseline sends to the provider, and which answers it refuses."""

from collections.abc import Sequence
from pathlib import Path

import pytest

from conformdag.benchmark_semantic import BenchmarkBaselineError, run_semantic_baseline
from conformdag.models import Confidence, SemanticRequest, SemanticResponse
from conformdag.semantic import SemanticCache


class Provider:
    """Answer each request with its own evidence, optionally dropping the last answers."""

    def __init__(self, unanswered: int = 0) -> None:
        self.asked: list[list[str]] = []
        self.unanswered = unanswered

    def evaluate_many(self, requests: Sequence[SemanticRequest], max_concurrency: int = 4) -> list[SemanticResponse]:
        self.asked.append([request.evidence for request in requests])
        answers = [
            SemanticResponse(
                status="PASS",
                evidence=request.evidence,
                explanation="safe",
                confidence=Confidence.HIGH,
                served_model="pinned",
            )
            for request in requests
        ]
        return answers[: len(answers) - self.unanswered]


def _request(evidence: str) -> SemanticRequest:
    return SemanticRequest(
        policy_id="AIR-TST-001", prompt_version="1", context_hash=evidence, system_prompt="judge", evidence=evidence
    )


def test_only_uncached_requests_are_sent_and_answers_keep_request_order(tmp_path: Path) -> None:
    cache = SemanticCache(tmp_path / "cache.json")
    run_semantic_baseline([_request("b")], Provider(), mode="hybrid", model="pinned", configuration={}, cache=cache)
    provider = Provider()

    result = run_semantic_baseline(
        [_request("a"), _request("b"), _request("c")],
        provider,
        mode="hybrid",
        model="pinned",
        configuration={},
        cache=cache,
    )

    assert provider.asked == [["a", "c"]]
    assert [response.evidence for response in result.responses] == ["a", "b", "c"]
    assert (result.cache_hits, result.total_requests, result.cache_reuse_rate) == (1, 3, 1 / 3)


def test_a_run_with_no_requests_reuses_nothing_and_asks_nothing() -> None:
    provider = Provider()

    result = run_semantic_baseline([], provider, mode="llm-only", model="pinned", configuration={})

    assert (result.responses, result.cache_reuse_rate, provider.asked) == ((), 0.0, [])


def test_an_unknown_mode_is_refused_before_anything_is_sent() -> None:
    provider = Provider()

    with pytest.raises(ValueError, match="llm-only, hybrid, or generic-reviewer"):
        run_semantic_baseline([_request("a")], provider, mode="both", model="pinned", configuration={})

    assert provider.asked == []


def test_a_provider_that_leaves_a_request_unanswered_is_refused() -> None:
    with pytest.raises(BenchmarkBaselineError, match="unexpected response count"):
        run_semantic_baseline(
            [_request("a"), _request("b")], Provider(unanswered=1), mode="hybrid", model="pinned", configuration={}
        )
