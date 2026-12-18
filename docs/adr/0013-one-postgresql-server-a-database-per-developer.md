---
state: accepted
date: 2026-12-11
supersedes: [1]
amends: [3, 4, 5, 6]
areas: [kb]
---
# 0013 One PostgreSQL server, a database per developer

Date: 2026-12-11
Status: accepted; supersedes [0001](0001-neo4j-community-is-the-canonical-store.md); amends
[0003](0003-one-database-with-scopes.md), [0004](0004-raw-cypher-read-and-write.md),
[0005](0005-records-events-and-links-in-the-graph.md) and
[0006](0006-search-stays-lexical-with-the-summary-indexed.md); amended by
[0014](0014-a-project-scope-can-be-private.md) (a project scope can be private: the policies
test a `private` flag the database writes from the scope, and the index's `personal` column is
`private`) and [0015](0015-kb-runs-on-its-own-postgresql-too.md) (kb runs on its own
PostgreSQL too: `kb-setup --local`, so "nothing runs locally" holds for the team server only);
the move (`kb migrate neo4j`) and the Neo4j driver were removed on 2026-12-18, once every
developer had moved

## Context

kb ran on a Neo4j Community of its own on every developer's machine (0001). The user's team, about
five developers, wants every kb on one server, each developer writing their own and reading every
other one, with the database itself enforcing that the others' are read-only: an agent's raw write
must not be able to damage a colleague's kb. Personal records stay the owner's alone.

Measured on the live store (2026-12-11: 2,251 records, 20,004 events, 5,355 links):

- **Neo4j Community cannot do it.** It has one user database (`SHOW DATABASES`: `neo4j` and
  `system`) and no roles (`SHOW ROLES` is refused in Community Edition): every user can do
  everything, raw writes included. Enterprise has both, under a commercial licence.
- **The graph is barely used.** Of 877 raw Cypher statements in the agents' transcripts, 828 read
  one record, 48 follow one relationship, 1 follows two, none uses a variable-length pattern;
  `kb graph` ran at most 4 times. Search is the part that pays: `kb search` 1,221 calls, beside
  `kb show` 2,721 and `kb query` 1,135.
