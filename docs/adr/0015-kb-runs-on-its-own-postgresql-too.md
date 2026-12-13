---
state: accepted
date: 2026-12-13
amends: [13]
areas: [kb]
---
# 0015 kb runs on its own PostgreSQL too

Date: 2026-12-13
Status: accepted; amends [0013](0013-one-postgresql-server-a-database-per-developer.md)

## Context

0013 put every kb on one team server and kept nothing on the developer's machine: "the client
connects; nothing runs locally". That leaves out two people. Someone who likes kb and has no team
cannot run it without setting up a server and an admin for one user. A developer who leaves the
team keeps their kb only as a dump that nothing on their own machine can read.

The code was close already. A `[server] host` that is a directory is a unix socket without TLS,
the schema's bootstrap skips the team's grants when there is no `kb_team` role ("this database is
not shared"), and the test suite starts a throwaway PostgreSQL on a socket with `initdb`. What was
missing was a supported way to run that PostgreSQL, and a dump that loads in both places: the
team's read policies name `kb_team`, so a dump of a team database failed to restore where that
role does not exist.

## Decision

**`kb-setup --local` gives kb a PostgreSQL of its own on the machine, for one person.** It makes a
cluster under `~/.local/share/kb/postgres`, with the data directory named after the PostgreSQL
major (`18`) and the directory above it, 0700, as the socket directory. PostgreSQL listens on no
TCP port. `pg_hba.conf` takes only `local` connections by peer authentication, and
`pg_ident.conf` maps the login user to the superuser `postgres` and to the developer's role
`kb_<handle>`: no password, no TLS, nobody but that user. The developer's role and database are
made as on the team server (the database owned by the role, the builtin `C.UTF-8` collation), and
the schema is put in place by connecting as the role. The config says `[server] local = true`,
with `host` the socket directory.

**A systemd user unit runs it through kb.** `kb-local-postgresql.service` runs `kb postgres`, a
hidden command that execs the PostgreSQL binary of the kb that is installed now, on the data
directory of that binary's major. The unit names the profile's `kb`, which an upgrade keeps, so a
garbage collection never leaves it pointing at a removed store path; without kb in the profile
`kb-setup --local` says the unit names a store path and how to fix it. A data directory of another
major is refused by name, with the way across: a `kb backup` with the old kb, the directory moved
out of `~/.local/share/kb/postgres`, then `kb-setup --local` and `kb restore` with the new one;
`kb postgres` exits 78 on it, which the unit does not restart. kb does not run `pg_upgrade`.

**Local mode has no team.** `--user`, `HANDLE:ID`, `kb search --team`, `kb admin` without
`--host` and `kb passwd` refuse with one line instead of failing on a database that is not there.

**A dump moves a kb either way.** `kb restore` loads without the dump's policies
(`pg_restore --no-policies`, PostgreSQL 18), and puts them back from the code through the
bootstrap where there is a `kb_team`. The bootstrap runs whether the load went through or not, and
the policies already on the tables are dropped just before the load, because `--clean` cannot
drop tables they depend on once the dump's own policy entries are skipped. In between, the team
reads nothing of that kb, for two reasons in turn: until the load commits, the old tables keep
row-level security with no policy left, which shows no row; once it commits, the new tables have
neither row-level security (`--no-policies` skips the dump's `ENABLE ROW LEVEL SECURITY` too) nor
the team's grant (`--no-privileges`), so the team may not select at all. The two flags hold that
window shut together, and the bootstrap gives back the grant, row-level security and the policies
in one transaction. A dump is loaded only into an empty kb; nothing is merged or renumbered.

## Consequences

- One package, two ways to run it, and the same storage code and search in both. kb never grew a
  second backend for the single user.
- A local kb depends on a PostgreSQL process and on the user's systemd session, not on the network
  or a VPN. When the unit is down the session goes without memory, as with an unreachable server.
- A major upgrade of PostgreSQL is a backup and a restore, done by hand, with the old kb still
  installed for the backup.
- The move between a team and a local kb is tested both ways, with the reader of the team server
  seeing the same rows after the round trip.
- 0013's "the client connects; nothing runs locally" now holds for the team server only.

## Alternatives considered

- **SQLite for the single user.** No process at all, but a second storage backend in the code, and
  a search measured worse on the labelled set of 0006 (30 of 47 against 37).
- **The unit naming the PostgreSQL binary's store path.** Simpler, and broken by the first
  garbage collection after an upgrade, until `kb-setup --local` runs again.
- **`trust` authentication on the socket.** Enough with a 0700 directory, but peer authentication
  keeps other local users out even when the directory's mode is changed.
- **A remote MCP server instead, reachable from anywhere.** Considered the same day and dropped:
  hook-driven clients and chat clients would still behave differently, and it was weeks of work
  for one user.
