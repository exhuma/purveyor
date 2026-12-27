"""
The rules of spaces: who may create, see and manage them.

The library knows one permission, :data:`MANAGE`. All others belong to the
application, which names them in :class:`SpacePolicy` and decides what they
allow.
"""

import logging
import re
import uuid
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.orm import Session

from purveyor._logs import by
from purveyor.clock import Clock, utc_now
from purveyor.errors import (
    ConflictError,
    ForbiddenError,
    InvalidError,
    NotFoundError,
)
from purveyor.identity import Principal
from purveyor.spaces.models import (
    FormerSpace,
    Invitation,
    Member,
    RoleGrant,
    Space,
)
from purveyor.sync.content import delete_unused_blobs
from purveyor.texts import checked_name, checked_text
from purveyor.tokens import hash_token, new_token

#: Permission to change a space, its people and its sources.
MANAGE = "manage"

_log = logging.getLogger(__name__)

_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@dataclass(frozen=True, slots=True, kw_only=True)
class SpacePolicy:
    """
    What the application and its operator decide about spaces.

    *permissions* are the application's own permission names. *create_role*
    limits creating spaces to a role; ``None`` lets every user do it.
    """

    permissions: frozenset[str] = field(default_factory=frozenset)
    create_role: str | None = None
    invitation_lifetime: timedelta = timedelta(days=7)


