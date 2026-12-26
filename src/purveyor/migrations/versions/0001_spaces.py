"""
Add spaces, members, linked roles and invitations.
"""

import sqlalchemy as sa
from alembic import op

from purveyor.database import UtcDateTime

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    Apply the change.
    """
    op.create_table(
        "purveyor_space",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("slug", sa.String(63), nullable=False, unique=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
    )
    op.create_table(
        "purveyor_former_space",
        sa.Column("slug", sa.String(63), primary_key=True),
    )
    op.create_table(
        "purveyor_member",
        _space_id(primary_key=True),
        sa.Column("subject", sa.String(255), primary_key=True),
        sa.Column("display_name", sa.String(200), nullable=False),
        sa.Column("permissions", sa.JSON(), nullable=False),
        sa.Column("joined_at", UtcDateTime(), nullable=False),
    )
    op.create_index(
        "ix_purveyor_member_subject", "purveyor_member", ["subject"]
    )
    op.create_table(
        "purveyor_role_grant",
        _space_id(primary_key=True),
        sa.Column("role", sa.String(255), primary_key=True),
        sa.Column("permissions", sa.JSON(), nullable=False),
    )
    op.create_index(
        "ix_purveyor_role_grant_role", "purveyor_role_grant", ["role"]
    )
    op.create_table(
        "purveyor_invitation",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _space_id(nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("note", sa.String(200), nullable=False),
        sa.Column("permissions", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(255), nullable=False),
        sa.Column("expires_at", UtcDateTime(), nullable=False),
    )
    op.create_index(
        "ix_purveyor_invitation_space_id", "purveyor_invitation", ["space_id"]
    )


def downgrade() -> None:
    """
    Take the change back.
    """
    op.drop_table("purveyor_invitation")
    op.drop_table("purveyor_role_grant")
    op.drop_table("purveyor_member")
    op.drop_table("purveyor_former_space")
    op.drop_table("purveyor_space")


def _space_id(**options: bool) -> sa.Column[object]:
    return sa.Column(
        "space_id",
        sa.Uuid(),
        sa.ForeignKey("purveyor_space.id", ondelete="CASCADE"),
        **options,  # type: ignore[arg-type]
    )
