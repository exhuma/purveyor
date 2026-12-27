# purveyor

Shared building blocks for self-hosted web applications in which teams bring
their own content. It is used by [adriano] (architecture decisions) and
[Quartermaster] (instruction kits).

People work in **spaces**. Whoever creates a space manages it, invites others
and can give permissions to everyone with a certain role at the identity
provider. The application decides what else a permission allows.

purveyor is a Python library, not an application of its own. It is in an early
stage: any version before 1.0 may change its interface.

## Install

There are no releases on PyPI. Pin a git tag instead:

```toml
dependencies = [
    "purveyor[postgresql] @ git+https://github.com/exhuma/purveyor@v0.1.0",
]
```

It needs Python 3.14 or newer, and SQLite or PostgreSQL as the database. Leave
out `[postgresql]` if you use SQLite.

## Use

Create the tables first. Their names start with `purveyor_`, so they can live
in the database of your application.

```python
>>> from purveyor.database import make_engine
>>> from purveyor.migrate import upgrade
>>> engine = make_engine("sqlite://")
>>> upgrade(engine)

```

Name the permissions of your application, and hand over the signed-in user:

```python
>>> from sqlalchemy.orm import Session
>>> from purveyor.identity import Principal
>>> from purveyor.spaces import SpacePolicy, SpaceService
>>> policy = SpacePolicy(permissions=frozenset({"read", "publish"}))
>>> ann = Principal(subject="1f3a", display_name="Ann")
>>> ben = Principal(subject="9c07", display_name="Ben")

>>> with Session(engine) as session:
...     spaces = SpaceService(session, policy)
...     space = spaces.create(ann, slug="platform", name="Platform team")
...     invitation, token = spaces.invite(ann, "platform", ["read"])
...     space = spaces.accept_invitation(ben, token)
...     session.commit()
...     for space, permissions in spaces.visible(ben):
...         print(space.name, sorted(permissions))
Platform team ['read']
>>> engine.dispose()

```

The library never commits: your application ends the transaction. When a change
is refused, it raises one of the errors in `purveyor.errors`. Their messages
can be shown to the user.

If your application uses Alembic, run `upgrade` before your own migrations and
exclude the tables that start with `purveyor_` from autogeneration.

## Sources and runners

A space takes its files from **sources**: git repositories, projects on a
GitLab server, or folders. The application does not read them itself. A
**runner** asks it for work, reads the source and delivers the files over HTTP.
A runner belongs to one space, or it is shared by all spaces that accept shared
runners.

The application includes the routes for runners and says which files it wants.
`on_synced` is called after every successful sync, and returns the problems
the application found in it. In this example, `app` is your FastAPI application:

```python
from sqlalchemy.orm import sessionmaker

from purveyor.cipher import Cipher
from purveyor.sync.content import files
from purveyor.web import RunnerApi, add_error_handler, runner_router


def on_synced(session, source):
    for file in files(session, source.id):
        ...  # take over file.path and file.content
    return []


api = RunnerApi(
    sessions=sessionmaker(engine),
    cipher=Cipher(key),  # Cipher.new_key() makes a key; keep it secret
    include=("**/*.md",),
    on_synced=on_synced,
)
app.include_router(runner_router(api), prefix="/api/runner")
add_error_handler(app)
```

A stored access token is sent to the runner that gets the job, so every manager
of a space can find it out by adding a runner. A token that other managers must
not know belongs into the configuration of a runner. A runner keeps working when
the person who added it leaves the space; delete it if they still have it.

`SourceService` and `RunnerService` manage sources and runners for the user.
[The runner interface](docs/runner-interface.md) describes what runners send.
[From one person to a large company](docs/deployments.md) shows how much of all
this a deployment needs, and how it grows.

## Sign-in

`purveyor.signin` signs people in with an identity provider (OpenID Connect)
and gives them tokens for their agents. An application on one machine can do
without, with a fixed user. [Sign-in](docs/sign-in.md) describes how to add it,
how to connect a provider and what agents may do.

## What belongs here

Only what every application with spaces needs. The library knows a single
permission, `manage`, and it never looks into the content of a space. Anything
that only one application needs stays in that application.

## Develop

```sh
uv sync --all-extras
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest
```

The tests run on SQLite and on PostgreSQL. For PostgreSQL, set
`PURVEYOR_TEST_POSTGRES_URL` to a database that the tests may wipe, such as
`postgresql://user:password@localhost:5432/purveyor_test`. Without it, those
tests are skipped.

[adriano]: https://github.com/exhuma/adriano
[Quartermaster]: https://github.com/exhuma/quartermaster
