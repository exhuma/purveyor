"""
Store the contents of files, read them, and drop those nobody needs.

This is the only module that touches the stored contents, so that they can
move out of the database without a change elsewhere.
"""

import hashlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from io import BytesIO
from typing import BinaryIO, cast

from sqlalchemy import delete, exists, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from purveyor.errors import ConflictError, NotFoundError
from purveyor.sync.models import Blob, Collection, File, Job


@dataclass(frozen=True, slots=True, kw_only=True)
class StoredFile:
    """
    A file without its content. *collection* is the name of its repository.

    *size* is the number of bytes that :meth:`open` provides.
    """

    collection: str
    revision: str
    path: str
    sha256: str
    size: int
    url: str
    author: str
    _session: Session = field(repr=False, compare=False)

    def open(self) -> BinaryIO:
        """
        Return the content as a stream. Read from it, then close it.

        This uses the session that listed the file, during the listing or
        later. Raise NotFoundError if a sync has removed the content since
        then: list the files again.
        """
        content = self._session.scalar(
            select(Blob.content).where(Blob.sha256 == self.sha256)
        )
        if content is None:
            raise NotFoundError(
                f"the content of {self.path!r} is gone; list the files again"
            )
        return BytesIO(content)


def files(session: Session, source_id: uuid.UUID) -> Iterator[StoredFile]:
    """
    Yield the present files of a source, ordered by collection and path.

    This loads no contents: open the files you need.
    """
    query = (
        select(Collection, File)
        .join(File, File.collection_id == Collection.id)
        .where(Collection.source_id == source_id, Collection.job_id.is_(None))
        .order_by(Collection.name, Collection.id, File.path)
        .execution_options(yield_per=100)
    )
    # Closed even if the caller stops in the middle.
    with session.execute(query) as rows:
        for collection, file in rows:
            yield StoredFile(
                collection=collection.name,
                revision=collection.revision,
                path=file.path,
                # Present files always have their content.
                sha256=cast(str, file.sha256),
                size=file.size,
                url=file.url,
                author=file.author,
                _session=session,
            )


def store_blob(session: Session, content: bytes) -> str:
    """
    Make sure *content* is there, and return its hash.

    It stays until the transaction ends. By then a file has to refer to it.
    """
    sha256 = hashlib.sha256(content).hexdigest()
    there = (
        select(Blob.sha256)
        .where(Blob.sha256 == sha256)
        .with_for_update(read=True, key_share=True)
    )
    for _ in range(3):
        if session.scalar(there) is not None:
            return sha256
        try:
            with session.begin_nested():
                session.execute(
                    insert(Blob).values(sha256=sha256, content=content)
                )
        except IntegrityError:
            # The same content arrives elsewhere at this moment.
            continue
        return sha256
    raise ConflictError("the file could not be stored; send it again")


def delete_unused_blobs(session: Session) -> None:
    """
    Delete the contents that no file refers to any more.

    Call it after everything that removes files.
    """
    unused = ~exists().where(File.sha256 == Blob.sha256)
    # Skip those that a delivery is about to use.
    found = session.scalars(
        select(Blob.sha256).where(unused).with_for_update(skip_locked=True)
    ).all()
    session.execute(delete(Blob).where(Blob.sha256.in_(found), unused))


def last_job(session: Session, source_id: uuid.UUID) -> Job | None:
    """
    Return the newest job of a source, to show how it is doing.
    """
    return session.scalar(
        select(Job)
        .where(Job.source_id == source_id)
        .order_by(Job.created_at.desc(), Job.id)
        .limit(1)
    )
