"""
Talk to the server, as ``docs/runner-interface.md`` describes.
"""

import ssl
import uuid
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import quote

import httpx
from opentelemetry import propagate
from pydantic import BaseModel, ValidationError

from purveyor.runners.capabilities import Capabilities
from purveyor.sync.delivery import Problem
from purveyor.worker.requests import UnreachableError, request

_ACCEPT = "application/vnd.purveyor.runner+json; v=1.1"
_WAIT_SECONDS = 25


class RefusedError(Exception):
    """
    The server refuses a request. *code* and the message are its own.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        """
        Keep what the server said.
        """
        super().__init__(message)
        self.status = status
        self.code = code


class JobLostError(Exception):
    """
    The job is no longer this runner's.
    """


class Credential(BaseModel):
    """
    The access token of a job: none, one the runner knows, or the token.
    """

    kind: str
    name: str = ""
    token: str = ""


class JobLimits(BaseModel):
    """
    How much the server takes.
    """

    file_bytes: int
    collections: int


class Order(BaseModel):
    """
    A job as the server describes it.
    """

    id: uuid.UUID
    attempt: int
    lease_seconds: int
    space: str
    adapter: str
    settings: dict[str, Any]
    credential: Credential
    include: list[str]
    exclude: list[str]
    limits: JobLimits
    known: dict[str, str]


class Server:
    """
    The server of a runner.
    """

    def __init__(
        self,
        url: str,
        token: Callable[[], str],
        certificates: ssl.SSLContext,
    ) -> None:
        """
        Use the *token* that is valid at the time of each request.
        """
        self._token = token
        self._client = httpx.Client(
            base_url=f"{url}/",
            headers={"Accept": _ACCEPT},
            verify=certificates,
            timeout=httpx.Timeout(60, connect=10),
        )

    def close(self) -> None:
        """
        Close the connections.
        """
        self._client.close()

    def register(self, able: Capabilities) -> dict[str, Any]:
        """
        Say what the runner can do. Return its id and name.
        """
        body = able.model_dump(mode="json", exclude_none=True)
        answer = self.send("PUT", "runner", attempts=1, json=body)
        return dict(_json(answer))

    def claim(self) -> Order | None:
        """
        Wait a while for a job.
        """
        answer = self.send(
            "POST", "claims", attempts=1, json={"wait_seconds": _WAIT_SECONDS}
        )
        if answer.status_code == 204:
            return None
        try:
            return Order.model_validate(_json(answer))
        except ValidationError as error:
            raise UnreachableError("a job in an unknown form") from error

    def send(
        self, method: str, url: str, *, attempts: int = 4, **options: Any
    ) -> httpx.Response:
        """
        Send a request. Raise RefusedError if the server doesn't accept it.
        """
        headers = {"Authorization": f"Bearer {self._token()}"}
        propagate.inject(headers)
        answer = request(
            self._client,
            method,
            url,
            attempts=attempts,
            headers=headers,
            **options,
        )
        if answer.is_success:
            return answer
        try:
            said = answer.json()
            code, message = str(said["code"]), str(said["message"])
        except ValueError, KeyError, TypeError:
            code, message = "unexpected_answer", f"status {answer.status_code}"
        raise RefusedError(answer.status_code, code, message)


class JobLink:
    """
    The requests for one job.
    """

    def __init__(self, server: Server, order: Order) -> None:
        """
        Act for the job *order*.
        """
        self._server = server
        self._url = f"jobs/{order.id}"
        self._attempt = {"attempt": str(order.attempt)}

    def renew(self) -> None:
        """
        Keep the job for another while.
        """
        self._put("lease")

    def is_unchanged(self, key: str, revision: str) -> bool:
        """
        Say that a collection is unchanged. Return whether the server agrees.
        """
        try:
            self._put(
                f"collections/{key}",
                json={"unchanged": True, "revision": revision},
            )
        except RefusedError as error:
            if error.code == "other_revision":
                return False
            raise
        return True

    def list_files(self, key: str, listing: dict[str, Any]) -> list[str]:
        """
        List the files of a collection. Return the paths to send.
        """
        answer = self._put(f"collections/{key}", json=listing)
        return list(_json(answer)["wanted"])

    def send_file(self, key: str, path: str, content: bytes) -> None:
        """
        Send the content of a file.
        """
        self._put(
            f"collections/{key}/files/{quote(path, safe='/')}", content=content
        )

    def finish(
        self, outcome: str, problems: Sequence[Problem], *, complete: bool
    ) -> None:
        """
        End the job.
        """
        body = {
            "outcome": outcome,
            "complete": complete,
            "problems": listed(problems),
        }
        self._put("result", json=body)

    def _put(self, url: str, **options: Any) -> httpx.Response:
        try:
            return self._server.send(
                "PUT", f"{self._url}/{url}", params=self._attempt, **options
            )
        except RefusedError as error:
            if error.code == "conflict":
                raise JobLostError from error
            raise


def listed(problems: Sequence[Problem]) -> list[dict[str, str]]:
    """
    Return problems in the form the server takes. It keeps 100 of them.
    """
    return [
        {"code": p.code, "subject": p.subject, "message": p.message}
        for p in problems[:100]
    ]


def _json(answer: httpx.Response) -> Any:
    try:
        return answer.json()
    except ValueError as error:
        raise UnreachableError("an answer that is not JSON") from error
