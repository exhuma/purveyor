"""
The rules of spaces, members, linked roles and invitations.
"""

from collections.abc import Callable
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from purveyor.errors import (
    ConflictError,
    ForbiddenError,
    InvalidError,
    NotFoundError,
)
from purveyor.runners.service import RunnerService
from purveyor.spaces import (
    MANAGE,
    Invitation,
    Member,
    RoleGrant,
    Space,
    SpacePolicy,
    SpaceService,
)
from tests.conftest import FakeClock, person

ANN = person("ann")
BEN = person("ben")


@pytest.fixture(autouse=True)
def kitchen(spaces: SpaceService) -> None:
    """
    Start every test with the space "kitchen", managed by Ann.
    """
    spaces.create(ANN, slug="kitchen", name="Kitchen")


def _join(spaces: SpaceService, *permissions: str) -> None:
    """
    Make Ben a member of the kitchen.
    """
    _, token = spaces.invite(ANN, "kitchen", permissions)
    spaces.accept_invitation(BEN, token)


def _slugs(spaces: SpaceService, user_roles: tuple[str, ...]) -> list[str]:
    return [s.slug for s, _ in spaces.visible(person("eve", *user_roles))]


def test_creator_gets_all_permissions(spaces: SpaceService) -> None:
    """
    Ensure the creator of a space may do everything in it.
    """
    [(space, permissions)] = spaces.visible(ANN)
    assert space.slug == "kitchen"
    assert permissions == {MANAGE, "cook", "taste"}


def test_creating_can_be_limited_to_a_role(session: Session) -> None:
    """
    Ensure only people with the configured role may create spaces.
    """
    limited = SpaceService(session, SpacePolicy(create_role="chef"))
    with pytest.raises(ForbiddenError):
        limited.create(BEN, slug="bar", name="Bar")
    limited.create(person("ben", "chef"), slug="bar", name="Bar")


def test_short_name_is_unique(spaces: SpaceService) -> None:
    """
    Ensure a second space can't take a short name that is in use.
    """
    with pytest.raises(ConflictError):
        spaces.create(BEN, slug="kitchen", name="Another kitchen")
    assert spaces.visible(BEN) == []


@pytest.mark.parametrize(
    "slug", ["", "Kitchen", "a/b", "-a", "a-", "a b", "a\n", "a" * 64]
)
def test_bad_short_names(spaces: SpaceService, slug: str) -> None:
    """
    Ensure a short name that would break an address is refused.
    """
    with pytest.raises(InvalidError):
        spaces.create(BEN, slug=slug, name="Bar")


@pytest.mark.parametrize("slug", ["kitchen", "nowhere"])
def test_hidden_and_missing_spaces_look_the_same(
    spaces: SpaceService, slug: str
) -> None:
    """
    Ensure outsiders, admins included, can't tell that a space exists.
    """
    for outsider in (BEN, person("root", admin=True)):
        with pytest.raises(NotFoundError, match=f"there is no space '{slug}'"):
            spaces.get(outsider, slug)


def test_managing_needs_the_permission(spaces: SpaceService) -> None:
    """
    Ensure a member without the manage permission can't change the space.
    """
    _join(spaces, "cook", "taste")
    changes: list[Callable[[], object]] = [
        lambda: spaces.update(
            BEN,
            "kitchen",
            name="x",
            description="",
            accepts_shared_runners=True,
        ),
        lambda: spaces.delete(BEN, "kitchen"),
        lambda: spaces.set_member_permissions(
            BEN, "kitchen", BEN.subject, [MANAGE]
        ),
        lambda: spaces.remove_member(BEN, "kitchen", ANN.subject),
        lambda: spaces.link_role(BEN, "kitchen", "staff", ["cook"]),
        lambda: spaces.unlink_role(BEN, "kitchen", "staff"),
        lambda: spaces.invite(BEN, "kitchen", ["cook"]),
        lambda: spaces.invitations(BEN, "kitchen"),
    ]
    for change in changes:
        with pytest.raises(ForbiddenError):
            change()


def test_linked_role_adds_to_personal_permissions(
    spaces: SpaceService,
) -> None:
    """
    Ensure a member with a linked role has the permissions of both.
    """
    _join(spaces, "cook")
    spaces.link_role(ANN, "kitchen", "staff", ["taste"])
    [(_, permissions)] = spaces.visible(person("ben", "staff"))
    assert permissions == {"cook", "taste"}


