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
    **options: Any,
) -> httpx.Response:
    """
    Send a request that may be repeated, and return the answer.
    """
    for attempt in range(1, attempts + 1):
        wait = 2.0 ** (attempt - 1)
        try:
            answer = client.request(method, url, **options)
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
