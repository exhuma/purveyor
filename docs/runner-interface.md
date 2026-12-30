# The runner interface

How a runner gets work from an application (the *server*) and delivers files.
This page is for people who write or debug a runner. To run the one that comes
with this library, read [The runner](runner.md).

- The runner always calls the server, never the other way round.
- The runner reads files and sends them. It does not interpret them.
- The server trusts nothing it receives.
- Every request except `POST /claims` can be repeated without harm.

## Overview

The numbers in this diagram are the steps described below. The *application*
is the code that uses this library, on the same server.

```mermaid
sequenceDiagram
    participant G as Repository or folder
    participant R as Runner
    participant S as Server
    participant A as Application

    R->>S: 1. PUT /runner (what it can do)
    S-->>R: 200 id, name, shared

    loop as long as the runner lives
        R->>S: 2. POST /claims
        Note over S: queue the sources that are due,<br/>then look for a job for this runner
        alt nothing to do for 25 seconds
            S-->>R: 204
        else a job
            S-->>R: 201 job, attempt, settings, known revisions
            R->>G: read
            G-->>R: files
            loop each repository or folder
                R->>S: 4. PUT …/collections/{key} (list of files)
                S-->>R: 200 wanted paths
                loop each wanted path
                    R->>S: 5. PUT …/files/{path} (content)
                    S-->>R: 204
                end
            end
            R->>S: 6. PUT …/result (succeeded)
            Note over S: the new files replace the old ones
            S->>A: on_synced(source)
            A-->>S: problems found in the files
            S-->>R: 204
        end
    end
```

Until step 6, readers see the old files. The replacement and `on_synced` are one
transaction: if `on_synced` raises an error, the old files stay.

Step 3, renewing the lease, can happen at any time during a job.

### The states of a job

```mermaid
stateDiagram-v2
    [*] --> queued: source is due, new or changed,<br/>or somebody asks for it
    queued --> running: a runner claims it
    running --> running: lease ran out,<br/>a runner claims it again
    running --> succeeded: result "succeeded"
    running --> failed: result "failed",<br/>source was changed,<br/>or third lease ran out
    succeeded --> [*]
    failed --> [*]
```

A source has at most one queued and one running job. A job also fails if the
server can't decrypt the stored token. A failed job changes no files.
The next one is queued when the source is due again. If the source was changed,
that happens at once.

## Requests

The application decides where the routes start, for example at `/api/runner`.
Every request carries two headers:

```text
Authorization: Bearer <runner token>
Accept: application/vnd.purveyor.runner+json; v=1.1
```

A runner sends its token only over HTTPS, or to the same machine.

New optional fields raise the minor version, and both sides ignore fields they
do not know. Any other change raises the major version.

Errors look like `{"code": "conflict", "message": "…"}`. Only a malformed
address gets a 422 of a different form.

| Status | Meaning for the runner |
| --- | --- |
| 401 | The token is unknown or was withdrawn |
| 406 | The server speaks another version |
| 409 | `conflict`: the job is no longer yours, drop it. `other_revision`: see step 4 |
| 413 | Larger than allowed: end the job as failed |
| 422 | The request breaks a rule: end the job as failed |
| 5xx | Try again later, waiting longer each time |

## 1. Register

`PUT /runner`, at the start and whenever the configuration changes:

```json
{
  "adapters": ["git", "gitlab", "folder"],
  "hosts": [{"name": "gitlab.example.org", "spaces": ["*"]}],
  "folders": [{"name": "team-files", "spaces": ["home"]}],
  "credentials": [{"name": "gitlab-ro", "spaces": ["platform"]}]
}
```

`hosts`, `folders` and `credentials` hold names and the spaces that may use
them, never a path or a token. A space must exist before it is named here. Only
an admin can create a space that a shared runner names, and the short name of a
deleted space is never used again. `"spaces": ["*"]` offers
something to every space the runner works for, also to those created later.

`hosts` are the servers the runner reads repositories from, in lower case. A
port belongs to the name if the address of the source has one, as in
`git.example.org:2222`. A runner without `hosts` only gets jobs for folders.

The answer has the `id` and `name` of the runner, and whether it is `shared`.

## 2. Ask for a job

`POST /claims` with `{"wait_seconds": 25}`. The answer is 201 with a job as
soon as there is one, or 204 after that time (25 seconds at most). A new job can
take a little longer to be noticed when very many runners wait.

```json
{
  "id": "7d9c…",
  "attempt": 1,
  "lease_seconds": 120,
  "space": "platform",
  "adapter": "git",
  "settings": {"url": "https://git.example.org/a.git", "ref": "main",
               "path": "docs"},
  "credential": {"kind": "runner", "name": "gitlab-ro"},
  "include": ["**/*.md"],
  "exclude": [],
  "limits": {"file_bytes": 1048576, "collections": 500, "files": 10000,
             "total_bytes": 209715200},
  "known": {"repository": "9f3c…"}
}
```

