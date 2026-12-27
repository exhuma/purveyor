"""
Read a folder on the machine of the runner.

People who may write into the folder must not reach files outside of it, so
symbolic links are never followed, not even if they appear while reading.
"""

import hashlib
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from purveyor.worker.reading import (
    Content,
    Entry,
    Found,
    Report,
    Selection,
    SourceError,
    link,
    path_missing,
    too_large,
)

_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# Without O_NONBLOCK, opening a named pipe would wait forever.
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


@dataclass(frozen=True, slots=True, kw_only=True)
class FolderReader:
    """
    Reads the files below *path* in the folder *root*.
    """

    name: str
    root: Path
    path: str

    def collections(
        self, selection: Selection, _report: Report, _folder: Path
    ) -> Iterator[Found]:
        """
        Yield the folder.
        """
        yield Found(
            key="folder", name=self.name, load=partial(self._load, selection)
        )

    def _load(self, selection: Selection) -> Content:
        try:
            root = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as error:
            raise self._unreadable(error) from error
        try:
            entries = sorted(self._walk(root, selection), key=lambda e: e.path)
        except FileNotFoundError, NotADirectoryError:
            entries = []
        except OSError as error:
            # A list with holes would make the server delete files.
            raise self._unreadable(error) from error
        finally:
            os.close(root)
        summary = hashlib.sha256()
        for entry in entries:
            line = f"{entry.path}\0{entry.version}\0{entry.flaw}\n"
            summary.update(line.encode("utf-8", "surrogateescape"))
        missing = self.path and not entries
        return Content(
            revision=summary.hexdigest(),
            entries=entries,
            problems=[path_missing(self.path)] if missing else [],
        )

    def _unreadable(self, error: OSError) -> SourceError:
        # The path on this machine is not for the managers of a space.
        return SourceError(
            "folder_unreadable",
            f"the runner can't read the folder: {error.strerror}",
            self.name,
        )

    def _walk(self, root: int, selection: Selection) -> Iterator[Entry]:
        def fail(error: OSError) -> None:
            raise error

        start = _open_folder(root, self.path)
        try:
            for place, folders, names, handle in os.fwalk(
                ".", onerror=fail, dir_fd=start
            ):
                if ".git" in folders:
                    folders.remove(".git")
                inside = os.path.normpath(os.path.join(self.path, place))
                for name in [*names, *folders]:
                    path = os.path.normpath(os.path.join(inside, name))
                    if selection.wants(path):
                        yield from self._entry(handle, name, path, selection)
        finally:
            os.close(start)

    def _entry(
        self, handle: int, name: str, path: str, selection: Selection
    ) -> Iterator[Entry]:
        try:
            info = os.stat(name, dir_fd=handle, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                yield link(path)
                return
            if not stat.S_ISREG(info.st_mode):
                return
            if info.st_size > selection.file_bytes:
                yield too_large(path, selection.file_bytes)
                return
            content = _read(handle, name, selection.file_bytes)
        except FileNotFoundError:
            # Deleted at this moment.
            return
        version = hashlib.sha256(content).hexdigest()
        yield Entry(
            path=path,
            version=version,
            size=len(content),
            read=partial(self._again, path, version, selection.file_bytes),
        )

    def _again(self, path: str, version: str, limit: int) -> bytes:
        """
        Read a file once more, to send it. Not all of them fit into memory.
        """
        parent, _, name = path.rpartition("/")
        try:
            root = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                handle = _open_folder(root, parent)
                try:
                    content = _read(handle, name, limit)
                finally:
                    os.close(handle)
            finally:
                os.close(root)
        except OSError as error:
            raise self._unreadable(error) from error
        if hashlib.sha256(content).hexdigest() != version:
            raise SourceError(
                "changed_while_reading",
                "the file changed at this moment; the next sync takes it",
                path,
            )
        return content


def _open_folder(root: int, path: str) -> int:
    """
    Open the folder at *path* below *root* without following any link.
    """
    handle = os.dup(root)
    for part in path.split("/") if path else ():
        try:
            below = os.open(part, _FOLDER, dir_fd=handle)
        finally:
            os.close(handle)
        handle = below
    return handle


def _read(handle: int, name: str, limit: int) -> bytes:
    with open(os.open(name, _FILE, dir_fd=handle), "rb") as file:
        # One byte more, so that a file that grows is noticed.
        return file.read(limit + 1)
