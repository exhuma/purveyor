"""
Take in what a runner delivers, and make it the present content.

Nothing a runner sends is trusted: paths, sizes and numbers are checked here,
and the hash of a file is calculated from its content.
"""

import unicodedata
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass

from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.orm import Session

from purveyor._tracing import span
from purveyor.clock import Clock, utc_now
from purveyor.errors import ConflictError, InvalidError
from purveyor.paths import checked_path
from purveyor.runners.models import Runner
from purveyor.sources.models import Source
from purveyor.sync import queue
from purveyor.sync.content import store_blob
from purveyor.sync.models import Collection, File, Job, JobState

_MAX_PROBLEMS = 100
_MAX_MESSAGE = 1000

#: Numbers of collections, files and bytes.
type _Amount = tuple[int, int, int]


class OtherRevisionError(ConflictError):
    """
    A runner calls a collection unchanged that the server has differently.
    """


class TooLargeError(InvalidError):
    """
    A runner delivers more than the operator allows.
    """


@dataclass(frozen=True, slots=True, kw_only=True)
class Limits:
    """
    How much one source may deliver, all its collections together.

    All sources of a space together may have as much as *full_sources* that
    reach these limits.
    """

    file_bytes: int = 1024 * 1024
    collections: int = 500
    files: int = 10_000
    total_bytes: int = 200 * 1024 * 1024
    full_sources: int = 3


@dataclass(frozen=True, slots=True, kw_only=True)
class ListedFile:
    """
    A file as the runner lists it, before it sends the content.
    """

    path: str
    version: str
    size: int
    url: str = ""
    author: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class Problem:
    """
    Something the managers of a space should know about a source.

    *subject* says what it is about, such as a path.
    """

    code: str
    message: str
    subject: str = ""


#: Called in the same transaction after every successful sync, even if no file
#: has changed. The application returns the problems it finds in the files. If
#: it raises, the content stays as it was.
type OnSynced = Callable[[Session, Source], Iterable[Problem]]


def _rows(problems: Sequence[Problem]) -> list[dict[str, str]]:
    return [
        {
            "code": problem.code,
            "subject": problem.subject[:_MAX_MESSAGE],
            "message": problem.message[:_MAX_MESSAGE],
        }
        for problem in problems[:_MAX_PROBLEMS]
    ]


