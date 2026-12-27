"""
The logs and spans that ``docs/observability.md`` promises.
"""

import logging
from datetime import timedelta
from typing import Any

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import StatusCode
from sqlalchemy import Engine

from purveyor.spaces import SpaceService
from purveyor.sync import queue
from tests.conftest import FakeClock, person
from tests.pantry import ANN, GIT, ROOT, Pantry

SOUP = {"soup.txt": b"water", "cake.txt": b""}
_STANDARD = vars(logging.makeLogRecord({})).keys() | {"message", "asctime"}

type Event = tuple[str, str, dict[str, Any]]


@pytest.fixture
def pantry(engine: Engine, clock: FakeClock) -> Pantry:
    """
    Provide the made-up application with the space "kitchen".
    """
    return Pantry(engine, clock)


@pytest.fixture(autouse=True)
def _all_levels(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, "purveyor")


def _events(log: pytest.LogCaptureFixture) -> list[Event]:
    """
    Return level, message and attributes of what the library has logged.
    """
    found = [
        (
            record.levelname,
            record.getMessage(),
            {k: v for k, v in vars(record).items() if k not in _STANDARD},
        )
        for record in log.records
        if record.name.startswith("purveyor.")
    ]
    log.clear()
    return found


def _ours(spans: InMemorySpanExporter) -> dict[str, ReadableSpan]:
    """
    Return the spans of the library by name, without those of FastAPI.
    """
    return {
        span.name: span
        for span in spans.get_finished_spans()
        if span.instrumentation_scope is not None
        and span.instrumentation_scope.name == "purveyor"
    }


