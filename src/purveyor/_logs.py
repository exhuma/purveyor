"""
Attributes that many log records have in common.
"""

from purveyor.identity import Principal


def by(user: Principal, slug: str) -> dict[str, object]:
    """
    Say who changed something in which space. Never contains names of people.
    """
    return {"user.id": user.subject, "purveyor.space.slug": slug}
