"""
Paths of files inside a source.
"""

import unicodedata

from purveyor.errors import InvalidError

MAX_PATH = 500


class UnsafePathError(InvalidError, ValueError):
    """
    A path that could leave its folder or not exist on every system.

    It is a ValueError too, so that it can be raised while validating.
    """


def checked_path(path: str) -> str:
    """
    Return *path* if it is safe to use, otherwise raise UnsafePathError.

    A safe path is relative and has ``/`` between its parts.
    """
    if not 1 <= len(path) <= MAX_PATH:
        raise UnsafePathError(f"a path has 1 to {MAX_PATH} characters")
    if unicodedata.normalize("NFC", path) != path:
        raise UnsafePathError("the path is not in Unicode normal form C")
    if "\\" in path or any(unicodedata.category(c) in "CcCs" for c in path):
        raise UnsafePathError("the path contains a forbidden character")
    if any(part in {"", ".", ".."} for part in path.split("/")):
        raise UnsafePathError("the path has an empty, '.' or '..' part")
    return path