- **Search is a tokenizer and a formula, not a database.** On the labelled set of 0006 (hit in the
  top 5, kb's default view):

| Engine | Real (47) | Paraphrases (12) |
| --- | --- | --- |
| Neo4j full-text, Lucene | 37 | 9 |
| PostgreSQL, kb's own: Lucene-like tokenizer, BM25 per field summed, one SQL query | 37 | 9 |
| PostgreSQL, BM25 per field over PostgreSQL's own tokenizer | 34 | 8 |
| PostgreSQL + pg_search (Tantivy BM25) | 34 | 3-4 |
| SQLite FTS5 bm25, the best of 9 configurations | 30 | 9 |
| MariaDB / MySQL InnoDB FULLTEXT, one index over the four fields | 23 | 2 |
| PostgreSQL full-text search, `ts_rank` | 21 | 8 |

  The whole gap between 34 and Lucene's 37 was the tokenizer. Of the candidates, PostgreSQL alone
  has row-level security besides roles, which a team server with personal records needs.
- **Cost:** about 1.4 GB of RAM per developer for two JVMs, and a backup stops the service.

## Decision

**One PostgreSQL server for the team, one database per developer.** The handle `ivan` is the
login role `kb_ivan` and the database `kb_ivan`, which that role owns and every table of which it
owns. Ids and slugs stay per database, nothing is renumbered: `[369]` is a record of your kb,
`[ivan:369]` one of ivan's (`kb show ivan:369`). Scopes stay inside a database as 0003 has them.

**Read-only to the others, enforced by the database.** Every developer's role is in the group
`kb_team`, which has `CONNECT` on every kb database and `SELECT` on its record tables, nothing
else: no write, no temporary table, no schema, no `meta` or `counters`, and no large object, which
PostgreSQL lets any connected role make (the server's superuser revokes those functions in
`template1`, which every kb database is made from). Row-level security hides the scope
`personal` from `kb_team` in every table derived from a record: `records`, `events` (whose payloads
carry old titles and bodies), `links` (a link with either end personal), and the search index
`postings` and `field_lengths`. Policies on `events` and `links` look the record up; the index rows
carry the record's scope as a `personal` column, written by the same trigger that writes them,
because a look-up per posting made a reader's search a hundred times slower (200 ms median against
4 ms, measured). The owner owns the tables, so the policies never apply to them. The search's
statistics are counted from what the reader may see: an owner's over every record, as Lucene's
were, a reader's without the personal ones. `kb_admin` has `CREATEDB` and `CREATEROLE` and nothing
else: no superuser, no `BYPASSRLS`, no membership in `kb_team`, no `CONNECT` on a kb database.
`kb admin add-user` makes a developer's role (the password generated, printed once, stored as a
SCRAM verifier computed on the client) and their database (owned by them, collation the builtin
`C.UTF-8`, so `lower()` and `\w` follow Unicode as Python's do), then puts its schema in place as
them. `kb admin remove-user` takes the login away and ends the role's sessions; the database stays,
read by the team, written by nobody. kb's own commands keep to the rule too: `kb merge` refuses to
merge a personal record into a shared one (it would move the personal history, old titles and
bodies in the events, onto a record the team reads), and `kb consolidate` proposes no such merge.

**kb's own search.** A word is `\w+(?:[.'’:]\w+)*`, lowered: underscores and a single dot,
apostrophe or colon between word characters join, a hyphen, a slash or a `+` splits, as Lucene's
StandardTokenizer does. A trigger tokenizes title, summary, body and brief on every insert and on
every change of those fields or of the scope, so a raw SQL write is indexed as it commits. A query
is the words of the query text, repeats kept, ranked by BM25 (k1 1.2, b 0.75) per field, the four
fields' scores summed: the shape of Lucene's multi-field query. There is no query syntax. The
duplicate check of `kb add` takes its candidates from the same search, over title, summary and body
(0006's calibration of the cosine stands).

**Raw access is SQL.** `kb query` runs SQL on your database, read or write, or on another's with
`--user`, in a read-only transaction. `kb show REF --field F --json` reads single fields whole,
which is what the Cypher that agents and skills embedded did. A Cypher statement is answered with
that replacement, not with a syntax error. `kb graph` is a recursive query over `links`.

**The view.** Your own database, as before. `--user HANDLE` (or `HANDLE:REF`) reads another one;
`kb search --team` asks every kb you may read and merges them by reciprocal rank (60).

**The client connects; nothing runs locally.** `kb-setup --host HOST --user HANDLE` writes the
config's `[server]` table, the password (0600) and the copy of the server's certificate, and puts
the schema in place; TLS checks the server against that copy and the name dialled
(`verify-full`). With the server out of reach the session
goes without memory, as with a dead Neo4j before: no offline copy, no sync. `kb backup` and
`kb restore` are `pg_dump` and `pg_restore` of your own database, the restore in one transaction.

**The server is set up with Nix on a plain Linux box.** `server/` is a system-manager
configuration: PostgreSQL 18 as a unit, and `kb-server` (from the kb package) for the rest:
`init` (the system user, `initdb`, a self-signed server certificate for the configured names,
valid about ten years, which every client holds a copy of, handed over with the password,
`postgresql.conf`, a `pg_hba.conf` that takes TLS with a password from the configured networks
and refuses everything else, an nftables table for PostgreSQL's port), `roles`, `backup` (every kb
database and the roles, nightly, kept 14 days) and `check` (PostgreSQL answers, disk, the last
backup, the certificate; a change of what is wrong goes to a webhook or by mail, and so does a
failed unit). Every box-specific value is in `/etc/kb-server/server.toml` on the box.

**The move.** `kb migrate neo4j` copies a developer's Neo4j store into their database once:
read-only over bolt, a JSON export kept first, every record under its id, counts per kind and link
type checked before the commit, safe to run again. The file imports `kb migrate state|nodes|journal`
are gone with the store they wrote. The Neo4j driver stays a dependency for that one command.

## Consequences

- kb depends on the network and, from home, the VPN. Office round trips measured 2-28 ms; a
  command was about 0.5 s before, 0.4 s of it Python starting.
- A search takes 4 ms (median, 10 ms p95) on the server at today's size, reader or owner, and
  11 ms (36 ms p95) with the data copied five times (11,290 records, 2.4 M postings); the
  database is 92 MB, 64 MB of it the index.
- What the database cannot hide: an event of a record the team sees may name the id of a personal
  record it was linked to (a `linked` event's target), never its title or text. A reader's search
  scores differ from the owner's for the same records, because their statistics leave out the
  personal ones. A reader can still write one kind of row in another developer's database:
`ALTER DEFAULT PRIVILEGES` for themselves, a default for objects they cannot create there; it
shows nothing, and blocking it would take an event trigger the owner's own restore could not
replay. The server's superuser sees everything; `kb_admin`, holding `CREATEROLE`, could
  give itself a developer's role, as any role-creating admin can.
- 0001 is superseded. 0003 holds inside a database, and the personal scope is now hidden by the
  server, not only by the CLI's view. 0004's raw access is SQL, still read and write, but only on
  your own kb. 0005's records, events and links are rows of three tables, the vocabulary and the
  ownership rules unchanged. 0006's search stays lexical, over the same four fields, ranked by
  kb's BM25 instead of Lucene, measured equal.
- Skills and hooks that embedded Cypher move to `kb show --field`.

## Alternatives considered

- **A shared Neo4j Community, read-only enforced by kb.** Small, and rejected: the CLI is not the
  database, and a raw write would reach a colleague's kb.
- **Neo4j Enterprise.** Roles and databases, under a commercial licence, for a graph nobody walks.
- **PostgreSQL with pg_search or its own full-text search.** 34/47 and 3-4/12, or 21/47: worse
  than Lucene, where kb's own BM25 is equal.
- **SQLite (libSQL) with FTS5.** 30/47, and no users or row-level roles for a shared server.
- **MariaDB or MySQL.** 23/47 and 2/12 with FULLTEXT; roles but no row-level security, only views
  on `CURRENT_USER()`. kb's own BM25 would rank the same there, but the tokenizer would need a
  stored procedure, and the roles stay the weaker half.
- **OpenSearch or Elasticsearch beside the database.** Lucene's search kept, at the price of a
  second service to run, secure and back up.
- **Search statistics in tables of their own, per audience.** The prototype's shape (precomputed
  document frequencies), kept up by triggers for the owner and for the team separately. Counted on
  the fly from what the reader sees they cost 3 ms at today's size and cannot drift.
