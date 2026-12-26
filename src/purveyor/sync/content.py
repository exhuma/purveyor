"""
Read the present files of a source.
"""

import uuid
from collections.abc import Iterator
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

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
