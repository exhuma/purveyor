"""
The description of all tables of the library.

Alembic compares it with the database. Every module with tables is imported
here, because a table is only known once its module is loaded.
"""

import purveyor.runners.models
import purveyor.signin.models
import purveyor.sources.models
import purveyor.spaces.models
import purveyor.sync.models  # noqa: F401
from purveyor.database import Base

metadata = Base.metadata
