"""
The signed-in user, as the application hands it to the library.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True, kw_only=True)
class Principal:
    """
    A signed-in user.

    *subject* is the stable id from the identity provider, not a name that
    can change. *roles* are the provider's roles or groups. *is_admin* marks
    those who run the instance; it gives no access to the content of a space.
    """

    subject: str
    display_name: str
    roles: frozenset[str] = frozenset()
    is_admin: bool = False
