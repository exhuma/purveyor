"""
A server with git repositories and the API of GitLab, for the tests.
"""

import base64
import json
import os
import ssl
import subprocess
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from email.parser import BytesHeaderParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

TOKEN = "glpat-secret"  # noqa: S105
_GIT = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "PATH": os.environ["PATH"],
}


class GitHost:
    """
    Serves the repositories below *folder* over https, on this machine.
    """

    def __init__(self, folder: Path) -> None:
        """
        Start without any repository, open to everybody.
        """
        self.repositories = folder / "repositories"
        self.repositories.mkdir()
        self.certificate = folder / "host.pem"
        #: The user name and token to ask for.
        self.login: tuple[str, str] | None = None
        #: The path and the authorization of every request.
        self.seen: list[tuple[str, str]] = []
        self.projects: list[dict[str, Any]] = []
        #: Old and new names of repositories that have moved.
        self.moved: dict[str, str] = {}
        self.before: Callable[[str], object] = lambda _path: None
        #: More headers for the answers of GitLab.
        self.extra: dict[str, str] = {}
        host = self

        class Handler(_Handler):
            owner = host

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.name = f"localhost:{self._server.server_port}"
        self.url = f"https://{self.name}"
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certificate, _certify(self.certificate))
        self._server.socket = context.wrap_socket(
            self._server.socket, server_side=True
        )
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        """
        Stop serving.
        """
        self._server.shutdown()
        self._server.server_close()

    def fetches(self) -> int:
        """
        Return how often somebody has asked for files, not only for commits.
        """
        return sum("/objects" in path for path, _ in self.seen)

    def commit(
        self,
        name: str,
        files: Mapping[str, bytes | None],
        *,
        links: dict[str, str] | None = None,
        branch: str = "main",
    ) -> str:
        """
        Commit *files* to a repository, creating it if needed.

        ``None`` as the content deletes a file. Return the commit.
        """
        bare = self.repositories / f"{name}.git"
        work = self.repositories.parent / "work" / name
        if not bare.exists():
            _git(work, "init", "-q", "--bare", "-b", "main", str(bare))
            _git(work, "init", "-q", "-b", branch)
            _git(bare, "config", "uploadpack.allowFilter", "true")
        for path, content in files.items():
            file = work / path
            file.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                file.unlink()
            else:
                file.write_bytes(content)
        for path, target in (links or {}).items():
            (work / path).symlink_to(target)
        _git(work, "add", "-A")
        _git(
            work,
            *("-c", "user.name=a", "-c", "user.email=a@example.org"),
            *("commit", "-q", "--allow-empty", "-m", "change"),
        )
        _git(work, "push", "-q", str(bare), f"HEAD:refs/heads/{branch}")
        return _git(work, "rev-parse", "HEAD")

    def configure(self, name: str, key: str, value: str) -> None:
        """
        Change a setting of git for one repository.
        """
        _git(self.repositories / f"{name}.git", "config", key, value)

    def commit_bomb(self, name: str, file: str, depth: int) -> None:
        """
        Commit a folder that contains the next one ten times, and so on.

        The repository stays tiny and has 10 to the power of *depth* files.
        """
        self.commit(name, {})
        bare = self.repositories / f"{name}.git"
        below = f"100644 blob {_git(bare, 'hash-object', '-w', os.devnull)}"
        names = [file]
        for _ in range(depth):
            tree = "".join(f"{below}\t{n}\n" for n in names)
            below = f"040000 tree {_git(bare, 'mktree', given=tree)}"
            names = list("abcdefghij")
        root = _git(
            bare, "mktree", given="".join(f"{below}\t{n}\n" for n in names)
        )
        commit = _git(
            bare,
            *("-c", "user.name=a", "-c", "user.email=a@example.org"),
            *("commit-tree", "-m", "bomb", root),
        )
        _git(bare, "update-ref", "refs/heads/main", commit)

    def tag(self, name: str, tag: str) -> None:
        """
        Put an annotated tag on the newest commit.
        """
        work = self.repositories.parent / "work" / name
        _git(
            work,
            *("-c", "user.name=a", "-c", "user.email=a@example.org"),
            *("tag", "-a", "-m", "release", tag),
        )
        bare = self.repositories / f"{name}.git"
        _git(work, "push", "-q", str(bare), f"refs/tags/{tag}")

    def add_project(self, path: str, **details: Any) -> int:
        """
        Make a repository known as a project of GitLab. Return its number.
        """
        number = len(self.projects) + 1
        self.projects.append(
            {
                "id": number,
                "path_with_namespace": path,
                "default_branch": "main",
                "archived": False,
            }
            | details
        )
        return number


