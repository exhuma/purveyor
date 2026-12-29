# Changelog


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

