"""The size limit on what a model server sends back."""

from __future__ import annotations

import gzip
from collections.abc import Iterator

import httpx
import pytest

from conformdag.semantic.transport import MAX_ANSWER_BYTES, AnswerTooLargeError, post_json

_CHUNK = b" " * 65_536


class _Endless(httpx.SyncByteStream):
    """An answer without an end that counts what was read of it."""

    def __init__(self) -> None:
        self.sent = 0

    def __iter__(self) -> Iterator[bytes]:
        while True:
            self.sent += len(_CHUNK)
            yield _CHUNK


def _post(response: httpx.Response) -> httpx.Response:
    with httpx.Client(transport=httpx.MockTransport(lambda _: response)) as client:
        return post_json(client, "https://model.example/v1", {"model": "m"}, timeout=5)


def test_reading_stops_at_the_limit() -> None:
    stream = _Endless()

    with pytest.raises(AnswerTooLargeError, match="larger than 4 MB"):
        _post(httpx.Response(200, stream=stream))

    assert stream.sent <= MAX_ANSWER_BYTES + len(_CHUNK)


def test_an_answer_at_the_limit_is_read_whole() -> None:
    body = b"x" * MAX_ANSWER_BYTES

    assert _post(httpx.Response(200, content=body)).content == body


def test_a_compressed_answer_counts_with_its_decompressed_size() -> None:
    headers = {"content-encoding": "gzip"}

    assert _post(httpx.Response(200, headers=headers, content=gzip.compress(b'{"a": 1}'))).json() == {"a": 1}
    with pytest.raises(AnswerTooLargeError):
        _post(httpx.Response(200, headers=headers, content=gzip.compress(b" " * (MAX_ANSWER_BYTES + 1))))


def test_the_body_of_an_error_is_not_read() -> None:
    stream = _Endless()

    response = _post(httpx.Response(503, stream=stream))

    assert (response.status_code, response.content, stream.sent) == (503, b"", 0)
