"""
The made-up application of the tests: teams share recipes, as text files.
"""

from collections.abc import Iterable
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from purveyor.cipher import Cipher
from purveyor.errors import NotFoundError
from purveyor.identity import Principal
from purveyor.runners.models import Runner
from purveyor.runners.service import RunnerService
from purveyor.sources.models import Source
from purveyor.sources.service import SourceService
from purveyor.spaces import SpaceService
from purveyor.sync.content import files, last_job
from purveyor.sync.delivery import Limits, Problem
from purveyor.web import RunnerApi, add_error_handler, runner_router
from tests.conftest import PANTRY, FakeClock, person
from tests.runner_client import FakeRunner

ANN = person("ann")
ROOT = person("root", admin=True)
GIT = {"url": "https://git.example.org/recipes.git"}


class Pantry:
    """
    The application with its database, seen by Ann, who has the "kitchen".
    """

    def __init__(self, engine: Engine, clock: FakeClock) -> None:
        """
        Start with the empty space "kitchen".
        """
        self.clock = clock
        self.cipher = Cipher(Cipher.new_key())
        self.sessions = sessionmaker(engine, expire_on_commit=False)
        self.spoiled: Exception | None = None
        app = self.app = FastAPI()
        add_error_handler(app)
        app.include_router(
            runner_router(
                RunnerApi(
                    sessions=self.sessions,
                    cipher=self.cipher,
                    include=("**/*.txt",),
                    on_synced=self._on_synced,
                    limits=Limits(
                        file_bytes=100, collections=3, files=5, total_bytes=300
                    ),
                    clock=clock,
                )
            )
        )
        self.http = TestClient(app)
        self.add_space("kitchen")

    def _on_synced(self, session: Session, source: Source) -> Iterable[Problem]:
        if self.spoiled is not None:
            raise self.spoiled
        for file in files(session, source.id):
            if not file.size:
                yield Problem(
                    code="empty_recipe", subject=file.path, message="no text"
                )

    def add_space(self, slug: str, user: Principal = ANN) -> None:
        """
        Create a space, by default for Ann.
        """
        with self.sessions.begin() as session:
            spaces = SpaceService(session, PANTRY, self.clock)
            spaces.create(user, slug=slug, name=slug)

    def refuse_shared_runners(self, slug: str) -> None:
        """
        Let only the space's own runners work for it.
        """
        with self.sessions.begin() as session:
            SpaceService(session, PANTRY, self.clock).update(
                ANN,
                slug,
                name=slug,
                description="",
                accepts_shared_runners=False,
            )

    def services(self, session: Session) -> tuple[SourceService, RunnerService]:
        """
        Return the services for one transaction.
        """
        spaces = SpaceService(session, PANTRY, self.clock)
        return (
            SourceService(session, spaces, self.cipher, self.clock),
            RunnerService(session, spaces, self.clock),
        )

    def add_source(
        self,
        space: str = "kitchen",
        *,
        user: Principal = ANN,
        adapter: str = "git",
        settings: dict[str, Any] = GIT,
        **options: Any,
    ) -> Source:
        """
        Add a source, by default a git repository.
        """
        with self.sessions.begin() as session:
            return self.services(session)[0].add(
                user,
                space,
                name="Recipes",
                adapter=adapter,
                settings=settings,
                **options,
            )

    def add_runner(
        self, space: str | None = "kitchen"
    ) -> tuple[Runner, FakeRunner]:
        """
        Create a runner that can read git; without *space*, a shared one.
        """
        with self.sessions.begin() as session:
            runners = self.services(session)[1]
            if space is None:
                runner, token = runners.create_shared(ROOT, name="shared")
            else:
                runner, token = runners.create(ANN, space, name="own")
        client = FakeRunner(self.http, token)
        assert client.register("git").status_code == 200
        return runner, client

    def sync_now(self, source: Source) -> None:
        """
        Ask for a sync, as with a button in the web interface.
        """
        with self.sessions.begin() as session:
            self.services(session)[0].sync_now(ANN, "kitchen", source.id)

    def recipes(self, source: Source) -> dict[str, bytes]:
        """
        Return what users see of a source: paths and contents.

        Each file is opened while the listing still goes on. If a sync has
        just removed one, the listing starts again.
        """
        while True:
            recipes = {}
            with self.sessions() as session:
                try:
                    for file in files(session, source.id):
                        with file.open() as stream:
                            recipes[file.path] = stream.read()
                except NotFoundError:
                    continue
            return recipes

    def outcome(self, source: Source) -> tuple[str, list[str]]:
        """
        Return the state of the newest job and the codes of its problems.
        """
        with self.sessions() as session:
            job = last_job(session, source.id)
            assert job is not None
            return job.state, [problem["code"] for problem in job.problems]
