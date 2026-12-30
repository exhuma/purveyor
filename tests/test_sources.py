"""
The rules for sources and runners in the hands of users.
"""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import Engine

from purveyor.errors import (
    ConflictError,
    ForbiddenError,
    InvalidError,
    NotFoundError,
)
from purveyor.sources.models import Source
from purveyor.sources.service import StoredCredential
from tests.conftest import FakeClock, person
from tests.pantry import ANN, GIT, ROOT, Pantry

BEN = person("ben")


@pytest.fixture
def pantry(engine: Engine, clock: FakeClock) -> Pantry:
    """
    Provide the made-up application with the space "kitchen".
    """
    return Pantry(engine, clock)


@pytest.mark.parametrize(
    ("adapter", "settings", "message"),
    [
        ("svn", {}, "unknown kind of source"),
        ("git", {}, "url: Field required"),
        ("git", {"url": "http://example.org/a"}, "must start with https://"),
        ("git", {"url": "file:///etc"}, "must start with https://"),
        ("git", {"url": "ext::sh -c id"}, "must start with https://"),
        ("git", {"url": "https://u:p@example.org/a"}, "user or password"),
        ("git", {"url": "ssh://-oProxyCommand=id/a"}, "not a valid address"),
        ("git", {"url": "ssh://-oX=id@example.org/a"}, "not a valid address"),
        ("git", {"url": "ssh://x%3A22%2F@example.org/a"}, "not a valid"),
        ("git", {"url": "ssh://example.org%2Fa/b"}, "not a valid address"),
        ("git", {"url": "https://example.org/a\\b"}, "not a valid"),
        ("git", {"url": "https://exam\nple.org/a"}, "not a valid address"),
        ("git", GIT | {"ref": "--upload-pack=id"}, "ref: "),
        ("git", GIT | {"path": "../other"}, "'..' part"),
        ("git", GIT | {"brnach": "x"}, "brnach: Extra inputs"),
        ("gitlab", {"url": "https://example.org"}, "at least one group"),
        ("folder", {"folder": "a", "path": "/etc"}, "path: "),
    ],
)
def test_bad_settings(
    pantry: Pantry, adapter: str, settings: dict[str, Any], message: str
) -> None:
    """
    Ensure wrong or dangerous settings are refused with a reason.
    """
    with pytest.raises(InvalidError, match=message.replace(".", r"\.")):
        pantry.add_source(adapter=adapter, settings=settings)


def test_only_managers_touch_sources_and_runners(pantry: Pantry) -> None:
    """
    Ensure people who only use a space can't see or change its sources.
    """
    source = pantry.add_source()
    runner, _ = pantry.add_runner()
    with pantry.sessions.begin() as session:
        sources, runners = pantry.services(session)
        spaces = sources._spaces
        _, token = spaces.invite(ANN, "kitchen", ["cook"])
        spaces.accept_invitation(BEN, token)
        actions: list[Callable[[], object]] = [
            lambda: sources.list(BEN, "kitchen"),
            lambda: sources.remove(BEN, "kitchen", source.id),
            lambda: sources.sync_now(BEN, "kitchen", source.id),
            lambda: sources.reorder(BEN, "kitchen", [source.id]),
            lambda: runners.create(BEN, "kitchen", name="x"),
            lambda: runners.usable(BEN, "kitchen"),
            lambda: runners.delete(BEN, "kitchen", runner.id),
            lambda: runners.create_shared(BEN, name="x"),
            lambda: runners.shared(BEN),
            lambda: runners.delete_shared(BEN, runner.id),
        ]
        for action in actions:
            with pytest.raises(ForbiddenError):
                action()


def test_source_of_another_space_is_out_of_reach(pantry: Pantry) -> None:
    """
    Ensure a manager can't change a source through a different space.
    """
    source = pantry.add_source()
    pantry.add_space("bar")
    with pantry.sessions.begin() as session:
        with pytest.raises(NotFoundError):
            pantry.services(session)[0].remove(ANN, "bar", source.id)


