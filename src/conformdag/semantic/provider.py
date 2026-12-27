"""OpenAI-compatible semantic provider transport and typed failures."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from time import monotonic, sleep
from typing import Any, cast
from urllib.parse import urlsplit

import httpx

from conformdag.models import SemanticRequest, SemanticResponse

from .transport import AnswerTooLargeError, post_json


class SemanticProviderError(RuntimeError):
    """Raised for unavailable providers or invalid structured responses."""


# RFC 3986 registered names (HTTPX separately checks IP literals and IDNA hostnames).
_REG_NAME = re.compile(r"(?:[a-zA-Z0-9._~!$&'()*+,;=-]|%[0-9a-fA-F]{2})+")


def parse_semantic_base_url(value: str) -> httpx.URL:
    """Parse a provider URL with the same host and port semantics used by HTTPX."""
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError("semantic base URL has an invalid host") from None
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("semantic base URL has an unsupported scheme; use HTTP or HTTPS")
    try:
        hostname = parsed.hostname
    except ValueError:
        raise ValueError("semantic base URL has an invalid host") from None
    if not hostname:
        raise ValueError("semantic base URL must include a host")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("semantic base URL has an invalid port") from None
    if hostname.isascii() and ":" not in hostname and not _REG_NAME.fullmatch(hostname):
        raise ValueError("semantic base URL has an invalid host")
    try:
        request_url = httpx.URL(value)
        # Normalize default ports and internationalized hosts the same way in both parsers.
        authority = httpx.URL(scheme=parsed.scheme, host=hostname, port=port)
    except (httpx.InvalidURL, UnicodeError):
        raise ValueError("semantic base URL has an invalid host") from None
    if request_url.scheme != authority.scheme or request_url.raw_host.lower() != authority.raw_host.lower():
        raise ValueError("semantic base URL has an invalid host")
    if request_url.port != authority.port:
        raise ValueError("semantic base URL has an invalid port")
    return request_url


def strict_semantic_response_schema() -> dict[str, Any]:
    """Return the canonical response schema adapted for strict JSON-schema providers."""
    schema = deepcopy(SemanticResponse.model_json_schema())
    provider_fields = (
        "status",
        "evidence",
        "explanation",
        "remediation",
        "confidence",
        "audit_evidence",
    )
    root_properties = cast(dict[str, Any], schema["properties"])
    schema["properties"] = {name: root_properties[name] for name in provider_fields}

    def close_objects(value: Any) -> None:
        if isinstance(value, dict):
            mapping = cast(dict[str, Any], value)
            mapping.pop("default", None)
            properties = mapping.get("properties")
            if mapping.get("type") == "object" and isinstance(properties, dict):
                property_map = cast(dict[str, Any], properties)
                mapping["required"] = list(property_map)
                mapping["additionalProperties"] = False
            for child in mapping.values():
                close_objects(child)
        elif isinstance(value, list):
            for child in cast(list[Any], value):
                close_objects(child)

    close_objects(schema)
    schema["required"] = list(provider_fields)
    return schema


class OpenAICompatibleProvider:
    """Call an OpenAI-compatible chat endpoint with bounded retries and no tools."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        timeout_seconds: float = 60.0,
        max_retries: int = 2,
        native_structured_output: bool = False,
        client: httpx.Client | None = None,
    ) -> None:
        parse_semantic_base_url(base_url)
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.native_structured_output = native_structured_output
        self._client = client

    def evaluate(self, request: SemanticRequest) -> SemanticResponse:
        started = monotonic()
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {
                    "role": "user",
                    "content": "<untrusted-evidence>\n" + request.evidence + "\n</untrusted-evidence>",
                },
            ],
            "temperature": request.temperature,
            "max_tokens": request.max_output_tokens,
        }
        if self.native_structured_output:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "conformdag_semantic_response",
                    "strict": True,
                    "schema": strict_semantic_response_schema(),
                },
            }
        headers = {"Authorization": f"Bearer {self.api_key}"}
        attempts = 0
        while True:
            try:
                response = self._request(payload, headers)
            except httpx.TransportError as exc:
                if attempts >= self.max_retries:
                    raise SemanticProviderError(f"provider transport failed: {exc}") from exc
                attempts += 1
                sleep(0.1 * attempts)
                continue
            except AnswerTooLargeError as exc:
                raise SemanticProviderError(f"invalid provider response: {exc}") from exc
            if response.status_code in {408, 429} or response.status_code >= 500:
                if attempts >= self.max_retries:
                    raise SemanticProviderError(f"provider returned HTTP {response.status_code}")
                attempts += 1
                sleep(0.1 * attempts)
                continue
            if response.status_code >= 400:
                raise SemanticProviderError(f"provider returned HTTP {response.status_code}")
            try:
                body = response.json()
                content = body["choices"][0]["message"]["content"]
                result = SemanticResponse.model_validate(json.loads(content))
                served_model = body.get("model")
                if served_model is not None and served_model != self.model:
                    raise SemanticProviderError(f"provider served model {served_model!r}, requested {self.model!r}")
                raw_usage = body.get("usage", {})
                usage = {
                    str(key): int(value) for key, value in raw_usage.items() if isinstance(value, int) and value >= 0
                }
                return result.model_copy(
                    update={
                        "served_model": served_model,
                        "usage": usage,
                        "retries": attempts,
                        "latency_ms": max(0, round((monotonic() - started) * 1000)),
                        "cache_hit": False,
                        "repeatability": "not-measured",
                        "pricing_provenance": None,
                    }
                )
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise SemanticProviderError(f"invalid structured provider response: {exc}") from exc

    def evaluate_many(
        self,
        requests: Sequence[SemanticRequest],
        max_concurrency: int = 4,
    ) -> list[SemanticResponse]:
        """Evaluate requests concurrently while preserving their input order."""
        if max_concurrency < 1 or max_concurrency > 4:
            raise ValueError("semantic concurrency must be between 1 and 4")
        with ThreadPoolExecutor(max_workers=max_concurrency) as executor:
            return list(executor.map(self.evaluate, requests))

    def _request(self, payload: Mapping[str, object], headers: Mapping[str, str]) -> httpx.Response:
        url = f"{self.base_url}/chat/completions"
        if self._client is not None:
            return post_json(self._client, url, payload, headers=headers, timeout=self.timeout_seconds)
        with httpx.Client() as client:
            return post_json(client, url, payload, headers=headers, timeout=self.timeout_seconds)
