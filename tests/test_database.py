"""
What differs between SQLite and PostgreSQL.
"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta, timezone

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from purveyor.database import Base
from purveyor.errors import ConflictError, NotFoundError, PurveyorError
from purveyor.spaces import MANAGE, Member, Space, SpaceService
from tests.conftest import PANTRY, person


def test_migrations_match_the_models(engine: Engine) -> None:
    """
    Ensure the migrations create exactly the tables the models describe.
    """
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"version_table": "purveyor_version"}
        )
        assert compare_metadata(context, Base.metadata) == []


def test_dates_keep_their_moment(session: Session) -> None:
    """
    Ensure a date in another time zone is read back as the same moment.
    """
    noon_in_tokyo = datetime(
        2026, 1, 1, 12, tzinfo=timezone(timedelta(hours=9))
    )
    session.add(
        Space(slug="s", name="S", description="", created_at=noon_in_tokyo)
    )
    session.commit()
    session.expire_all()
    stored = session.scalars(select(Space)).one().created_at
    assert stored.isoformat() == "2026-01-01T03:00:00+00:00"


def _overlap(
    engine: Engine,
    first: Callable[[SpaceService], object],
    second: Callable[[SpaceService], object],
) -> PurveyorError | None:
    """
    Run *second* while the transaction of *first* is still open.

    Return the error of *second*, if any.
    """

    def run_second() -> PurveyorError | None:
        with Session(engine) as session:
            try:
                second(SpaceService(session, PANTRY))
            except PurveyorError as error:
                return error
            session.commit()
            return None

    with Session(engine) as session, ThreadPoolExecutor(1) as pool:
        first(SpaceService(session, PANTRY))
        result = pool.submit(run_second)
        # It has to wait for us. If it doesn't, it is done long before this.
        wait([result], timeout=0.5)
        session.commit()
        return result.result()


def test_two_managers_leaving_at_once(engine: Engine) -> None:
    """
    Ensure one manager stays when the last two leave at the same time.
    """
    ann, ben = person("ann"), person("ben")
    with Session(engine) as session:
        spaces = SpaceService(session, PANTRY)
        space = spaces.create(ann, slug="kitchen", name="Kitchen")
        session.add(
            Member(
                space_id=space.id,
                subject=ben.subject,
                display_name="ben",
                permissions=[MANAGE],
                joined_at=datetime.now(UTC),
            )
        )
        session.commit()

    refused = _overlap(
        engine,
        lambda spaces: spaces.remove_member(ann, "kitchen", ann.subject),
        lambda spaces: spaces.remove_member(ben, "kitchen", ben.subject),
    )

    assert isinstance(refused, ConflictError)


def test_managing_a_space_that_is_being_deleted(engine: Engine) -> None:
    """
    Ensure a change to a space that disappears meanwhile is refused.
    """
    ann = person("ann")
    with Session(engine) as session:
        spaces = SpaceService(session, PANTRY)
        spaces.create(ann, slug="kitchen", name="Kitchen")
        session.commit()

    refused = _overlap(
        engine,
        lambda spaces: spaces.delete(ann, "kitchen"),
        lambda spaces: spaces.invite(ann, "kitchen", ["cook"]),
    )

    assert isinstance(refused, NotFoundError)


def test_two_people_using_one_invitation(engine: Engine) -> None:
    """
    Ensure only one of two people gets in with the same invitation.
    """
    ann = person("ann")
    with Session(engine) as session:
        spaces = SpaceService(session, PANTRY)
        spaces.create(ann, slug="kitchen", name="Kitchen")
        _, token = spaces.invite(ann, "kitchen", ["cook"])
        session.commit()

    refused = _overlap(
        engine,
        lambda spaces: spaces.accept_invitation(person("ben"), token),
        lambda spaces: spaces.accept_invitation(person("cat"), token),
    )

    assert isinstance(refused, NotFoundError)
