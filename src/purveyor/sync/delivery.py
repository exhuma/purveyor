"""
Take in what a runner delivers, and make it the present content.

Nothing a runner sends is trusted: paths, sizes and numbers are checked here,
and the hash of a file is calculated here.
"""

import hashlib
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import delete, exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from purveyor.clock import Clock, utc_now
from purveyor.errors import ConflictError, InvalidError
from purveyor.paths import checked_path
from purveyor.runners.models import Runner
from purveyor.sources.models import Source
from purveyor.sync import queue
from purveyor.sync.models import Blob, Collection, File, Job, JobState

_MAX_PROBLEMS = 100
_MAX_MESSAGE = 1000


class TooLargeError(InvalidError):
    """
    A runner delivers more than the operator allows.
    """


@dataclass(frozen=True, slots=True, kw_only=True)
class Limits:
    """
    How much one repository or folder may deliver.
    """

    file_bytes: int = 1024 * 1024
    files: int = 5000
    total_bytes: int = 100 * 1024 * 1024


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


#: Called in the same transaction when a source has new content. The
#: application returns the problems it finds in the files. If it raises, the
#: content stays as it was.
type OnSynced = Callable[[Session, Source], Iterable[Problem]]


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
    ) -> list[str]:
        """
        Note the files of a collection. Return the paths to be sent.

        A file with a known path and version needs no sending. Listing the
        same collection again replaces the earlier list.
        """
        job = self._running(job_id, attempt)
        self._check_listing(files)
        present = self._present(job.source_id, key)
        known = {} if present is None else self._known(present)
        self._session.execute(
            delete(Collection).where(
                Collection.job_id == job.id, Collection.key == key
            )
        )
        collection = Collection(
            source_id=job.source_id,
            job_id=job.id,
            key=key,
            name=name,
            revision=revision,
            fingerprint=job.fingerprint,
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
            raise ConflictError("the server has another revision; list it")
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
        sha256 = hashlib.sha256(content).hexdigest()
        if self._session.get(Blob, sha256) is None:
            try:
                with self._session.begin_nested():
                    self._session.add(Blob(sha256=sha256, content=content))
            except IntegrityError:
                pass  # The same content arrived elsewhere at this moment.
        file.sha256 = sha256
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
        source = self._session.get_one(Source, job.source_id)
        found = [*problems, *on_synced(self._session, source)]
        self._close(job, JobState.SUCCEEDED, found)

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
        rows = [
            {
                "code": problem.code,
                "subject": problem.subject[:_MAX_MESSAGE],
                "message": problem.message[:_MAX_MESSAGE],
            }
            for problem in problems[:_MAX_PROBLEMS]
        ]
        queue.close(self._session, job, state, rows, self._clock())
        self._session.execute(
            delete(Blob).where(~exists().where(File.sha256 == Blob.sha256))
        )

    def _running(
        self,
        job_id: uuid.UUID,
        attempt: int,
        *,
        or_ended_as: JobState | None = None,
    ) -> Job:
        """
        Return the job with a new lease, if it is the runner's.

        The lock keeps the requests for one job in line.
        """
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
        if len(files) > self._limits.files:
            raise TooLargeError(
                f"{len(files)} files, allowed are {self._limits.files}"
            )
        total = 0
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
            total += file.size
        if total > self._limits.total_bytes:
            raise TooLargeError(
                f"{total} bytes together, allowed are "
                f"{self._limits.total_bytes}"
            )

    def _require_contents(self, job: Job) -> None:
        missing = self._session.scalar(
            select(File.path)
            .join(Collection, Collection.id == File.collection_id)
            .where(Collection.job_id == job.id, File.sha256.is_(None))
            .limit(1)
        )
        if missing is not None:
            raise InvalidError(f"the content of {missing!r} is missing")
