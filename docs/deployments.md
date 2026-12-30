# From one person to a large company

The same application can serve one person at home or many teams that do not
trust each other. This page shows what each of them needs, how a deployment
grows from one to the next, and what your application has to do for it.

## Three profiles

| | One person | Small team | Large company |
| --- | --- | --- | --- |
| Spaces | one or a few | several | many |
| Who trusts whom | one owner | everybody | only the own team |
| Sign-in | a fixed user, or identity provider | identity provider | identity provider |
| Runners | built in | built in, or one shared | shared ones and one per team |
| Tokens for repositories | stored in the application | stored in the application | in the team's runner |
| To operate | one container | one or two containers | the server, and each team its runner |

They are not modes, and there is no setting to choose one. Every deployment has
spaces, sources and runners. A small one has fewer of them, and the application
creates the first runner itself.

### One person

```mermaid
flowchart LR
    U[You] --> S
    subgraph C[One container]
        S[Application] --- B[Built-in runner]
    end
    B --> R[(Repositories<br/>and folders)]
```

You list the servers and folders to read in the configuration of the built-in
runner. Then you create a space, add the address of a repository and are done.
The application starts the runner and registers it. You never see a runner
token.

- **Sign-in:** without it, everybody who reaches the server is you. That is fine
  while the server, your browser and your agents are on one machine. If anything
  connects from elsewhere, use an identity provider, also when you are the only
  user.
- **Folders** are offered to every space with `"spaces": ["*"]`. A new space can
  use them at once.
- **Private repositories:** you enter the access token with the source. It is
  stored encrypted.

### Small team

```mermaid
flowchart LR
    A[Group A] --> S
    B[Group B] --> S
    subgraph C[Operated as one unit]
        S[Application] --- R[Built-in or<br/>one shared runner]
    end
    R --> G[(Repositories)]
```

Everybody signs in, and spaces separate the groups: a linked role gives a whole
group its permissions, an invitation adds a single person.

The built-in runner is still enough. A separate shared runner is worth it when
the server itself should not run git or reach the repositories.

### Large company

```mermaid
flowchart LR
    P[(Internal repositories)] --> H[Shared runner]
    GA[(Private to team A)] --> A[Runner of team A]
    GB[(Private to team B)] --> B[Runner of team B]
    H --> S[Application]
    A --> S
    B --> S
```

The arrows show the way of the files. A team that wants control adds its own
runner to its space:

- **Its access tokens stay with it.** The server knows only their names.
- **Its network stays closed.** The runner calls the server, never the other way
  round.
- **It decides who reads its sources.** The space can refuse shared runners, or
  a single source can name its runner.

Teams without such needs keep using the shared runners. If these reach different
servers, each one announces its hosts and only gets the jobs for them. More
runners also share the work: each job goes to the first suitable one that asks.
People take turns with the spaces they have created, so nobody holds up the
others for long with many spaces or slow sources. Spaces that an admin has
created each have their own turn. A job that no runner fits stays in the queue.

The built-in runner should be switched off here. It runs next to the server's
own secrets and in the server's network.

## Growing

Each step adds something. Spaces, sources, delivered files and addresses stay as
they are.

| Step | What you do | What stays |
| --- | --- | --- |
| Real accounts | Turn on sign-in, then hand over each space | Everything in the spaces |
| A runner on another machine | Start a shared runner, then switch off the built-in one | All sources, unless they name the old runner |
| A runner for one team | Add it to the space, then let the space refuse shared runners | The sources of the space, and all other teams |
| Tokens out of the server | Put the token into the runner and choose it in the source | The files |

A source names no runner unless somebody chooses one. That is why another runner
can take over: it needs the same kinds of source and the same hosts, and folders
and tokens of the same names.

**Handing over a space:** a fixed user is not the account you have after turning
on sign-in. An admin appoints the new manager of each
space, who then removes the old user.

### What to decide early

- **The database.** The library runs on SQLite and PostgreSQL, but does not move
  data from one to the other. SQLite takes one writer at a time and suits a
  single server process. If your application offers both, choose PostgreSQL
  when you expect many teams.
- **Who may create spaces.** By default everybody, up to ten each. `"*"` on a shared runner then
  opens a folder to everybody who can sign in. Before a deployment gets users
  who should not read it, name the spaces instead.
- **How much a space may hold.** By default, one source can deliver 200 MB, and
  all sources of a space together 600 MB. With ten spaces each, that is 6 GB per
  person. If you don't know everybody who can sign in, limit who may create
  spaces.
- **Stored tokens.** Every manager of a space can get at them by adding a
  runner. That is fine while they trust each other.

## What your application has to do

The library makes no difference between the profiles. The application keeps the
small ones simple:

- **Offer a fixed user** for deployments without sign-in: the same `Principal`
  for every request, with `is_admin=True`. It must be off by default. Say
  clearly that such a server must not be reachable from other machines.
- **Start the built-in runner** with `BuiltInRunner`, and offer a setting to
  switch it off. [The runner](runner.md) shows how.
- **Keep runners out of sight** while there is only the built-in one.
- **Let admins appoint managers** (`SpaceService.appoint_manager`). Without it,
  nobody can take over the spaces of the fixed user.
- **Make `SpacePolicy.create_role` a setting**, so that a company can limit who
  creates spaces. `spaces_per_person` is worth one as well.
- **Choose the limits** in `RunnerApi.limits` to fit your content. `Limits` has
  numbers for one source, and `full_sources` says how many times as much all
  sources of a space may have together.
- **Tell operators to limit the calls** of `POST /claims` in front of the server
  if strangers can sign in: everybody with a space can create a runner token.
- **Reserve the short names your application gives a meaning to**, such as a
  space that it creates itself, with `SpacePolicy.reserved`.

`tests/test_growth.py` takes one deployment through all three profiles.
