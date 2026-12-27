"""
Add runners, sources, sync jobs and delivered files.
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    Apply the change.
    """
    op.add_column(
        "purveyor_space",
        sa.Column(
            "accepts_shared_runners",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )
    op.create_table(
        "purveyor_runner",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _reference("space", nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("capabilities", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
    )
    _index("runner", "space_id")
    op.create_table(
        "purveyor_source",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _reference("space", nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("adapter", sa.String(20), nullable=False),
        sa.Column("settings", sa.JSON(), nullable=False),
        _reference("runner", nullable=True, ondelete="SET NULL"),
        sa.Column("credential_kind", sa.String(10), nullable=False),
        sa.Column("credential", sa.Text(), nullable=False),
        sa.Column("interval_seconds", sa.Integer(), nullable=False),
        sa.Column("next_sync_at", sa.DateTime(timezone=True), nullable=False),
    )
    for column in ("space_id", "runner_id", "next_sync_at"):
        _index("source", column)
    op.create_table(
        "purveyor_job",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _reference("source", nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        _reference("runner", nullable=True, ondelete="SET NULL"),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("problems", sa.JSON(), nullable=False),
    )
    _index("job", "source_id")
    for state in ("queued", "running"):
        _partial_unique("job", state, ["source_id"], f"state = '{state}'")
    op.create_table(
        "purveyor_collection",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _reference("source", nullable=False),
        _reference("job", nullable=True),
        sa.Column("key", sa.String(200), nullable=False),
        sa.Column("name", sa.String(500), nullable=False),
        sa.Column("revision", sa.String(200), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.UniqueConstraint("job_id", "key"),
    )
    _partial_unique(
        "collection", "current", ["source_id", "key"], "job_id IS NULL"
    )
    op.create_table(
        "purveyor_blob",
        sa.Column("sha256", sa.String(64), primary_key=True),
        sa.Column("content", sa.LargeBinary(), nullable=False),
    )
    op.create_table(
        "purveyor_file",
        sa.Column(
            "collection_id",
            sa.Uuid(),
            sa.ForeignKey("purveyor_collection.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("path", sa.String(500), primary_key=True),
        sa.Column("version", sa.String(200), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column(
            "sha256", sa.String(64), sa.ForeignKey("purveyor_blob.sha256")
        ),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("author", sa.Text(), nullable=False),
    )
    _index("file", "sha256")


def downgrade() -> None:
    """
    Take the change back.
    """
    for table in ("file", "blob", "collection", "job", "source", "runner"):
        op.drop_table(f"purveyor_{table}")
    op.drop_column("purveyor_space", "accepts_shared_runners")


def _reference(
    table: str, *, nullable: bool, ondelete: str = "CASCADE"
) -> sa.Column[object]:
    return sa.Column(
        f"{table}_id",
        sa.Uuid(),
        sa.ForeignKey(f"purveyor_{table}.id", ondelete=ondelete),
        nullable=nullable,
    )


def _index(table: str, column: str) -> None:
    name = f"purveyor_{table}"
    op.create_index(f"ix_{name}_{column}", name, [column])


def _partial_unique(
    table: str, name: str, columns: list[str], where: str
) -> None:
    op.create_index(
        f"uq_purveyor_{table}_{name}",
        f"purveyor_{table}",
        columns,
        unique=True,
        sqlite_where=sa.text(where),
        postgresql_where=sa.text(where),
    )
