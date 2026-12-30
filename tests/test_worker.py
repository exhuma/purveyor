"""
The runner program reads real sources and delivers them to a real server.
"""

import logging
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from sqlalchemy import Engine, select

from purveyor.builtin import BUILT_IN_ID, BuiltInRunner
from purveyor.runners.models import Runner
from purveyor.sources.models import Source
from purveyor.sources.service import RunnerCredential, StoredCredential
from purveyor.sync.content import files, last_job
from purveyor.worker import program
from purveyor.worker.config import SERVER_ENV, TOKEN_ENV, ConfigError, load
from purveyor.worker.job import Lease, reader_for
from purveyor.worker.reading import SourceError
from purveyor.worker.server import JobLink, Order, Server
from tests.conftest import FakeClock
from tests.git_host import TOKEN, GitHost
from tests.pantry import ANN, ROOT, Pantry

SOUP = {"soup.txt": b"water", "sweet/cake.txt": b"flour"}
FOLDER: dict[str, Any] = {"adapter": "folder", "settings": {"folder": "shelf"}}


@pytest.fixture
def pantry(engine: Engine, clock: FakeClock) -> Pantry:
    """
    Provide the made-up application with the space "kitchen".
    """
    return Pantry(engine, clock)


@pytest.fixture
def host(tmp_path: Path) -> Iterator[GitHost]:
    """
    Provide a server with git repositories.
    """
    host = GitHost(tmp_path)
    yield host
    host.close()


@pytest.fixture
def shelf(tmp_path: Path) -> Path:
    """
    Provide a folder with the soup and the cake.
    """
    shelf = tmp_path / "shelf"
    for path, content in SOUP.items():
        file = shelf / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
    return shelf


@contextmanager
def _served(pantry: Pantry) -> Iterator[str]:
    """
    Serve the application on a port of this machine.
    """
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(pantry.app, log_config=None, lifespan="off")
        )
        thread = threading.Thread(target=server.run, args=([listener],))
        thread.start()
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join()


class _Kitchen:
    """
    A shared runner with its configuration, working step by step.
    """

    def __init__(
        self, pantry: Pantry, url: str, folder: Path, config: str
    ) -> None:
        self.pantry = pantry
        with pantry.sessions.begin() as session:
            _, token = pantry.services(session)[1].create_shared(
                ROOT, name="shared"
            )
        file = folder / "runner.toml"
        file.write_text(f'server = "{url}"\n{config}')
        environment = {
            "PURVEYOR_RUNNER_TOKEN": token,
            "GITLAB_TOKEN": TOKEN,
        }
        loaded = load(file, environment)
        tools = program.make_tools(loaded, environment, folder)
        self.server = Server(url, lambda: token, tools.certificates)
        self.runner = program.Runner(self.server, tools)
        self.runner.register()

    def shorten_jobs(self, *, seconds: float) -> None:
        """
        Allow less time than an operator can configure.
        """
        tools = self.runner._tools
        short = tools.config.model_copy(update={"job_minutes": seconds / 60})
        self.runner._tools = replace(tools, config=short)

    def sync(self, source: Source) -> tuple[str, list[str]]:
        """
        Sync *source* now. Return the state and the codes of the problems.
        """
        self.pantry.clock.now = self.pantry.clock.now.replace(
            microsecond=self.pantry.clock.now.microsecond + 1
        )
        self.pantry.sync_now(source)
        self.runner.work()
        return self.pantry.outcome(source)


type _Start = Any


@pytest.fixture
def start(pantry: Pantry, tmp_path: Path) -> Iterator[_Start]:
    """
    Provide a function that starts a runner with a configuration.
    """
    with _served(pantry) as url:
        kitchens = []

        def start(config: str) -> _Kitchen:
            kitchens.append(_Kitchen(pantry, url, tmp_path, config))
            return kitchens[-1]

        yield start
        for kitchen in kitchens:
            kitchen.server.close()


def _trusting(host: GitHost, spaces: str = '["*"]') -> str:
    return f"""
        ca_file = "{host.certificate}"
        [hosts."{host.name}"]
        spaces = ["*"]
        [credentials.reader]
        token_env = "GITLAB_TOKEN"
        hosts = ["{host.name}"]
        spaces = {spaces}
    """


