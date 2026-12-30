# Logs and traces

What the library reports about itself. This page is for people who operate an
application with it, and for those who build one.

The library uses Python's `logging` and the API of OpenTelemetry. It never
decides where anything goes: the application configures that. Without a
configured OpenTelemetry SDK, spans cost next to nothing and go nowhere.

Messages, attributes and span names are part of the interface. You can build
alerts on them.

## Logs

All loggers are below `purveyor`. Each message is a fixed text, and the values
are attributes of the log record (`extra`).

### Syncs and runners

| Level | Message | Attributes |
| --- | --- | --- |
| info or warning | `Sync finished` | the job, `purveyor.job.state`, `purveyor.job.duration`, `purveyor.job.problems`, `error.type` |
| warning | `Runner lost during a sync` | the job |
| warning | `Runner token refused` | |
| info | `Runner registered` | `purveyor.runner.id` |
| debug | `Sync started` | the job |

"The job" stands for `purveyor.job.id`, `purveyor.source.id`,
`purveyor.job.attempt` and, unless the runner was deleted, `purveyor.runner.id`.

- **`Sync finished`** appears once for each job and sums it up.
  `purveyor.job.state` is `succeeded` or `failed`. `purveyor.job.duration` is in
  seconds and counts from when the job was queued, so it includes the wait for a
  runner. `purveyor.job.problems` is the number of problems.
- **A failed sync is a warning**, and `error.type` is the code of its first
  problem. The exception is `superseded`: somebody changed the source, and a new
  sync is on its way.
- **`Runner lost during a sync`** names the runner that fell silent. Another one
  starts over, and `purveyor.job.attempt` is the number of its attempt. After
  three lost runners the job fails with `runner_lost`.
- **No record for a source that never syncs.** If no runner can take a job, it
  waits. Look for sources without a recent `Sync finished`.

### The runner

The runner program writes its log to the standard error output, with the
attributes at the end of each line. The built-in runner uses the output of the
application.

| Level | Message | Attributes |
| --- | --- | --- |
| info | `Registered` | `purveyor.runner.id`, `purveyor.runner.adapters`, `purveyor.runner.hosts` |
| info or warning | `Job finished` | `purveyor.job.id`, `purveyor.job.attempt`, `purveyor.job.state`, `purveyor.job.duration`, `purveyor.job.collections`, `purveyor.job.files_sent`, `purveyor.job.problems`, `purveyor.space.slug`, `purveyor.source.adapter`, `error.type` |
| warning | `Server unreachable` | `error.type`, `purveyor.wait` |
| warning | `Program git not found, so only folders are read` | |
| error | `Refused by the server` | `error.type`, `http.response.status_code`, `purveyor.wait` |
| error | `Credential unusable` | `purveyor.credential.name` |
| error | `Job broken off by an unexpected error` | the exception |
| error | `Built-in runner stopped` | `process.exit.code`, `purveyor.wait` |

- **`Job finished`** is a warning if `purveyor.job.state` is `failed`, `lost`
  (the server gave the job away or the source changed) or `abandoned` (the
  server did not answer).
- **`Registered`** has the number of servers in `purveyor.runner.hosts`. With 0,
  the runner only reads folders.
- **`Refused by the server`** with `unauthorized` means that the runner was
  deleted or has the wrong token.
- **`purveyor.wait`** is the number of seconds until the next attempt.
- **`Built-in runner stopped`** comes from the application, which starts it
  again.

### Changes by people

These are all on the level info. Each has `user.id`, who did it, and
`purveyor.space.slug`, except for shared runners, which have no space.

| Message | More attributes |
| --- | --- |
| `Space created`, `Space changed`, `Space deleted` | |
| `Permissions of a member changed` | `purveyor.member.id`, `purveyor.permissions` |
| `Member removed` | `purveyor.member.id` |
| `Manager appointed` | `purveyor.member.id` |
| `Role linked` | `purveyor.role`, `purveyor.permissions` |
| `Role unlinked` | `purveyor.role` |
| `Invitation created`, `Invitation accepted` | `purveyor.invitation.id`, `purveyor.permissions` |
| `Invitation withdrawn` | `purveyor.invitation.id` |
| `Source added`, `Source changed`, `Source removed` | `purveyor.source.id`, `purveyor.source.adapter` |
| `Runner created`, `Runner deleted` | `purveyor.runner.id` |

`purveyor.permissions` are the permissions afterwards, not only the new ones.

The library never commits. A record is written when the change is made, so it
stays in the log even if the application takes the change back afterwards. Don't
use the log as proof in an audit.

### Privacy

Logs and spans contain ids, short names of spaces, names of roles and
permissions. They never contain names of people, notes, addresses of sources,
paths of files or tokens. `user.id` and `purveyor.member.id` are what the
application passes as `Principal.subject`.

## Spans

| Span | What it covers | Attributes |
| --- | --- | --- |
| `purveyor.files.list` | Compare the list of files of a runner with what is there | `purveyor.job.id`, `purveyor.files.listed`, `purveyor.files.wanted` |
| `purveyor.sync.apply` | Make the delivered files the present ones | `purveyor.job.id`, `purveyor.source.id` |
| `purveyor.sync.on_synced` | The `on_synced` function of the application, within the span above | `purveyor.job.id`, `purveyor.source.id` |

The runner has two of its own:

| Span | What it covers | Attributes |
| --- | --- | --- |
| `purveyor.runner.job` | A whole job, from reading to the result | `purveyor.job.id`, `purveyor.job.attempt`, `purveyor.space.slug`, `purveyor.source.adapter` |
| `purveyor.runner.fetch` | Get the files of a git repository | `server.address` |

The runner sends the id of its trace along, so that the spans of the server
appear below `purveyor.runner.job`. To see that, both have to export their
spans. The runner program does not configure an OpenTelemetry SDK: start it with
`opentelemetry-instrument`. The built-in runner and the container image export
no spans.

A failed span has `error.type`. There is no span for each file, and none for a
runner that asks for work.

FastAPI adds its own span around each request, including those of runners.

## Metrics

The library has none. FastAPI already counts and times the requests of each
route, and everything about syncs can be counted from `Sync finished`. If you
need more, add it in the application, which knows the names and the system it
uses for metrics.

Leave the route `/claims` out of alerts on slow requests: a runner waits there
for up to 25 seconds until there is work.
