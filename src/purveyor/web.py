"""
The HTTP interface that runners use, as a FastAPI router.

``docs/runner-interface.md`` describes it for both sides.
"""

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from fastapi import APIRouter, FastAPI, Path, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    RootModel,
    StringConstraints,
    ValidationError,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from purveyor.cipher import Cipher, UnreadableSecretError
from purveyor.clock import Clock, utc_now
from purveyor.errors import (
    ConflictError,
    ForbiddenError,
    InvalidError,
    NotFoundError,
    PurveyorError,
)
from purveyor.runners.capabilities import Capabilities
from purveyor.runners.models import Runner
from purveyor.runners.service import authenticate
from purveyor.sources.models import CredentialKind, Source
from purveyor.spaces.models import Space
from purveyor.sync import queue
from purveyor.sync.delivery import (
    Delivery,
    Limits,
    ListedFile,
    OnSynced,
    OtherRevisionError,
    Problem,
    TooLargeError,
)
from purveyor.sync.models import Collection, Job

MEDIA_TYPE = "application/vnd.purveyor.runner+json"
VERSION = "1.1"

#: Enough for a listing of 5000 files with long paths and addresses.
_MAX_JSON_BYTES = 8 * 1024 * 1024
#: Loaded with every request of the runner, so it has to stay small.
_MAX_CAPABILITIES_BYTES = 64 * 1024

_log = logging.getLogger(__name__)
_MAX_WAIT_SECONDS = 25
#: How often all waiting runners together look for a job.
_LOOKS_PER_SECOND = 50


class UnauthorizedError(PurveyorError):
    """
    The request has no valid runner token.
    """


class UnsupportedVersionError(PurveyorError):
    """
    The runner and the server speak different versions.
    """


_STATUS: tuple[tuple[type[PurveyorError], int, str], ...] = (
    (UnauthorizedError, 401, "unauthorized"),
    (ForbiddenError, 403, "forbidden"),
    (NotFoundError, 404, "not_found"),
    (UnsupportedVersionError, 406, "unsupported_version"),
    (OtherRevisionError, 409, "other_revision"),
    (ConflictError, 409, "conflict"),
    (TooLargeError, 413, "too_large"),
    (InvalidError, 422, "invalid"),
)


@dataclass(frozen=True, slots=True, kw_only=True)
class RunnerApi:
    """
    What the interface needs from the application.

    *include* and *exclude* are the patterns of the files the application
    wants, such as ``**/*.md``. *on_synced* is called with new content.
    """

    sessions: sessionmaker[Session]
    cipher: Cipher
    include: tuple[str, ...]
    on_synced: OnSynced
    exclude: tuple[str, ...] = ()
    limits: Limits = field(default_factory=Limits)
    clock: Clock = utc_now


def _without_nul(text: str) -> str:
    # PostgreSQL can't store this character.
    return text.replace("\0", "")


type _Text = Annotated[
    str, StringConstraints(max_length=2000), AfterValidator(_without_nul)
]
#: Applications show it as a link, so it must not be a script.
type _WebAddress = Annotated[
    str, StringConstraints(max_length=2000, pattern=r"^(https?://[!-~]+)?$")
]
type _Token = Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,200}$")]


class _File(BaseModel):
    path: str
    version: _Token
    size: Annotated[int, Field(ge=0)]
    url: _WebAddress = ""
    author: _Text = ""


class _Problem(BaseModel):
    code: Annotated[str, StringConstraints(pattern=r"^[a-z_]{1,50}$")]
    message: _Text
    subject: _Text = ""


class _Listing(BaseModel):
    name: Annotated[
        str,
        StringConstraints(min_length=1, max_length=500),
        AfterValidator(_without_nul),
    ]
    revision: _Token
    files: list[_File]
    problems: list[_Problem] = []


class _Unchanged(BaseModel):
    unchanged: Literal[True]
    revision: _Token


class _CollectionBody(RootModel[_Unchanged | _Listing]):
    pass


class _Result(BaseModel):
    outcome: Literal["succeeded", "failed"]
    complete: bool = False
    problems: list[_Problem] = []


class _Claim(BaseModel):
    wait_seconds: Annotated[int, Field(ge=0)] = 0


type _Key = Annotated[str, Path(pattern=r"^[A-Za-z0-9._-]{1,200}$")]
type _Attempt = Annotated[int, Query(ge=1)]