def _urls(pantry: Pantry, source: Source) -> set[str]:
    with pantry.sessions() as session:
        return {file.url for file in files(session, source.id)}


def test_git_repository(pantry: Pantry, host: GitHost, start: _Start) -> None:
    """
    Ensure a private repository is read, and again only after a commit.
    """
    host.login = ("oauth2", TOKEN)
    host.commit(
        "team/recipes",
        SOUP | {"notes.md": b"no recipe", "sweet/big.txt": b"x" * 101},
        links={"link.txt": "/etc/passwd"},
    )
    kitchen = start(_trusting(host))
    # Without ".git", as people copy it from the browser.
    source = pantry.add_source(
        settings={"url": f"{host.url}/team/recipes"},
        credential=RunnerCredential("reader"),
    )
    skipped = ["link_skipped", "file_too_large"]
    assert kitchen.sync(source) == ("succeeded", skipped)
    assert pantry.recipes(source) == SOUP
    fetches = host.fetches()
    assert fetches > 0

    assert kitchen.sync(source) == ("succeeded", skipped)
    assert host.fetches() == fetches
    host.commit("team/recipes", {"soup.txt": b"broth", "sweet/cake.txt": None})
    kitchen.sync(source)
    assert pantry.recipes(source) == {"soup.txt": b"broth"}


def test_git_ref_and_path(pantry: Pantry, host: GitHost, start: _Start) -> None:
    """
    Ensure a branch, a tag and a folder narrow down what is read.
    """
    host.commit("recipes", SOUP)
    host.tag("recipes", "v1")
    host.commit("recipes", {"sweet/cake.txt": b"sugar"})
    host.commit("recipes", {"sweet/cake.txt": b"honey"}, branch="next")
    kitchen = start(_trusting(host))
    url = f"{host.url}/recipes.git"

    def read(**settings: str) -> tuple[Any, dict[str, bytes]]:
        source = pantry.add_source(settings={"url": url} | settings)
        outcome = kitchen.sync(source)
        return outcome, pantry.recipes(source)

    good: tuple[str, list[str]] = ("succeeded", [])
    assert read(ref="v1") == (good, SOUP)
    assert read(path="sweet") == (good, {"sweet/cake.txt": b"sugar"})
    assert read(ref="next", path="sweet")[1] == {"sweet/cake.txt": b"honey"}
    assert read(path="salty") == (("succeeded", ["path_missing"]), {})
    # It could lead to a server that this space may not read.
    host.moved = {"former": "recipes"}
    assert read(url=f"{host.url}/former.git")[0] == (
        "failed",
        ["repository_unavailable"],
    )
    assert read(ref="v2") == (("failed", ["ref_missing"]), {})


