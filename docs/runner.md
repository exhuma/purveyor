# The runner

A runner reads git repositories, GitLab projects and folders, and delivers their
files to an application. This page is for people who operate one.

A small deployment needs nothing from this page except the first section.
[From one person to a large company](deployments.md) helps to choose.

## The built-in runner

The application can start a runner itself. In the code of the application:

```python
from contextlib import asynccontextmanager
from pathlib import Path

from purveyor.builtin import BuiltInRunner


@asynccontextmanager
async def lifespan(app):
    with BuiltInRunner(
        sessions,  # the sessionmaker of the application
        cipher,
        "http://127.0.0.1:8000/api/runner",  # its own runner routes
        config=Path("/etc/pantry/runner.toml"),  # optional, see below
    ):
        yield
```

- It is a process of its own, and a shared runner with the name `built-in`. It
  registers itself, and starts again if it stops.
- If the application has several processes, each of them may start one.
- Its token comes from the encryption key of the application. Nobody has to know
  it.
- The machine or container needs the program `git`, and `ssh` for addresses that
  start with `ssh://`. Without `git`, the runner only reads folders.

**It reads folders and servers only when its configuration names them.** For
public repositories on GitHub, this is enough:

```toml
[hosts."github.com"]
spaces = ["*"]
```

**It gives no protection of its own.** It runs as the same user and in the same
network as the application. Use a runner on another machine when not everybody
who manages a space is trusted.

To move to another runner, start that one, switch the built-in one off and
delete it from the list of shared runners.

## A runner on its own

First create the runner in the application, and copy its token. Then write a
file `runner.toml` that says what the runner may read:

```toml
[hosts."gitlab.example.org"]
spaces = ["*"]
```

Start the container:

```sh
docker run --detach --restart unless-stopped --name runner \
  --env PURVEYOR_RUNNER_SERVER=https://pantry.example.org/api/runner \
  --env PURVEYOR_RUNNER_TOKEN=run_… \
  --volume ./runner.toml:/etc/purveyor/runner.toml:ro \
  ghcr.io/exhuma/purveyor-runner:0.3.0 --config /etc/purveyor/runner.toml
```

The log shows `Registered`, with the number of servers in
`purveyor.runner.hosts`. This runner reads the repositories on that server that
need no access token.

Without a container, install the library with the extra `runner` and start
`purveyor-runner --config runner.toml`.

Several runners share the work. Each does one job at a time.

## Configuration

A complete example. Every part is optional, except that the address of the
server has to be here or in the environment.

```toml
server = "https://pantry.example.org/api/runner"
token_file = "/run/secrets/runner-token"

# Certificates of your own, in addition to the usual ones.
ca_file = "/etc/purveyor/ca.pem"
# The host keys for ssh.
known_hosts_file = "/etc/purveyor/known_hosts"

# So much one source may cost. These are the defaults.
job_minutes = 30
repository_megabytes = 1024

# The servers to read from. The runner reads from no others.
[hosts."gitlab.example.org"]
spaces = ["*"]

[folders.team-files]
path = "/srv/team"
spaces = ["platform"]

[credentials.gitlab-ro]
token_env = "GITLAB_TOKEN"
hosts = ["gitlab.example.org"]
spaces = ["platform", "design"]

[credentials.deploy-key]
key_file = "/run/secrets/id_ed25519"
hosts = ["git.example.org:2222"]
spaces = ["design"]
```

- **`spaces`** are the short names of the spaces that may use something. `"*"`
  means every space the runner works for, also those created later.
- **Tokens are never in this file.** Name an environment variable (`token_env`)
  or a file (`token_file`). A file is read again for every job, so a new token
  needs no restart.
- **`hosts` of a credential** says where it may be sent. Without this, a space
  could have the token sent to a server of its own.
- **A host** is written in lower case, with the port if the address of the
  source has one.
- **`username`** is needed if a server wants a certain name with a token, such as
  the deploy tokens of GitLab. Otherwise any name will do.
- **`job_minutes`** is how long the runner works on one source. After that, the
  source reports `job_timeout`, and the other sources get their turn. Allow more
  if a GitLab group with hundreds of projects does not finish.
- **`repository_megabytes`** is how large the files of git may get for one
  repository. Above that, the source reports `repository_too_large`.
- **`PURVEYOR_RUNNER_SERVER` and `PURVEYOR_RUNNER_TOKEN`** in the environment go
  before `server` and `token_file`.

**Name only servers that the spaces may read.** The managers of a space choose
the addresses. A listed server that is only reachable in your own network shows
them everything that needs no access token.

**Create a space before you name it here.** A shared runner reserves the names in
its configuration: only an admin can create such a space. But that begins when
the runner registers. If somebody has already taken the name, the folder or
token is theirs to use.

A mistake in the file stops the runner at once, with a message that names it.
After a change, restart the runner.

## What it reads

| | git | GitLab | Folder |
| --- | --- | --- | --- |
| Address | `https://` or `ssh://` | `https://` | a name from the configuration |
| Reads | one repository | groups with all subgroups, and single projects | the folder with all folders in it |
| Token | with read access | with the scopes `read_api` and `read_repository` | none |

- **Only the newest commit** of the branch or tag is fetched, into a temporary
  folder that is deleted after the job. If nothing has changed, nothing is
  fetched.
- **The temporary folder** has to take one repository at a time, without the
  files that are too large anyway. Git writes an index beside the repository, so
  have room for twice `repository_megabytes`.
- **The memory:** git can need several times the size of a file to unpack a
  repository that was made to do harm. If you don't trust everybody, limit the
  memory of the container.
- **Symbolic links are not followed**, and submodules are left out. Files with
  Git LFS arrive as the small text that stands for them.
- **Redirects are not followed**, except from an address to the same one with
  `.git`. After a repository was moved, correct its address.
- **Archived and empty projects** of GitLab are left out.

### When something is missing

A runner never lets files disappear just because it can't read them.

| Situation | The files |
| --- | --- |
| The server is down, the token is refused, the folder is not mounted | stay |
| One project of several can't be read, or GitLab doesn't know the group | stay, the others are brought up to date |
| A project left the group, was archived or lacks the branch | go |
| A file was deleted, or is now too large or a link | goes |

All of this appears as a problem of the source, except what was deleted on
purpose.