def test_unlinking_a_role_ends_the_access(spaces: SpaceService) -> None:
    """
    Ensure people lose a space when their role is unlinked.
    """
    spaces.link_role(ANN, "kitchen", "staff", ["taste"])
    assert _slugs(spaces, ("staff",)) == ["kitchen"]
    spaces.unlink_role(ANN, "kitchen", "staff")
    assert _slugs(spaces, ("staff",)) == []


def test_former_manager_cannot_come_back(spaces: SpaceService) -> None:
    """
    Ensure an invitation is void once its author may no longer invite.
    """
    for end in (
        lambda: spaces.remove_member(ANN, "kitchen", BEN.subject),
        lambda: spaces.set_member_permissions(
            ANN, "kitchen", BEN.subject, ["taste"]
        ),
    ):
        _join(spaces, MANAGE)
        _, token = spaces.invite(BEN, "kitchen", [MANAGE])
        end()
        with pytest.raises(NotFoundError):
            spaces.accept_invitation(BEN, token)


def test_short_name_of_a_deleted_space_stays_taken(
    spaces: SpaceService,
) -> None:
    """
    Ensure nobody can pose as a deleted space by taking its short name.
    """
    spaces.delete(ANN, "kitchen")
    with pytest.raises(ConflictError):
        spaces.create(BEN, slug="kitchen", name="Kitchen")
    assert spaces.visible(BEN) == []


def test_number_of_spaces_for_one_person(
    session: Session, clock: FakeClock
) -> None:
    """
    Ensure nobody but an admin can fill the application with spaces.
    """
    limited = SpaceService(session, SpacePolicy(spaces_per_person=2), clock)
    limited.create(BEN, slug="bar", name="Bar")
    limited.create(BEN, slug="cellar", name="Cellar")
    limited.delete(BEN, "cellar")
    with pytest.raises(ForbiddenError, match="2 spaces"):
        limited.create(BEN, slug="attic", name="Attic")
    assert _all_slugs(session) == {"kitchen", "bar"}

    limited.create(ANN, slug="attic", name="Attic")
    root = person("root", admin=True)
    for number in range(3):
        limited.create(root, slug=f"room-{number}", name="Room")
    # The deleted one no longer counts, the other one does.
    clock.advance(timedelta(days=31))
    limited.create(BEN, slug="garden", name="Garden")
    with pytest.raises(ForbiddenError):
        limited.create(BEN, slug="shed", name="Shed")


def _all_slugs(session: Session) -> set[str]:
    return set(session.scalars(select(Space.slug)))


@pytest.mark.parametrize("kind", ["hosts", "folders", "credentials"])
def test_reserved_short_names(
    session: Session, clock: FakeClock, kind: str
) -> None:
    """
    Ensure only an admin can create a space that a shared runner trusts.
    """
    policy = SpacePolicy(reserved=frozenset({"default"}))
    reserving = SpaceService(session, policy, clock)
    runners = RunnerService(session, reserving, clock)
    root = person("root", admin=True)
    shared, _ = runners.create_shared(root, name="shared")
    own, _ = runners.create(ANN, "kitchen", name="own")
    for runner, slug in ((shared, "company"), (own, "bar")):
        runner.capabilities = {kind: [{"name": "x", "spaces": [slug, "*"]}]}
    session.flush()
    for slug in ("default", "company"):
        with pytest.raises(ForbiddenError, match="reserved"):
            reserving.create(BEN, slug=slug, name="Mine now")
        reserving.create(root, slug=slug, name="As planned")
    # Nobody can reserve names with a runner of their own.
    reserving.create(BEN, slug="bar", name="Bar")


@pytest.mark.parametrize("bad", ["a\0b", "x" * 5001])
def test_texts_that_cannot_be_stored(spaces: SpaceService, bad: str) -> None:
    """
    Ensure every text field refuses what a database would choke on.
    """
    actions: list[Callable[[], object]] = [
        lambda: spaces.create(ANN, slug="bar", name=bad),
        lambda: spaces.create(ANN, slug="bar", name="b", description=bad),
        lambda: spaces.link_role(ANN, "kitchen", bad, ["cook"]),
        lambda: spaces.invite(ANN, "kitchen", ["cook"], note=bad),
    ]
    for action in actions:
        with pytest.raises(InvalidError):
            action()
    with pytest.raises(NotFoundError):
        spaces.get(ANN, bad)


def test_odd_names_from_the_provider(spaces: SpaceService) -> None:
    """
    Ensure a person with an endless display name can still get in.
    """
    _, token = spaces.invite(ANN, "kitchen", ["cook"])
    spaces.accept_invitation(person("z" * 300, id_="z"), token)
    assert len(spaces.members(ANN, "kitchen")) == 2


