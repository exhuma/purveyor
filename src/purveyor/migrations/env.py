"""
Alembic environment of the library's own tables.
"""

from alembic import context

import purveyor.sync.models  # noqa: F401  (registers all tables)
from purveyor.database import Base

context.configure(
    connection=context.config.attributes["connection"],
    target_metadata=Base.metadata,
    version_table="purveyor_version",
)
with context.begin_transaction():
    context.run_migrations()
