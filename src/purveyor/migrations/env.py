"""
Alembic environment of the library's own tables.
"""

from alembic import context

from purveyor.database import Base
from purveyor.spaces import models  # noqa: F401  (registers the tables)

context.configure(
    connection=context.config.attributes["connection"],
    target_metadata=Base.metadata,
    version_table="purveyor_version",
)
with context.begin_transaction():
    context.run_migrations()