def test_unknown_permissions_are_refused(spaces: SpaceService) -> None:
    """
    Ensure only permissions of the application can be given.
    """
    with pytest.raises(InvalidError, match="unknown permissions: clean"):
        spaces.link_role(ANN, "kitchen", "staff", ["clean", "cook"])
    assert spaces.role_grants(ANN, "kitchen") == []


def test_last_manager_must_stay(spaces: SpaceService) -> None:
    """
    Ensure the last manager can neither leave nor give up managing.
    """
    _join(spaces, "cook")
    with pytest.raises(ConflictError):
        spaces.remove_member(ANN, "kitchen", ANN.subject)
    with pytest.raises(ConflictError):
        spaces.set_member_permissions(ANN, "kitchen", ANN.subject, ["cook"])
    assert MANAGE in spaces.visible(ANN)[0][1]


def test_manager_may_leave_when_a_role_manages(spaces: SpaceService) -> None:
    """
    Ensure the last personal manager may leave if a linked role manages.
    """
    spaces.link_role(ANN, "kitchen", "staff", [MANAGE])
    spaces.remove_member(ANN, "kitchen", ANN.subject)
    assert spaces.visible(ANN) == []


def test_members_may_leave(spaces: SpaceService) -> None:
    """
    Ensure a member needs nobody's permission to leave.
    """
    _join(spaces, "cook")
    spaces.remove_member(BEN, "kitchen", BEN.subject)
    assert spaces.visible(BEN) == []


def test_invitation_works_once(spaces: SpaceService) -> None:
    """
    Ensure an accepted invitation gives its permissions to one person only.
    """
    _, token = spaces.invite(ANN, "kitchen", ["taste"])
    spaces.accept_invitation(BEN, token)
    [(_, permissions)] = spaces.visible(BEN)
    assert permissions == {"taste"}
    with pytest.raises(NotFoundError):
        spaces.accept_invitation(person("cat"), token)


def test_invitation_never_takes_permissions_away(spaces: SpaceService) -> None:
    """
    Ensure a manager who accepts a smaller invitation stays a manager.
    """
    _, token = spaces.invite(ANN, "kitchen", ["taste"])
    spaces.accept_invitation(ANN, token)
    [(_, permissions)] = spaces.visible(ANN)
    assert MANAGE in permissions


def test_expired_invitation(spaces: SpaceService, clock: FakeClock) -> None:
    """
    Ensure an invitation stops working after its lifetime.
    """
    _, token = spaces.invite(ANN, "kitchen", ["taste"])
    clock.advance(timedelta(days=7))
    with pytest.raises(NotFoundError):
        spaces.accept_invitation(BEN, token)
    assert spaces.invitations(ANN, "kitchen") == []


def test_withdrawn_invitation(spaces: SpaceService) -> None:
    """
    Ensure a withdrawn invitation stops working.
    """
    invitation, token = spaces.invite(ANN, "kitchen", ["taste"])
    spaces.withdraw_invitation(ANN, "kitchen", invitation.id)
    with pytest.raises(NotFoundError):
        spaces.accept_invitation(BEN, token)


def test_invitation_of_another_space_stays(spaces: SpaceService) -> None:
    """
    Ensure a manager can't withdraw the invitation of a different space.
    """
    invitation, token = spaces.invite(ANN, "kitchen", ["taste"])
    spaces.create(BEN, slug="bar", name="Bar")
    spaces.withdraw_invitation(BEN, "bar", invitation.id)
    assert spaces.invited_to(token)[0].slug == "kitchen"


def test_admin_appoints_a_visible_manager(spaces: SpaceService) -> None:
    """
    Ensure an admin can hand over a space, and members see the new manager.
    """
    root = person("root", admin=True)
    with pytest.raises(ForbiddenError):
        spaces.appoint_manager(
            BEN, "kitchen", subject=BEN.subject, display_name="ben"
        )
    spaces.appoint_manager(
        root, "kitchen", subject=BEN.subject, display_name="ben"
    )
    assert spaces.managed(BEN, "kitchen").slug == "kitchen"
    names = [m.display_name for m in spaces.members(ANN, "kitchen")]
    assert names == ["ann", "ben"]


def test_deleted_space_leaves_nothing_behind(
    spaces: SpaceService, session: Session
) -> None:
    """
    Ensure deleting a space also deletes its people, roles and invitations.
    """
    spaces.link_role(ANN, "kitchen", "staff", ["taste"])
    spaces.invite(ANN, "kitchen", ["taste"])
    spaces.delete(ANN, "kitchen")
    for table in (Member, RoleGrant, Invitation):
        assert session.scalars(select(table)).all() == []
