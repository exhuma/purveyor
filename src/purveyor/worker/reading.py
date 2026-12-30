"""
What the kinds of sources have in common for the runner.
"""

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol

from purveyor.sync.delivery import Problem


class SourceError(Exception):
    """
    A source, or one repository of it, can't be read. Managers see this.
    """

    def __init__(self, code: str, message: str, subject: str = "") -> None:
        """
        Say what is wrong and where.
        """
        super().__init__(message)
        self.problem = problem(code, message, subject)


@dataclass(frozen=True, slots=True, kw_only=True)
class Selection:
    """
    Which files the application wants, by the patterns of the job.

    A collection with more than *files* of them is not worth listing: the
    server would refuse it.
    """

    include: Sequence[str]
    exclude: Sequence[str]
    file_bytes: int
    files: int

    def wants(self, path: str) -> bool:
        """
        Return whether the file at *path* is one of them.
        """
        pure = PurePosixPath(path)
        return any(map(pure.full_match, self.include)) and not any(
            map(pure.full_match, self.exclude)
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Entry:
    """
    A wanted file. Without *read*, it can't be delivered because of *flaw*.
    """

    path: str
    version: str = ""
    size: int = 0
    url: str = ""
    read: Callable[[], bytes] | None = None
    flaw: Problem | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Content:
    """
    The files of a repository or folder at one revision.
    """

    revision: str
    entries: Sequence[Entry]
    problems: Sequence[Problem] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class Found:
    """
    A repository or folder whose files have not been looked at yet.

    *revision* is empty if it can't be known without that.
    """

    key: str
    name: str
    load: Callable[[], Content]
    revision: str = ""


@dataclass(slots=True)
class Report:
    """
    What went wrong outside of a collection, and whether any was left out.
    """

    problems: list[Problem] = field(default_factory=list)
    complete: bool = True

    def missing(self, error: SourceError) -> None:
        """
        Note that a repository could not be read. The server keeps its files.
        """
        self.problems.append(error.problem)
        self.complete = False


class Reader(Protocol):
    """
    Reads one kind of source.
    """

    def collections(
        self, selection: Selection, report: Report, folder: Path
    ) -> Iterator[Found]:
        """
        Yield the repositories or folders of the source.

        Each can be loaded until the next one is asked for. *folder* is an
        empty directory for temporary files.
        """
        ...


def problem(code: str, message: str, subject: str = "") -> Problem:
    """
    Return a problem whose texts can be sent, whatever a file is called.
    """
    return Problem(code=code, message=clean(message), subject=clean(subject))


def clean(text: str) -> str:
    """
    Return *text* without characters that UTF-8 doesn't have.
    """
    return text.encode("utf-8", "replace").decode()[:1000]


def too_large(path: str, limit: int) -> Entry:
    """
    Return an entry for a file above the size limit.
    """
    flaw = problem("file_too_large", f"larger than {limit} bytes", path)
    return Entry(path=path, flaw=flaw)


def link(path: str) -> Entry:
    """
    Return an entry for a symbolic link.
    """
    flaw = problem("link_skipped", "symbolic links are not followed", path)
    return Entry(path=path, flaw=flaw)


def path_missing(path: str) -> Problem:
    """
    Return the problem of a source without the folder that was asked for.
    """
    return problem("path_missing", "there are no matching files here", path)
