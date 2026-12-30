"""
A minimal runner that speaks the HTTP interface, for the tests.
"""

import hashlib
from typing import Any

from fastapi.testclient import TestClient
from httpx import Response

#: The server in the addresses of the tests' sources.
HOST = "git.example.org"
ACCEPT = "application/vnd.purveyor.runner+json; v=1.0"


class FakeRunner:
    """
    Sends what a runner would send. Every method returns the raw answer.
    """

    def __init__(self, http: TestClient, token: str) -> None:
        """
        Use *token* for all requests.
        """
        self._http = http
        self.token = token
        self.headers = {"Authorization": f"Bearer {token}", "Accept": ACCEPT}

    def put(self, path: str, **options: Any) -> Response:
        """
        Send a PUT request.
        """
        answer: Response = self._http.put(path, headers=self.headers, **options)
        return answer

    def register(
        self,
        *adapters: str,
        hosts: dict[str, list[str]] | None = None,
        folders: dict[str, list[str]] | None = None,
        credentials: dict[str, list[str]] | None = None,
    ) -> Response:
        """
        Say what this runner can do; names map to the allowed spaces.

        Without *hosts*, it can read from the usual one of the tests.
        """

        def offers(items: dict[str, list[str]] | None) -> list[Any]:
            return [
                {"name": name, "spaces": spaces}
                for name, spaces in (items or {}).items()
            ]

        able = {
            "adapters": adapters or ["git"],
            "hosts": offers({HOST: ["*"]} if hosts is None else hosts),
            "folders": offers(folders),
            "credentials": offers(credentials),
        }
        return self.put("/runner", json=able)

    def claim(self, wait_seconds: int = 0) -> dict[str, Any] | None:
        """
        Ask for a job, by default without waiting for one.
        """
        answer = self._http.post(
            "/claims",
            json={"wait_seconds": wait_seconds},
            headers=self.headers,
        )
        if answer.status_code == 204:
            return None
        assert answer.status_code == 201, answer.text
        job: dict[str, Any] = answer.json()
        return job

    def list_files(
        self,
        job: dict[str, Any],
        files: dict[str, bytes],
        *,
        key: str = "repo",
        revision: str = "r1",
        problems: tuple[dict[str, str], ...] = (),
    ) -> Response:
        """
        List *files*, a map of paths to contents.
        """
        listed = [
            {
                "path": path,
                "size": len(content),
                "version": hashlib.sha1(content).hexdigest(),  # noqa: S324
            }
            for path, content in files.items()
        ]
        return self.put(
            _url(job, f"collections/{key}"),
            json={
                "name": key,
                "revision": revision,
                "files": listed,
                "problems": problems,
            },
        )

    def send(
        self,
        job: dict[str, Any],
        path: str,
        content: bytes,
        *,
        key: str = "repo",
    ) -> Response:
        """
        Send the content of a file.
        """
        return self.put(
            _url(job, f"collections/{key}/files/{path}"), content=content
        )

    def finish(self, job: dict[str, Any], **result: Any) -> Response:
        """
        End the job, by default with success.
        """
        body = {"outcome": "succeeded", "complete": True} | result
        return self.put(_url(job, "result"), json=body)

    def deliver(
        self,
        job: dict[str, Any],
        files: dict[str, bytes],
        *,
        key: str = "repo",
        revision: str = "r1",
    ) -> list[str]:
        """
        List the files and send those the server wants. Return their paths.
        """
        answer = self.list_files(job, files, key=key, revision=revision)
        assert answer.status_code == 200, answer.text
        wanted: list[str] = answer.json()["wanted"]
        for path in wanted:
            sent = self.send(job, path, files[path], key=key)
            assert sent.status_code == 204, sent.text
        return wanted


def _url(job: dict[str, Any], rest: str) -> str:
    return f"/jobs/{job['id']}/{rest}?attempt={job['attempt']}"
