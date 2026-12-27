"""
Alembic environment of the library's own tables.
"""

from alembic import context

from purveyor.tables import metadata

context.configure(
    connection=context.config.attributes["connection"],
    target_metadata=metadata,
    version_table="purveyor_version",
)
with context.begin_transaction():
    context.run_migrations()
