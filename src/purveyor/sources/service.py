"""
Add, change and remove the sources of a space.
"""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purveyor._logs import by
from purveyor.cipher import Cipher
from purveyor.clock import Clock, utc_now
from purveyor.errors import InvalidError, NotFoundError
from purveyor.identity import Principal
from purveyor.runners.models import Runner
from purveyor.runners.service import may_serve
from purveyor.sources.models import CredentialKind, Source
from purveyor.sources.settings import SourceSettings, parse_settings
from purveyor.spaces.models import Space
from purveyor.spaces.service import SpaceService
from purveyor.sync.content import delete_unused_blobs
from purveyor.sync.queue import cancel, request_sync
from purveyor.texts import checked_name, checked_text

MIN_INTERVAL = timedelta(minutes=1)
MAX_INTERVAL = timedelta(days=30)
#: How many sources a space can have.
MAX_SOURCES = 50

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RunnerCredential:
    """
    An access token that only the runner knows, under this *name*.
    """

    name: str


@dataclass(frozen=True, slots=True)
class StoredCredential:
    """
    An access token that is stored encrypted and sent along with the job.

    Every manager of the space can get it by adding a runner. A token that
    other managers must not know belongs to a runner instead.
    """

    token: str


@dataclass(frozen=True, slots=True)
class _NoCredential:
    pass


#: The source can be read without an access token.
NO_CREDENTIAL = _NoCredential()

type Credential = RunnerCredential | StoredCredential | _NoCredential


