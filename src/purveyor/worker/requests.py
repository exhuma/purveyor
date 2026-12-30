"""
HTTP requests that are repeated when a server has a bad moment.
"""

import time
from collections.abc import Callable
from typing import Any

import httpx

_ATTEMPTS = 4
_LONGEST_PAUSE = 60


class UnreachableError(Exception):
    """
    A server gives no useful answer, even after some attempts.
    """


def request(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    attempts: int = _ATTEMPTS,
    pause: Callable[[float], None] = time.sleep,
    most_bytes: int | None = None,
    **options: Any,
) -> httpx.Response:
    """
    Send a request that may be repeated, and return the answer.

    With *most_bytes*, a longer answer raises UnreachableError, and the
    answer must not be compressed.
    """
    for attempt in range(1, attempts + 1):
        wait = 2.0 ** (attempt - 1)
        try:
            answer = _send(client, method, url, most_bytes, options)
        except httpx.TransportError as error:
            reason = type(error).__name__
        else:
            if answer.status_code != 429 and answer.status_code < 500:
                return answer
            reason = f"status {answer.status_code}"
            asked = answer.headers.get("Retry-After", "")
            if asked.isdigit():
                wait = float(asked)
        if attempt < attempts:
            pause(min(wait, _LONGEST_PAUSE))
    raise UnreachableError(reason)


def _send(
    client: httpx.Client,
    method: str,
    url: str,
    most_bytes: int | None,
    options: dict[str, Any],
) -> httpx.Response:
    if most_bytes is None:
        return client.request(method, url, **options)
    content = bytearray()
    with client.stream(method, url, **options) as answer:
        # Never unpacked: a small answer could become a huge one.
        for part in answer.iter_raw():
            content += part
            if len(content) > most_bytes:
                raise UnreachableError(f"more than {most_bytes} bytes")
    headers = httpx.Headers(answer.headers)
    headers.pop("Content-Encoding", None)
    return httpx.Response(
        answer.status_code, headers=headers, content=bytes(content)
    )
