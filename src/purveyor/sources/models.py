"""
Table of the sources.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from purveyor.database import Base, UtcDateTime


class CredentialKind(StrEnum):
    """
    Where the access token of a source is kept.
    """

    NONE = "none"
    RUNNER = "runner"
    STORED = "stored"


class Source(Base):
    """
    A place the files of a space come from.

    Sources with a lower *position* come first; the application decides what
    that means. If *runner_id* is set, only that runner reads the source.
    *credential* is a name known to the runner or an encrypted token,
    depending on *credential_kind*.
    """

    __tablename__ = "purveyor_source"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    space_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("purveyor_space.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    position: Mapped[int]
    adapter: Mapped[str] = mapped_column(String(20))
    settings: Mapped[dict[str, Any]] = mapped_column(JSON)
    runner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("purveyor_runner.id", ondelete="SET NULL"), index=True
    )
    credential_kind: Mapped[str] = mapped_column(String(10))
    credential: Mapped[str] = mapped_column(Text, default="")
    interval_seconds: Mapped[int]
    next_sync_at: Mapped[datetime] = mapped_column(UtcDateTime, index=True)
