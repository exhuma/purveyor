"""
Runners fetch jobs and deliver files through the HTTP interface.
"""

import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, event, func, select

from purveyor import web
from purveyor.cipher import Cipher
from purveyor.errors import ConflictError, NotFoundError
from purveyor.runners.service import authenticate
from purveyor.sources.models import Source
from purveyor.sources.service import RunnerCredential, StoredCredential
from purveyor.spaces import SpaceService
from purveyor.sync import queue
from purveyor.sync.content import files
from purveyor.sync.delivery import Delivery, Limits
from purveyor.sync.models import Blob, Collection, Job
from tests.conftest import PANTRY, FakeClock, person
from tests.pantry import ANN, GIT, ROOT, Pantry
from tests.runner_client import FakeRunner

BEN = person("ben")
SOUP = {"soup.txt": b"water", "sweet/cake.txt": b"flour"}
FOLDER = {"folder": "shelf"}


@pytest.fixture
def pantry(engine: Engine, clock: FakeClock) -> Pantry:
    """
    Provide the made-up application with the space "kitchen".
    """
    return Pantry(engine, clock)


@pytest.fixture
def runner(pantry: Pantry) -> FakeRunner:
    """
    Provide a runner of the kitchen.
    """
    return pantry.add_runner()[1]


def _claimed(runner: FakeRunner) -> dict[str, Any]:
    job = runner.claim()
    assert job is not None
    return job


def _synced(pantry: Pantry, runner: FakeRunner) -> Source:
    """
    Add a source and deliver the soup and the cake.
    """
    source = pantry.add_source()
    job = _claimed(runner)
    runner.deliver(job, SOUP)
    assert runner.finish(job).status_code == 204
    pantry.clock.advance(timedelta(seconds=1))
    return source


