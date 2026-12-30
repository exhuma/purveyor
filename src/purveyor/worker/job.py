"""
Do one job: read a source and deliver its files.
"""

import logging
import signal
import ssl
import threading
import time
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Self

from purveyor._tracing import span
from purveyor.errors import InvalidError
from purveyor.paths import UnsafePathError, checked_path
from purveyor.sources.settings import (
    FolderSettings,
    GitLabSettings,
    GitSettings,
    host_of,
    parse_settings,
)
from purveyor.sync.delivery import Problem
from purveyor.worker.config import Config, ConfigError
from purveyor.worker.folder import FolderReader
from purveyor.worker.git import GitReader, Login, Repository, Trust
from purveyor.worker.gitlab import GitLabReader
from purveyor.worker.reading import (
    Entry,
    Found,
    Reader,
    Report,
    Selection,
    SourceError,
    problem,
)
from purveyor.worker.requests import UnreachableError
from purveyor.worker.server import (
    JobLink,
    JobLostError,
    Order,
    RefusedError,
    Server,
    listed,
)

_log = logging.getLogger(__name__)


class _TimeUpError(BaseException):
    """
    The job has taken too long.

    Like KeyboardInterrupt, it is no Exception: nobody may mistake it for a
    fault of one repository and go on with the next.
    """


@dataclass(frozen=True, slots=True, kw_only=True)
class Tools:
    """
    What every job needs from the runner.
    """

    config: Config
    environment: Mapping[str, str]
    certificates: ssl.SSLContext
    trust: Trust


@dataclass(slots=True)
class _Tally:
    collections: int = 0
    sent: int = 0
    report: Report = field(default_factory=Report)


def do_job(server: Server, order: Order, tools: Tools) -> None:
    """
    Do the job and tell the server how it went.
    """
    started = time.monotonic()
    link, tally = JobLink(server, order), _Tally()
    about: dict[str, str | int] = {
        "purveyor.job.id": str(order.id),
        "purveyor.job.attempt": order.attempt,
        "purveyor.space.slug": order.space,
        "purveyor.source.adapter": order.adapter,
    }
    with span("purveyor.runner.job", about), Lease(link, order.lease_seconds):
        try:
            state, reason = _attempt(link, order, tools, tally), ""
        except JobLostError:
            state, reason = "lost", "conflict"
        except UnreachableError as error:
            state, reason = "abandoned", str(error)
    if state == "failed":
        problems = tally.report.problems
        reason = problems[0].code if problems else "unknown"
    _log.log(
        logging.INFO if state == "succeeded" else logging.WARNING,
        "Job finished",
        extra=about
        | {
            "purveyor.job.state": state,
            "purveyor.job.duration": round(time.monotonic() - started, 3),
            "purveyor.job.collections": tally.collections,
            "purveyor.job.files_sent": tally.sent,
            "purveyor.job.problems": len(tally.report.problems),
        }
        | ({"error.type": reason} if reason else {}),
    )


def _attempt(link: JobLink, order: Order, tools: Tools, tally: _Tally) -> str:
    """
    Read and deliver. Whatever goes wrong with the source ends the job.
    """
    report = tally.report
    minutes = tools.config.job_minutes
    try:
        with _at_most(minutes * 60):
            _deliver_all(link, order, tools, tally)
        state = "succeeded"
        if not report.complete and not tally.collections:
            state = "failed"
        link.finish(state, report.problems, complete=report.complete)
        return state
    except SourceError as error:
        found = error.problem
    except RefusedError as error:
        found = problem(error.code, str(error))
    except _TimeUpError:
        text = f"the runner stopped after {minutes} minutes"
        found = problem("job_timeout", text)
    except JobLostError, UnreachableError:
        raise
    except Exception:
        _log.exception("Job broken off by an unexpected error")
        found = problem("runner_error", "the log of the runner says more")
    report.problems.insert(0, found)
    link.finish("failed", report.problems, complete=False)
    return "failed"


@contextmanager
def _at_most(seconds: float) -> Iterator[None]:
    """
    Raise _TimeUpError in here after some time, whatever is going on.

    A server that answers one byte at a time never runs into the time limits
    of single requests. Only the main thread of a program can do this.
    """
    over = False

    def stop(_signal: int, _frame: object) -> None:
        if not over:
            raise _TimeUpError

    before = signal.signal(signal.SIGALRM, stop)
    # Again after a while, in case something has swallowed the first one.
    signal.setitimer(signal.ITIMER_REAL, seconds, 60)
    try:
        try:
            yield
        finally:
            # The time can also run out right here.
            over = True
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def _deliver_all(
    link: JobLink, order: Order, tools: Tools, tally: _Tally
) -> None:
    reader = reader_for(order, tools)
    selection = Selection(
        include=order.include,
        exclude=order.exclude,
        file_bytes=order.limits.file_bytes,
        files=order.limits.files,
    )
    with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        for collection in reader.collections(
            selection, tally.report, Path(folder)
        ):
            try:
                tally.sent += _deliver(link, order, collection)
            except SourceError as error:
                named = error.problem.subject or collection.name
                tally.report.missing(
                    SourceError(error.problem.code, str(error), named)
                )
            else:
                tally.collections += 1


