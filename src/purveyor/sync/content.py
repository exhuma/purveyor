"""
Store the contents of files, read them, and drop those nobody needs.

This is the only module that touches the stored contents, so that they can
move out of the database without a change elsewhere.
"""

import hashlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

from sqlalchemy import delete, exists, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from purveyor.errors import ConflictError
from purveyor.sync.models import Blob, Collection, File, Job


@dataclass(frozen=True, slots=True, kw_only=True)
class StoredFile:
    """
    A file with its content. *collection* is the name of its repository.
    """

    collection: str
    revision: str
    path: str
    sha256: str
    content: bytes
    url: str
    author: str


def files(session: Session, source_id: uuid.UUID) -> Iterator[StoredFile]:
    """
    Yield the present files of a source, ordered by collection and path.
    """
    rows = session.execute(
        select(Collection, File, Blob)
        .join(File, File.collection_id == Collection.id)
        .join(Blob, Blob.sha256 == File.sha256)
        .where(Collection.source_id == source_id, Collection.job_id.is_(None))
        .order_by(Collection.name, Collection.id, File.path)
        .execution_options(yield_per=100)
    )
    for collection, file, blob in rows:
        yield StoredFile(
            collection=collection.name,
            revision=collection.revision,
            path=file.path,
            sha256=blob.sha256,
            content=blob.content,
            url=file.url,
            author=file.author,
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