def add_error_handler(app: FastAPI) -> None:
    """
    Answer with the matching status code when the library raises an error.
    """

    def handle(_request: Request, error: Exception) -> JSONResponse:
        status, code = 500, "internal"
        for kind, status_, code_ in _STATUS:
            if isinstance(error, kind):
                status, code = status_, code_
                break
        headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
        return JSONResponse(
            {"code": code, "message": str(error)}, status, headers
        )

    app.add_exception_handler(PurveyorError, handle)


class _Routes:
    """
    The handlers of the routes, with what they all need.
    """

    def __init__(self, api: RunnerApi) -> None:
        self._api = api
        #: How many requests are waiting for a job in this process.
        self._waiting = 0

    async def _run[T](
        self, request: Request, action: Callable[[Session, Runner], T]
    ) -> T:
        """
        Run *action* for the runner that sent the request, and commit.
        """
        _check_version(request)
        token = _token(request)

        def work() -> T:
            with self._api.sessions.begin() as session:
                try:
                    runner = authenticate(session, token, self._api.clock)
                except NotFoundError as error:
                    raise UnauthorizedError(str(error)) from error
                return action(session, runner)

        return await run_in_threadpool(work)

    async def _deliver[T](
        self, request: Request, action: Callable[[Delivery], T]
    ) -> T:
        return await self._run(
            request,
            lambda session, runner: action(
                Delivery(session, runner, self._api.limits, self._api.clock)
            ),
        )

    async def _body[M: BaseModel](
        self, request: Request, model: type[M], limit: int = _MAX_JSON_BYTES
    ) -> M:
        # Checked first, so that strangers can't make the server read much.
        await self._run(request, lambda _session, _runner: None)
        return _parse(model, await _read(request, limit))

    async def register(self, request: Request) -> Response:
        """
        Note what the runner can do.
        """
        able = await self._body(request, Capabilities, _MAX_CAPABILITIES_BYTES)

        def action(_session: Session, runner: Runner) -> dict[str, Any]:
            runner.capabilities = able.model_dump(mode="json")
            _log.info(
                "Runner registered",
                extra={"purveyor.runner.id": str(runner.id)},
            )
            return {
                "id": str(runner.id),
                "name": runner.name,
                "shared": runner.shared,
            }

        return _answer(await self._run(request, action))

    async def claim(self, request: Request) -> Response:
        """
        Give the runner a job, waiting for one if it wants to.
        """
        wait = (await self._body(request, _Claim)).wait_seconds
        loop = asyncio.get_running_loop()
        end = loop.time() + min(wait, _MAX_WAIT_SECONDS)

        def action(session: Session, runner: Runner) -> dict[str, Any] | None:
            found = queue.claim(session, runner, self._api.clock())
            if found is None:
                return None
            try:
                return _job(session, self._api, *found)
            except UnreadableSecretError as error:
                # Otherwise this job would be in the way of all others.
                queue.fail(
                    session,
                    found[0],
                    "credential_unreadable",
                    str(error),
                    self._api.clock(),
                )
                return None

        self._waiting += 1
        try:
            while True:
                job = await self._run(request, action)
                if job is not None:
                    return _answer(job, 201)
                left = end - loop.time()
                if left <= 0 or await request.is_disconnected():
                    return Response(status_code=204)
                # All of them together must not keep the server busy.
                pause = max(1, self._waiting / _LOOKS_PER_SECOND)
                await asyncio.sleep(min(pause, left))
        finally:
            self._waiting -= 1

    async def renew(
        self, request: Request, job_id: uuid.UUID, attempt: _Attempt
    ) -> Response:
        """
        Keep the job.
        """
        await self._deliver(request, lambda d: d.renew(job_id, attempt))
        return Response(status_code=204)

    async def put_collection(
        self, request: Request, job_id: uuid.UUID, key: _Key, attempt: _Attempt
    ) -> Response:
        """
        Take the list of files of a repository or folder.
        """
        listing = (await self._body(request, _CollectionBody)).root

        def action(session: Session, runner: Runner) -> list[str]:
            delivery = Delivery(
                session, runner, self._api.limits, self._api.clock
            )
            if isinstance(listing, _Unchanged):
                delivery.keep(
                    job_id, attempt, key=key, revision=listing.revision
                )
                return []
            return delivery.list_files(
                job_id,
                attempt,
                key=key,
                name=listing.name,
                revision=listing.revision,
                files=[ListedFile(**f.model_dump()) for f in listing.files],
                problems=[Problem(**p.model_dump()) for p in listing.problems],
            )

        return _answer({"wanted": await self._run(request, action)})

    async def put_file(
        self,
        request: Request,
        job_id: uuid.UUID,
        key: _Key,
        path: str,
        attempt: _Attempt,
    ) -> Response:
        """
        Take the content of one file.
        """
        await self._deliver(request, lambda d: d.renew(job_id, attempt))
        content = await _read(request, self._api.limits.file_bytes)
        await self._deliver(
            request,
            lambda d: d.store(
                job_id, attempt, key=key, path=path, content=content
            ),
        )
        return Response(status_code=204)

    async def finish(
        self, request: Request, job_id: uuid.UUID, attempt: _Attempt
    ) -> Response:
        """
        End the job.
        """
        result = await self._body(request, _Result)
        problems = [Problem(**p.model_dump()) for p in result.problems]

        def action(delivery: Delivery) -> None:
            if result.outcome == "failed":
                delivery.fail(job_id, attempt, problems)
                return
            delivery.succeed(
                job_id,
                attempt,
                complete=result.complete,
                problems=problems,
                on_synced=self._api.on_synced,
            )

        await self._deliver(request, action)
        return Response(status_code=204)