- A runner only gets jobs it has the adapter, host, folder and credential for.
- `credential.kind` is `none`, `runner` with a `name`, or `inline` with a
  `token`. The runner keeps such a token in memory only and never logs it.
- `limits` apply to all collections of the source together. The server also has a
  limit for the whole space, and answers 413 when the job would exceed it.
- `ref` can be `null`, which means the default branch.
- The runner checks its own configuration as well: it refuses a folder, a
  credential or a host that this space may not use, whatever the server says.

All further requests go to `/jobs/{id}/…?attempt={attempt}`.

## 3. Keep the job

`PUT /jobs/{id}/lease` renews the lease, and so does every other request for the
job. When it runs out, the job goes to another runner with a higher `attempt`,
and requests with the old one get 409. After three lost attempts the job fails.

```mermaid
sequenceDiagram
    participant A as Runner A
    participant S as Server
    participant B as Runner B

    A->>S: POST /claims
    S-->>A: 201 job 7d9c, attempt 1
    A->>S: PUT /jobs/7d9c/collections/docs?attempt=1
    S-->>A: 200 wanted paths
    Note over A: hangs for more than two minutes
    B->>S: POST /claims
    Note over S: the lease ran out: drop what<br/>attempt 1 has delivered
    S-->>B: 201 job 7d9c, attempt 2
    A->>S: PUT …/files/a.md?attempt=1
    S-->>A: 409 conflict
    Note over A: drops the job
    B->>S: PUT /jobs/7d9c/collections/docs?attempt=2
    S-->>B: 200 wanted paths
```

## 4. List the files

A *collection* is one repository or folder. A git or folder source has one; a
GitLab source has one for each project. `PUT /jobs/{id}/collections/{key}`:

```json
{
  "name": "platform/docs",
  "revision": "4be1…",
  "files": [
    {"path": "docs/a.md", "version": "c2a7…", "size": 812,
     "url": "https://…", "author": "…"}
  ],
  "problems": [
    {"code": "link_skipped", "subject": "docs/b.md", "message": "…"}
  ]
}
```

The answer names the files to send: `{"wanted": ["docs/a.md"]}`.

```mermaid
sequenceDiagram
    participant R as Runner
    participant S as Server

    alt the job's "known" has the present revision
        R->>S: PUT …/collections/{key} (unchanged, revision)
        alt the server still has that revision
            S-->>R: 200 nothing wanted
        else
            S-->>R: 409 other_revision
            Note over R: lists the files after all
        end
    else new or changed
        R->>S: PUT …/collections/{key} (all files with their versions)
        Note over S: compare path, version and size<br/>with the present files
        S-->>R: 200 paths of new and changed files
    end
```

- `key` has letters, digits, `.`, `_` and `-`. It has to stay the same when a
  repository is renamed.
- `version` has to change whenever the content does, such as the id of a git
  blob or a hash of the content.
- All files must belong to the one `revision`. A runner that can't list a
  collection completely leaves it out and reports a problem.
- If `known` has the present revision for this key, the runner may send
  `{"unchanged": true, "revision": "9f3c…"}` instead. The answer
  `other_revision` means that it has to list the files after all.
- `problems` are about this collection, and optional. The server repeats them
  after every sync until the collection is listed again.
- `url` is empty or starts with `https://` or `http://`.

Paths are relative, have `/` between their parts and are in Unicode normal form
C. `..`, backslashes and control characters are refused, and so are two paths
that differ only in upper and lower case.

## 5. Send the files

`PUT /jobs/{id}/collections/{key}/files/{path}` with the bytes of the file as
the body. Nobody sees the file yet.

## 6. Finish

`PUT /jobs/{id}/result`:

```json
{
  "outcome": "succeeded",
  "complete": true,
  "problems": [
    {"code": "group_unavailable", "subject": "platform", "message": "…"}
  ]
}
```

`problems` are those that belong to no collection.

With `succeeded`, all delivered collections replace the old ones in one step.
With `complete`, collections that this job did not mention are removed; without
it they stay. With `failed`, nothing changes.

## In the code

For people who work on this library. The routes in `purveyor/web.py` check the
token and the form of a request, and commit. The rules are one level below, in
`purveyor/sync`:

| Request | Route in `web.py` | Rules |
| --- | --- | --- |
| `PUT /runner` | `register` | `Capabilities` in `runners/service.py` |
| `POST /claims` | `claim` | `claim` in `queue.py` |
| `PUT …/lease` | `renew` | `Delivery.renew` in `delivery.py` |
| `PUT …/collections/{key}` | `put_collection` | `Delivery.list_files`, or `keep` if unchanged |
| `PUT …/files/{path}` | `put_file` | `Delivery.store` |
| `PUT …/result` | `finish` | `Delivery.succeed` or `fail` |

- Every method of `Delivery` starts with `_running`. It locks the job, refuses a
  runner that has lost it, and renews the lease.
- There is no background task. `POST /claims` also queues the sources that are
  due and gives up jobs whose third lease ran out.
- A collection with a `job_id` is still being delivered. `succeed` clears the
  `job_id`, which makes it the present one.
