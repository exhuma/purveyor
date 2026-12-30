"""
What a runner can do, and for which spaces.
"""

from collections.abc import Sequence
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator

#: Stands for all spaces in an offer. No short name of a space looks like this.
EVERY_SPACE = "*"


class Offer(BaseModel):
    """
    A folder, access token or host in the configuration of a runner.

    Only the *name* is known here, never the path or the token. *spaces* are
    the short names of the spaces that may use it, or ``*`` for every space
    the runner works for.
    """

    name: str
    spaces: frozenset[str]


def _or_none(hosts: Any) -> Any:
    return () if hosts is None else hosts


class Capabilities(BaseModel):
    """
    What a runner can do, as it says itself. Without *hosts*, it reads none.
    """

    adapters: frozenset[str] = frozenset()
    #: Older runners leave this out or send null when nobody configured it.
    hosts: Annotated[tuple[Offer, ...], BeforeValidator(_or_none)] = ()
    folders: tuple[Offer, ...] = ()
    credentials: tuple[Offer, ...] = ()

    @property
    def spaces(self) -> frozenset[str]:
        """
        The short names of all spaces that may use something of the runner.
        """
        offers = (*self.hosts, *self.folders, *self.credentials)
        named = frozenset[str]().union(*(offer.spaces for offer in offers))
        return named - {EVERY_SPACE}

    def has_host(self, name: str, space: str) -> bool:
        """
        Return whether the runner reads from the host for *space*.
        """
        return _offered(self.hosts, name, space)

    def has_folder(self, name: str, space: str) -> bool:
        """
        Return whether *space* may use the folder.
        """
        return _offered(self.folders, name, space)

    def has_credential(self, name: str, space: str) -> bool:
        """
        Return whether *space* may use the access token.
        """
        return _offered(self.credentials, name, space)


def _offered(offers: Sequence[Offer], name: str, space: str) -> bool:
    return any(
        o.name == name and not o.spaces.isdisjoint({space, EVERY_SPACE})
        for o in offers
    )
