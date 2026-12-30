"""
The configuration of a runner: a TOML file and a few environment variables.
"""

import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Self
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from purveyor.errors import PurveyorError
from purveyor.runners.capabilities import Capabilities, Offer

SERVER_ENV = "PURVEYOR_RUNNER_SERVER"
TOKEN_ENV = "PURVEYOR_RUNNER_TOKEN"  # noqa: S105

_LOCAL = {"localhost", "127.0.0.1", "::1"}


class ConfigError(PurveyorError):
    """
    The configuration of the runner is wrong.
    """


def _absolute(path: Path) -> Path:
    if not path.is_absolute():
        raise ValueError("the path must be absolute")
    return path


def _server(url: str) -> str:
    parts = urlsplit(url)
    local = parts.scheme == "http" and parts.hostname in _LOCAL
    if not parts.hostname or not (parts.scheme == "https" or local):
        # The runner's token and the files would travel in the clear.
        raise ValueError("the address must start with https://")
    return url.rstrip("/")


type _Path = Annotated[Path, AfterValidator(_absolute)]
type _Name = Annotated[str, StringConstraints(min_length=1, max_length=200)]
#: As in the address of a source: lower case, with the port if it has one.
type _Host = Annotated[
    str, StringConstraints(pattern=r"^[a-z0-9.\-\[\]:]+$", max_length=255)
]
type _Spaces = Annotated[frozenset[str], Field(min_length=1)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class HostSection(_Section):
    """
    A server that these *spaces* may read repositories from.
    """

    spaces: _Spaces


class FolderSection(_Section):
    """
    A folder that these *spaces* may read.
    """

    path: _Path
    spaces: _Spaces


class CredentialSection(_Section):
    """
    An access token or an SSH key, for these *spaces* and *hosts*.

    Without *hosts*, a space could send the token to a server of its own.
    """

    spaces: _Spaces
    hosts: Annotated[frozenset[_Host], Field(min_length=1)]
    token_env: str | None = None
    token_file: _Path | None = None
    key_file: _Path | None = None
    username: Annotated[str, StringConstraints(pattern=r"^[!-9;-~]+$")] = (
        "oauth2"
    )

    @model_validator(mode="after")
    def _has_one_secret(self) -> Self:
        given = [self.token_env, self.token_file, self.key_file]
        if sum(value is not None for value in given) != 1:
            raise ValueError("give one of token_env, token_file and key_file")
        return self

    def token(self, environment: Mapping[str, str]) -> str:
        """
        Return the token as it is now. Raise ConfigError if there is none.
        """
        return _secret(self.token_env, self.token_file, environment)


class Config(_Section):
    """
    All a runner knows. It reads from no other servers than *hosts*.
    """

    server: Annotated[str, AfterValidator(_server)]
    token_env: str = TOKEN_ENV
    token_file: _Path | None = None
    ca_file: _Path | None = None
    known_hosts_file: _Path | None = None
    #: So long one job may take, and so much git may write to the disk for one
    #: repository. A shared runner must not be busy or full because of one
    #: space.
    job_minutes: Annotated[int, Field(gt=0, le=24 * 60)] = 30
    repository_megabytes: Annotated[int, Field(gt=0)] = 1024
    hosts: dict[_Host, HostSection] = {}
    folders: dict[_Name, FolderSection] = {}
    credentials: dict[_Name, CredentialSection] = {}

    def token(self, environment: Mapping[str, str]) -> str:
        """
        Return the token of the runner itself.
        """
        env = None if self.token_file else self.token_env
        return _secret(env, self.token_file, environment)

    def secrets_in_environment(self) -> frozenset[str]:
        """
        Return the names of the variables that hold access tokens.
        """
        return frozenset(
            c.token_env for c in self.credentials.values() if c.token_env
        )

    def capabilities(self, adapters: frozenset[str]) -> Capabilities:
        """
        Return what the runner tells the server: names, no paths or tokens.
        """
        return Capabilities(
            adapters=adapters,
            hosts=_offers(self.hosts),
            folders=_offers(self.folders),
            credentials=_offers(self.credentials),
        )


def load(path: Path | None, environment: Mapping[str, str]) -> Config:
    """
    Return the checked configuration. Raise ConfigError if it is wrong.

    The server's address and the token in the environment go first.
    """
    data: dict[str, Any] = {}
    if path is not None:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ConfigError(f"{path}: {error}") from error
    if server := environment.get(SERVER_ENV):
        data["server"] = server
    if TOKEN_ENV in environment:
        data.pop("token_file", None)
        data["token_env"] = TOKEN_ENV
    try:
        return Config.model_validate(data)
    except ValidationError as error:
        problems = [
            f"{'.'.join(map(str, e['loc']))}: "
            f"{e['msg'].removeprefix('Value error, ')}"
            for e in error.errors(include_input=False, include_url=False)
        ]
        where = path or "the environment"
        raise ConfigError(f"{where}: {'; '.join(problems)}") from error


def _secret(
    name: str | None, file: Path | None, environment: Mapping[str, str]
) -> str:
    if file is not None:
        try:
            secret, where = file.read_text(encoding="utf-8").strip(), str(file)
        except (OSError, ValueError) as error:
            raise ConfigError(f"can't read {file}") from error
    else:
        where = name or ""
        secret = environment.get(where, "").strip()
    if not secret or not secret.isascii() or not secret.isprintable():
        raise ConfigError(f"there is no usable token in {where}")
    return secret


def _offers(
    sections: Mapping[str, HostSection | FolderSection | CredentialSection],
) -> tuple[Offer, ...]:
    return tuple(
        Offer(name=name, spaces=section.spaces)
        for name, section in sorted(sections.items())
    )