def test_files_appear_when_the_job_ends(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure delivered files become visible together, at the end of the job.
    """
    source = pantry.add_source()
    job = _claimed(runner)
    assert job["settings"]["url"] == GIT["url"]
    assert job["include"] == ["**/*.txt"]
    assert sorted(runner.deliver(job, SOUP)) == sorted(SOUP)
    assert pantry.recipes(source) == {}
    assert runner.finish(job).status_code == 204
    assert pantry.recipes(source) == SOUP
    assert pantry.outcome(source) == ("succeeded", [])


def test_waiting_runner_gets_a_new_job(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a runner that waits for work gets a job added in the meantime.
    """
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(runner.claim, 20)
        with pytest.raises(TimeoutError):
            waiting.result(timeout=0.5)
        pantry.add_source()
        assert waiting.result(timeout=10) is not None


def test_only_changed_files_are_sent(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure the server asks only for new files and forgets removed ones.
    """
    source = _synced(pantry, runner)
    pantry.sync_now(source)
    job = _claimed(runner)
    assert job["known"] == {"repo": "r1"}
    now = {"soup.txt": b"water", "tea.txt": b"leaves"}
    assert runner.deliver(job, now, revision="r2") == ["tea.txt"]
    runner.finish(job)
    assert pantry.recipes(source) == now
    with pantry.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Blob)) == 2


def test_listing_loads_no_contents(
    engine: Engine, pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a listing has all sizes, also of files sent earlier, but no content.
    """
    source = _synced(pantry, runner)
    pantry.sync_now(source)
    job = _claimed(runner)
    now = {"broth.txt": b"water", "soup.txt": b"water", "tea.txt": b"leaves"}
    assert runner.deliver(job, now, revision="r2") == ["broth.txt", "tea.txt"]
    runner.finish(job)
    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def note(*args: Any) -> None:
        statements.append(args[2])

    with pantry.sessions() as session:
        listed = list(files(session, source.id))
        assert any("purveyor_file" in sql for sql in statements)
        assert not any("purveyor_blob" in sql for sql in statements)
        assert {file.path: file.size for file in listed} == {
            "broth.txt": 5,
            "soup.txt": 5,
            "tea.txt": 6,
        }
        assert {file.path: file.open().read() for file in listed} == now


def test_opening_a_removed_content(pantry: Pantry, runner: FakeRunner) -> None:
    """
    Ensure a file that a sync has removed since the listing can't be opened.
    """
    source = _synced(pantry, runner)
    with pantry.sessions() as session:
        soup, cake = files(session, source.id)
        session.commit()
        pantry.sync_now(source)
        job = _claimed(runner)
        runner.deliver(job, {"soup.txt": b"water"}, revision="r2")
        runner.finish(job)
        with pytest.raises(NotFoundError, match="list the files again"):
            cake.open()
        assert soup.open().read() == b"water"


def test_unchanged_revision_needs_no_listing(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure files stay when the runner only says that nothing has changed.
    """
    source = _synced(pantry, runner)
    pantry.sync_now(source)
    job = _claimed(runner)
    url = f"/jobs/{job['id']}/collections/repo?attempt=1"
    wrong = runner.put(url, json={"unchanged": True, "revision": "r0"})
    assert wrong.status_code == 409
    same = runner.put(url, json={"unchanged": True, "revision": "r1"})
    assert same.json() == {"wanted": []}
    runner.finish(job)
    assert pantry.recipes(source) == SOUP


def test_problems_of_a_repository_stay(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a skipped file is still reported while its repository is unchanged.
    """
    source = pantry.add_source()
    skipped = {"code": "link_skipped", "subject": "a.txt", "message": "a link"}
    job = _claimed(runner)
    runner.list_files(job, {}, problems=(skipped,))
    runner.finish(job)
    assert pantry.outcome(source) == ("succeeded", ["link_skipped"])

    pantry.sync_now(source)
    pantry.clock.advance(timedelta(seconds=1))
    job = _claimed(runner)
    runner.put(
        f"/jobs/{job['id']}/collections/repo?attempt=1",
        json={"unchanged": True, "revision": "r1"},
    )
    runner.finish(job)
    assert pantry.outcome(source) == ("succeeded", ["link_skipped"])

    pantry.sync_now(source)
    pantry.clock.advance(timedelta(seconds=1))
    job = _claimed(runner)
    runner.list_files(job, {}, revision="r2")
    runner.finish(job)
    assert pantry.outcome(source) == ("succeeded", [])


def test_new_settings_start_over(pantry: Pantry, runner: FakeRunner) -> None:
    """
    Ensure changed settings end the running job and make old revisions void.
    """
    source = _synced(pantry, runner)
    pantry.sync_now(source)
    old_job = _claimed(runner)
    with pantry.sessions.begin() as session:
        pantry.services(session)[0].update(
            ANN,
            "kitchen",
            source.id,
            name="Recipes",
            settings=GIT | {"path": "sweet"},
            credential=None,
            runner_id=None,
            interval=timedelta(minutes=5),
        )
    assert runner.list_files(old_job, SOUP).status_code == 409
    new_job = _claimed(runner)
    assert new_job["known"] == {}
    unchanged = runner.put(
        f"/jobs/{new_job['id']}/collections/repo?attempt=1",
        json={"unchanged": True, "revision": "r1"},
    )
    assert unchanged.status_code == 409


@pytest.mark.parametrize(
    ("complete", "left"),
    [(True, {"b.txt"}), (False, {"a.txt", "b.txt"})],
)
def test_missing_collections(
    pantry: Pantry, runner: FakeRunner, complete: bool, left: set[str]
) -> None:
    """
    Ensure a repository disappears only if the runner has seen all of them.
    """
    source = pantry.add_source()
    job = _claimed(runner)
    runner.deliver(job, {"a.txt": b"a"}, key="one")
    runner.deliver(job, {"b.txt": b"b"}, key="two")
    runner.finish(job)
    pantry.sync_now(source)
    job = _claimed(runner)
    runner.deliver(job, {"b.txt": b"b"}, key="two")
    runner.finish(job, complete=complete)
    assert set(pantry.recipes(source)) == left


def test_unfinished_delivery_changes_nothing(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure old files stay while a content is missing or when the job fails.
    """
    source = _synced(pantry, runner)
    pantry.sync_now(source)
    job = _claimed(runner)
    runner.list_files(job, {"soup.txt": b"wine"}, revision="r2")
    assert runner.finish(job).status_code == 422
    assert pantry.recipes(source) == SOUP
    problem = {"code": "unavailable", "message": "no network"}
    ended = runner.finish(job, outcome="failed", problems=[problem])
    assert ended.status_code == 204
    assert pantry.recipes(source) == SOUP
    assert pantry.outcome(source) == ("failed", ["unavailable"])
    with pantry.sessions() as session:
        assert len(session.scalars(select(Collection)).all()) == 1


def test_problems_of_runner_and_application(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure managers see what the runner and what the application found.
    """
    source = pantry.add_source()
    job = _claimed(runner)
    runner.deliver(job, {"blank.txt": b""})
    problem = {"code": "link_skipped", "message": "a link", "subject": "x"}
    runner.finish(job, problems=[problem])
    assert pantry.outcome(source) == (
        "succeeded",
        ["link_skipped", "empty_recipe"],
    )


def test_application_error_keeps_the_old_files(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a crash of the application while it takes over files undoes all.
    """
    source = _synced(pantry, runner)
    pantry.sync_now(source)
    job = _claimed(runner)
    runner.deliver(job, {"tea.txt": b"leaves"}, revision="r2")
    pantry.spoiled = RuntimeError("bug")
    with pytest.raises(RuntimeError):
        runner.finish(job)
    assert pantry.recipes(source) == SOUP
    pantry.spoiled = None
    assert runner.finish(job).status_code == 204
    assert pantry.recipes(source) == {"tea.txt": b"leaves"}


def test_result_can_be_repeated(pantry: Pantry, runner: FakeRunner) -> None:
    """
    Ensure a runner may send its result again after a lost answer.
    """
    source = pantry.add_source()
    job = _claimed(runner)
    runner.deliver(job, SOUP)
    assert runner.finish(job).status_code == 204
    assert runner.finish(job).status_code == 204
    assert pantry.recipes(source) == SOUP


def test_job_of_a_silent_runner_moves_on(
    pantry: Pantry, runner: FakeRunner, clock: FakeClock
) -> None:
    """
    Ensure another runner takes over, and the first can't deliver any more.
    """
    source = pantry.add_source(interval=timedelta(days=1))
    _, second = pantry.add_runner()
    job = _claimed(runner)
    runner.list_files(job, SOUP)
    clock.advance(queue.LEASE - timedelta(seconds=1))
    lease = f"/jobs/{job['id']}/lease?attempt=1"
    assert runner.put(lease).status_code == 204
    clock.advance(queue.LEASE - timedelta(seconds=1))
    assert second.claim() is None

    clock.advance(timedelta(seconds=1))
    taken = _claimed(second)
    assert (taken["id"], taken["attempt"]) == (job["id"], 2)
    assert runner.put(lease).status_code == 409
    assert runner.send(job, "soup.txt", b"water").status_code == 409
    second.deliver(taken, {"tea.txt": b"leaves"})
    second.finish(taken)
    assert pantry.recipes(source) == {"tea.txt": b"leaves"}


def test_restarted_runner_starts_over(
    pantry: Pantry, runner: FakeRunner, clock: FakeClock
) -> None:
    """
    Ensure nothing of a broken-off attempt gets into the next one.
    """
    source = pantry.add_source(interval=timedelta(days=1))
    before = _claimed(runner)
    runner.deliver(before, {"old.txt": b"old"}, key="old")
    clock.advance(queue.LEASE)
    after = _claimed(runner)
    assert runner.list_files(before, SOUP).status_code == 409
    runner.deliver(after, SOUP)
    runner.finish(after)
    assert pantry.recipes(source) == SOUP


def test_job_that_loses_every_runner_fails(
    pantry: Pantry, runner: FakeRunner, clock: FakeClock
) -> None:
    """
    Ensure a job is given up after three runners vanished with it.
    """
    source = pantry.add_source(interval=timedelta(days=1))
    for _ in range(3):
        _claimed(runner)
        clock.advance(queue.LEASE)
    assert runner.claim() is None
    assert pantry.outcome(source) == ("failed", ["runner_lost"])


def test_sources_are_read_regularly(
    pantry: Pantry, runner: FakeRunner, clock: FakeClock
) -> None:
    """
    Ensure a source gets a new job when its interval is over, not earlier.
    """
    _synced(pantry, runner)
    clock.advance(timedelta(minutes=5, seconds=-2))
    assert runner.claim() is None
    clock.advance(timedelta(seconds=1))
    assert runner.claim() is not None


def test_old_jobs_are_forgotten(pantry: Pantry, runner: FakeRunner) -> None:
    """
    Ensure the list of finished jobs doesn't grow forever.
    """
    source = pantry.add_source()
    for _ in range(queue.KEEP_JOBS + 3):
        pantry.sync_now(source)
        pantry.clock.advance(timedelta(seconds=1))
        runner.finish(_claimed(runner))
    with pantry.sessions() as session:
        count = session.scalar(select(func.count()).select_from(Job))
    assert count == queue.KEEP_JOBS


def test_waiting_requests_become_one_job(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure impatient clicks on "sync now" lead to a single job.
    """
    source = pantry.add_source()
    pantry.sync_now(source)
    pantry.sync_now(source)
    runner.finish(_claimed(runner))
    assert runner.claim() is None


def test_source_is_read_by_one_runner_at_a_time(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a new job waits until the running one of the source has ended.
    """
    source = pantry.add_source()
    first = _claimed(runner)
    pantry.sync_now(source)
    assert runner.claim() is None
    runner.finish(first)
    assert runner.claim() is not None


def test_two_runners_never_get_the_same_job(pantry: Pantry) -> None:
    """
    Ensure each of many jobs goes to one runner when several ask at once.
    """
    for _ in range(6):
        pantry.add_source()
    runners = [pantry.add_runner()[1] for _ in range(3)]

    def drain(runner: FakeRunner) -> list[str]:
        jobs = []
        while (job := runner.claim()) is not None:
            jobs.append(job["id"])
        return jobs

    with ThreadPoolExecutor(3) as pool:
        ids = [id_ for ids in pool.map(drain, runners) for id_ in ids]
    assert len(set(ids)) == len(ids) == 6


def test_spaces_take_turns(pantry: Pantry) -> None:
    """
    Ensure a space with many jobs does not keep the others waiting.
    """
    pantry.add_space("bar")
    for space, count in (("kitchen", 4), ("bar", 2)):
        for _ in range(count):
            pantry.add_source(space)
            pantry.clock.advance(timedelta(milliseconds=1))
    [(_, first), (_, second)] = [pantry.add_runner(None) for _ in range(2)]
    order = []
    for _ in range(3):
        # Two runners at the same time, which end their jobs one by one.
        jobs = [_claimed(first), _claimed(second)]
        order.append([job["space"] for job in jobs])
        for runner, job in zip((first, second), jobs, strict=True):
            pantry.clock.advance(timedelta(milliseconds=1))
            runner.finish(job)
    assert order == [["kitchen", "bar"]] * 2 + [["kitchen", "kitchen"]]


def test_slow_space_waits_for_the_others(pantry: Pantry) -> None:
    """
    Ensure one runner does the job of another space before the next slow one.
    """
    pantry.add_source()
    pantry.add_source()
    _, runner = pantry.add_runner(None)
    slow = _claimed(runner)
    pantry.clock.advance(timedelta(minutes=1))
    pantry.add_space("bar")
    pantry.add_source("bar")
    runner.finish(slow)
    assert [_claimed(runner)["space"] for _ in range(2)] == ["bar", "kitchen"]


def test_people_take_turns(pantry: Pantry) -> None:
    """
    Ensure nobody gets more turns by having more spaces or new sources.
    """
    for slug, user in (("bar", ANN), ("garden", BEN), ("cellar", ROOT)):
        pantry.add_space(slug, user)
    pantry.add_space("attic", ROOT)
    _, runner = pantry.add_runner(None)
    others = {"garden": BEN, "cellar": ROOT, "attic": ROOT}
    for slug, user in others.items():
        for _ in range(2):
            pantry.add_source(slug, user=user)
    served = []
    for _ in range(12):
        # Ann replaces her sources all the time, so all her jobs are new.
        mine = [pantry.add_source(slug) for slug in ("kitchen", "bar")]
        pantry.clock.advance(timedelta(minutes=1))
        job = _claimed(runner)
        served.append(job["space"])
        if job["space"] in others:
            runner.finish(job)
        with pantry.sessions.begin() as session:
            sources = pantry.services(session)[0]
            for slug, source in zip(("kitchen", "bar"), mine, strict=True):
                sources.remove(ANN, slug, source.id)
    anns = [slug for slug in served if slug not in others]
    # An admin creates spaces for others: each of them has its own turn.
    assert len(anns) == 3
    assert set(anns) == {"kitchen", "bar"}
    assert all(set(served[at : at + 4]) > set(others) for at in (0, 4, 8))


def test_changing_a_space_holds_up_no_runner(pantry: Pantry) -> None:
    """
    Ensure a runner gets its job while somebody changes the space.
    """
    if pantry.sessions.kw["bind"].dialect.name == "sqlite":
        pytest.skip("SQLite has only one lock for everything")
    pantry.add_source()
    _, runner = pantry.add_runner(None)
    with ThreadPoolExecutor(1) as pool:
        with pantry.sessions.begin() as session:
            SpaceService(session, PANTRY, pantry.clock).managed(ANN, "kitchen")
            claimed = pool.submit(_claimed, runner)
            assert claimed.result(timeout=5)["space"] == "kitchen"


def test_many_waiting_runners_look_less_often(
    pantry: Pantry, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Ensure the server stays quick however many requests wait for a job.
    """
    looks = []
    claim = queue.claim

    def counted(*given: Any) -> Any:
        looks.append(1)
        return claim(*given)

    monkeypatch.setattr(queue, "claim", counted)
    monkeypatch.setattr(web, "_LOOKS_PER_SECOND", 0.1)
    assert runner.claim(wait_seconds=2) is None
    assert len(looks) == 2


def test_runner_of_another_space_gets_nothing(pantry: Pantry) -> None:
    """
    Ensure a runner works only for its own space.
    """
    pantry.add_space("bar")
    _, stranger = pantry.add_runner("bar")
    pantry.add_source()
    assert stranger.claim() is None


def test_space_can_refuse_shared_runners(pantry: Pantry) -> None:
    """
    Ensure shared runners get jobs only of spaces that accept them.
    """
    _, shared = pantry.add_runner(None)
    pantry.add_source()
    pantry.refuse_shared_runners("kitchen")
    assert shared.claim() is None
    pantry.add_space("bar")
    pantry.add_source("bar")
    assert _claimed(shared)["space"] == "bar"


def test_chosen_runner_is_the_only_one(pantry: Pantry) -> None:
    """
    Ensure a source that names a runner is read by no other.
    """
    chosen, chosen_client = pantry.add_runner()
    _, other = pantry.add_runner()
    pantry.add_source(runner_id=chosen.id)
    assert other.claim() is None
    assert chosen_client.claim() is not None


@pytest.mark.parametrize(
    ("adapter", "settings", "host"),
    [
        ("git", {"url": "https://Git.example.org/a.git"}, "git.example.org"),
        (
            "git",
            {"url": "ssh://git@git.example.org:2222/a.git"},
            "git.example.org:2222",
        ),
        (
            "gitlab",
            {"url": "https://git.example.org", "groups": ["cooks"]},
            "git.example.org",
        ),
    ],
    ids=["https", "ssh with port", "gitlab"],
)
def test_job_goes_to_a_runner_that_serves_the_host(
    pantry: Pantry, adapter: str, settings: dict[str, Any], host: str
) -> None:
    """
    Ensure of two shared runners only the one for the right host gets the job.
    """
    _, wrong = pantry.add_runner(None)
    _, right = pantry.add_runner(None)
    pantry.add_source(adapter=adapter, settings=settings)
    for hosts in ({}, {"other.example.org": ["*"]}, {host: ["bar"]}):
        wrong.register("git", "gitlab", hosts=hosts)
        assert wrong.claim() is None
    # An older runner whose configuration has no hosts.
    for able in ({}, {"hosts": None}):
        old = wrong.put("/runner", json={"adapters": ["git", "gitlab"]} | able)
        assert old.status_code == 200
        assert wrong.claim() is None
    right.register("git", "gitlab", hosts={host: ["kitchen"]})
    assert right.claim() is not None


def test_folder_must_be_open_to_the_space(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a runner gets a folder source only if it offers that folder.
    """
    pantry.add_source(adapter="folder", settings=FOLDER)
    for folders in ({}, {"shelf": ["bar"]}, {"cellar": ["kitchen"]}):
        runner.register("folder", folders=folders)
        assert runner.claim() is None
    runner.register("folder", folders={"shelf": ["kitchen"]})
    assert runner.claim() is not None


def test_token_of_the_runner_must_be_open_to_the_space(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a source with a runner's token needs a runner that offers it.
    """
    pantry.add_source(credential=RunnerCredential("deploy"))
    runner.register("git", credentials={"deploy": ["bar"]})
    assert runner.claim() is None
    runner.register("git", credentials={"deploy": ["kitchen"]})
    job = _claimed(runner)
    assert job["credential"] == {"kind": "runner", "name": "deploy"}


def test_stored_token(pantry: Pantry, runner: FakeRunner) -> None:
    """
    Ensure the runner gets the token, while the database has no trace of it.
    """
    source = pantry.add_source(credential=StoredCredential("s3cret"))
    assert "s3cret" not in source.credential
    job = _claimed(runner)
    assert job["credential"] == {"kind": "inline", "token": "s3cret"}


def test_deleted_space_hands_nothing_on(pantry: Pantry) -> None:
    """
    Ensure nobody gets at a runner's folder by reusing a space's short name.

    Not even an admin, who may take the names that a shared runner lists.
    """
    _, shared = pantry.add_runner(None)
    shared.register("folder", folders={"shelf": ["kitchen"]})
    with pantry.sessions.begin() as session:
        SpaceService(session, PANTRY).delete(ANN, "kitchen")
    with pantry.sessions() as session, pytest.raises(ConflictError):
        SpaceService(session, PANTRY).create(ROOT, slug="kitchen", name="K")


def test_new_interval_counts_from_now(
    pantry: Pantry, runner: FakeRunner, clock: FakeClock
) -> None:
    """
    Ensure a shorter interval doesn't wait for the date of the old one.
    """
    source = pantry.add_source(interval=timedelta(days=30))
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
    runner.finish(_claimed(runner))
    clock.advance(timedelta(minutes=5))
    assert runner.claim() is not None


def test_limits_count_for_the_whole_job(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a runner can't get around the limits with many collections.
    """
    pantry.add_source()
    job = _claimed(runner)
    big = {f"{n}.txt": b"x" * 100 for n in range(2)}
    assert runner.list_files(job, big, key="a").status_code == 200
    assert runner.list_files(job, big, key="a").status_code == 200
    assert runner.list_files(job, big, key="b").status_code == 413
    many = {f"{n}.txt": b"" for n in range(4)}
    assert runner.list_files(job, many, key="b").status_code == 413
    assert runner.list_files(job, {}, key="b").status_code == 200
    assert runner.list_files(job, {}, key="c").status_code == 200
    assert runner.list_files(job, {}, key="d").status_code == 413


def test_limits_count_for_what_stays(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a runner can't add more and more collections in many jobs.
    """
    source = pantry.add_source()
    job = _claimed(runner)
    for key in "abc":
        runner.deliver(job, {f"{key}.txt": b""}, key=key)
    runner.finish(job)
    pantry.sync_now(source)
    job = _claimed(runner)
    runner.deliver(job, {"d.txt": b""}, key="d")
    assert runner.finish(job, complete=False).status_code == 413
    assert set(pantry.recipes(source)) == {"a.txt", "b.txt", "c.txt"}
    assert runner.finish(job, outcome="failed").status_code == 204


def test_limits_count_for_the_whole_space(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure many sources can't fill the disk, and full ones can still change.
    """

    def full(content: bytes) -> dict[str, bytes]:
        return {f"{number}.txt": content * 100 for number in range(3)}

    for _ in range(3):
        pantry.add_source()
    for content in (b"a", b"b"):
        pantry.clock.advance(timedelta(minutes=5))
        jobs = [_claimed(runner) for _ in range(3)]
        for job in jobs:
            runner.deliver(job, full(content), revision=content.hex())
        for job in jobs:
            assert runner.finish(job).status_code == 204

    pantry.add_source()
    refused = runner.list_files(_claimed(runner), {"soup.txt": b"x"})
    assert refused.status_code == 413
    assert "all sources of the space" in refused.json()["message"]
    pantry.add_space("bar")
    pantry.add_source("bar")
    _, neighbour = pantry.add_runner("bar")
    assert neighbour.deliver(_claimed(neighbour), {"soup.txt": b"x"})


def test_huge_capabilities_are_refused(runner: FakeRunner) -> None:
    """
    Ensure a runner can't make each of its requests expensive.
    """
    folders = {f"folder-{n}": ["kitchen"] for n in range(5000)}
    assert runner.register("folder", folders=folders).status_code == 413


@pytest.mark.parametrize("url", ["javascript:alert(1)", "https://a b", "//x"])
def test_only_web_addresses_as_links(
    pantry: Pantry, runner: FakeRunner, url: str
) -> None:
    """
    Ensure a runner can't deliver a link that runs a script.
    """
    pantry.add_source()
    job = _claimed(runner)
    file = {"path": "a.txt", "version": "1", "size": 0, "url": url}
    answer = runner.put(
        f"/jobs/{job['id']}/collections/repo?attempt=1",
        json={"name": "r", "revision": "1", "files": [file]},
    )
    assert answer.status_code == 422


def test_job_renewed_at_the_last_moment_is_kept(
    pantry: Pantry, runner: FakeRunner, clock: FakeClock
) -> None:
    """
    Ensure a runner that renews its job just in time doesn't lose it.
    """
    pantry.add_source(interval=timedelta(days=1))
    job = _claimed(runner)
    _, other = pantry.add_runner()
    clock.advance(queue.LEASE)
    with (
        ThreadPoolExecutor(1) as pool,
        pantry.sessions.begin() as session,
    ):
        row = authenticate(session, runner.token, clock)
        Delivery(session, row, Limits(), clock).renew(uuid.UUID(job["id"]), 1)
        session.flush()
        waiting = pool.submit(other.claim)
        wait([waiting], timeout=0.5)
        session.commit()
        assert waiting.result(timeout=10) is None


def test_source_becomes_due_while_files_are_listed(
    pantry: Pantry, runner: FakeRunner, clock: FakeClock
) -> None:
    """
    Ensure the queue and a delivery of the same source don't block forever.
    """
    pantry.add_source(interval=timedelta(minutes=1))
    job = _claimed(runner)
    clock.advance(timedelta(minutes=1))
    _, other = pantry.add_runner()
    with (
        ThreadPoolExecutor(1) as pool,
        pantry.sessions.begin() as session,
    ):
        row = authenticate(session, runner.token, clock)
        delivery = Delivery(session, row, Limits(), clock)
        delivery.renew(uuid.UUID(job["id"]), 1)
        waiting = pool.submit(other.claim)
        wait([waiting], timeout=0.5)
        delivery.list_files(
            uuid.UUID(job["id"]),
            1,
            key="repo",
            name="r",
            revision="1",
            files=[],
        )
        session.commit()
        assert waiting.result(timeout=10) is None


def test_source_is_removed_while_files_are_listed(
    pantry: Pantry, runner: FakeRunner, clock: FakeClock
) -> None:
    """
    Ensure removing a source works while a runner delivers to it.
    """
    source = pantry.add_source()
    job = _claimed(runner)

    def remove() -> None:
        with pantry.sessions.begin() as session:
            pantry.services(session)[0].remove(ANN, "kitchen", source.id)

    with (
        ThreadPoolExecutor(1) as pool,
        pantry.sessions.begin() as session,
    ):
        row = authenticate(session, runner.token, clock)
        delivery = Delivery(session, row, Limits(), clock)
        delivery.renew(uuid.UUID(job["id"]), 1)
        session.flush()
        removing = pool.submit(remove)
        wait([removing], timeout=0.5)
        delivery.list_files(
            uuid.UUID(job["id"]),
            1,
            key="repo",
            name="r",
            revision="1",
            files=[],
        )
        session.commit()
        removing.result(timeout=10)
    assert runner.finish(job).status_code == 409


def test_shared_content_is_dropped_and_delivered_at_once(
    pantry: Pantry, runner: FakeRunner, clock: FakeClock
) -> None:
    """
    Ensure two sources can lose and gain the same content at the same time.
    """
    old = _synced(pantry, runner)
    new = pantry.add_source()
    _, other = pantry.add_runner()
    gaining = _claimed(other)
    other.list_files(gaining, SOUP)
    pantry.sync_now(old)
    losing = _claimed(runner)
    with (
        ThreadPoolExecutor(1) as pool,
        pantry.sessions.begin() as session,
    ):
        row = authenticate(session, other.token, clock)
        for path, content in SOUP.items():
            Delivery(session, row, Limits(), clock).store(
                uuid.UUID(gaining["id"]),
                1,
                key="repo",
                path=path,
                content=content,
            )
        ended = pool.submit(runner.finish, losing)
        wait([ended], timeout=0.5)
        session.commit()
        assert ended.result(timeout=10).status_code == 204
    assert other.finish(gaining).status_code == 204
    assert pantry.recipes(old) == {}
    assert pantry.recipes(new) == SOUP


def test_unreadable_token_blocks_no_other_job(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a source whose token can't be decrypted fails on its own.
    """
    foreign = Cipher(Cipher.new_key()).encrypt("s3cret")
    broken = pantry.add_source(credential=StoredCredential("x"))
    with pantry.sessions.begin() as session:
        session.get_one(Source, broken.id).credential = foreign
    pantry.clock.advance(timedelta(seconds=1))
    pantry.add_source()
    assert runner.claim() is None
    assert pantry.outcome(broken) == ("failed", ["credential_unreadable"])
    assert runner.claim() is not None


@pytest.mark.parametrize(
    ("files", "status"),
    [
        ({"../up.txt": b""}, 422),
        ({"/etc/passwd": b""}, 422),
        ({"a//b.txt": b""}, 422),
        ({"a\\b.txt": b""}, 422),
        ({"a\0.txt": b""}, 422),
        ({"ü.txt": b""}, 422),
        ({"Soup.txt": b"", "soup.txt": b""}, 422),
        ({"big.txt": b"x" * 101}, 413),
        ({f"{n}.txt": b"" for n in range(6)}, 413),
        ({f"{n}.txt": b"x" * 100 for n in range(4)}, 413),
    ],
)
def test_bad_listings_are_refused(
    pantry: Pantry, runner: FakeRunner, files: dict[str, bytes], status: int
) -> None:
    """
    Ensure unsafe, ambiguous and too large listings are not taken.
    """
    pantry.add_source()
    job = _claimed(runner)
    assert runner.list_files(job, files).status_code == status
    with pantry.sessions() as session:
        assert session.scalars(select(Collection)).all() == []


@pytest.mark.parametrize(
    ("path", "content", "status"),
    [
        ("soup.txt", b"wate", 422),
        ("other.txt", b"water", 422),
        ("a%00", b"water", 422),
        ("soup.txt", b"x" * 101, 413),
    ],
)
def test_content_must_match_the_listing(
    pantry: Pantry,
    runner: FakeRunner,
    path: str,
    content: bytes,
    status: int,
) -> None:
    """
    Ensure a runner can't send other files than it listed.
    """
    pantry.add_source()
    job = _claimed(runner)
    runner.list_files(job, SOUP)
    assert runner.send(job, path, content).status_code == status
    with pantry.sessions() as session:
        assert session.scalars(select(Blob)).all() == []


def test_known_files_of_others_are_not_given_away(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure listing the version of another space's file doesn't reveal it.
    """
    _synced(pantry, runner)
    pantry.add_space("bar")
    pantry.add_source("bar")
    _, spy = pantry.add_runner("bar")
    answer = spy.list_files(_claimed(spy), SOUP)
    assert sorted(answer.json()["wanted"]) == sorted(SOUP)


def test_job_of_another_runner_is_out_of_reach(
    pantry: Pantry, runner: FakeRunner
) -> None:
    """
    Ensure a runner can't deliver to a job that another one has.
    """
    pantry.add_source()
    job = _claimed(runner)
    _, other = pantry.add_runner()
    assert other.list_files(job, SOUP).status_code == 409
    assert other.finish(job).status_code == 409


def test_deleted_runner_is_locked_out(pantry: Pantry) -> None:
    """
    Ensure a token stops working when its runner is deleted.
    """
    row, client = pantry.add_runner()
    with pantry.sessions.begin() as session:
        pantry.services(session)[1].delete(ANN, "kitchen", row.id)
    answer = client.register("git")
    assert answer.status_code == 401
    assert answer.headers["WWW-Authenticate"] == "Bearer"


def test_other_interface_version_is_refused(runner: FakeRunner) -> None:
    """
    Ensure a runner that speaks another version is told so.
    """
    runner.headers["Accept"] = "application/vnd.purveyor.runner+json; v=2.0"
    answer = runner.register("git")
    assert answer.status_code == 406
    assert answer.json()["code"] == "unsupported_version"


@pytest.mark.parametrize("removed", ["source", "space", "unfinished job"])
def test_contents_go_with_what_needed_them(
    pantry: Pantry, runner: FakeRunner, removed: str
) -> None:
    """
    Ensure contents are deleted at once, except those that are still in use.
    """
    _, bar_runner = pantry.add_runner(None)
    pantry.add_space("bar")
    staying = pantry.add_source("bar")
    job = _claimed(bar_runner)
    bar_runner.deliver(job, {"soup.txt": b"water"})
    bar_runner.finish(job)
    source = pantry.add_source()
    job = _claimed(runner)
    runner.deliver(job, SOUP)
    if removed != "unfinished job":
        runner.finish(job)
    with pantry.sessions.begin() as session:
        if removed == "space":
            SpaceService(session, PANTRY).delete(ANN, "kitchen")
        elif removed == "source":
            pantry.services(session)[0].remove(ANN, "kitchen", source.id)
        else:
            queue.cancel(session, source.id, pantry.clock())
    with pantry.sessions() as session:
        assert session.scalars(select(Blob.content)).all() == [b"water"]
    assert pantry.recipes(staying) == {"soup.txt": b"water"}
