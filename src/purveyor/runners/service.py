"""
Create runners, recognise them by their token and know what they can do.
"""

import logging
import uuid
from collections.abc import Sequence
from datetime import timedelta

from pydantic import BaseModel
from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.orm import Session

from purveyor._logs import by
from purveyor.clock import Clock, utc_now
from purveyor.errors import (
    ConflictError,
    ForbiddenError,
    InvalidError,
    NotFoundError,
)
from purveyor.identity import Principal
from purveyor.runners.models import Runner
from purveyor.sources.models import Source
from purveyor.spaces.models import Space
from purveyor.spaces.service import SpaceService
from purveyor.texts import checked_name
from purveyor.tokens import hash_token, new_token

#: Stands for all spaces in an offer. No short name of a space looks like this.
EVERY_SPACE = "*"

#: How many runners a space can have.
MAX_RUNNERS = 20

#: How exact ``last_seen_at`` is. Saves a write for every single request.
_SEEN_STEP = timedelta(seconds=30)

_log = logging.getLogger(__name__)


class Offer(BaseModel):
    """
    A folder, access token or host in the configuration of a runner.

    Only the *name* is known here, never the path or the token. *spaces* are
    the short names of the spaces that may use it, or ``*`` for every space
    the runner works for.
    """

    name: str
    spaces: frozenset[str]


class Capabilities(BaseModel):
    """
    What a runner can do, as it says itself. Without *hosts*, it reads any.
    """

    adapters: frozenset[str] = frozenset()
    hosts: tuple[Offer, ...] | None = None
    folders: tuple[Offer, ...] = ()
    credentials: tuple[Offer, ...] = ()

    def has_host(self, name: str, space: str) -> bool:
        """
        Return whether the runner reads from the host for *space*.
        """
        return self.hosts is None or _offered(self.hosts, name, space)

    def has_folder(self, name: str, space: str) -> bool:
        """
        Return whether *space* may use the folder.
        """
        return _offered(self.folders, name, space)

    def has_credential(self, name: str, space: str) -> bool:
        """
        Return whether *space* may use the access token.
        """
        return _offered(self.credentials, name, space)


class RunnerService:
    """
    Manage runners. Like SpaceService, it never commits.
    """

    def __init__(
        self, session: Session, spaces: SpaceService, clock: Clock = utc_now
    ) -> None:
        """
        Use *spaces* to check what a user may do.
        """
        self._session = session
        self._spaces = spaces
        self._clock = clock

    def create(
        self, user: Principal, slug: str, *, name: str
    ) -> tuple[Runner, str]:
        """
        Create a runner for a space and return it with its token.

        The token can't be read again later.
        """
        space = self._spaces.managed(user, slug)
        count = self._session.scalar(
            select(func.count())
            .select_from(Runner)
            .where(Runner.space_id == space.id)
        )
        if (count or 0) >= MAX_RUNNERS:
            raise InvalidError(f"a space has {MAX_RUNNERS} runners at most")
        return self._create(space.id, name, by(user, slug))

    def create_shared(
        self, admin: Principal, *, name: str
    ) -> tuple[Runner, str]:
        """
        Create a runner for all spaces that accept shared runners.
        """
        _require_admin(admin)
        return self._create(None, name, {"user.id": admin.subject})

    def usable(self, user: Principal, slug: str) -> Sequence[Runner]:
        """
        Return the runners that may work for a space.
        """
        space = self._spaces.managed(user, slug)
        own = Runner.space_id == space.id
        shared = Runner.space_id.is_(None)
        return self._session.scalars(
            select(Runner)
            .where(or_(own, shared) if space.accepts_shared_runners else own)
            .order_by(Runner.name, Runner.id)
        ).all()

    def shared(self, admin: Principal) -> Sequence[Runner]:
        """
        Return the shared runners, for an admin.
        """
        _require_admin(admin)
        return self._session.scalars(
            select(Runner)
            .where(Runner.space_id.is_(None))
            .order_by(Runner.name, Runner.id)
        ).all()

    def delete(self, user: Principal, slug: str, runner_id: uuid.UUID) -> None:
        """
        Delete a runner of a space. Its token stops working at once.

        Raise ConflictError while a source names this runner.
        """
        space = self._spaces.managed(user, slug)
        self._delete(Runner.space_id == space.id, runner_id, by(user, slug))

    def delete_shared(self, admin: Principal, runner_id: uuid.UUID) -> None:
        """
        Delete a shared runner.

        Raise ConflictError while a source names this runner.
        """
        _require_admin(admin)
        self._delete(
            Runner.space_id.is_(None), runner_id, {"user.id": admin.subject}
        )

    def _delete(
        self,
        which: ColumnElement[bool],
        runner_id: uuid.UUID,
        who: dict[str, object],
    ) -> None:
        runner = self._session.scalar(
            select(Runner)
            .where(which, Runner.id == runner_id)
            .with_for_update()
        )
        if runner is None:
            return
        # Without its runner, any other one could read such a source and get
        # the access token.
        used = select(Source.id).where(Source.runner_id == runner.id).limit(1)
        if self._session.scalar(used) is not None:
            raise ConflictError(
                "a source uses this runner; choose another one there first"
            )
        self._session.delete(runner)
        self._session.flush()
        _log.info(
            "Runner deleted", extra=who | {"purveyor.runner.id": str(runner_id)}
        )

    def _create(
        self, space_id: uuid.UUID | None, name: str, who: dict[str, object]
    ) -> tuple[Runner, str]:
        token = new_token("run")
        runner = Runner(
            space_id=space_id,
            name=checked_name(name),
            token_hash=hash_token(token),
            created_at=self._clock(),
        )
        self._session.add(runner)
        self._session.flush()
        _log.info(
            "Runner created", extra=who | {"purveyor.runner.id": str(runner.id)}
        )
        return runner, token


def authenticate(
    session: Session, token: str, clock: Clock = utc_now
) -> Runner:
    """
    Return the runner that *token* belongs to, and note that it was here.

    Raise NotFoundError for an unknown token.
    """
    runner = session.scalar(
        select(Runner)
        .where(Runner.token_hash == hash_token(token))
        .with_for_update(read=True, key_share=True)
    )
    if runner is None:
        _log.warning("Runner token refused")
        raise NotFoundError("this runner token is not valid")
    now = clock()
    if runner.last_seen_at is None or now - runner.last_seen_at > _SEEN_STEP:
        runner.last_seen_at = now
    return runner


def capabilities(runner: Runner) -> Capabilities:
    """
    Return what the runner said it can do.
    """
    return Capabilities.model_validate(runner.capabilities)


def may_serve(runner: Runner, space: Space) -> bool:
    """
    Return whether the runner is allowed to work for the space at all.
    """
    if runner.shared:
        return space.accepts_shared_runners
    return runner.space_id == space.id


def _offered(offers: Sequence[Offer], name: str, space: str) -> bool:
    return any(
        o.name == name and not o.spaces.isdisjoint({space, EVERY_SPACE})
        for o in offers
    )


def _require_admin(user: Principal) -> None:
    if not user.is_admin:
        raise ForbiddenError("only admins may manage shared runners")
