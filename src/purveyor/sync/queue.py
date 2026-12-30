"""
Queue sync jobs and hand them to runners.

There is no background task: whenever a runner asks for work, the jobs that
are due are queued and the ones of lost runners are given up.
"""

import logging
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Row,
    and_,
    delete,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from purveyor.runners.capabilities import Capabilities
from purveyor.runners.models import Runner
from purveyor.runners.service import capabilities
from purveyor.sources.models import CredentialKind, Source
from purveyor.sources.settings import host_of
from purveyor.spaces.models import Space
from purveyor.sync.content import delete_unused_blobs
from purveyor.sync.models import Collection, Job, JobState

#: How long a runner may be silent before its job goes to another one.
LEASE = timedelta(seconds=120)
#: After this many lost runners a job fails: it may be what breaks them.
MAX_ATTEMPTS = 3
#: How many finished jobs of a source are kept to look at.
KEEP_JOBS = 20
#: How many due sources one request queues. The next one takes the rest.
_DUE_AT_ONCE = 100

_ACTIVE = (JobState.QUEUED, JobState.RUNNING)

#: What decides whose turn it is: the running jobs, since when they wait, and
#: whether they had a turn at all.
type _Turn = tuple[int, datetime, bool]

_log = logging.getLogger(__name__)


def request_sync(session: Session, source_id: uuid.UUID, now: datetime) -> None:
    """
    Queue a job for the source, unless one is waiting already.
    """
    job = Job(source_id=source_id, state=JobState.QUEUED, created_at=now)
    try:
        with session.begin_nested():
            session.add(job)
    except IntegrityError:
        # Either a job is waiting, which is fine, or the source is gone.
        return


def cancel(session: Session, source_id: uuid.UUID, now: datetime) -> None:
    """
    Fail the running job of a source, because its settings have changed.
    """
    job = session.scalar(
        select(Job)
        .where(Job.source_id == source_id, Job.state == JobState.RUNNING)
        .with_for_update()
    )
    if job is not None:
        fail(session, job, "superseded", "the source was changed", now)


def fail(
    session: Session, job: Job, code: str, message: str, now: datetime
) -> None:
    """
    End a job without a result. The present files stay as they are.
    """
    problem = {"code": code, "subject": "", "message": message}
    close(session, job, JobState.FAILED, [problem], now)


def close(
    session: Session,
    job: Job,
    state: JobState,
    problems: list[dict[str, str]],
    now: datetime,
) -> None:
    """
    End a job, drop what it left unfinished, and forget very old jobs.
    """
    job.state = state
    job.problems = problems
    job.finished_at = now
    job.lease_until = None
    session.flush()
    _note_turn(session, job.source_id, now)
    session.execute(delete(Collection).where(Collection.job_id == job.id))
    delete_unused_blobs(session)
    kept = (
        select(Job.id)
        .where(Job.source_id == job.source_id)
        .order_by(Job.created_at.desc(), Job.id)
        .limit(KEEP_JOBS)
    )
    session.execute(
        delete(Job).where(
            Job.source_id == job.source_id,
            Job.state.not_in(_ACTIVE),
            Job.id != job.id,
            Job.id.not_in(kept),
        )
    )
    _log_end(job, now)


def claim(
    session: Session, runner: Runner, now: datetime
) -> tuple[Job, Source, Space] | None:
    """
    Give *runner* a job it can do, or ``None`` if there is none.

    The spaces and the people who created them take turns, so that nobody with
    many or slow sources keeps the others waiting. Within a space, the oldest
    job comes first.
    """
    _queue_due(session, now)
    _give_up_lost(session, now)
    able = capabilities(runner)
    # Only a few columns: there can be many jobs that need another runner.
    waiting = session.execute(
        select(
            Job.id,
            Job.attempt,
            Job.runner_id,
            Source.adapter,
            Source.settings,
            Source.credential_kind,
            Source.credential,
            Source.space_id,
            Space.slug,
        )
        .join(Source, Source.id == Job.source_id)
        .join(Space, Space.id == Source.space_id)
        .where(
            _free(now),
            Space.accepts_shared_runners
            if runner.shared
            else Space.id == runner.space_id,
            Source.adapter.in_(able.adapters),
            or_(Source.runner_id.is_(None), Source.runner_id == runner.id),
        )
        .order_by(Job.created_at, Job.id)
    ).all()
    for row in _in_turn(session, waiting, now):
        if not _has_access(able, row):
            continue
        job = _take(session, row.id, row.attempt, runner, now)
        if job is not None:
            if row.attempt:
                lost = _about(job, row.runner_id)
                _log.warning("Runner lost during a sync", extra=lost)
            _log.debug("Sync started", extra=_about(job, runner.id))
            source = session.get_one(Source, job.source_id)
            return job, source, session.get_one(Space, source.space_id)
    return None


def _free(now: datetime) -> ColumnElement[bool]:
    """
    Select jobs that are waiting or whose runner has vanished.
    """
    return or_(
        Job.state == JobState.QUEUED,
        and_(Job.state == JobState.RUNNING, Job.lease_until <= now),
    )


