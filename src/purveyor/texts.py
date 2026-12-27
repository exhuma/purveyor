"""
Checks for texts that people enter.
"""

from purveyor.errors import InvalidError


def checked_text(text: str, what: str, *, longest: int, empty: bool) -> str:
    """
    Return *text* without spaces around it, if it can be stored.

    *what* names the field in the message of the InvalidError.
    """
    text = text.strip()
    if "\0" in text:
        # PostgreSQL can't store this character.
        raise InvalidError(f"{what}: contains a forbidden character")
    if len(text) > longest:
        raise InvalidError(f"{what}: at most {longest} characters are allowed")
    if not text and not empty:
        raise InvalidError(f"{what}: must not be empty")
    return text


def checked_name(name: str) -> str:
    """
    Return *name* without spaces around it, if it is a valid name.
    """
    return checked_text(name, "name", longest=200, empty=False)
