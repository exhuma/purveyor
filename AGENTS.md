# AGENTS.md

Context: purveyor is a shared Python library for self-hosted web applications,
in which software teams manage spaces, members and file sources.

Read `README.md` for the purpose, the use and the commands.

## Rules

- Stay within "Scope" in `README.md`. Only what a space, a source or a runner
  needs to work belongs here. That several applications need something is not
  enough. When in doubt, leave it out and ask.
- Nothing in here knows about architecture decisions, instruction kits or any
  other content.
- Nothing in here signs anybody in: no cookies, sessions, login pages, identity
  providers or tokens for people and agents. The application hands over a
  `Principal`. Runner tokens are the exception, since runners belong here.
- No web routes except those for runners.
- `manage` is the only permission the library knows. Applications name theirs
  in `SpacePolicy`.
- The tests use a made-up application, never one of the real ones.
- Every query has to work on SQLite and PostgreSQL.
- Services never commit. A change that is refused leaves nothing behind in the
  open transaction.
- Texts from people go through `purveyor.texts`: PostgreSQL refuses some that
  SQLite takes.
- Whoever may not see a space gets the same answer as for a missing one.
- Log messages never change; values go into `extra`. No names, notes, addresses
  or tokens, only ids and short names of spaces. New logs and spans go into
  `docs/observability.md` and into a test: others build alerts on them.
- No metrics in here. They belong to the application.
- A change to a table needs a migration in `src/purveyor/migrations/versions`.
  A released migration is never edited. Migrations never import from
  `purveyor`: they have to run unchanged while the library moves on. Use plain
  SQLAlchemy types, for example `sa.DateTime(timezone=True)` for `UtcDateTime`.
- Never publish to PyPI. A release is a git tag `vX.Y.Z`.
- Docstrings: quotes on lines of their own, at most 79 characters per line.
  Tests start theirs with "Ensure".
- Every change a user of the library notices gets a row in `changelog.in` with
  the version `unreleased`.
