"""
The settings of each kind of source.

The server checks them when a source is saved, and the runner when it gets
the job, because it doesn't trust the server blindly.
"""

import re
from typing import Annotated, Any, ClassVar, Self
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    StringConstraints,
    ValidationError,
    model_validator,
)

from purveyor.errors import InvalidError
from purveyor.paths import checked_path

#: The server in an address: maybe a user, a name or IP address, maybe a port.
_SERVER = re.compile(
    r"([A-Za-z0-9_][A-Za-z0-9_.-]*@)?"
    r"([A-Za-z0-9_][A-Za-z0-9_.-]*|\[[0-9A-Fa-f:.]+\])"
    r"(:[0-9]+)?"
)
_ODD = re.compile(r"[\s\x00-\x1f\x7f\\]")


def _plain_url(url: str, schemes: tuple[str, ...]) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port
    except ValueError as error:
        raise ValueError("this is not a valid address") from error
    if parts.scheme not in schemes or not host:
        allowed = " or ".join(f"{scheme}://" for scheme in schemes)
        raise ValueError(f"the address must start with {allowed}")
    # An ssh address has a user name, but a password belongs to the token.
    if parts.password or (parts.username and parts.scheme != "ssh"):
        raise ValueError("the address must not contain a user or password")
    if parts.query or parts.fragment:
        raise ValueError("the address must not contain ? or #")
    # Programs disagree about odd characters: git decodes a "%", for example,
    # and would then go to another server than the one that was checked. It
    # would also read a leading hyphen as an option.
    if not _SERVER.fullmatch(parts.netloc) or _ODD.search(url):
        raise ValueError("this is not a valid address")
    return url.rstrip("/")


def _git_url(url: str) -> str:
    return _plain_url(url, ("https", "ssh"))


def _https_url(url: str) -> str:
    return _plain_url(url, ("https",))


def host_of(url: str) -> str:
    """
    Return the host in a source's address, with the port if it names one.
    """
    return urlsplit(url).netloc.rpartition("@")[2].lower()


def _folder_path(path: str) -> str:
    return checked_path(path) if path else ""


#: A branch or tag. Git would read a leading hyphen as an option.
type Ref = Annotated[
    str, StringConstraints(pattern=r"^[^\s\-:~^?*\[\\][^\s:~^?*\[\\]{0,199}$")
]
#: The path of a group or project on a GitLab server.
type NamespacePath = Annotated[
    str,
    StringConstraints(pattern=r"^\w[\w.\-]*(/\w[\w.\-]*)*$", max_length=500),
]
#: A folder inside the source. Empty means all of it.
type SubPath = Annotated[str, AfterValidator(_folder_path)]


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Whether a token makes sense for this kind of source.
    takes_credential: ClassVar[bool] = True

    path: SubPath = ""

    def host(self) -> str:
        """
        Return the host that an access token would be sent to.
        """
        return ""


class GitSettings(_Settings):
    """
    One git repository. Without *ref*, its default branch is used.
    """

    url: Annotated[str, AfterValidator(_git_url)]
    ref: Ref | None = None

    def host(self) -> str:
        """
        Return the host that an access token would be sent to.
        """
        return urlsplit(self.url).netloc.lower()


class GitLabSettings(_Settings):
    """
    Projects on a GitLab server: whole groups, single projects or both.
    """

    url: Annotated[str, AfterValidator(_https_url)]
    groups: tuple[NamespacePath, ...] = ()
    projects: tuple[NamespacePath, ...] = ()
    ref: Ref | None = None

    @model_validator(mode="after")
    def _has_scope(self) -> Self:
        if not self.groups and not self.projects:
            raise ValueError("name at least one group or project")
        return self

    def host(self) -> str:
        """
        Return the host that an access token would be sent to.
        """
        return urlsplit(self.url).netloc.lower()


class FolderSettings(_Settings):
    """
    A folder on the machine of a runner.

    *folder* is its name in the configuration of the runner.
    """

    takes_credential = False

    folder: Annotated[str, StringConstraints(pattern=r"^[^\x00-\x1f]{1,200}$")]


type SourceSettings = GitSettings | GitLabSettings | FolderSettings

ADAPTERS: dict[str, type[SourceSettings]] = {
    "git": GitSettings,
    "gitlab": GitLabSettings,
    "folder": FolderSettings,
}


def parse_settings(adapter: str, settings: dict[str, Any]) -> SourceSettings:
    """
    Return the checked settings. Raise InvalidError if they are wrong.
    """
    model = ADAPTERS.get(adapter)
    if model is None:
        raise InvalidError(f"unknown kind of source: {adapter}")
    try:
        return model.model_validate(settings)
    except ValidationError as error:
        problems = [
            f"{'.'.join(map(str, e['loc'])) or 'source'}: "
            f"{e['msg'].removeprefix('Value error, ')}"
            for e in error.errors(include_input=False, include_url=False)
        ]
        raise InvalidError("; ".join(problems)) from error