class SpaceService:
    """
    Work with spaces on behalf of a user.

    The methods write to *session* but never commit: the caller ends the
    transaction. A space the user has no permission in raises NotFoundError,
    so nobody learns that it exists.
    """

    def __init__(
        self, session: Session, policy: SpacePolicy, clock: Clock = utc_now
    ) -> None:
        """
        Use *session* for all queries.
        """
        self._session = session
        self._policy = policy
        self._clock = clock

    def create(
        self, user: Principal, *, slug: str, name: str, description: str = ""
    ) -> Space:
        """
        Create a space with *user* as its first member, with all permissions.

        Raise ConflictError if *slug* is or ever was in use.
        """
        role = self._policy.create_role
        if role is not None and role not in user.roles:
            raise ForbiddenError("you may not create spaces")
        if not _SLUG.fullmatch(slug):
            raise InvalidError(
                "a short name has 1 to 63 lower-case letters, digits and "
                "hyphens, and starts and ends with a letter or digit"
            )
        now = self._clock()
        space = Space(
            slug=slug,
            name=checked_name(name),
            description=_checked_description(description),
            created_at=now,
        )
        try:
            with self._session.begin_nested():
                self._session.add(space)
                self._session.flush()
                # Looked up after adding: until then, the old space may just
                # be on its way out.
                if self._session.get(FormerSpace, slug) is not None:
                    raise ConflictError(
                        f"the short name {slug!r} belonged to a deleted space"
                    )
                member = _new_member(space, user, now)
                member.permissions = sorted(self._policy.permissions | {MANAGE})
                self._session.add(member)
        except IntegrityError as error:
            raise ConflictError(
                f"the short name {slug!r} is already in use"
            ) from error
        _log.info("Space created", extra=by(user, slug))
        return space

    def permissions(
        self, user: Principal, space_id: uuid.UUID
    ) -> frozenset[str]:
        """
        Return what *user* may do in the space, personally or through a role.
        """
        return self._permissions_by_space(user, space_id).get(
            space_id, frozenset()
        )

    def visible(
        self, user: Principal
    ) -> Sequence[tuple[Space, frozenset[str]]]:
        """
        Return the spaces *user* has a permission in, with the permissions.
        """
        permissions = self._permissions_by_space(user)
        spaces = self._session.scalars(
            select(Space)
            .where(Space.id.in_(list(permissions)))
            .order_by(Space.slug)
        )
        return [(space, permissions[space.id]) for space in spaces]

    def get(self, user: Principal, slug: str) -> Space:
        """
        Return the space, if *user* has any permission in it.
        """
        if not _SLUG.fullmatch(slug):
            raise NotFoundError(f"there is no space {slug!r}")
        space = self._session.scalar(select(Space).where(Space.slug == slug))
        if space is None or not self.permissions(user, space.id):
            raise NotFoundError(f"there is no space {slug!r}")
        return space

    def managed(self, user: Principal, slug: str) -> Space:
        """
        Return the space, if *user* may manage it, and lock it.

        The lock lasts until the end of the transaction. It keeps two
        managers from removing each other at the same time.
        """
        space = self.get(user, slug)
        self._lock(space)
        # Checked after the lock: the permission may just have been removed.
        if MANAGE not in self.permissions(user, space.id):
            raise ForbiddenError("only managers of the space may do this")
        return space

    def update(
        self,
        user: Principal,
        slug: str,
        *,
        name: str,
        description: str,
        accepts_shared_runners: bool,
    ) -> Space:
        """
        Change what a manager can set for a space.
        """
        space = self.managed(user, slug)
        space.name = checked_name(name)
        space.description = _checked_description(description)
        space.accepts_shared_runners = accepts_shared_runners
        self._session.flush()
        _log.info("Space changed", extra=by(user, slug))
        return space

    def delete(self, user: Principal, slug: str) -> None:
        """
        Delete the space with everything the library stores for it.

        Its short name can't be used again. Others may still trust it, such as
        a runner that lists the spaces allowed to use a folder.
        """
        self._session.delete(self.managed(user, slug))
        self._session.add(FormerSpace(slug=slug))
        self._session.flush()
        delete_unused_blobs(self._session)
        _log.info("Space deleted", extra=by(user, slug))

    def members(self, user: Principal, slug: str) -> Sequence[Member]:
        """
        Return the people of a space. Everyone in the space may see them.
        """
        space = self.get(user, slug)
        return self._session.scalars(
            select(Member)
            .where(Member.space_id == space.id)
            .order_by(Member.display_name, Member.subject)
        ).all()

    def role_grants(self, user: Principal, slug: str) -> Sequence[RoleGrant]:
        """
        Return the linked roles of a space.
        """
        space = self.get(user, slug)
        return self._session.scalars(
            select(RoleGrant)
            .where(RoleGrant.space_id == space.id)
            .order_by(RoleGrant.role)
        ).all()

    def set_member_permissions(
        self,
        user: Principal,
        slug: str,
        subject: str,
        permissions: Collection[str],
    ) -> Member:
        """
        Replace the permissions of a member.
        """
        space = self.managed(user, slug)
        member = self._session.get(Member, (space.id, subject))
        if member is None:
            raise NotFoundError("this person is not a member of the space")
        with self._keeping_a_manager(space):
            member.permissions = self._checked_permissions(permissions)
            if MANAGE not in member.permissions:
                self._drop_invitations_of(space, subject)
        _log.info(
            "Permissions of a member changed",
            extra=by(user, slug)
            | {
                "purveyor.member.id": subject,
                "purveyor.permissions": member.permissions,
            },
        )
        return member

    def remove_member(self, user: Principal, slug: str, subject: str) -> None:
        """
        Remove a member. Everyone may remove themselves.
        """
        if subject == user.subject:
            space = self.get(user, slug)
            self._lock(space)
        else:
            space = self.managed(user, slug)
        with self._keeping_a_manager(space):
            removed = self._session.scalar(
                delete(Member)
                .where(Member.space_id == space.id, Member.subject == subject)
                .returning(Member.subject)
            )
            self._drop_invitations_of(space, subject)
        if removed is not None:
            _log.info(
                "Member removed",
                extra=by(user, slug) | {"purveyor.member.id": subject},
            )

    def link_role(
        self,
        user: Principal,
        slug: str,
        role: str,
        permissions: Collection[str],
    ) -> RoleGrant:
        """
        Give everyone with *role* these permissions, replacing older ones.

        Nobody has to accept this: whoever hands out the role at the identity
        provider decides about the people.
        """
        role = checked_text(role, "role", longest=255, empty=False)
        space = self.managed(user, slug)
        with self._keeping_a_manager(space):
            grant = self._session.merge(
                RoleGrant(
                    space_id=space.id,
                    role=role,
                    permissions=self._checked_permissions(permissions),
                )
            )
        _log.info(
            "Role linked",
            extra=by(user, slug)
            | {
                "purveyor.role": role,
                "purveyor.permissions": grant.permissions,
            },
        )
        return grant

    def unlink_role(self, user: Principal, slug: str, role: str) -> None:
        """
        Remove the permissions that *role* gives in the space.
        """
        space = self.managed(user, slug)
        with self._keeping_a_manager(space):
            unlinked = self._session.scalar(
                delete(RoleGrant)
                .where(RoleGrant.space_id == space.id, RoleGrant.role == role)
                .returning(RoleGrant.role)
            )
        if unlinked is not None:
            _log.info(
                "Role unlinked",
                extra=by(user, slug) | {"purveyor.role": role},
            )

    def invite(
        self,
        user: Principal,
        slug: str,
        permissions: Collection[str],
        *,
        note: str = "",
    ) -> tuple[Invitation, str]:
        """
        Create an invitation and return it with its token.

        The token works once, for whoever has it, until the invitation
        expires. It can't be read again later. *note* helps the managers to
        tell open invitations apart.
        """
        space = self.managed(user, slug)
        token = new_token("inv")
        invitation = Invitation(
            space_id=space.id,
            token_hash=hash_token(token),
            note=_checked_note(note),
            permissions=self._checked_permissions(permissions),
            created_by=user.subject,
            expires_at=self._clock() + self._policy.invitation_lifetime,
        )
        self._session.add(invitation)
        self._session.flush()
        _log.info(
            "Invitation created",
            extra=by(user, slug)
            | {
                "purveyor.invitation.id": str(invitation.id),
                "purveyor.permissions": invitation.permissions,
            },
        )
        return invitation, token

    def invitations(self, user: Principal, slug: str) -> Sequence[Invitation]:
        """
        Return the invitations of a space that can still be accepted.
        """
        space = self.managed(user, slug)
        return self._session.scalars(
            select(Invitation)
            .where(
                Invitation.space_id == space.id,
                Invitation.expires_at > self._clock(),
            )
            .order_by(Invitation.expires_at)
        ).all()

    def withdraw_invitation(
        self, user: Principal, slug: str, invitation_id: uuid.UUID
    ) -> None:
        """
        Delete an invitation, so that its token stops working.
        """
        space = self.managed(user, slug)
        withdrawn = self._session.scalar(
            delete(Invitation)
            .where(
                Invitation.space_id == space.id,
                Invitation.id == invitation_id,
            )
            .returning(Invitation.id)
        )
        if withdrawn is not None:
            _log.info(
                "Invitation withdrawn",
                extra=by(user, slug)
                | {"purveyor.invitation.id": str(withdrawn)},
            )

    def invited_to(self, token: str) -> tuple[Space, Invitation]:
        """
        Return what *token* invites to, to ask the user before accepting.
        """
        found = self._session.execute(
            select(Space, Invitation)
            .join(Invitation, Invitation.space_id == Space.id)
            .where(
                Invitation.token_hash == hash_token(token),
                Invitation.expires_at > self._clock(),
            )
        ).one_or_none()
        if found is None:
            raise _invalid_invitation()
        return found[0], found[1]

    def accept_invitation(self, user: Principal, token: str) -> Space:
        """
        Make *user* a member and use up the invitation.

        Someone who is a member already keeps their permissions and gets
        those of the invitation as well.
        """
        space, invitation = self.invited_to(token)
        invitation_id = str(invitation.id)
        self._lock(space)
        # Deleting decides: of two people with one token, one gets a row.
        permissions = self._session.scalar(
            delete(Invitation)
            .where(Invitation.token_hash == hash_token(token))
            .returning(Invitation.permissions)
        )
        if permissions is None:
            raise _invalid_invitation()
        member = self._session.get(Member, (space.id, user.subject))
        if member is None:
            member = _new_member(space, user, self._clock())
            self._session.add(member)
        member.permissions = sorted({*member.permissions, *permissions})
        self._session.flush()
        _log.info(
            "Invitation accepted",
            extra=by(user, space.slug)
            | {
                "purveyor.invitation.id": invitation_id,
                "purveyor.permissions": member.permissions,
            },
        )
        return space

    def appoint_manager(
        self, admin: Principal, slug: str, *, subject: str, display_name: str
    ) -> None:
        """
        Give an abandoned space a new manager. Only admins may do this.

        The new manager appears in the list of members, so an admin can't
        enter a space unnoticed.
        """
        if not admin.is_admin:
            raise ForbiddenError("only admins may appoint a manager")
        space = self._session.scalar(
            select(Space).where(Space.slug == slug).with_for_update()
        )
        if space is None:
            raise NotFoundError(f"there is no space {slug!r}")
        member = self._session.get(Member, (space.id, subject))
        if member is None:
            person = Principal(subject=subject, display_name=display_name)
            member = _new_member(space, person, self._clock())
            self._session.add(member)
        member.permissions = sorted({*member.permissions, MANAGE})
        self._session.flush()
        _log.info(
            "Manager appointed",
            extra=by(admin, slug) | {"purveyor.member.id": subject},
        )

    def _lock(self, space: Space) -> None:
        """
        Wait for other changes to the people of *space*.

        SQLite ignores this: there, a transaction has the only write lock.
        """
        try:
            self._session.refresh(space, with_for_update=True)
        except InvalidRequestError as error:
            # Somebody has just deleted it.
            raise NotFoundError("the space was deleted") from error

    def _drop_invitations_of(self, space: Space, subject: str) -> None:
        """
        Keep a former manager from coming back with their own invitation.
        """
        self._session.execute(
            delete(Invitation).where(
                Invitation.space_id == space.id,
                Invitation.created_by == subject,
            )
        )

    def _permissions_by_space(
        self, user: Principal, space_id: uuid.UUID | None = None
    ) -> dict[uuid.UUID, frozenset[str]]:
        personal = select(Member.space_id, Member.permissions).where(
            Member.subject == user.subject
        )
        through_role = select(RoleGrant.space_id, RoleGrant.permissions).where(
            RoleGrant.role.in_(user.roles)
        )
        if space_id is not None:
            personal = personal.where(Member.space_id == space_id)
            through_role = through_role.where(RoleGrant.space_id == space_id)
        found: dict[uuid.UUID, frozenset[str]] = {}
        for query in (personal, through_role):
            for space, permissions in self._session.execute(query):
                known = found.get(space, frozenset())
                found[space] = known | frozenset(permissions)
        return found

    def _checked_permissions(self, permissions: Collection[str]) -> list[str]:
        unknown = set(permissions) - self._policy.permissions - {MANAGE}
        if unknown:
            raise InvalidError(
                f"unknown permissions: {', '.join(sorted(unknown))}"
            )
        if not permissions:
            raise InvalidError("choose at least one permission")
        return sorted(set(permissions))

    @contextmanager
    def _keeping_a_manager(self, space: Space) -> Iterator[None]:
        """
        Undo the changes in the block if nobody could manage *space* then.

        Raise ConflictError in that case. A linked role counts, although
        nobody may have it: the library can't ask the identity provider.
        """
        with self._session.begin_nested():
            yield
            self._session.flush()
            if not self._has_manager(space):
                raise ConflictError("the space needs at least one manager")

    def _has_manager(self, space: Space) -> bool:
        holders = [
            *self._session.scalars(
                select(Member.permissions).where(Member.space_id == space.id)
            ),
            *self._session.scalars(
                select(RoleGrant.permissions).where(
                    RoleGrant.space_id == space.id
                )
            ),
        ]
        return any(MANAGE in permissions for permissions in holders)


def _checked_note(text: str) -> str:
    return checked_text(text, "note", longest=200, empty=True)


def _checked_description(text: str) -> str:
    return checked_text(text, "description", longest=5000, empty=True)


def _new_member(space: Space, user: Principal, joined_at: datetime) -> Member:
    return Member(
        space_id=space.id,
        subject=checked_text(user.subject, "user id", longest=255, empty=False),
        # Nobody can correct a name from the provider here, so it is cut.
        display_name=user.display_name.replace("\0", "")[:200],
        permissions=[],
        joined_at=joined_at,
    )


def _invalid_invitation() -> NotFoundError:
    return NotFoundError("this invitation was used, withdrawn or has expired")
