"""
A runner that the application starts itself, for small deployments.
"""

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Self
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from purveyor.cipher import Cipher
from purveyor.clock import Clock, utc_now
from purveyor.runners.models import Runner
from purveyor.tokens import hash_token
from purveyor.worker.config import SERVER_ENV, TOKEN_ENV, load

#: The built-in runner is the same one after every start.
BUILT_IN_ID = UUID("b17b17b1-0000-4000-8000-000000000001")

_LONGEST_PAUSE = 60
_STOP_SECONDS = 10
#: What the runner gets from the environment of the application. All the rest
#: may be secrets.
_PASSED_ON = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "PYTHONPATH",
    "TMPDIR",
    "HTTPS_PROXY",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
    "ALL_PROXY",
    "all_proxy",
)

_log = logging.getLogger(__name__)


class BuiltInRunner:
    """
    Runs the runner program as a process of its own, and restarts it.

    Use it as a context manager around the life of the application. It is a
    shared runner, and it gives no protection: it runs as the same user and
    in the same network as the application.
    """

    def __init__(
        self,
        sessions: sessionmaker[Session],
        cipher: Cipher,
        url: str,
        *,
        config: Path | None = None,
        clock: Clock = utc_now,
    ) -> None:
        """
        Prepare a runner for the runner routes at *url*, on this machine.

        *config* is a configuration file of the runner program, for folders,
        hosts and credentials. Raise ConfigError if it is wrong.
        """
        self._sessions = sessions
        self._clock = clock
        self._token = f"run_{cipher.derived('built-in runner')}"
        self._command = [
            *(sys.executable, "-P", "-m", "purveyor.worker.program"),
            "--stop-with-parent",
            *(("--config", str(config)) if config else ()),
        ]
        checked = load(config, {SERVER_ENV: url})
        names = {*_PASSED_ON, *checked.secrets_in_environment()}
        self._environment = {
            name: os.environ[name] for name in names if name in os.environ
        } | {SERVER_ENV: url, TOKEN_ENV: self._token}
        self._stopping = threading.Event()
        self._process: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._keeper = threading.Thread(
            target=self._keep_running, name="built-in runner", daemon=True
        )

    def __enter__(self) -> Self:
        """
        Register the runner in the database and start it.
        """
        self._register()
        self._keeper.start()
        return self

    def __exit__(self, *_: object) -> None:
        """
        Stop the runner.
        """
        with self._lock:
            self._stopping.set()
            process = self._process
        if process is not None:
            process.terminate()
        self._keeper.join(_STOP_SECONDS)
        if process is not None and process.poll() is None:
            process.kill()

    def _register(self) -> None:
        """
        Make sure the runner exists and has the token of the present key.
        """
        try:
            with self._sessions.begin() as session:
                self._put_runner(session)
        except IntegrityError:
            # Another process of the application was faster.
            with self._sessions.begin() as session:
                self._put_runner(session)

    def _put_runner(self, session: Session) -> None:
        runner = session.get(Runner, BUILT_IN_ID)
        if runner is None:
            runner = Runner(
                id=BUILT_IN_ID, name="built-in", created_at=self._clock()
            )
            session.add(runner)
        runner.token_hash = hash_token(self._token)

    def _keep_running(self) -> None:
        wait = 1
        while True:
            with self._lock:
                if self._stopping.is_set():
                    return
                started = self._clock()
                self._process = subprocess.Popen(  # noqa: S603
                    self._command,
                    env=self._environment,
                    stdin=subprocess.PIPE,
                )
            # Also closes the pipe whose end tells the runner to stop.
            with self._process:
                code = self._process.wait()
            if self._stopping.is_set():
                return
            if (self._clock() - started).total_seconds() > _LONGEST_PAUSE:
                wait = 1
            _log.error(
                "Built-in runner stopped",
                extra={"process.exit.code": code, "purveyor.wait": wait},
            )
            self._stopping.wait(wait)
            wait = min(wait * 2, _LONGEST_PAUSE)
