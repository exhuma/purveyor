"""
The command ``purveyor-runner``.
"""

import argparse
import logging
import os
import shutil
import signal
import ssl
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NoReturn

import certifi

from purveyor.worker.config import Config, ConfigError, load
from purveyor.worker.git import Trust
from purveyor.worker.job import Tools, do_job
from purveyor.worker.requests import UnreachableError
from purveyor.worker.server import RefusedError, Server

_LONGEST_PAUSE = 60
_STANDARD = vars(logging.makeLogRecord({})).keys() | {"message", "asctime"}

_log = logging.getLogger(__name__)


class Runner:
    """
    Asks the server for jobs and does them, one after the other.
    """

    def __init__(
        self,
        server: Server,
        tools: Tools,
        pause: Callable[[float], None] = time.sleep,
    ) -> None:
        """
        Work for *server*.
        """
        self._server = server
        self._tools = tools
        self._pause = pause

    def run(self) -> NoReturn:
        """
        Work until the process ends.
        """
        self._patiently(self.register)
        while True:
            self._patiently(self.work)

    def register(self) -> None:
        """
        Tell the server what this runner can do.
        """
        adapters = {"folder"}
        if shutil.which("git"):
            adapters |= {"git", "gitlab"}
        else:
            _log.warning("Program git not found, so only folders are read")
        able = self._tools.config.capabilities(frozenset(adapters))
        said = self._server.register(able)
        _log.info(
            "Registered",
            extra={
                "purveyor.runner.id": str(said.get("id", "")),
                "purveyor.runner.adapters": sorted(adapters),
                "purveyor.runner.hosts": len(able.hosts),
            },
        )

    def work(self) -> None:
        """
        Wait a while for a job, and do it if there is one.
        """
        order = self._server.claim()
        if order is not None:
            do_job(self._server, order, self._tools)

    def _patiently(self, action: Callable[[], None]) -> None:
        """
        Repeat *action* until the server answers, waiting longer each time.
        """
        wait = 1.0
        while True:
            try:
                return action()
            except UnreachableError as error:
                _log.warning(
                    "Server unreachable",
                    extra={"error.type": str(error), "purveyor.wait": wait},
                )
            except RefusedError as error:
                _log.error(  # noqa: TRY400
                    "Refused by the server",
                    extra={
                        "error.type": error.code,
                        "http.response.status_code": error.status,
                        "purveyor.wait": wait,
                    },
                )
            self._pause(wait)
            wait = min(wait * 2, _LONGEST_PAUSE)


class _Lines(logging.Formatter):
    """
    One line for each record, with its attributes at the end.
    """

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        more = [
            f"{key}={value!r}" if isinstance(value, str) else f"{key}={value}"
            for key, value in vars(record).items()
            if key not in _STANDARD
        ]
        first, newline, rest = line.partition("\n")
        return " ".join([first, *more]) + newline + rest


def main(arguments: Sequence[str] | None = None) -> None:
    """
    Run the program.
    """
    options = _options(arguments)
    handler = logging.StreamHandler()
    handler.setFormatter(
        _Lines("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    logging.basicConfig(level=options.log_level, handlers=[handler])
    # They write down every single request.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    # Ends the program in an orderly way: git is stopped, files are deleted.
    signal.signal(signal.SIGTERM, _stop)
    if options.stop_with_parent:
        threading.Thread(target=_watch_parent, daemon=True).start()
    try:
        _run(options.config, os.environ)
    except ConfigError as error:
        sys.exit(f"purveyor-runner: {error}")
    except KeyboardInterrupt:
        sys.exit(130)


def _run(path: Path | None, environment: Mapping[str, str]) -> None:
    config = load(path, environment)
    config.token(environment)
    with tempfile.TemporaryDirectory(
        prefix="purveyor-runner-", ignore_cleanup_errors=True
    ) as folder:
        # Whatever is left behind is then in one place.
        tempfile.tempdir = folder
        tools = make_tools(config, environment, Path(folder))
        server = Server(
            config.server,
            lambda: config.token(environment),
            tools.certificates,
        )
        try:
            Runner(server, tools).run()
        finally:
            server.close()


def make_tools(
    config: Config, environment: Mapping[str, str], folder: Path
) -> Tools:
    """
    Prepare what the jobs need. *folder* has to stay until the end.
    """
    bundle = None
    if config.ca_file:
        # Added to the usual certificates instead of replacing them.
        bundle = folder / "certificates.pem"
        try:
            own = config.ca_file.read_text(encoding="utf-8")
            usual = Path(certifi.where()).read_text(encoding="utf-8")
            bundle.write_text(f"{usual}\n{own}", encoding="utf-8")
            certificates = ssl.create_default_context(cafile=str(bundle))
        except (OSError, ValueError) as error:
            raise ConfigError(f"ca_file: can't use {config.ca_file}") from error
    else:
        certificates = ssl.create_default_context(cafile=certifi.where())
    return Tools(
        config=config,
        environment=environment,
        certificates=certificates,
        trust=Trust(ca_bundle=bundle, known_hosts=config.known_hosts_file),
    )


def _options(arguments: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="purveyor-runner",
        description="Read sources and deliver their files to a server.",
    )
    parser.add_argument(
        "--config", type=Path, metavar="FILE", help="the configuration (TOML)"
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    parser.add_argument(
        "--stop-with-parent", action="store_true", help=argparse.SUPPRESS
    )
    return parser.parse_args(arguments)


def _stop(_signal: int, _frame: object) -> NoReturn:
    sys.exit(0)


def _watch_parent() -> None:
    """
    End this program when the one that started it is gone.

    That one holds the other end of the standard input, and never writes.
    """
    # Not through sys.stdin: its lock would be in the way when Python ends.
    while os.read(0, 1024):
        pass
    os.kill(os.getpid(), signal.SIGTERM)


if __name__ == "__main__":
    main()