def _deliver(link: JobLink, order: Order, found: Found) -> int:
    """
    Deliver one collection. Return how many files had to be sent.
    """

    def is_unchanged(revision: str) -> bool:
        known = revision and order.known.get(found.key) == revision
        return bool(known) and link.is_unchanged(found.key, revision)

    if is_unchanged(found.revision):
        return 0
    content = found.load()
    if content.revision != found.revision and is_unchanged(content.revision):
        return 0
    entries, problems = _checked(content.entries)
    wanted = link.list_files(
        found.key,
        {
            "name": found.name[:500],
            "revision": content.revision,
            "files": [
                {
                    "path": entry.path,
                    "version": entry.version,
                    "size": entry.size,
                    "url": entry.url if len(entry.url) <= 2000 else "",
                }
                for entry in entries.values()
            ],
            "problems": listed([*content.problems, *problems]),
        },
    )
    for path in wanted:
        entry = entries.get(path)
        if entry is None or entry.read is None:
            raise UnreachableError("the server wants a file nobody listed")
        link.send_file(found.key, path, entry.read())
    return len(wanted)


def _checked(
    entries: Sequence[Entry],
) -> tuple[dict[str, Entry], list[Problem]]:
    """
    Sort out what the server would refuse, and say why.
    """
    good: dict[str, Entry] = {}
    problems = []
    seen: set[str] = set()
    for entry in entries:
        flaw = entry.flaw
        if flaw is None:
            folded = unicodedata.normalize("NFC", entry.path.casefold())
            try:
                checked_path(entry.path)
            except UnsafePathError as error:
                flaw = problem("path_skipped", str(error), entry.path)
            else:
                if folded in seen:
                    text = "another path differs only in upper and lower case"
                    flaw = problem("path_skipped", text, entry.path)
            seen.add(folded)
        if flaw is None:
            good[entry.path] = entry
        else:
            problems.append(flaw)
    return good, problems


def reader_for(order: Order, tools: Tools) -> Reader:
    """
    Return the reader for a job, after checking the runner's own rules.

    The server has checked them too. But it is not the server that decides
    which space may use what this runner can reach.
    """
    try:
        settings = parse_settings(order.adapter, order.settings)
    except InvalidError as error:
        raise SourceError("settings_refused", str(error)) from error
    config = tools.config
    if isinstance(settings, FolderSettings):
        able = config.capabilities(frozenset())
        if not able.has_folder(settings.folder, order.space):
            raise _refused("folder", settings.folder)
        return FolderReader(
            name=settings.folder,
            root=config.folders[settings.folder].path,
            path=settings.path,
        )
    login = _login(order, settings, tools)
    if isinstance(settings, GitSettings):
        return GitReader(
            repository=Repository(
                url=settings.url,
                ref=settings.ref,
                login=login,
                trust=tools.trust,
                megabytes=config.repository_megabytes,
            ),
            path=settings.path,
        )
    return GitLabReader(
        settings=settings,
        login=login,
        trust=tools.trust,
        certificates=tools.certificates,
        most_projects=order.limits.collections,
        megabytes=config.repository_megabytes,
    )


def _login(
    order: Order, settings: GitSettings | GitLabSettings, tools: Tools
) -> Login | None:
    """
    Return how to sign in at the host, if this space may use that.
    """
    able = tools.config.capabilities(frozenset())
    host = host_of(settings.url)
    if not able.has_host(host, order.space):
        raise _refused("host", host)
    login = None
    credential = order.credential
    if credential.kind == "inline":
        login = Login(token=credential.token)
    elif credential.kind == "runner":
        name = credential.name
        if not able.has_credential(name, order.space):
            raise _refused("credential", name)
        section = tools.config.credentials[name]
        if host not in section.hosts:
            raise SourceError(
                "credential_refused",
                f"the runner doesn't send this credential to {host}",
                name,
            )
        try:
            token = "" if section.key_file else section.token(tools.environment)
        except ConfigError as error:
            _log.error(  # noqa: TRY400
                "Credential unusable", extra={"purveyor.credential.name": name}
            )
            raise SourceError(
                "credential_missing", "the runner can't read it", name
            ) from error
        login = Login(
            username=section.username, token=token, key_file=section.key_file
        )
    elif credential.kind != "none":
        raise SourceError("credential_refused", "an unknown kind of credential")
    by_ssh = settings.url.startswith("ssh://")
    if by_ssh != bool(login and login.key_file) and (by_ssh or login):
        raise SourceError(
            "credential_refused",
            "an ssh address needs a key that the runner has, and only that"
            if by_ssh
            else "an https address needs a token, not a key",
        )
    return login


def _refused(what: str, name: str) -> SourceError:
    return SourceError(
        f"{what}_refused", f"this space may not use this {what} here", name
    )


class Lease(threading.Thread):
    """
    Keeps a job while the runner is busy reading.
    """

    def __init__(self, link: JobLink, seconds: int) -> None:
        """
        Renew the job in time for a lease of *seconds*.
        """
        super().__init__(name="lease", daemon=True)
        self._link = link
        self._pause = max(seconds / 4, 1)
        self._over = threading.Event()

    def __enter__(self) -> Self:
        """
        Start renewing.
        """
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        """
        Stop renewing.
        """
        self._over.set()

    def run(self) -> None:
        """
        Renew until told to stop, or until the job is lost.
        """
        while not self._over.wait(self._pause):
            try:
                self._link.renew()
            except JobLostError, RefusedError:
                # The next request of the job itself will notice.
                return
            except UnreachableError, ConfigError:
                continue
