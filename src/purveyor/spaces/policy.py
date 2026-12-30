"""
What the operator decides about spaces, above all who may create one.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purveyor.errors import ForbiddenError
from purveyor.identity import Principal
from purveyor.runners.capabilities import Capabilities
from purveyor.runners.models import Runner
from purveyor.spaces.models import FormerSpace, Space

#: So long a deleted space still counts for the person who created it.
#: Otherwise, somebody could use up short names without end.
DELETED_COUNT = timedelta(days=30)


@dataclass(frozen=True, slots=True, kw_only=True)
class SpacePolicy:
    """
    What the application and its operator decide about spaces.

    *permissions* are the application's own permission names. *create_role*
    limits creating spaces to a role; ``None`` lets every user do it.

    Two more limits don't apply to admins. A person can create
    *spaces_per_person* spaces, or any number with ``None``. Only admins can
    use one of the *reserved* short names. Those that a shared runner names in
    its configuration are always reserved: whoever has such a space can read
    what the runner offers to it.
    """

    permissions: frozenset[str] = field(default_factory=frozenset)
    create_role: str | None = None
    spaces_per_person: int | None = 10
    reserved: frozenset[str] = field(default_factory=frozenset)
    invitation_lifetime: timedelta = timedelta(days=7)


def require_may_create(
    session: Session,
    policy: SpacePolicy,
    user: Principal,
    slug: str,
    now: datetime,
) -> None:
    """
    Raise ForbiddenError if *user* may not create a space with this name.
    """
    role = policy.create_role
    if role is not None and role not in user.roles:
        raise ForbiddenError("you may not create spaces")
    if user.is_admin:
        return
    if slug in policy.reserved | _trusted_by_shared_runners(session):
        raise ForbiddenError(
            f"the short name {slug!r} is reserved; ask an admin to create "
            f"this space"
        )
    # Requests at the same moment can exceed the limit a little. That is no
    # reason to make all others wait.
    most = policy.spaces_per_person
    if most is not None and _created(session, user, now) >= most:
        raise ForbiddenError(
            f"you may create {most} spaces, and deleted ones count for "
            f"{DELETED_COUNT.days} days; ask an admin to create this one"
        )


def _trusted_by_shared_runners(session: Session) -> frozenset[str]:
    """
    Return the short names in the configurations of the shared runners.
    """
    shared = session.scalars(
        select(Runner.capabilities).where(Runner.space_id.is_(None))
    )
    return frozenset[str]().union(
        *(Capabilities.model_validate(able).spaces for able in shared)
    )


def _created(session: Session, user: Principal, now: datetime) -> int:
    """
    Return how many spaces of *user* count for the limit.
    """
    present = select(func.count()).where(Space.created_by == user.subject)
    deleted = select(func.count()).where(
        FormerSpace.created_by == user.subject,
        FormerSpace.deleted_at > now - DELETED_COUNT,
    )
    # Not "union": it would leave out one of two equal numbers.
    return sum(session.scalars(present.union_all(deleted)))