def runner_router(api: RunnerApi) -> APIRouter:
    """
    Return the routes for runners. Call :func:`add_error_handler` as well.
    """
    routes = _Routes(api)
    router = APIRouter(include_in_schema=False)
    router.add_api_route("/runner", routes.register, methods=["PUT"])
    router.add_api_route("/claims", routes.claim, methods=["POST"])
    router.add_api_route("/jobs/{job_id}/lease", routes.renew, methods=["PUT"])
    router.add_api_route(
        "/jobs/{job_id}/collections/{key}",
        routes.put_collection,
        methods=["PUT"],
    )
    router.add_api_route(
        "/jobs/{job_id}/collections/{key}/files/{path:path}",
        routes.put_file,
        methods=["PUT"],
    )
    router.add_api_route(
        "/jobs/{job_id}/result", routes.finish, methods=["PUT"]
    )
    return router


def _job(
    session: Session, api: RunnerApi, job: Job, source: Source, space: Space
) -> dict[str, Any]:
    """
    Describe a job to its runner.
    """
    job.fingerprint = _fingerprint(api, source)
    present = session.scalars(
        select(Collection).where(
            Collection.source_id == source.id,
            Collection.job_id.is_(None),
            Collection.fingerprint == job.fingerprint,
        )
    )
    return {
        "id": str(job.id),
        "attempt": job.attempt,
        "lease_seconds": int(queue.LEASE.total_seconds()),
        "space": space.slug,
        "adapter": source.adapter,
        "settings": source.settings,
        "credential": _credential(api.cipher, source),
        "include": list(api.include),
        "exclude": list(api.exclude),
        "limits": {
            "file_bytes": api.limits.file_bytes,
            "collections": api.limits.collections,
            "files": api.limits.files,
            "total_bytes": api.limits.total_bytes,
        },
        "known": {c.key: c.revision for c in present},
    }


def _credential(cipher: Cipher, source: Source) -> dict[str, str]:
    match source.credential_kind:
        case CredentialKind.RUNNER:
            return {"kind": "runner", "name": source.credential}
        case CredentialKind.STORED:
            token = cipher.decrypt(source.credential)
            return {"kind": "inline", "token": token}
        case _:
            return {"kind": "none"}


def _fingerprint(api: RunnerApi, source: Source) -> str:
    """
    Return a value that changes when the same revision means other files.
    """
    parts = [source.adapter, source.settings, api.include, api.exclude]
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True).encode()
    ).hexdigest()


def _token(request: Request) -> str:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise UnauthorizedError("a runner token is needed")
    return token


def _check_version(request: Request) -> None:
    accepted = request.headers.get("Accept", "").replace(" ", "")
    if not accepted.startswith(f"{MEDIA_TYPE};v=1."):
        raise UnsupportedVersionError(
            f"this server speaks {MEDIA_TYPE}; v={VERSION}"
        )


def _parse[M: BaseModel](model: type[M], data: bytes) -> M:
    try:
        return model.model_validate_json(data)
    except ValidationError as error:
        first = error.errors(include_input=False, include_url=False)[0]
        where = ".".join(map(str, first["loc"]))
        raise InvalidError(f"{where}: {first['msg']}") from error


async def _read(request: Request, limit: int) -> bytes:
    """
    Return the body, but stop reading when it gets longer than *limit*.
    """
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise TooLargeError(f"more than {limit} bytes")
    return bytes(data)


def _answer(content: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(
        content, status, media_type=f"{MEDIA_TYPE}; v={VERSION}"
    )
