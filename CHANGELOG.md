# Changelog


## Release 0.4.0 (2026-12-30)

Protection against misuse, for applications that let many people in.


Before you update, list the servers of your sources under `[hosts]` in

the configuration of each runner. Without that, a runner reads 
folders
only.

The tables have changed: run `upgrade` after the 
update.
`Capabilities` and `Offer` are now in 
`purveyor.runners.capabilities`.



### Changed
- ☆ **Let people and spaces take turns when they wait for the same
  runner**

  All
      spaces that one person has created share their turns. Spaces of admins
      each have their own.


### Security
- ☆ **Refuse addresses that git reads differently than the check of
  the host**

  For
      example an ssh address with ``%`` in the name of the server. International
      names of servers need their ``xn--`` form.

- ☆ **Limit how much all sources of a space can hold together**

  By default three
      times the limits of one source, so 600 MB. ``Limits.full_sources`` changes
      that. The limits of one source now also count the repositories that a job
      did not mention.

- ☆ **Stop reading a source that takes too long or gets too large for
  a runner**

  By default
      after 30 minutes, and when git needs a file of more than 1024 MB for one
      repository. ``job_minutes`` and ``repository_megabytes`` in the
      configuration of the runner change that. There are fixed limits for the
      number of paths and for the answers of GitLab.

- ☆ **Read only from servers that the configuration of a runner
  lists**

  Until now, a runner
      without ``[hosts]`` read from any server that it could reach, also in
      your own network. Add a section for each server before you update, or
      its sources stop syncing. Folders need nothing new.

- ☆ **Limit how many spaces one person can create, to 10 by default**

  Admins have no
      limit. Deleted spaces count for 30 days. ``SpacePolicy.spaces_per_person``
      changes the number.

- ☆ **Reserve the short names of spaces that a shared runner names in
  its configuration**

  Only
      admins can create such a space. An application can reserve more names with
      ``SpacePolicy.reserved``.

- Stay quick when very many requests wait for a job

## Release 0.3.0 (2026-12-29)

A listing of files no longer loads their contents.

Replace 
`file.content` with `file.open().read()`, and only for the
files that 
you need. The tables have not changed.



### Added
- Show the size of a file in the listing, as ``StoredFile.size``

### Changed
- ☆ **List the files of a source without loading their contents**

  ``files()``
      yields files without ``content``. Call ``open()`` on the files you need: it
      returns a binary stream. It raises ``NotFoundError`` if a sync has removed
      the content since the listing; list the files again then.


## Release 0.2.0 (2026-12-27)

The runner is here: a program that reads the sources.
Applications 
that start it need the extra `runner`.

The tables have changed: run 
`upgrade` after the update.



### Added
- Let runners report problems of one repository, which stay until it
  changes
- Start a built-in runner together with the application
- Read git repositories, GitLab projects and folders with the program
  ``purveyor-runner``

## Release 0.1.0 (2026-12-27)

The first release, with the server side only. The program that runs
as
 a runner is not part of it yet.

Any version before 1.0 may change 
the interface.



### Added
- Report syncs, runners and changes to spaces as logs and
  OpenTelemetry spans
- Manage spaces with members, invitations and linked roles
- Register git, GitLab and folder sources and have runners deliver
  their files

