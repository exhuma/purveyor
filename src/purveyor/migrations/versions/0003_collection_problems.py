"""
Keep the problems of a collection with it.
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    Apply the change.
    """
    op.add_column(
        "purveyor_collection",
        sa.Column("problems", sa.JSON(), nullable=False, server_default="[]"),
    )


def downgrade() -> None:
    """
    Take the change back.
    """
    op.drop_column("purveyor_collection", "problems")
