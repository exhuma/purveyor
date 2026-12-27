"""
One deployment on its way from a single user to a large company.
"""

from datetime import timedelta
from typing import Any

from sqlalchemy import Engine

from purveyor.sources.models import Source
from purveyor.sources.service import StoredCredential
from purveyor.spaces import SpaceService
from tests.conftest import PANTRY, FakeClock, person
from tests.pantry import ANN, ROOT, Pantry
from tests.runner_client import FakeRunner

BEN = person("ben")
SHELF = {"shelf": ["*"]}
SOUP = {"soup.txt": b"water"}


def _sync(pantry: Pantry, runner: FakeRunner) -> tuple[set[str], list[str]]:
    """
    Let *runner* do all jobs that are due.

    Return the spaces it worked for and the files it had to send.
    """
    pantry.clock.advance(timedelta(minutes=5))
    spaces, sent = set(), []
    while job := runner.claim():
        spaces.add(job["space"])
        sent += runner.deliver(job, SOUP)
        assert runner.finish(job).status_code == 204
    return spaces, sent


def test_deployment_grows_without_touching_its_sources(
    engine: Engine, clock: FakeClock
) -> None:
    """
    Ensure sources and files stay while people and runners are added.
    """
    pantry = Pantry(engine, clock)

    # One person, signed in as a fixed user, and one runner for everything.
    first, only_runner = pantry.add_runner(None)
    only_runner.register("git", "folder", folders=SHELF)
    pantry.add_space("cellar")  # the runner needs no new configuration
    shelf: dict[str, Any] = {
        "adapter": "folder",
        "settings": {"folder": "shelf"},
    }
    sources: list[Source] = [
        pantry.add_source("kitchen", credential=StoredCredential("secret")),
        pantry.add_source("kitchen", **shelf),
        pantry.add_source("cellar", **shelf),
    ]
    spaces, sent = _sync(pantry, only_runner)
    assert spaces == {"kitchen", "cellar"}
    assert len(sent) == len(sources)

    # A team: real accounts, and a runner on another machine.
    with pantry.sessions.begin() as session:
        people = SpaceService(session, PANTRY, clock)
        people.appoint_manager(
            ROOT, "kitchen", subject=BEN.subject, display_name="ben"
        )
        people.remove_member(BEN, "kitchen", ANN.subject)
    _, team_runner = pantry.add_runner(None)
    team_runner.register("git", "folder", folders=SHELF)
    with pantry.sessions.begin() as session:
        pantry.services(session)[1].delete_shared(ROOT, first.id)
    assert _sync(pantry, team_runner) == ({"kitchen", "cellar"}, [])

    # A company: the kitchen works with a runner of its own only.
    with pantry.sessions.begin() as session:
        SpaceService(session, PANTRY, clock).update(
            BEN,
            "kitchen",
            name="Kitchen",
            description="",
            accepts_shared_runners=False,
        )
        _, token = pantry.services(session)[1].create(
            BEN, "kitchen", name="own"
        )
    own_runner = FakeRunner(pantry.http, token)
    own_runner.register("git", "folder", folders=SHELF)
    assert _sync(pantry, own_runner) == ({"kitchen"}, [])
    assert _sync(pantry, team_runner)[0] == {"cellar"}

    assert [pantry.recipes(source) for source in sources] == [SOUP] * 3
