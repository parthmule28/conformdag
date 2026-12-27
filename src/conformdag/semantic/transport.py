"""The bounded HTTP request that both model clients share."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

import httpx

MAX_ANSWER_BYTES: Final = 4 * 1024 * 1024


class AnswerTooLargeError(ValueError):
    """Raised when a model server sends more than ``MAX_ANSWER_BYTES``."""


def post_json(
    client: httpx.Client,
    url: str,
    payload: Mapping[str, object],
    *,
    timeout: float,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    """Post a request and read no more than ``MAX_ANSWER_BYTES`` of a successful answer.

    Returns:
        The status with the decoded body. The body of an unsuccessful answer is not read and stays empty.

    Raises:
        AnswerTooLargeError: The answer is larger than that, also after decompression.
        httpx.HTTPError: The request failed.
    """
    body = bytearray()
    with client.stream("POST", url, json=payload, headers=headers, timeout=timeout) as response:
        if response.is_success:
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_ANSWER_BYTES:
                    raise AnswerTooLargeError(f"the answer is larger than {MAX_ANSWER_BYTES // 1024**2} MB")
    return httpx.Response(response.status_code, content=bytes(body), request=response.request)