def test_runner_of_another_space_cannot_be_chosen(pantry: Pantry) -> None:
    """
    Ensure a source can't name a runner that may not work for its space.
    """
    pantry.add_space("bar")
    foreign, _ = pantry.add_runner("bar")
    with pytest.raises(InvalidError):
        pantry.add_source(runner_id=foreign.id)


def _move(
    pantry: Pantry,
    source: Source,
    url: str,
    credential: StoredCredential | None = None,
) -> None:
    with pantry.sessions.begin() as session:
        pantry.services(session)[0].update(
            ANN,
            "kitchen",
            source.id,
            name="Recipes",
            settings={"url": url},
            credential=credential,
            runner_id=None,
            interval=timedelta(minutes=5),
        )


def test_stored_token_stays_with_its_host(pantry: Pantry) -> None:
    """
    Ensure a stored token is never sent to a host it was not entered for.
    """
    source = pantry.add_source(credential=StoredCredential("s3cret"))
    _move(pantry, source, "https://git.example.org/other.git")
    with pytest.raises(InvalidError):
        _move(pantry, source, "https://evil.example.org/a.git")
    _move(
        pantry, source, "https://new.example.org/a.git", StoredCredential("n")
    )


def test_order_of_sources(pantry: Pantry) -> None:
    """
    Ensure new sources come last and managers can change the order.
    """
    first, second = pantry.add_source(), pantry.add_source()
    with pantry.sessions.begin() as session:
        sources, _ = pantry.services(session)
        ids = [source.id for source in sources.list(ANN, "kitchen")]
        assert ids == [first.id, second.id]
        with pytest.raises(InvalidError):
            sources.reorder(ANN, "kitchen", [second.id])
        sources.reorder(ANN, "kitchen", [second.id, first.id])
        ids = [source.id for source in sources.list(ANN, "kitchen")]
        assert ids == [second.id, first.id]


def test_refused_change_leaves_nothing_behind(pantry: Pantry) -> None:
    """
    Ensure a refused change of a source stores no part of it.
    """
    source = pantry.add_source(credential=StoredCredential("s3cret"))
    with pantry.sessions.begin() as session:
        with pytest.raises(InvalidError):
            pantry.services(session)[0].update(
                ANN,
                "kitchen",
                source.id,
                name="",
                settings={"url": "https://new.example.org/a.git"},
                credential=StoredCredential("new"),
                runner_id=None,
                interval=timedelta(minutes=5),
            )
    with pantry.sessions() as session:
        stored = session.get_one(Source, source.id)
        assert pantry.cipher.decrypt(stored.credential) == "s3cret"
        assert stored.settings["url"] == GIT["url"]


@pytest.mark.parametrize("interval", [timedelta(0), timedelta(days=9000)])
def test_interval_has_limits(pantry: Pantry, interval: timedelta) -> None:
    """
    Ensure an interval that would disturb the queue is refused.
    """
    with pytest.raises(InvalidError):
        pantry.add_source(interval=interval)


def test_runner_in_use_cannot_be_deleted(pantry: Pantry) -> None:
    """
    Ensure a source never loses its runner, which would let in all others.
    """
    own, _ = pantry.add_runner()
    shared, _ = pantry.add_runner(None)
    pantry.add_source(runner_id=own.id)
    pantry.add_source(runner_id=shared.id)
    with pantry.sessions.begin() as session:
        runners = pantry.services(session)[1]
        with pytest.raises(ConflictError):
            runners.delete(ANN, "kitchen", own.id)
        with pytest.raises(ConflictError):
            runners.delete_shared(ROOT, shared.id)


def test_number_of_sources_and_runners_is_limited(
    pantry: Pantry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Ensure one space can't keep the queue busy with countless sources.
    """
    monkeypatch.setattr("purveyor.sources.service.MAX_SOURCES", 1)
    monkeypatch.setattr("purveyor.runners.service.MAX_RUNNERS", 1)
    pantry.add_source()
    pantry.add_runner()
    with pytest.raises(InvalidError):
        pantry.add_source()
    with pytest.raises(InvalidError):
        pantry.add_runner()