def test_servers_have_to_be_listed(
    pantry: Pantry,
    host: GitHost,
    start: _Start,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Ensure nobody makes a runner read from a server that no operator named.
    """
    monkeypatch.setattr("purveyor.worker.server._WAIT_SECONDS", 0)
    host.commit("recipes", SOUP)
    kitchen = start(f'ca_file = "{host.certificate}"')
    source = pantry.add_source(settings={"url": f"{host.url}/recipes.git"})
    assert kitchen.server.claim() is None, "the server keeps the job back"
    with pantry.sessions() as session:
        job = last_job(session, source.id)
        assert job is not None and job.state == "queued"
    assert host.fetches() == 0


def test_git_trouble_leaves_the_files(
    pantry: Pantry, host: GitHost, start: _Start
) -> None:
    """
    Ensure a revoked token is reported and nothing is lost.
    """
    host.login = ("oauth2", "stored")
    host.commit("recipes", SOUP)
    kitchen = start(_trusting(host))
    source = pantry.add_source(
        settings={"url": f"{host.url}/recipes.git"},
        credential=StoredCredential("stored"),
    )
    assert kitchen.sync(source) == ("succeeded", [])
    host.login = ("oauth2", "changed")
    assert kitchen.sync(source) == ("failed", ["access_denied"])
    assert pantry.recipes(source) == SOUP


def test_git_over_ssh(
    pantry: Pantry,
    host: GitHost,
    start: _Start,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Ensure ssh uses the key of the credential and nothing else.
    """
    host.commit("recipes", SOUP)
    key = tmp_path / "key"
    key.write_text("the key")
    key.chmod(0o644)  # like a mounted secret; ssh itself would refuse it
    log = tmp_path / "ssh.log"
    fake = tmp_path / "bin" / "ssh"
    fake.parent.mkdir()
    fake.write_text(
        f"""#!{sys.executable}
import os, stat, sys
key = sys.argv[sys.argv.index("-i") + 1]
with open({str(log)!r}, "w") as log:
    print(open(key).read(), oct(stat.S_IMODE(os.stat(key).st_mode)), file=log)
    print(*sys.argv, file=log)
os.execvp("git", ["git", "upload-pack", {str(host.repositories)!r} +
          "/recipes.git"])
"""
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    kitchen = start(f"""
        known_hosts_file = "/etc/known"
        [hosts."git.example.org"]
        spaces = ["*"]
        [credentials.deploy]
        key_file = "{key}"
        hosts = ["git.example.org"]
        spaces = ["kitchen"]
    """)
    settings = {"url": "ssh://git@git.example.org/recipes.git"}
    source = pantry.add_source(
        settings=settings, credential=RunnerCredential("deploy")
    )
    assert kitchen.sync(source) == ("succeeded", [])
    assert pantry.recipes(source) == SOUP
    said = log.read_text()
    assert said.startswith("the key 0o600")
    assert "StrictHostKeyChecking=yes" in said
    assert "UserKnownHostsFile" in said

    without = pantry.add_source(settings=settings)
    assert kitchen.sync(without) == ("failed", ["credential_refused"])


def test_gitlab_group(pantry: Pantry, host: GitHost, start: _Start) -> None:
    """
    Ensure the projects of a group come and go, whatever happens to others.
    """
    host.login = ("oauth2", TOKEN)
    for name in ("team/one", "team/sub/two"):
        host.commit(name, {f"{name.rpartition('/')[2]}.txt": b"x"})
        host.add_project(name)
    host.add_project("team/empty", default_branch=None)
    host.add_project("team/old", archived=True)
    kitchen = start(_trusting(host))
    settings: dict[str, Any] = {"url": host.url, "groups": ["team"]}
    source = pantry.add_source(
        adapter="gitlab",
        settings=settings,
        credential=RunnerCredential("reader"),
    )
    assert kitchen.sync(source) == ("succeeded", [])
    assert set(pantry.recipes(source)) == {"one.txt", "two.txt"}
    assert any(
        url.startswith(f"{host.url}/team/sub/two/-/blob/")
        for url in _urls(pantry, source)
    )

    # A project without its repository is a fault: its files stay.
    broken = host.repositories / "team/one.git"
    broken.rename(broken.with_name("gone"))
    assert kitchen.sync(source) == ("succeeded", ["access_denied"])
    assert set(pantry.recipes(source)) == {"one.txt", "two.txt"}

    # A project that GitLab does not list any more is really gone.
    del host.projects[0]
    assert kitchen.sync(source) == ("succeeded", [])
    assert set(pantry.recipes(source)) == {"two.txt"}

    # The whole group is hidden: maybe the token has lost its rights.
    host.projects.clear()
    assert kitchen.sync(source) == ("failed", ["not_found"])
    assert set(pantry.recipes(source)) == {"two.txt"}


@pytest.mark.parametrize(
    ("file", "depth", "code"),
    [
        ("soup.txt", 5, "too_many_files"),
        ("notes.md", 7, "repository_too_large"),
    ],
    ids=["wanted", "not wanted"],
)
def test_tiny_repository_with_countless_files(
    pantry: Pantry,
    host: GitHost,
    start: _Start,
    file: str,
    depth: int,
    code: str,
) -> None:
    """
    Ensure millions of paths neither fill the memory nor stop the runner.
    """
    host.commit_bomb("bomb", file, depth)
    host.commit("recipes", SOUP)
    kitchen = start(_trusting(host))
    bomb = pantry.add_source(settings={"url": f"{host.url}/bomb.git"})
    assert kitchen.sync(bomb) == ("failed", [code])
    good = pantry.add_source(settings={"url": f"{host.url}/recipes.git"})
    assert kitchen.sync(good) == ("succeeded", [])


def test_repository_that_would_fill_the_disk(
    pantry: Pantry, host: GitHost, start: _Start
) -> None:
    """
    Ensure git stops when a repository gets larger than configured.
    """
    host.commit("recipes", SOUP | {"film.mp4": os.urandom(3 * 1024 * 1024)})
    # Then the server sends everything, and not only small files.
    host.configure("recipes", "uploadpack.allowFilter", "false")
    source = pantry.add_source(settings={"url": f"{host.url}/recipes.git"})
    small = start(f"repository_megabytes = 1\n{_trusting(host)}")
    assert small.sync(source) == ("failed", ["repository_too_large"])
    large = start(f"repository_megabytes = 4\n{_trusting(host)}")
    assert large.sync(source) == ("succeeded", [])


@pytest.mark.parametrize(
    ("limit", "extra", "code"),
    [
        ("_MOST_PAGES", {"X-Next-Page": "1"}, "too_many_projects"),
        ("_ANSWER_BYTES", {}, "gitlab_unavailable"),
        # Not unpacked, however small it looks.
        ("", {"Content-Encoding": "gzip"}, "succeeded"),
    ],
    ids=["endless pages", "large answer", "compressed answer"],
)
def test_gitlab_that_wants_to_do_harm(
    pantry: Pantry,
    host: GitHost,
    start: _Start,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    extra: dict[str, str],
    code: str,
) -> None:
    """
    Ensure a server that only looks like GitLab can't keep the runner busy.
    """
    host.commit("team/one", {"one.txt": b"x"})
    # Empty projects are left out, so they never add up to too many.
    host.add_project(
        "team/one", default_branch="main" if limit != "_MOST_PAGES" else None
    )
    host.extra = extra
    if limit:
        monkeypatch.setattr(f"purveyor.worker.gitlab.{limit}", 3)
    kitchen = start(_trusting(host))
    source = pantry.add_source(
        adapter="gitlab", settings={"url": host.url, "groups": ["team"]}
    )
    state, problems = kitchen.sync(source)
    assert code in (state, *problems)


def test_job_that_takes_too_long(
    pantry: Pantry, host: GitHost, start: _Start
) -> None:
    """
    Ensure a slow server costs the others some time, but not all of it.
    """
    for name in ("team/one", "team/two"):
        host.commit(name, {"soup.txt": b"water"})
        host.add_project(name)
    kitchen = start(_trusting(host))
    kitchen.shorten_jobs(seconds=1)
    source = pantry.add_source(
        adapter="gitlab", settings={"url": host.url, "groups": ["team"]}
    )
    host.before = lambda path: time.sleep(3 if "one" in path else 0)
    began = time.monotonic()
    assert kitchen.sync(source) == ("failed", ["job_timeout"])
    assert time.monotonic() - began < 3
    host.before = lambda _path: None
    kitchen.shorten_jobs(seconds=60)
    assert kitchen.sync(source) == ("succeeded", [])


def test_gitlab_projects(pantry: Pantry, host: GitHost, start: _Start) -> None:
    """
    Ensure single projects can be named, and a new name is reported.
    """
    host.commit("team/new", {"new.txt": b"x"})
    host.commit("team/other", {"other.txt": b"x"}, branch="draft")
    host.add_project("team/new", old="team/former")
    host.add_project("team/other")
    kitchen = start(_trusting(host))
    source = pantry.add_source(
        adapter="gitlab",
        settings={
            "url": host.url,
            "projects": ["team/former", "team/other", "team/none"],
            "ref": "main",
        },
    )
    assert kitchen.sync(source) == (
        "succeeded",
        ["project_renamed", "not_found", "ref_missing"],
    )
    assert set(pantry.recipes(source)) == {"new.txt"}


def test_folder(
    pantry: Pantry, start: _Start, shelf: Path, tmp_path: Path
) -> None:
    """
    Ensure a folder is read without following links out of it.
    """
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key.txt").write_bytes(b"secret")
    (shelf / "key.txt").symlink_to(secret / "key.txt")
    (shelf / "stolen").symlink_to(secret)
    (shelf / "big.txt").write_bytes(b"x" * 101)
    os.mkfifo(shelf / "pipe.txt")
    kitchen = start(f'[folders.shelf]\npath = "{shelf}"\nspaces = ["*"]')
    source = pantry.add_source(**FOLDER)
    skipped = ["file_too_large", "link_skipped"]
    assert kitchen.sync(source) == ("succeeded", skipped)
    assert pantry.recipes(source) == SOUP

    (shelf / "soup.txt").write_bytes(b"broth")
    kitchen.sync(source)
    assert pantry.recipes(source)["soup.txt"] == b"broth"

    inside = pantry.add_source(
        adapter="folder", settings={"folder": "shelf", "path": "stolen"}
    )
    kitchen.sync(inside)
    assert pantry.recipes(inside) == {}

    # The disk is not mounted: that is no reason to delete anything.
    shelf.rename(tmp_path / "elsewhere")
    assert kitchen.sync(source) == ("failed", ["folder_unreadable"])
    assert set(pantry.recipes(source)) == set(SOUP)


def test_job_is_kept_while_reading() -> None:
    """
    Ensure a slow repository doesn't cost the runner its job.
    """
    renewed = threading.Event()

    class Link(JobLink):
        def __init__(self) -> None:
            pass

        def renew(self) -> None:
            renewed.set()

    with Lease(Link(), 4):
        assert renewed.wait(5)


def test_lost_job_is_dropped(
    pantry: Pantry,
    host: GitHost,
    start: _Start,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Ensure the runner carries on after somebody took the job away.
    """
    host.commit("recipes", SOUP)
    kitchen = start(_trusting(host))
    source = pantry.add_source(settings={"url": f"{host.url}/recipes.git"})

    def remove(_path: str) -> None:
        host.before = lambda _path: None
        with pantry.sessions.begin() as session:
            pantry.services(session)[0].remove(ANN, "kitchen", source.id)

    host.before = remove
    kitchen.runner.work()
    record = [r for r in caplog.records if r.getMessage() == "Job finished"][0]
    assert vars(record)["purveyor.job.state"] == "lost"


def _order(**changes: Any) -> Order:
    return Order.model_validate(
        {
            "id": "7d9c0000-0000-4000-8000-000000000000",
            "attempt": 1,
            "lease_seconds": 120,
            "space": "kitchen",
            "adapter": "git",
            "settings": {"url": "https://git.example.org/a.git"},
            "credential": {"kind": "none"},
            "include": [],
            "exclude": [],
            "limits": {"file_bytes": 1, "collections": 1, "files": 1},
            "known": {},
        }
        | changes
    )


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"space": "cellar"}, "host_refused"),
        (
            {"settings": {"url": "https://evil.example.org/a.git"}},
            "host_refused",
        ),
        ({"settings": {"url": "file:///etc"}}, "settings_refused"),
        (
            {
                "settings": {"url": "https://other.example.org/a.git"},
                "credential": {"kind": "runner", "name": "reader"},
            },
            "credential_refused",
        ),
        (
            {
                "space": "attic",
                "credential": {"kind": "runner", "name": "reader"},
            },
            "credential_refused",
        ),
        (
            {
                "space": "cellar",
                "adapter": "folder",
                "settings": {"folder": "shelf"},
            },
            "folder_refused",
        ),
    ],
)
def test_runner_has_its_own_rules(
    changes: dict[str, Any], code: str, tmp_path: Path
) -> None:
    """
    Ensure a server can't make the runner give away more than configured.
    """
    file = tmp_path / "runner.toml"
    file.write_text("""
        server = "https://pantry.example.org/api/runner"
        [hosts."git.example.org"]
        spaces = ["kitchen", "attic"]
        [hosts."other.example.org"]
        spaces = ["kitchen"]
        [folders.shelf]
        path = "/srv/shelf"
        spaces = ["kitchen"]
        [credentials.reader]
        token_env = "GITLAB_TOKEN"
        hosts = ["git.example.org"]
        spaces = ["kitchen"]
    """)
    tools = program.make_tools(load(file, {}), {"GITLAB_TOKEN": "x"}, tmp_path)
    reader_for(_order(), tools)
    with pytest.raises(SourceError) as error:
        reader_for(_order(**changes), tools)
    assert error.value.problem.code == code


@pytest.mark.parametrize(
    ("config", "said"),
    [
        ("", "server"),
        ('server = "http://pantry.example.org"', "https://"),
        ("server = ", "runner.toml"),
        ('server = "https://a"\nfolder = 1', "folder"),
        (
            'server = "https://a"\n[folders.a]\npath = "b"\nspaces = ["*"]',
            "absolute",
        ),
        (
            'server = "https://a"\n[credentials.a]\ntoken_env = "A"\n'
            'spaces = ["*"]',
            "hosts",
        ),
    ],
)
def test_wrong_configuration(config: str, said: str, tmp_path: Path) -> None:
    """
    Ensure a mistake in the configuration stops the runner and is named.
    """
    file = tmp_path / "runner.toml"
    file.write_text(config)
    with pytest.raises(ConfigError, match=said):
        load(file, {})


def test_logs_and_spans(
    pantry: Pantry,
    host: GitHost,
    start: _Start,
    caplog: pytest.LogCaptureFixture,
    spans: InMemorySpanExporter,
) -> None:
    """
    Ensure an operator can follow a job from the runner to the server.
    """
    caplog.set_level(logging.INFO, "purveyor")
    host.commit("recipes", SOUP)
    kitchen = start(_trusting(host))
    source = pantry.add_source(settings={"url": f"{host.url}/recipes.git"})
    kitchen.sync(source)
    record = [r for r in caplog.records if r.getMessage() == "Job finished"][0]
    about = vars(record)
    assert record.levelname == "INFO"
    assert about["purveyor.space.slug"] == "kitchen"
    assert about["purveyor.job.files_sent"] == 2
    assert "error.type" not in about
    ended = {span.name: span for span in spans.get_finished_spans()}
    job, apply = ended["purveyor.runner.job"], ended["purveyor.sync.apply"]
    assert ended["purveyor.runner.fetch"].parent == job.context
    assert apply.context.trace_id == job.context.trace_id


def _wait_for(condition: Any) -> None:
    for _ in range(300):
        if condition():
            return
        time.sleep(0.1)
    pytest.fail("this took too long")


def test_runner_ends_with_its_parent() -> None:
    """
    Ensure no runner is left over when the application is killed.
    """
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "purveyor.worker.program", "--stop-with-parent"],
        env={SERVER_ENV: "http://127.0.0.1:9", TOKEN_ENV: "run_x"},
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdin is not None
        assert process.stderr is not None
        lines = iter(process.stderr.readline, b"")
        assert any(b"Server unreachable" in line for line in lines)
        process.stdin.close()
        assert process.wait(10) == 0


def test_built_in_runner(
    pantry: Pantry, shelf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Ensure the application's own runner works, comes back and ends with it.
    """
    config = tmp_path / "runner.toml"
    config.write_text(f'[folders.shelf]\npath = "{shelf}"\nspaces = ["*"]')
    monkeypatch.setenv("DATABASE_PASSWORD", "secret")
    source = pantry.add_source(**FOLDER)
    with _served(pantry) as url:
        built_in = BuiltInRunner(
            pantry.sessions, pantry.cipher, url, config=config
        )
        with built_in:
            _wait_for(lambda: pantry.recipes(source) == SOUP)
            first = built_in._process
            assert first is not None
            environment = Path(f"/proc/{first.pid}/environ").read_bytes()
            assert b"DATABASE_PASSWORD" not in environment
            first.kill()
            _wait_for(lambda: built_in._process is not first)
            (shelf / "soup.txt").write_bytes(b"broth")
            pantry.sync_now(source)
            _wait_for(lambda: pantry.recipes(source)["soup.txt"] == b"broth")
            second = built_in._process
        assert second is not None
        assert second.poll() == 0
        # The next start finds the same runner.
        with BuiltInRunner(pantry.sessions, pantry.cipher, url):
            pass
    with pantry.sessions() as session:
        assert session.scalars(select(Runner.id)).all() == [BUILT_IN_ID]
