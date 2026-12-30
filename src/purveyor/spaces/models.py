"""
Tables of spaces and the people in them.
"""

import uuid
from datetime import datetime

from sqlalchemy import JSON, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from purveyor.database import Base, UtcDateTime


class Space(Base):
    """
    A group of people and what they share.

    *slug* is part of addresses and names, so it never changes.
    """

    __tablename__ = "purveyor_space"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(63), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    accepts_shared_runners: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    #: The id of the person this space counts for. Admins have no limit, and
    #: often create spaces for others, so theirs count for nobody.
    created_by: Mapped[str | None] = mapped_column(String(255))
    #: When a runner last started or ended a job for this space.
    last_served_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class FormerSpace(Base):
    """
    The short name of a deleted space, which is never given out again.
    """

    __tablename__ = "purveyor_former_space"

    slug: Mapped[str] = mapped_column(String(63), primary_key=True)
    created_by: Mapped[str | None] = mapped_column(String(255))
    deleted_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class Member(Base):
    """
    A person in a space, with the permissions given to them there.
    """

    __tablename__ = "purveyor_member"

    space_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("purveyor_space.id", ondelete="CASCADE"), primary_key=True
    )
    subject: Mapped[str] = mapped_column(
        String(255), primary_key=True, index=True
    )
    display_name: Mapped[str] = mapped_column(String(200))
    permissions: Mapped[list[str]] = mapped_column(JSON)
    joined_at: Mapped[datetime] = mapped_column(UtcDateTime)


class RoleGrant(Base):
    """
    Permissions in a space for everyone who has a role at the provider.
    """

    __tablename__ = "purveyor_role_grant"

    space_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("purveyor_space.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(255), primary_key=True, index=True)
    permissions: Mapped[list[str]] = mapped_column(JSON)


class Invitation(Base):
    """
    An open invitation. It is deleted when somebody accepts it.
    """

    __tablename__ = "purveyor_invitation"
    __table_args__ = (UniqueConstraint("token_hash"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    space_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("purveyor_space.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64))
    note: Mapped[str] = mapped_column(String(200))
    permissions: Mapped[list[str]] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(255))
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime)
