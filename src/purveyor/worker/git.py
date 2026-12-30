"""
Read git repositories with the ``git`` command.

Every repository is fetched into a new directory: only the newest commit, and
no files above the size limit. Nothing is checked out or executed.
"""

import base64
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import IO
from urllib.parse import quote, urlsplit

from purveyor._tracing import span
from purveyor.sources.settings import host_of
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

_LOOK_SECONDS = 60
_FETCH_SECONDS = 600
#: So much git may print. The paths of a million files fit in.
_OUTPUT_MEGABYTES = 100
#: At the end is why git has failed.
_REASON_BYTES = 64 * 1024
#: Variables of the runner that git may see. Its tokens are not among them.
_PASSED_ON = (
    "PATH",
    "HTTPS_PROXY",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
    "ALL_PROXY",
    "all_proxy",
)
_REFUSED = re.compile(
    r"Authentication failed|could not read Username|error: 40[13]"
    r"|Permission denied|Host key verification failed"
    r"|repository .* not found|Repository not found"
)
_REDIRECTED = re.compile(r"error: 30\d")


@dataclass(frozen=True, slots=True, kw_only=True)
class Login:
    """
    How to sign in: with a token over https, or with a key over ssh.
    """

    username: str = "oauth2"
    token: str = ""
    key_file: Path | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Trust:
    """
    The certificates and ssh host keys to accept, instead of the usual ones.
    """

    ca_bundle: Path | None = None
    known_hosts: Path | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Repository:
    """
    A repository on a server.

    Fetching it may write files of *megabytes* to the disk at most.
    """

    url: str
    ref: str | None
    login: Login | None
    trust: Trust
    megabytes: int

    def find(self) -> tuple[Repository, str, str]:
        """
        Return the address that works, the full name of the ref, the commit.
        """
        try:
            return self, *self._look()
        except _GitError as error:
            # Some servers only know the address with ".git", and answer the
            # other one with a redirect. Those are never followed: they could
            # lead to a server this source may not read.
            if self.url.endswith(".git") or not _REDIRECTED.search(error.said):
                raise
        full = replace(self, url=f"{self.url}.git")
        return full, *full._look()

    def _look(self) -> tuple[str, str]:
        names = ["HEAD"]
        if self.ref is not None:
            tag = f"refs/tags/{self.ref}"
            names = [f"refs/heads/{self.ref}", f"{tag}^{{}}", tag]
        with tempfile.TemporaryDirectory(prefix="look-") as folder:
            said = self.run(
                Path(folder),
                ["ls-remote", "--", self.url, *names],
                seconds=_LOOK_SECONDS,
            )
        there = {}
        for line in said.decode("utf-8", "replace").splitlines():
            commit, _, name = line.partition("\t")
            there[name] = commit
        for name in names:
            if name in there:
                return name.removesuffix("^{}"), there[name]
        if self.ref is None:
            raise SourceError("repository_empty", "the repository is empty")
        raise SourceError(
            "ref_missing", "there is no such branch or tag", self.ref
        )

    def fetch(self, folder: Path, ref: str, limit: int) -> str:
        """
        Get the newest commit of *ref* into *folder*, and return its id.
        """
        host = urlsplit(self.url).hostname or ""
        with span("purveyor.runner.fetch", {"server.address": host}):
            self.run(folder, ["init", "--quiet", "--bare", "--template="])
            self.run(folder, ["remote", "add", "origin", "--", self.url])
            self.run(
                folder,
                [
                    "fetch",
                    "--quiet",
                    "--depth=1",
                    "--no-tags",
                    f"--filter=blob:limit={limit + 1}",
                    "origin",
                    ref,
                ],
                seconds=_FETCH_SECONDS,
                megabytes=self.megabytes,
            )
        commit = self.run(folder, ["rev-parse", "FETCH_HEAD^{commit}"])
        return commit.decode().strip()

    def run(
        self,
        folder: Path,
        arguments: Sequence[str],
        *,
        seconds: float = _LOOK_SECONDS,
        megabytes: int = _OUTPUT_MEGABYTES,
        given: bytes = b"",
    ) -> bytes:
        """
        Run git in *folder* and return what it prints.
        """
        with self.printed(
            folder, arguments, seconds=seconds, megabytes=megabytes, given=given
        ) as out:
            return out.read()

    @contextmanager
    def printed(
        self,
        folder: Path,
        arguments: Sequence[str],
        *,
        seconds: float = _LOOK_SECONDS,
        megabytes: int = _OUTPUT_MEGABYTES,
        given: bytes = b"",
    ) -> Iterator[IO[bytes]]:
        """
        Run git in *folder* and provide what it prints as a file.

        No file that git writes gets larger than *megabytes*. That includes
        its output: a tiny repository can have billions of paths, which would
        not fit into the memory.
        """
        most = megabytes * 1024 * 1024
        with (
            tempfile.TemporaryFile(dir=folder) as out,
            tempfile.TemporaryFile(dir=folder) as err,
        ):
            git = subprocess.Popen(  # noqa: S603
                [  # noqa: S607
                    *("sh", "-c", 'ulimit -f "$0" && exec git "$@"'),
                    *(str(most // 512), *arguments),
                ],
                cwd=folder,
                env=self._environment(folder),
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
            try:
                git.communicate(given, timeout=seconds)
            except subprocess.TimeoutExpired:
                raise SourceError(
                    "timeout", f"the server took longer than {seconds} seconds"
                ) from None
            finally:
                if git.returncode is None:
                    # Also its helpers, which do the network traffic.
                    os.killpg(git.pid, signal.SIGKILL)
                    git.communicate()
            if git.returncode != 0:
                err.seek(max(err.seek(0, os.SEEK_END) - _REASON_BYTES, 0))
                said = err.read().decode("utf-8", "replace")
                if git.returncode == -signal.SIGXFSZ or _is_full(folder, most):
                    raise SourceError(
                        "repository_too_large",
                        f"git needs a file of more than {megabytes} MB for it",
                    )
                raise _GitError(said)
            out.seek(0)
            yield out

    def _environment(self, folder: Path) -> dict[str, str]:
        settings = {
            "credential.helper": "",
            "http.followRedirects": "false",
            "http.lowSpeedLimit": "1000",
            "http.lowSpeedTime": "60",
            # Always one file, so that its size can be limited.
            "fetch.unpackLimit": "1",
            # Larger files are not held in memory while they are unpacked.
            "core.bigFileThreshold": "16m",
        }
        if self.trust.ca_bundle:
            settings["http.sslCAInfo"] = str(self.trust.ca_bundle)
        if self.login and self.login.token:
            pair = f"{self.login.username}:{self.login.token}"
            secret = base64.b64encode(pair.encode()).decode()
            # Not on the command line, which everybody on the machine sees.
            settings[f"http.https://{host_of(self.url)}/.extraHeader"] = (
                f"Authorization: Basic {secret}"
            )
        environment = {
            name: os.environ[name] for name in _PASSED_ON if name in os.environ
        } | {
            "HOME": str(folder),
            "LC_ALL": "C",
            "GIT_ALLOW_PROTOCOL": "https:ssh",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": str(len(settings)),
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_SSH_COMMAND": self._ssh(folder),
            "GIT_TERMINAL_PROMPT": "0",
        }
        for number, (key, value) in enumerate(settings.items()):
            environment[f"GIT_CONFIG_KEY_{number}"] = key
            environment[f"GIT_CONFIG_VALUE_{number}"] = value
        return environment

    def _ssh(self, folder: Path) -> str:
        if self.login is None or self.login.key_file is None:
            return "false"
        # ssh refuses a key that others can read, as mounted secrets often are.
        key = folder / "ssh-key"
        if not key.exists():
            key.touch(mode=0o600)
            shutil.copyfile(self.login.key_file, key)
        options = [
            "IdentitiesOnly=yes",
            "IdentityAgent=none",
            "BatchMode=yes",
            "ConnectTimeout=20",
            "StrictHostKeyChecking=yes",
        ]
        if self.trust.known_hosts:
            options.append(f'UserKnownHostsFile="{self.trust.known_hosts}"')
        command = ["ssh", "-F", os.devnull, "-i", str(key)]
        for option in options:
            command += ["-o", option]
        return shlex.join(command)


def _is_full(folder: Path, most: int) -> bool:
    """
    Tell whether a file in *folder* has reached the limit.

    Git often does not say so itself: it blames the program that it started.
    """
    return any(
        file.is_file() and file.stat().st_size >= most
        for file in folder.rglob("*")
    )


class _GitError(SourceError):
    """
    Git has failed. *said* is all it printed about that.
    """

    def __init__(self, said: str) -> None:
        self.said = said
        if _REFUSED.search(said):
            super().__init__(
                "access_denied",
                "the server refuses access, or there is no such repository",
            )
            return
        lines = [line for line in said.splitlines() if line.strip()]
        reasons = [line for line in lines if line.startswith("fatal: ")]
        last = (reasons or lines or ["git failed"])[-1]
        super().__init__("repository_unavailable", last.removeprefix("fatal: "))


@dataclass(frozen=True, slots=True, kw_only=True)
class GitReader:
    """
    Reads one repository.
    """

    repository: Repository
    path: str

    def collections(
        self, selection: Selection, _report: Report, folder: Path
    ) -> Iterator[Found]:
        """
        Yield the repository.
        """
        url = self.repository.url
        web = ""
        if host_of(url) == "github.com" and url.startswith("https://"):
            web = f"{url.removesuffix('.git')}/blob"
        name = urlsplit(url).path.strip("/").removesuffix(".git")
        yield find_repository(
            self.repository,
            key="repository",
            name=name or url,
            path=self.path,
            web=web,
            selection=selection,
            folder=folder,
            path_expected=True,
        )


def find_repository(
    repository: Repository,
    *,
    key: str,
    name: str,
    path: str,
    web: str,
    selection: Selection,
    folder: Path,
    path_expected: bool,
) -> Found:
    """
    Look up the newest commit of a repository.

    *web* is the address of its files in a browser, up to the commit. With
    *path_expected*, a repository without the folder *path* has a problem.
    """
    repository, ref, commit = repository.find()

    def load() -> Content:
        revision = repository.fetch(folder, ref, selection.file_bytes)
        entries = list(
            _entries(
                repository,
                folder,
                path,
                f"{web}/{revision}" if web else "",
                selection,
            )
        )
        missing = path and path_expected and not entries
        return Content(
            revision=revision,
            entries=entries,
            problems=[path_missing(path)] if missing else [],
        )

    return Found(key=key, name=name, revision=commit, load=load)


def _entries(
    repository: Repository,
    folder: Path,
    path: str,
    web: str,
    selection: Selection,
) -> Iterator[Entry]:
    below = ["--", path] if path else []
    listing = ["ls-tree", "-r", "-z", "--full-tree", "FETCH_HEAD", *below]
    blobs = []
    with repository.printed(folder, listing) as listed:
        for number, (mode, name, blob) in enumerate(
            _wanted(listed, selection), 1
        ):
            # Not all of them count for the server, so there is some room.
            if number > 2 * selection.files:
                raise SourceError(
                    "too_many_files", f"far more than {selection.files} files"
                )
            if mode == "120000":
                yield link(name)
            else:
                blobs.append((name, blob))
    sizes = _sizes(repository, folder, [blob for _, blob in blobs])
    for name, blob in blobs:
        size = sizes.get(blob)
        if size is None or size > selection.file_bytes:
            yield too_large(name, selection.file_bytes)
            continue
        yield Entry(
            path=name,
            version=blob,
            size=size,
            url=f"{web}/{_quoted(name)}" if web else "",
            read=partial(repository.run, folder, ["cat-file", "blob", blob]),
        )


def _wanted(
    listed: IO[bytes], selection: Selection
) -> Iterator[tuple[str, str, str]]:
    """
    Yield mode, path and id of the wanted files in the output of ls-tree.
    """
    for line in _split(listed):
        about, _, raw = line.partition(b"\t")
        mode, kind, blob = about.decode().split(" ")
        name = raw.decode("utf-8", "surrogateescape")
        # Anything else is a submodule.
        if kind == "blob" and selection.wants(name):
            yield mode, name, blob


def _split(listed: IO[bytes]) -> Iterator[bytes]:
    """
    Yield what is between the NUL characters, without loading all at once.
    """
    rest = b""
    while part := listed.read(1024 * 1024):
        *lines, rest = (rest + part).split(b"\0")
        yield from lines


def _sizes(
    repository: Repository, folder: Path, blobs: Sequence[str]
) -> dict[str, int]:
    """
    Return the sizes of the blobs that are here. Large ones are not.
    """
    said = repository.run(
        folder,
        ["cat-file", "--batch-check=%(objectname) %(objectsize)"],
        given="".join(f"{blob}\n" for blob in blobs).encode(),
    )
    pairs = [line.split(" ") for line in said.decode().splitlines()]
    return {blob: int(size) for blob, size in pairs if size.isdigit()}


def _quoted(path: str) -> str:
    return quote(path.encode("utf-8", "surrogateescape"), safe="/")
