---
state: accepted
date: 2026-12-12
amends: [3, 13]
areas: [kb]
---
# 0014 A project scope can be private

Date: 2026-12-12
Status: accepted; amends [0003](0003-one-database-with-scopes.md) and
[0013](0013-one-postgresql-server-a-database-per-developer.md)

## Context

On the team server every developer reads every other developer's kb, all of it but the scope
`personal` (0013). A developer may also keep a project there that is theirs alone, a side
project for instance, with tasks, sessions, decision records and glossary terms of its own. That
is work, not life, so it cannot live in `personal`: it needs its own scope, its own directory,
its own Odoo and git sources, and its own sessions. 0013 left that project as readable to the team
as any other.

## Decision

**A project scope can be made private, in its owner's database.** `kb scope private NAME` hides
it from the team, `kb scope share NAME` shows it again, and `kb scope add NAME PATH --private`
registers a new scope hidden from the start (the database first: with the server out of reach
nothing is written). A new scope is shared unless said otherwise. `global` is always shared and
`personal` always private; neither changes. `kb scope list` marks the private ones.

**The database keeps it, not the config.** The table `private_scopes` (scope, since) holds the
names. The owner owns it and the team has no grant on it, so a reader learns neither which scopes
are private nor how many. Every record carries a `private` flag: the trigger `records_private`
writes it before every insert and every update of the scope or of the flag itself, as `personal`
or a scope `private_scopes` names. A raw write of the flag is written again from the scope, and a
change of `private_scopes`, a raw one included, rewrites the flag of that scope's records in the
same statement (the trigger `private_scopes_changed`), so the flag never disagrees with the
scope.

**The team's policies test the flag.** 0013's `scope <> 'personal'` becomes `NOT private` on
`records`, and the look-up of `events` and `links` tests the record's flag. The search index's
`personal` column becomes `private`, copied from the record by the trigger that writes the index,
so a reader's search stays a column test per posting; `records_view` includes the flag beside the
scope its candidate filter reads. No policy, function or statistic the
team can read names a scope: the policies test a column, the functions read the table, and
PostgreSQL shows `pg_stats` of a table under row-level security to no role it applies to.

**kb's own rule follows.** `kb merge` refuses a private record (personal, or of a private scope)
into a shared one, and `kb consolidate` proposes no such merge, as 0013 had it for `personal`.

**Version 2 of the schema.** `kb-setup` brings a version-1 database up to date in one
transaction: the flag added, the index's column renamed, `records_view` made again, every flag
written from the scope.

## Consequences

- A developer hides a side project from the team with one command, and it stays a project:
  its directory, sources, sessions and view work as before. In its own sessions the project shows
  as any other.
- Privacy is per scope. A record written to `global` from a private project's session is shared,
  and so is a shared record that names the project in its text.
- A record moved from a private scope to a shared one by raw SQL takes its history with it, old
  titles and bodies in the events, as a record moved out of `personal` does.
- What the database cannot hide is 0013's list: an event of a shared record may name the id of a
  private record it was linked to, a reader's search scores leave out the private records'
  statistics, and the planner's row estimates (`pg_class`) count every record. The server's
  superuser, and anyone with the box's disk or backups, reads everything, private scopes included.
- `kb scope share` gives the team the whole scope at once, its history included.

## Alternatives considered

- **More reserved scopes like `personal`** (`personal:<project>`). The name is the project's
  directory mapping, its sources and its sessions; renaming it to hide it would move every record
  and break the sources bound to it.
- **The private list in `config.toml`.** The config is per machine and the CLI's, and a raw
  write does not read it; the policies need it in the database.
- **The names in the policies' text** (`scope NOT IN (...)`). `pg_policies` is readable by every
  role, so the team would read the names, and every change would rewrite five policies.
- **A look-up of `private_scopes` in each policy.** The team would need a grant on the table,
  names included, and a reader's search would look the scope up per posting, the cost 0013
  measured a hundred times slower.
- **A second database outside the team server** for private scopes. It would hide them from the
  box's administrators too, but kb would read two databases, with no links between them, two
  backups and two searches to merge.
