"""
Table of the runners.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from purveyor.database import Base, UtcDateTime


class Runner(Base):
    """
    A runner of one space, or a shared one if *space_id* is empty.

    *capabilities* is what the runner said about itself when it last
    registered; it is empty until then.
    """

    __tablename__ = "purveyor_runner"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    space_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("purveyor_space.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    capabilities: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    last_seen_at: Mapped[datetime | None] = mapped_column(UtcDateTime)

    @property
    def shared(self) -> bool:
        """
        Whether the runner works for every space that accepts it.
        """
        return self.space_id is None
