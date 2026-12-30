"""
Note who created a space, also after it was deleted, and when it had a turn.
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    Apply the change.
    """
    for table in ("purveyor_space", "purveyor_former_space"):
        op.add_column(table, sa.Column("created_by", sa.String(255)))
    op.add_column(
        "purveyor_space",
        sa.Column("last_served_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "purveyor_former_space",
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    """
    Take the change back.
    """
    op.drop_column("purveyor_former_space", "deleted_at")
    op.drop_column("purveyor_space", "last_served_at")
    for table in ("purveyor_former_space", "purveyor_space"):
        op.drop_column(table, "created_by")