def _in_turn(
    session: Session, waiting: Sequence[Row[*tuple[Any, ...]]], now: datetime
) -> Sequence[Row[*tuple[Any, ...]]]:
    """
    Put the jobs first that have waited longest for a turn.

    People take turns with all spaces they have created, and then those spaces
    among themselves. Otherwise, whoever has more spaces gets more turns. A
    new space goes to the end of the line, for the same reason.
    """
    ids = {row.space_id for row in waiting}
    if len(ids) < 2:
        return waiting
    creators = select(Space.created_by).where(
        Space.id.in_(ids), Space.created_by.is_not(None)
    )
    spaces = session.execute(
        select(
            Space.id,
            Space.created_by,
            Space.created_at,
            Space.last_served_at,
            func.count(Job.id).label("running"),
        )
        .outerjoin(Source, Source.space_id == Space.id)
        .outerjoin(
            Job,
            and_(
                Job.source_id == Source.id,
                Job.state == JobState.RUNNING,
                Job.lease_until > now,
            ),
        )
        .where(or_(Space.id.in_(ids), Space.created_by.in_(creators)))
        .group_by(Space.id)
    ).all()
    of_space: dict[uuid.UUID, _Turn] = {}
    of_person: dict[str | uuid.UUID, _Turn] = {}
    for space in spaces:
        served = space.last_served_at
        turn = space.running, served or space.created_at, served is not None
        of_space[space.id] = turn
        person = space.created_by or space.id
        others = of_person.get(person, (0, *turn[1:]))
        of_person[person] = (
            others[0] + turn[0],
            *max(others[1:], turn[1:]),
        )
    order = {
        space.id: of_person[space.created_by or space.id] + of_space[space.id]
        for space in spaces
    }
    # Jobs of the same space keep their order.
    return sorted(waiting, key=lambda row: order[row.space_id])


def _note_turn(session: Session, source_id: uuid.UUID, now: datetime) -> None:
    """
    Note that a runner works for the space of this source.

    If somebody is changing the space, this is left out: waiting for them could
    end in a deadlock, and one missing note does no harm.
    """
    space = aliased(Space)
    free = (
        select(space.id)
        .join(Source, Source.space_id == space.id)
        .where(Source.id == source_id)
        .with_for_update(of=space, skip_locked=True, key_share=True)
    )
    session.execute(
        update(Space).where(Space.id.in_(free)).values(last_served_at=now)
    )


def _queue_due(session: Session, now: datetime) -> None:
    due = session.scalars(
        select(Source)
        .where(Source.next_sync_at <= now)
        .order_by(Source.next_sync_at, Source.id)
        .limit(_DUE_AT_ONCE)
        .with_for_update(skip_locked=True)
    )
    for source in due.all():
        source.next_sync_at = now + timedelta(seconds=source.interval_seconds)
        request_sync(session, source.id, now)


def _give_up_lost(session: Session, now: datetime) -> None:
    lost = session.scalars(
        select(Job)
        .where(
            Job.state == JobState.RUNNING,
            Job.lease_until <= now,
            Job.attempt >= MAX_ATTEMPTS,
        )
        .with_for_update(skip_locked=True)
    )
    for job in lost.all():
        message = f"{MAX_ATTEMPTS} times a runner took this job and vanished"
        fail(session, job, "runner_lost", message, now)


def _has_access(able: Capabilities, row: Row[*tuple[Any, ...]]) -> bool:
    """
    Return whether the runner has the host, token and folder for a job.
    """
    url = row.settings.get("url")
    if url is not None and not able.has_host(host_of(url), row.slug):
        return False
    if row.credential_kind == CredentialKind.RUNNER:
        if not able.has_credential(row.credential, row.slug):
            return False
    if row.adapter == "folder":
        return able.has_folder(row.settings["folder"], row.slug)
    return True


def _take(
    session: Session,
    job_id: uuid.UUID,
    attempt: int,
    runner: Runner,
    now: datetime,
) -> Job | None:
    """
    Take the job, unless another runner was faster or it is in use again.
    """
    take = (
        update(Job)
        .where(Job.id == job_id, Job.attempt == attempt, _free(now))
        .values(
            state=JobState.RUNNING,
            attempt=attempt + 1,
            runner_id=runner.id,
            lease_until=now + LEASE,
        )
        .returning(Job.id)
    )
    try:
        with session.begin_nested():
            taken = session.scalar(take) is not None
    except IntegrityError:
        # Another job of this source is running.
        return None
    if not taken:
        return None
    # What an earlier attempt delivered is of no use any more.
    session.execute(delete(Collection).where(Collection.job_id == job_id))
    job = session.get_one(Job, job_id, populate_existing=True)
    _note_turn(session, job.source_id, now)
    return job


def _about(job: Job, runner_id: uuid.UUID | None) -> dict[str, object]:
    about: dict[str, object] = {
        "purveyor.job.id": str(job.id),
        "purveyor.source.id": str(job.source_id),
        "purveyor.job.attempt": job.attempt,
    }
    if runner_id is not None:
        about["purveyor.runner.id"] = str(runner_id)
    return about


def _log_end(job: Job, now: datetime) -> None:
    """
    Sum up the whole job in one record.
    """
    about = _about(job, job.runner_id) | {
        "purveyor.job.state": str(job.state),
        "purveyor.job.duration": (now - job.created_at).total_seconds(),
        "purveyor.job.problems": len(job.problems),
    }
    level = logging.INFO
    if job.state == JobState.FAILED:
        code = job.problems[0]["code"] if job.problems else "unknown"
        about["error.type"] = code
        # Somebody changed the source: nothing is wrong.
        if code != "superseded":
            level = logging.WARNING
    _log.log(level, "Sync finished", extra=about)
