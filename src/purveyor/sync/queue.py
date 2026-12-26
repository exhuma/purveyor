"""
Queue sync jobs and hand them to runners.

There is no background task: whenever a runner asks for work, the jobs that
are due are queued and the ones of lost runners are given up.
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from purveyor.runners.models import Runner
from purveyor.runners.service import Capabilities, capabilities, may_serve
from purveyor.sources.models import CredentialKind, Source
from purveyor.spaces.models import Space
from purveyor.sync.models import Collection, Job, JobState

#: How long a runner may be silent before its job goes to another one.
LEASE = timedelta(seconds=120)
#: After this many lost runners a job fails: it may be what breaks them.
MAX_ATTEMPTS = 3
#: How many finished jobs of a source are kept to look at.
KEEP_JOBS = 20

_ACTIVE = (JobState.QUEUED, JobState.RUNNING)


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
    session.execute(delete(Collection).where(Collection.job_id == job.id))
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


def claim(
    session: Session, runner: Runner, now: datetime
) -> tuple[Job, Source, Space] | None:
    """
    Give *runner* the oldest job it can do, or ``None`` if there is none.
    """
    _queue_due(session, now)
    _give_up_lost(session, now)
    able = capabilities(runner)
    lost = and_(Job.state == JobState.RUNNING, Job.lease_until <= now)
    waiting = session.execute(
        select(Job, Source, Space)
        .join(Source, Source.id == Job.source_id)
        .join(Space, Space.id == Source.space_id)
        .where(or_(Job.state == JobState.QUEUED, lost))
        .order_by(Job.created_at, Job.id)
    ).all()
    for job, source, space in waiting:
        if _can_do(runner, able, source, space) and _take(
            session, job, runner, now
        ):
            return job, source, space
    return None


def _queue_due(session: Session, now: datetime) -> None:
    # In a fixed order, so that two runners can't wait for each other.
    due = session.scalars(
        select(Source)
        .where(Source.next_sync_at <= now)
        .order_by(Source.id)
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


def _can_do(
    runner: Runner, able: Capabilities, source: Source, space: Space
) -> bool:
    if not may_serve(runner, space) or source.adapter not in able.adapters:
        return False
    if source.runner_id not in {None, runner.id}:
        return False
    if source.credential_kind == CredentialKind.RUNNER:
        if not able.has_credential(source.credential, space.slug):
            return False
    if source.adapter == "folder":
        return able.has_folder(source.settings["folder"], space.slug)
    return True


def _take(session: Session, job: Job, runner: Runner, now: datetime) -> bool:
    """
    Take the job, unless another runner was faster.
    """
    take = (
        update(Job)
        .where(
            Job.id == job.id,
            Job.attempt == job.attempt,
            Job.state == job.state,
        )
        .values(
            state=JobState.RUNNING,
            attempt=job.attempt + 1,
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
        return False
    if taken:
        # What an earlier attempt delivered is of no use any more.
        session.execute(delete(Collection).where(Collection.job_id == job.id))
        session.refresh(job)
    return taken