class _Handler(BaseHTTPRequestHandler):
    owner: GitHost
    # Keeps connections open. Git takes a sudden end of them for a fault.
    protocol_version = "HTTP/1.1"

    def log_message(self, *_: object) -> None:
        pass

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        self.owner.before(path)
        if path.startswith("/api/v4/"):
            token = self.headers.get("PRIVATE-TOKEN", "")
            self.owner.seen.append((path, token))
            self._api(path, token)
            return
        given = self.headers.get("Authorization", "")
        kind = "/refs"
        if self.command == "POST":
            body = self.rfile.read(int(self.headers["Content-Length"]))
            kind = "/objects" if b"command=fetch" in body else "/refs"
        else:
            body = b""
        self.owner.seen.append((path + kind, given))
        if ".git/" not in path:
            # As GitLab does for an address without ".git".
            place = self.path.replace("/info/", ".git/info/")
            self._answer(301, {"Location": f"{self.owner.url}{place}"})
            return
        for old, new in self.owner.moved.items():
            if path.startswith(f"/{old}.git/"):
                place = self.path.replace(old, new, 1)
                self._answer(301, {"Location": f"{self.owner.url}{place}"})
                return
        if self.owner.login is not None:
            pair = ":".join(self.owner.login).encode()
            if given != f"Basic {base64.b64encode(pair).decode()}":
                self._answer(401, {"WWW-Authenticate": 'Basic realm="git"'})
                return
        self._git(path, body)

    do_POST = do_GET

    def _git(self, path: str, body: bytes) -> None:
        answer = subprocess.run(  # noqa: S603
            ["git", "http-backend"],  # noqa: S607
            input=body,
            capture_output=True,
            check=True,
            env=_GIT
            | {
                "GIT_PROJECT_ROOT": str(self.owner.repositories),
                "GIT_HTTP_EXPORT_ALL": "1",
                "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                "HTTP_CONTENT_ENCODING": self.headers.get(
                    "Content-Encoding", ""
                ),
                "REQUEST_METHOD": self.command,
                "PATH_INFO": path,
                "QUERY_STRING": urlsplit(self.path).query,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(len(body)),
            },
        ).stdout
        head, _, content = answer.partition(b"\r\n\r\n")
        headers = BytesHeaderParser().parsebytes(head)
        status = int(headers.get("Status", "200").split()[0])
        del headers["Status"]
        self._answer(status, dict(headers.items()), content)

    def _answer(
        self, status: int, headers: dict[str, str], content: bytes = b""
    ) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _api(self, path: str, token: str) -> None:
        login = self.owner.login
        if login is not None and token != login[1]:
            self._json({"message": "401 Unauthorized"}, 401)
            return
        kind, name, *_ = [unquote(p) for p in path.split("/")[3:]]
        if kind == "projects":
            for project in self.owner.projects:
                if name in {project["path_with_namespace"], project.get("old")}:
                    self._json(project)
                    return
            self._json({"message": "404 Project Not Found"}, 404)
            return
        inside = [
            project
            for project in self.owner.projects
            if project["path_with_namespace"].startswith(f"{name}/")
            and not project["archived"]
        ]
        if not inside:
            self._json({"message": "404 Group Not Found"}, 404)
            return
        # One project on each page.
        query = parse_qs(urlsplit(self.path).query)
        page = int(query["page"][0])
        following = str(page + 1) if page < len(inside) else ""
        self._json([inside[page - 1]], following=following)

    def _json(
        self, content: Any, status: int = 200, following: str = ""
    ) -> None:
        body = json.dumps(content).encode()
        headers = {"X-Next-Page": following} | self.owner.extra
        self._answer(status, headers, body)


def _git(folder: Path, *arguments: str, given: str = "") -> str:
    folder.mkdir(parents=True, exist_ok=True)
    return subprocess.run(  # noqa: S603
        ["git", *arguments],  # noqa: S607
        cwd=folder,
        env=_GIT,
        input=given,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _certify(file: Path) -> Path:
    """
    Write a new certificate to *file* and its key beside it.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    public = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]),
            critical=False,
        )
        .add_extension(public, critical=False)
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=0), critical=True
        )
        .sign(key, hashes.SHA256())
    )
    file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    secret = file.with_suffix(".key")
    secret.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return secret
