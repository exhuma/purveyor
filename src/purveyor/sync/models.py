"""
Tables of sync jobs and delivered files.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    JSON,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from purveyor.database import Base, UtcDateTime
from purveyor.runners.models import Runner
from purveyor.sources.models import Source

__all__ = ["Blob", "Collection", "File", "Job", "JobState"]

_ = (Runner, Source)  # their tables are referenced below


class JobState(StrEnum):
    """
    How far a job is.
    """

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


def _one_per_source(state: JobState) -> Index:
    only = text(f"state = '{state}'")
    return Index(
        f"uq_purveyor_job_{state}",
        "source_id",
        unique=True,
        sqlite_where=only,
        postgresql_where=only,
    )


class Job(Base):
    """
    One reading of a source.

    A source has at most one waiting and one running job. *attempt* counts
    how often a runner took the job: only the latest one may deliver.
    *fingerprint* stands for the settings the runner got.
    """

    __tablename__ = "purveyor_job"
    __table_args__ = (
        _one_per_source(JobState.QUEUED),
        _one_per_source(JobState.RUNNING),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("purveyor_source.id", ondelete="CASCADE"), index=True
    )
    state: Mapped[str] = mapped_column(String(10))
    attempt: Mapped[int] = mapped_column(default=0)
    fingerprint: Mapped[str] = mapped_column(String(64), default="")
    runner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("purveyor_runner.id", ondelete="SET NULL")
    )
    lease_until: Mapped[datetime | None] = mapped_column(UtcDateTime)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    problems: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list)


class Collection(Base):
    """
    The files of one repository or folder of a source, at one *revision*.

    With *job_id* it is still being delivered and nobody sees it. Without,
    it is the present content. *fingerprint* stands for the settings it was
    read with: after a change, the same revision can mean other files.
    *problems* are what the runner found in it, such as a skipped file. They
    hold as long as the collection doesn't change.
    """

    __tablename__ = "purveyor_collection"
    __table_args__ = (
        UniqueConstraint("job_id", "key"),
        Index(
            "uq_purveyor_collection_current",
            "source_id",
            "key",
            unique=True,
            sqlite_where=text("job_id IS NULL"),
            postgresql_where=text("job_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("purveyor_source.id", ondelete="CASCADE")
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("purveyor_job.id", ondelete="CASCADE")
    )
    key: Mapped[str] = mapped_column(String(200))
    name: Mapped[str] = mapped_column(String(500))
    revision: Mapped[str] = mapped_column(String(200))
    fingerprint: Mapped[str] = mapped_column(String(64))
    problems: Mapped[list[dict[str, str]]] = mapped_column(
        JSON, default=list, server_default="[]"
    )


class Blob(Base):
    """
    The content of files, stored once however many files have it.
    """

    __tablename__ = "purveyor_blob"

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary)


class File(Base):
    """
    A file in a collection. *sha256* is empty until its content arrives.

    *version* changes whenever the content does. The runner chooses it.
    *size* is what the runner listed. A content of another size is refused.
    """

    __tablename__ = "purveyor_file"
    __table_args__ = (
        ForeignKeyConstraint(
            ["collection_id"], ["purveyor_collection.id"], ondelete="CASCADE"
        ),
    )

    collection_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    path: Mapped[str] = mapped_column(String(500), primary_key=True)
    version: Mapped[str] = mapped_column(String(200))
    size: Mapped[int]
    sha256: Mapped[str | None] = mapped_column(
        ForeignKey("purveyor_blob.sha256"), index=True
    )
    url: Mapped[str] = mapped_column(Text)
    author: Mapped[str] = mapped_column(Text)
