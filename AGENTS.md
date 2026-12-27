# AGENTS.md

Context: purveyor is a shared Python library for self-hosted web applications,
in which software teams manage spaces, members and file sources.

Read `README.md` for the purpose, the use and the commands.

## Rules

- Nothing in here knows about architecture decisions, instruction kits or any
  other content. If only one application needs it, it belongs there. When in
  doubt, leave it out.
- `manage` is the only permission the library knows. Applications name theirs
  in `SpacePolicy`.
- The tests use a made-up application, never one of the real ones.
- Every query has to work on SQLite and PostgreSQL.
- Services never commit. A change that is refused leaves nothing behind in the
  open transaction. The exception is `purveyor.signin`: its sessions and started
  sign-ins have transactions of their own.
- Never keep a transaction open while waiting for another server. SQLite has
  only one writer at a time.
- Never write a token, code or cookie to a log or an error message.
- Texts from people go through `purveyor.texts`: PostgreSQL refuses some that
  SQLite takes.
- Whoever may not see a space gets the same answer as for a missing one.
- A change to a table needs a migration in `src/purveyor/migrations/versions`.
  A released migration is never edited. Migrations never import from
  `purveyor`: they have to run unchanged while the library moves on. Use plain
  SQLAlchemy types, for example `sa.DateTime(timezone=True)` for `UtcDateTime`.
- Never publish to PyPI. A release is a git tag `vX.Y.Z`.
- Docstrings: quotes on lines of their own, at most 79 characters per line.
  Tests start theirs with "Ensure".
- Every change a user of the library notices gets a row in `changelog.in` with
  the version `unreleased`.
