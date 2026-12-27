# The runner interface

How a runner gets work from an application (the *server*) and delivers files.
This page is for people who write or debug a runner.

- The runner always calls the server, never the other way round.
- The runner reads files and sends them. It does not interpret them.
- The server trusts nothing it receives.
- Every request except `POST /claims` can be repeated without harm.

## Requests

The application decides where the routes start, for example at `/api/runner`.
Every request carries two headers:

```text
Authorization: Bearer <runner token>
Accept: application/vnd.purveyor.runner+json; v=1.0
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
  "folders": [{"name": "team-files", "spaces": ["home"]}],
  "credentials": [{"name": "gitlab-ro", "spaces": ["platform"]}]
}
```

`folders` and `credentials` hold names and the spaces that may use them, never
a path or a token. A space must exist before it is named here. The short name of
a deleted space is never used again.

The answer has the `id` and `name` of the runner, and whether it is `shared`.

## 2. Ask for a job

`POST /claims` with `{"wait_seconds": 25}`. The answer is 201 with a job as
soon as there is one, or 204 after that time (25 seconds at most).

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

- A runner only gets jobs it has the adapter, folder and credential for.
- `credential.kind` is `none`, `runner` with a `name`, or `inline` with a
  `token`. The runner keeps such a token in memory only and never logs it.
- `limits` apply to all collections of the source together.
- `ref` can be `null`, which means the default branch.
- The runner checks its own configuration as well: it refuses a folder, a
  credential or a host that this space may not use, whatever the server says.

All further requests go to `/jobs/{id}/…?attempt={attempt}`.

## 3. Keep the job

`PUT /jobs/{id}/lease` renews the lease, and so does every other request for the
job. When it runs out, the job goes to another runner with a higher `attempt`,
and requests with the old one get 409. After three lost attempts the job fails.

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
  ]
}
```

The answer names the files to send: `{"wanted": ["docs/a.md"]}`.

- `key` has letters, digits, `.`, `_` and `-`. It has to stay the same when a
  repository is renamed.
- `version` has to change whenever the content does, such as the id of a git
  blob or a hash of the content.
- All files must belong to the one `revision`. A runner that can't list a
  collection completely leaves it out and reports a problem.
- If `known` has the present revision for this key, the runner may send
  `{"unchanged": true, "revision": "9f3c…"}` instead. The answer
  `other_revision` means that it has to list the files after all.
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
    {"code": "link_skipped", "subject": "docs/b.md", "message": "…"}
  ]
}
```

With `succeeded`, all delivered collections replace the old ones in one step.
With `complete`, collections that this job did not mention are removed; without
it they stay. With `failed`, nothing changes.