def test_logs_of_syncs(
    pantry: Pantry, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Ensure one record sums up each sync, and only trouble is a warning.
    """
    first, client = pantry.add_runner()
    second, other = pantry.add_runner()
    source = pantry.add_source()
    caplog.clear()

    lost = client.claim()
    assert lost is not None
    about = {
        "purveyor.job.id": lost["id"],
        "purveyor.source.id": str(source.id),
    }
    pantry.clock.advance(queue.LEASE)
    job = other.claim()
    assert job is not None
    other.deliver(job, SOUP)
    pantry.clock.advance(timedelta(seconds=5))
    other.finish(job)
    by_first = about | {"purveyor.runner.id": str(first.id)}
    by_second = about | {
        "purveyor.runner.id": str(second.id),
        "purveyor.job.attempt": 2,
    }
    assert _events(caplog) == [
        ("DEBUG", "Sync started", by_first | {"purveyor.job.attempt": 1}),
        (
            "WARNING",
            "Runner lost during a sync",
            by_first | {"purveyor.job.attempt": 2},
        ),
        ("DEBUG", "Sync started", by_second),
        (
            "INFO",
            "Sync finished",
            by_second
            | {
                "purveyor.job.state": "succeeded",
                "purveyor.job.duration": 125.0,
                "purveyor.job.problems": 1,
            },
        ),
    ]


def test_logs_of_failed_syncs(
    pantry: Pantry, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Ensure a failure has its reason, and a changed source is no trouble.
    """
    client = pantry.add_runner()[1]
    source = pantry.add_source()
    assert client.claim() is not None
    with pantry.sessions.begin() as session:
        pantry.services(session)[0].update(
            ANN,
            "kitchen",
            source.id,
            name="Recipes",
            settings=GIT,
            credential=None,
            runner_id=None,
            interval=timedelta(minutes=5),
        )
    job = client.claim()
    assert job is not None
    secret = "https://ann:pw@git.example.org"  # noqa: S105
    client.finish(
        job,
        outcome="failed",
        problems=[{"code": "unreachable", "message": secret}],
    )
    events = [e for e in _events(caplog) if e[1] == "Sync finished"]
    assert [(level, about["error.type"]) for level, _, about in events] == [
        ("INFO", "superseded"),
        ("WARNING", "unreachable"),
    ]
    assert secret not in str(events)


def test_logs_of_runners(
    pantry: Pantry, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Ensure an operator sees runners come and go, and wrong tokens.
    """
    caplog.clear()
    own, client = pantry.add_runner()
    shared, _ = pantry.add_runner(None)
    with pantry.sessions.begin() as session:
        runners = pantry.services(session)[1]
        runners.delete(ANN, "kitchen", own.id)
        runners.delete_shared(ROOT, shared.id)
    assert client.register("git").status_code == 401
    ann = {"user.id": "id-ann", "purveyor.space.slug": "kitchen"}
    root = {"user.id": "id-root"}
    is_own = {"purveyor.runner.id": str(own.id)}
    is_shared = {"purveyor.runner.id": str(shared.id)}
    assert _events(caplog) == [
        ("INFO", "Runner created", ann | is_own),
        ("INFO", "Runner registered", is_own),
        ("INFO", "Runner created", root | is_shared),
        ("INFO", "Runner registered", is_shared),
        ("INFO", "Runner deleted", ann | is_own),
        ("INFO", "Runner deleted", root | is_shared),
        ("WARNING", "Runner token refused", {}),
    ]


def test_logs_of_sources(
    pantry: Pantry, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Ensure changed sources are logged without their address.
    """
    caplog.clear()
    source = pantry.add_source()
    with pantry.sessions.begin() as session:
        sources = pantry.services(session)[0]
        sources.update(
            ANN,
            "kitchen",
            source.id,
            name="Recipes",
            settings=GIT,
            credential=None,
            runner_id=None,
            interval=timedelta(minutes=5),
        )
        sources.remove(ANN, "kitchen", source.id)
    about = {
        "user.id": "id-ann",
        "purveyor.space.slug": "kitchen",
        "purveyor.source.id": str(source.id),
        "purveyor.source.adapter": "git",
    }
    assert _events(caplog) == [
        ("INFO", "Source added", about),
        ("INFO", "Source changed", about),
        ("INFO", "Source removed", about),
    ]


def test_logs_of_spaces(
    spaces: SpaceService, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Ensure it can be traced who gave whom access, by id and not by name.
    """
    ben = person("ben")
    spaces.create(ANN, slug="bar", name="Bar")
    spaces.update(
        ANN, "bar", name="Bar", description="", accepts_shared_runners=True
    )
    spaces.link_role(ANN, "bar", "cooks", ["cook"])
    spaces.unlink_role(ANN, "bar", "cooks")
    spaces.unlink_role(ANN, "bar", "cooks")
    unused, _ = spaces.invite(ANN, "bar", ["cook"])
    spaces.withdraw_invitation(ANN, "bar", unused.id)
    spaces.withdraw_invitation(ANN, "bar", unused.id)
    invitation, token = spaces.invite(ANN, "bar", ["taste"], note="for Ben")
    used = {"purveyor.invitation.id": str(invitation.id)}
    spaces.accept_invitation(ben, token)
    spaces.set_member_permissions(ANN, "bar", ben.subject, ["cook"])
    spaces.remove_member(ANN, "bar", ben.subject)
    spaces.remove_member(ANN, "bar", ben.subject)
    spaces.appoint_manager(ROOT, "bar", subject=ben.subject, display_name="ben")
    spaces.delete(ben, "bar")

    withdrawn = {"purveyor.invitation.id": str(unused.id)}
    is_ben = {"purveyor.member.id": "id-ben"}
    cook = {"purveyor.permissions": ["cook"]}
    taste = {"purveyor.permissions": ["taste"]}
    cooks = {"purveyor.role": "cooks"}
    expected: list[tuple[str, str, dict[str, Any]]] = [
        ("ann", "Space created", {}),
        ("ann", "Space changed", {}),
        ("ann", "Role linked", cooks | cook),
        ("ann", "Role unlinked", cooks),
        ("ann", "Invitation created", withdrawn | cook),
        ("ann", "Invitation withdrawn", withdrawn),
        ("ann", "Invitation created", used | taste),
        ("ben", "Invitation accepted", used | taste),
        ("ann", "Permissions of a member changed", is_ben | cook),
        ("ann", "Member removed", is_ben),
        ("root", "Manager appointed", is_ben),
        ("ben", "Space deleted", {}),
    ]
    assert _events(caplog) == [
        (
            "INFO",
            message,
            {"user.id": f"id-{who}", "purveyor.space.slug": "bar"} | more,
        )
        for who, message, more in expected
    ]


def test_spans_of_a_sync(pantry: Pantry, spans: InMemorySpanExporter) -> None:
    """
    Ensure the application's own part of a sync can be told apart.
    """
    client = pantry.add_runner()[1]
    source = pantry.add_source()
    job = client.claim()
    assert job is not None
    client.deliver(job, SOUP)
    pantry.spoiled = ValueError("secret soup")
    with pytest.raises(ValueError, match="secret soup"):
        client.finish(job)
    failed = _ours(spans)
    listing = failed["purveyor.files.list"]
    assert listing.attributes == {
        "purveyor.job.id": job["id"],
        "purveyor.files.listed": 2,
        "purveyor.files.wanted": 2,
    }
    about = {
        "purveyor.job.id": job["id"],
        "purveyor.source.id": str(source.id),
    }
    hook = failed["purveyor.sync.on_synced"]
    assert hook.attributes == about | {"error.type": "ValueError"}
    assert hook.status.status_code == StatusCode.ERROR
    assert "secret" not in hook.to_json()

    pantry.spoiled = None
    spans.clear()
    client.finish(job)
    done = _ours(spans)
    apply = done["purveyor.sync.apply"]
    assert apply.attributes == about
    assert apply.status.status_code == StatusCode.UNSET
    parent = done["purveyor.sync.on_synced"].parent
    assert parent is not None
    assert parent.span_id == apply.context.span_id