class Delivery:
    """
    What a runner may do with its job. Never commits.

    Every method raises ConflictError when the job is no longer the runner's.
    """

    def __init__(
        self,
        session: Session,
        runner: Runner,
        limits: Limits,
        clock: Clock = utc_now,
    ) -> None:
        """
        Act for *runner*.
        """
        self._session = session
        self._runner = runner
        self._limits = limits
        self._clock = clock

    def renew(self, job_id: uuid.UUID, attempt: int) -> None:
        """
        Keep the job for another while.
        """
        self._running(job_id, attempt)

    def list_files(
        self,
        job_id: uuid.UUID,
        attempt: int,
        *,
        key: str,
        name: str,
        revision: str,
        files: Sequence[ListedFile],
        problems: Sequence[Problem] = (),
    ) -> list[str]:
        """
        Note the files of a collection. Return the paths to be sent.

        A file with a known path and version needs no sending. Listing the
        same collection again replaces the earlier list.

        The *problems* stay with the collection until it changes.
        """
        with span(
            "purveyor.files.list",
            {
                "purveyor.job.id": str(job_id),
                "purveyor.files.listed": len(files),
            },
        ) as current:
            job = self._running(job_id, attempt)
            self._check_listing(files)
            self._check_total(job, key, files)
            wanted = self._list(
                Collection(
                    source_id=job.source_id,
                    job_id=job.id,
                    key=key,
                    name=name,
                    revision=revision,
                    fingerprint=job.fingerprint,
                    problems=_rows(problems),
                ),
                files,
            )
            current.set_attribute("purveyor.files.wanted", len(wanted))
        return wanted

    def _list(
        self, collection: Collection, files: Sequence[ListedFile]
    ) -> list[str]:
        present = self._present(collection.source_id, collection.key)
        known = {} if present is None else self._known(present)
        self._session.execute(
            delete(Collection).where(
                Collection.job_id == collection.job_id,
                Collection.key == collection.key,
            )
        )
        self._session.add(collection)
        self._session.flush()
        wanted = []
        for file in files:
            sha256 = known.get((file.path, file.version, file.size))
            if sha256 is None:
                wanted.append(file.path)
            self._session.add(
                File(
                    collection_id=collection.id,
                    path=file.path,
                    version=file.version,
                    size=file.size,
                    sha256=sha256,
                    url=file.url,
                    author=file.author,
                )
            )
        self._session.flush()
        return wanted

    def keep(
        self, job_id: uuid.UUID, attempt: int, *, key: str, revision: str
    ) -> None:
        """
        Note that a collection has not changed since *revision*.
        """
        job = self._running(job_id, attempt)
        present = self._present(job.source_id, key)
        if (
            present is None
            or present.revision != revision
            or present.fingerprint != job.fingerprint
        ):
            raise OtherRevisionError(
                "the server has another revision; list the files"
            )
        files = self._session.scalars(
            select(File).where(File.collection_id == present.id)
        )
        listed = [
            ListedFile(
                path=file.path,
                version=file.version,
                size=file.size,
                url=file.url,
                author=file.author,
            )
            for file in files
        ]
        self.list_files(
            job_id,
            attempt,
            key=key,
            name=present.name,
            revision=revision,
            files=listed,
            problems=[Problem(**problem) for problem in present.problems],
        )

    def store(
        self,
        job_id: uuid.UUID,
        attempt: int,
        *,
        key: str,
        path: str,
        content: bytes,
    ) -> None:
        """
        Store the content of a listed file.
        """
        checked_path(path)
        job = self._running(job_id, attempt)
        file = self._session.scalar(
            select(File)
            .join(Collection, Collection.id == File.collection_id)
            .where(
                Collection.job_id == job.id,
                Collection.key == key,
                File.path == path,
            )
        )
        if file is None:
            raise InvalidError("this file was not listed")
        if len(content) != file.size:
            raise InvalidError(
                f"the file has {len(content)} bytes, listed were {file.size}"
            )
        file.sha256 = store_blob(self._session, content)
        self._session.flush()

    def succeed(
        self,
        job_id: uuid.UUID,
        attempt: int,
        *,
        complete: bool,
        problems: Sequence[Problem],
        on_synced: OnSynced,
    ) -> None:
        """
        Make the delivered collections the present ones, all in one step.

        With *complete*, collections that the job did not mention are removed.
        Repeating the call does nothing.
        """
        job = self._running(job_id, attempt, or_ended_as=JobState.SUCCEEDED)
        if job.state != JobState.RUNNING:
            return
        about = {
            "purveyor.job.id": str(job.id),
            "purveyor.source.id": str(job.source_id),
        }
        with span("purveyor.sync.apply", about):
            source = self._apply(job, complete=complete)
            with span("purveyor.sync.on_synced", about):
                found = [
                    *problems,
                    *self._collected(job.source_id),
                    *on_synced(self._session, source),
                ]
            self._close(job, JobState.SUCCEEDED, found)

    def _apply(self, job: Job, *, complete: bool) -> Source:
        """
        Replace the present collections of the source, and return it.
        """
        delivered = self._session.scalars(
            select(Collection).where(Collection.job_id == job.id)
        ).all()
        self._require_contents(job)
        outdated = delete(Collection).where(
            Collection.source_id == job.source_id, Collection.job_id.is_(None)
        )
        if not complete:
            keys = [collection.key for collection in delivered]
            outdated = outdated.where(Collection.key.in_(keys))
        self._session.execute(outdated)
        for collection in delivered:
            collection.job_id = None
        self._session.flush()
        # Not known before: collections the job did not mention can stay.
        for source_id, amount in self._amounts(
            Collection.source_id == job.source_id, Collection.job_id.is_(None)
        ):
            self._require_within_limits(source_id, amount)
        return self._session.get_one(Source, job.source_id)

    def fail(
        self, job_id: uuid.UUID, attempt: int, problems: Sequence[Problem]
    ) -> None:
        """
        End the job without a result. The present content stays.
        """
        job = self._running(job_id, attempt, or_ended_as=JobState.FAILED)
        if job.state == JobState.RUNNING:
            self._close(job, JobState.FAILED, problems)

    def _close(
        self, job: Job, state: JobState, problems: Sequence[Problem]
    ) -> None:
        queue.close(self._session, job, state, _rows(problems), self._clock())

    def _collected(self, source_id: uuid.UUID) -> list[Problem]:
        """
        Return the problems of all present collections of a source.
        """
        rows = self._session.scalars(
            select(Collection.problems)
            .where(
                Collection.source_id == source_id, Collection.job_id.is_(None)
            )
            .order_by(Collection.name, Collection.id)
        )
        return [Problem(**problem) for row in rows for problem in row]

    def _running(
        self,
        job_id: uuid.UUID,
        attempt: int,
        *,
        or_ended_as: JobState | None = None,
    ) -> Job:
        """
        Return the job with a new lease, if it is the runner's.

        The lock keeps the requests for one job in line. The source is locked
        first, in the same order as when it is removed.
        """
        self._session.execute(
            select(Source.id)
            .join(Job, Job.source_id == Source.id)
            .where(Job.id == job_id)
            .with_for_update(read=True, key_share=True, of=Source)
        )
        job = self._session.scalar(
            select(Job).where(Job.id == job_id).with_for_update()
        )
        if (
            job is None
            or job.runner_id != self._runner.id
            or job.attempt != attempt
            or job.state not in {JobState.RUNNING, or_ended_as}
        ):
            raise ConflictError("this job is no longer yours")
        if job.state == JobState.RUNNING:
            job.lease_until = self._clock() + queue.LEASE
        return job

    def _present(self, source_id: uuid.UUID, key: str) -> Collection | None:
        return self._session.scalar(
            select(Collection).where(
                Collection.source_id == source_id,
                Collection.job_id.is_(None),
                Collection.key == key,
            )
        )

    def _known(
        self, collection: Collection
    ) -> dict[tuple[str, str, int], str | None]:
        # Only this collection counts. Otherwise a runner could read the file
        # of another space by listing its version.
        files = self._session.scalars(
            select(File).where(File.collection_id == collection.id)
        )
        return {(f.path, f.version, f.size): f.sha256 for f in files}

    def _check_listing(self, files: Sequence[ListedFile]) -> None:
        seen: set[str] = set()
        for file in files:
            checked_path(file.path)
            # Not every file system tells upper from lower case.
            folded = unicodedata.normalize("NFC", file.path.casefold())
            if folded in seen:
                raise InvalidError(f"{file.path!r} is listed twice")
            seen.add(folded)
            if file.size > self._limits.file_bytes:
                raise TooLargeError(
                    f"{file.path!r} has {file.size} bytes, allowed are "
                    f"{self._limits.file_bytes}"
                )

    def _check_total(
        self, job: Job, key: str, files: Sequence[ListedFile]
    ) -> None:
        """
        Add up what the job has listed so far, with this collection.
        """
        total = 1, len(files), sum(file.size for file in files)
        for _, others in self._amounts(
            Collection.job_id == job.id, Collection.key != key
        ):
            total = _added(total, others)
        self._require_within_limits(job.source_id, total)

    def _require_within_limits(
        self, source_id: uuid.UUID, total: _Amount
    ) -> None:
        """
        Raise TooLargeError if *total* is too much for the source or its space.
        """
        limits = self._limits
        allowed = limits.collections, limits.files, limits.total_bytes
        _require_at_most(allowed, total, "the source")
        space = select(Source.space_id).where(Source.id == source_id)
        others: dict[uuid.UUID, _Amount] = {}
        for other_id, amount in self._amounts(
            Collection.source_id.in_(
                select(Source.id).where(
                    Source.space_id == space.scalar_subquery(),
                    Source.id != source_id,
                )
            )
        ):
            # A source that is just being delivered is there twice: mostly the
            # same files, which are stored once.
            before = others.get(other_id, (0, 0, 0))
            others[other_id] = (
                max(before[0], amount[0]),
                max(before[1], amount[1]),
                max(before[2], amount[2]),
            )
        for amount in others.values():
            total = _added(total, amount)
        times = limits.full_sources
        allowed = allowed[0] * times, allowed[1] * times, allowed[2] * times
        _require_at_most(allowed, total, "all sources of the space")

    def _amounts(
        self, *where: ColumnElement[bool]
    ) -> Iterator[tuple[uuid.UUID, _Amount]]:
        """
        Yield how much each source has, present and delivered separately.
        """
        for source_id, collections, files, size in self._session.execute(
            select(
                Collection.source_id,
                func.count(Collection.id.distinct()),
                func.count(File.path),
                func.coalesce(func.sum(File.size), 0),
            )
            .outerjoin(File, File.collection_id == Collection.id)
            .where(*where)
            .group_by(Collection.source_id, Collection.job_id)
        ):
            yield source_id, (collections, files, int(size))

    def _require_contents(self, job: Job) -> None:
        missing = self._session.scalar(
            select(File.path)
            .join(Collection, Collection.id == File.collection_id)
            .where(Collection.job_id == job.id, File.sha256.is_(None))
            .limit(1)
        )
        if missing is not None:
            raise InvalidError(f"the content of {missing!r} is missing")


def _added(one: _Amount, other: _Amount) -> _Amount:
    return one[0] + other[0], one[1] + other[1], one[2] + other[2]


def _require_at_most(allowed: _Amount, found: _Amount, whose: str) -> None:
    kinds = "collections", "files", "bytes"
    for kind, most, count in zip(kinds, allowed, found, strict=True):
        if count > most:
            raise TooLargeError(
                f"{whose} would have {count} {kind}, allowed are {most}"
            )