class SourceService:
    """
    Manage sources. Like SpaceService, it never commits.
    """

    def __init__(
        self,
        session: Session,
        spaces: SpaceService,
        cipher: Cipher,
        clock: Clock = utc_now,
    ) -> None:
        """
        Use *spaces* to check what a user may do, *cipher* for tokens.
        """
        self._session = session
        self._spaces = spaces
        self._cipher = cipher
        self._clock = clock

    def list(self, user: Principal, slug: str) -> Sequence[Source]:
        """
        Return the sources of a space in their order.
        """
        return self._ordered(self._spaces.managed(user, slug))

    def add(
        self,
        user: Principal,
        slug: str,
        *,
        name: str,
        adapter: str,
        settings: dict[str, Any],
        credential: Credential = NO_CREDENTIAL,
        runner_id: uuid.UUID | None = None,
        interval: timedelta = timedelta(minutes=5),
    ) -> Source:
        """
        Add a source after the others and queue its first sync.
        """
        space = self._spaces.managed(user, slug)
        parsed = parse_settings(adapter, settings)
        count, last = self._session.execute(
            select(func.count(), func.max(Source.position)).where(
                Source.space_id == space.id
            )
        ).one()
        if count >= MAX_SOURCES:
            raise InvalidError(f"a space has {MAX_SOURCES} sources at most")
        source = Source(
            space_id=space.id,
            name=checked_name(name),
            position=0 if last is None else last + 1,
            adapter=adapter,
            settings=parsed.model_dump(mode="json"),
            runner_id=self._checked_runner(space, runner_id),
            interval_seconds=_checked_interval(interval),
            next_sync_at=self._clock() + interval,
        )
        self._set_credential(source, parsed, credential)
        self._session.add(source)
        self._session.flush()
        _log.info("Source added", extra=_about(user, slug, source))
        request_sync(self._session, source.id, self._clock())
        return source

    def update(
        self,
        user: Principal,
        slug: str,
        source_id: uuid.UUID,
        *,
        name: str,
        settings: dict[str, Any],
        credential: Credential | None,
        runner_id: uuid.UUID | None,
        interval: timedelta,
    ) -> Source:
        """
        Change a source and queue a sync.

        ``None`` as *credential* keeps the present one. That is refused for a
        stored token when the host changes, so that a token never goes to a
        server it was not entered for.
        """
        space = self._spaces.managed(user, slug)
        source = self._get(space, source_id)
        old = parse_settings(source.adapter, source.settings)
        new = parse_settings(source.adapter, settings)
        if (
            credential is None
            and source.credential_kind == CredentialKind.STORED
            and old.host() != new.host()
        ):
            raise InvalidError("enter the access token for the new address")
        name = checked_name(name)
        runner_id = self._checked_runner(space, runner_id)
        seconds = _checked_interval(interval)
        if credential is not None:
            self._set_credential(source, new, credential)
        # Nothing is refused from here on.
        source.name = name
        source.settings = new.model_dump(mode="json")
        source.runner_id = runner_id
        source.interval_seconds = seconds
        source.next_sync_at = self._clock() + interval
        self._session.flush()
        _log.info("Source changed", extra=_about(user, slug, source))
        # A running job still works with the old settings.
        cancel(self._session, source.id, self._clock())
        request_sync(self._session, source.id, self._clock())
        return source

    def reorder(
        self, user: Principal, slug: str, order: Sequence[uuid.UUID]
    ) -> None:
        """
        Put the sources in this *order*, which names each of them once.
        """
        space = self._spaces.managed(user, slug)
        sources = {source.id: source for source in self._ordered(space)}
        if len(order) != len(sources) or set(order) != set(sources):
            raise InvalidError("the order must name every source once")
        for position, source_id in enumerate(order):
            sources[source_id].position = position
        self._session.flush()

    def remove(self, user: Principal, slug: str, source_id: uuid.UUID) -> None:
        """
        Remove a source with the files that came from it.
        """
        space = self._spaces.managed(user, slug)
        source = self._get(space, source_id)
        about = _about(user, slug, source)
        self._session.delete(source)
        self._session.flush()
        delete_unused_blobs(self._session)
        _log.info("Source removed", extra=about)

    def sync_now(
        self, user: Principal, slug: str, source_id: uuid.UUID
    ) -> None:
        """
        Queue a sync, unless one is waiting already.
        """
        space = self._spaces.managed(user, slug)
        source = self._get(space, source_id)
        request_sync(self._session, source.id, self._clock())

    def _get(self, space: Space, source_id: uuid.UUID) -> Source:
        source = self._session.get(Source, source_id)
        if source is None or source.space_id != space.id:
            raise NotFoundError("the space has no such source")
        return source

    def _ordered(self, space: Space) -> Sequence[Source]:
        return self._session.scalars(
            select(Source)
            .where(Source.space_id == space.id)
            .order_by(Source.position)
        ).all()

    def _checked_runner(
        self, space: Space, runner_id: uuid.UUID | None
    ) -> uuid.UUID | None:
        if runner_id is None:
            return None
        runner = self._session.scalar(
            select(Runner)
            .where(Runner.id == runner_id)
            .with_for_update(read=True, key_share=True)
        )
        if runner is None or not may_serve(runner, space):
            raise InvalidError("the space can't use this runner")
        return runner.id

    def _set_credential(
        self, source: Source, settings: SourceSettings, credential: Credential
    ) -> None:
        if credential is not NO_CREDENTIAL and not settings.takes_credential:
            raise InvalidError("this kind of source needs no access token")
        match credential:
            case RunnerCredential(name):
                source.credential = checked_text(
                    name, "token name", longest=200, empty=False
                )
                source.credential_kind = CredentialKind.RUNNER
            case StoredCredential(token):
                source.credential_kind = CredentialKind.STORED
                source.credential = self._cipher.encrypt(token)
            case _:
                source.credential_kind = CredentialKind.NONE
                source.credential = ""


def _about(user: Principal, slug: str, source: Source) -> dict[str, object]:
    return by(user, slug) | {
        "purveyor.source.id": str(source.id),
        "purveyor.source.adapter": source.adapter,
    }


def _checked_interval(interval: timedelta) -> int:
    if not MIN_INTERVAL <= interval <= MAX_INTERVAL:
        raise InvalidError("the interval is between a minute and 30 days")
    return int(interval.total_seconds())
