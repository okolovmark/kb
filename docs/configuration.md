# Configuration

Every key of `config.toml`, the environment variables that override it, a project's tag
vocabulary, the optional Odoo and git sources (decision records, a domain glossary and update
notes), and the key prefixes of decision records kept in kb. Back to the [README](../README.md).

`~/.config/kb/config.toml`, override with `KB_CONFIG`. Missing file = defaults; unknown keys and
wrong types are errors. `kb config init` writes this file, `kb config show` prints the effective
one:

```toml
[general]
timezone = "Asia/Manila"

[server]                                 # the team's PostgreSQL; kb-setup fills it in
host = ""                                # its name or address; a directory is a unix socket
port = 5432
user = ""                                # your handle: you are role kb_<user> in database kb_<user>
password_file = "~/.config/kb/pg-auth"   # one line, 0600; kb-setup writes it
sslmode = "verify-full"                  # TLS, the server's name checked against its certificate
sslrootcert = "~/.config/kb/server.crt"  # a copy of the server's certificate, from the admin
connect_timeout = 5                      # seconds; past them the session goes without memory
local = false                            # true: kb runs its own PostgreSQL here (kb-setup --local)

[scopes]                                 # name = absolute path; cwd inside -> that scope
# my-project = "~/projects/my-project"
# shop = ["~/projects/shop-16", "~/projects/shop-20"]   # several directories; the first is primary

[sources.odoo.default]                   # one table per Odoo: [sources.odoo.<name>]
enabled = false
url = ""                                 # https://odoo.example.com
database = ""
username = ""                            # the RPC login (may be a service account)
assignee_login = ""                      # whose tasks to pull; empty = the RPC user
password_file = "~/.config/kb/odoo-auth" # one line, 0600; one file per source
project_id = 0                           # 0 = every project
scope = ""                               # kb scope the synced tasks get, one source per scope
timeout = 10                             # seconds per RPC call

[sources.git.default]                    # one table per repo: [sources.git.<name>]
enabled = false
path = ""                                # the checkout; empty = the primary [scopes] path of scope
scope = ""                               # kb scope the records get, one source per scope
prefix = ""                              # docs/adr keyed <prefix>-ADR-<n>: KB-ADR-11; empty = none
glossary = "CONTEXT.md"                  # one term record per **Term**:; empty = none

[adr]
stale_hours = 24                         # a copy of synced decision records older is unavailable

[adr.prefixes]                           # scope = "PREFIX": kb add --kind adr issues PREFIX-ADR-<n>
# my-project = "MYP"

[calendar]
country = "PH"
extra_days_off = []                      # "YYYY-MM-DD"

[escalation.hard]      # calendar days before the deadline
whisper = 14
normal = 7
loud = 2
[escalation.age]       # working days since the anchor
whisper = 5
normal = 10
loud = 15
[escalation.window]
skips_to_backlog = 2

[index]
budget_lines = 200                       # kb index prints at most this many lines

[backup]
dir = "~/kb-backups"
```

`[server]` is where your kb lives: the team's PostgreSQL, one database per developer
([install.md](install.md), [server.md](server.md)). `kb-setup --host HOST --user HANDLE` fills in
`host` and `user` and leaves every other line of the file as it was; `user` is your handle, lower
case letters, digits and `_`, a letter first, and you are the role `kb_<user>` in the database
`kb_<user>`. A `host` that is a directory is a unix socket (no TLS); over the network
`sslmode = "verify-full"` checks the server against `sslrootcert`, a copy of the server's own
self-signed certificate the admin hands over with the password, and the name you connect by (the
server's name or its address) against the names in it. The password the admin handed over is in `password_file`, one line, 0600. When the
server cannot be reached in `connect_timeout` seconds, every command fails with one line naming the
server and the reason, and `today`, `next`, `index` and `sync odoo` print it on stderr and exit 0:
the session goes without memory until the network is back.

`local = true` is kb on its own PostgreSQL on this machine, for you alone, with no team server
(`kb-setup --local`, [install.md](install.md#on-your-own-machine)). `kb-setup --local` writes it
with `host`, the socket directory `~/.local/share/kb/postgres` written out in full, and `port`;
`password_file`, `sslmode` and `sslrootcert` are not used, since only your login user gets in, by
peer authentication over the socket. A config with `local = true` and a `host` that is not a
directory does not load. In local mode there is nobody else's kb to read: `--user`, `HANDLE:ID`,
`kb search --team`, `kb admin` without `--host` and `kb passwd` say so and stop.

The scope of every enabled Odoo source must be `global` or a `[scopes]` name, and no two enabled
sources may share one; both are checked when the config loads. A disabled source is not checked.
The same holds for the git sources, whose scope may also be `personal`; a git source bound to
`global` or `personal` names its `path`. An enabled git source reads something: a `prefix`
(`docs/adr`), a `glossary` (a file of the repository, relative, `CONTEXT.md` unless it names
another), or both; with both empty it is an error. Every key prefix (a git source's `prefix`,
an `[adr.prefixes]` value) is upper case letters and digits, a letter first, and given once:
[Decision records](#decision-records).

### Registering a project

`kb scope add NAME [PATH]` writes `NAME = "PATH"` into `[scopes]` (PATH defaults to the current
directory and is stored with `~` for your home). It changes NAME's entry and leaves every other
line and comment of the file as it was, so a hand-edited config stays readable.
- **Re-running is safe.** A directory NAME has already exits 0 and writes nothing.
- **A name that exists already** takes PATH as one more directory, after the others: its entry
  becomes an array, `NAME = ["~/projects/shop-16", "~/projects/shop-20"]`. That is how a
  project's checkout for a new version of its platform shares the scope of its old checkout:
  the same tickets, pinned rules and records from either
  ([adr/0018](adr/0018-a-project-scope-can-hold-several-directories.md)).
- **`--primary`** puts PATH first, or moves it there when NAME has it already. The first
  directory is the scope's primary: where a scope needs one path, its `.kb/tags.toml` and the
  checkout of a [git source](#git-sources) without a `path`, it is the primary's.
- **`--force`** makes PATH NAME's one directory: the entry is rewritten to `NAME = "PATH"`.
- **A directory that already belongs to another scope** exits 6, with `--force` or without: a
  directory belongs to one scope, and renaming a scope would leave its records behind, so do
  that by hand.
- **Reserved names:** `global`, `personal` and `all` are kb's own and cannot be taken.

`kb scope remove NAME PATH` takes PATH out of NAME's directories (a directory deleted from disk
too); the others stay in their order, the next one becoming the primary when PATH was it, and
the entry is written as a string again once one is left.
- **Re-running is safe.** A PATH that is not NAME's exits 0 and writes nothing.
- **NAME's only directory** exits 6: a scope keeps one. Taking a scope out of `[scopes]` would
  leave its records and sources behind, so do that by hand.
- **A NAME not in `[scopes]`** exits 2.

The array is written only while a scope has more than one directory, so a config whose scopes
have one each reads the same to any kb. kb 1.1.0 is the first to load an array; 1.0.1 and
older do not ([Upgrade](install.md#upgrade)).

`kb scope list` prints every scope with its directories, one line each, the scope's name on the
first, which is the primary (marked `(primary)` when there are others); it marks a directory
that no longer exists, and a scope you made private (`kb scope private NAME`, or
`kb scope add NAME PATH --private`). Which are private is your database's, not the config's, so
with the server out of reach the list says it does not know
([model.md](model.md#private-projects)). Privacy is the scope's: it covers every directory. Under
`--json` each scope has `path` and `exists` of its primary, and `dirs`, every directory with its
`path` and `exists`.
`kb scope which [PATH]` prints the scope a directory is in (the longest matching directory wins,
of whichever scope, the same rule every command uses for the current directory) and exits 3 when
it is in none, which is how a project's session hook can tell that the project is not registered
yet.

`kb scope adr NAME PREFIX` gives the scope NAME its [decision record](#decision-records) key
prefix: `NAME = "PREFIX"` in `[adr.prefixes]`, for a project in kb mode. With `--git` it writes
the [git source](#git-sources) `[sources.git.NAME]` instead (`enabled = true`, `scope = "NAME"`,
`prefix = "PREFIX"`; a `path` already in the table stays, none means the scope's own checkout),
for a project in git mode. A project's setup script runs it after `kb scope add`, so the
developer never edits the file for it.
- **Re-running is safe.** The same prefix again exits 0 and writes nothing.
- **NAME must be a scope already.** A NAME missing from `[scopes]`, or a prefix kb cannot take
  (upper case letters and digits, a letter first), exits 2.
- **Another prefix for NAME** exits 6: the keys of its records would change. `--force` rewrites it.
- **The other mode** (a `--git` for a scope in `[adr.prefixes]`, or the reverse) exits 6, even
  with `--force`: change that by hand.
- **A prefix another source holds** exits 6 and writes nothing: the file is written only when it
  loads with the change.
- **A git source without a prefix** (one `kb scope glossary` wrote) keeps no decision records:
  `kb scope adr NAME PREFIX` takes a prefix in kb beside it, `--git` adds the prefix to it.

`kb scope glossary NAME [--file CONTEXT.md]` makes the scope NAME read its
[domain glossary](#the-glossary) from its repository: the git source `[sources.git.NAME]`,
`enabled = true`, `scope = "NAME"`, `glossary = "FILE"`. A `prefix` and a `path` already in the
table stay as they are, so a project in git mode keeps its decision records and a project in kb
or Odoo mode gets a source that reads the glossary alone.
- **Re-running is safe.** The table reading that file already (a table without `glossary` reads
  `CONTEXT.md`) exits 0 and writes nothing; another `--file` rewrites the line.
- **NAME must be a scope already**, and FILE a path inside the repository (relative, no `..`):
  exit 2 otherwise.
- **Another enabled git source bound to NAME** exits 6 and writes nothing: one source per scope.

## Environment

- `KB_CONFIG` — the config file to read instead of `~/.config/kb/config.toml`.
- `KB_PG_BIN` — the directory `pg_dump` and `pg_restore` are taken from (`kb backup`,
  `kb restore`); the package's wrapper sets it.
- `KB_TODAY=YYYY-MM-DD` — overrides today's date (what would the standup say on Monday?). Events
  written under it carry that date too, at the real time of day.
- `KB_SESSION=<id>` — tags every event the process writes with that session id, and decides which
  session record a write belongs to (see [model.md](model.md)).
- `CLAUDE_CODE_SESSION_ID=<id>` — read, never set by kb: Claude Code exports it into every command
  it runs, and a write with no `KB_SESSION` belongs to the session carrying it (see
  [model.md](model.md)).

When the server cannot be reached every command fails with one line, `kb server <host>:<port>,
database kb_<you>: <reason>`, within `[server] connect_timeout`; `today`, `next`, `index` and
`sync odoo` print it on stderr and exit 0.

## .kb/tags.toml

A project's area tags, in its repository: `<[scopes] path>/.kb/tags.toml`, at the primary
directory of a scope with several. The project owns the file and changes it like code; kb only reads it, and `kb tags init` writes a seed when there is
none.

```toml
[areas]
billing = "invoices, bills and their payment terms"
export = "the nightly export and its cron"
```

- One `[areas]` table, `name = "description"`. Anything else is an error naming the file, and
  every `add` in that scope fails until it is fixed.
- Names are lower case letters, digits, `_` and `-`, starting with a letter or digit. A name may
  repeat a built-in area (the file's description wins), never a type tag.
- Without the file a project scope has the built-in areas only. `global` and `personal` never
  read one.

What the tags mean and which commands check them: [model.md](model.md#tags).

## Raw SQL

`kb query "<sql>" [-p K=V ...] [--user HANDLE]` runs SQL on your database, read or write: one
JSON object per row on stdout, `rows: N` on stderr for a write. A parameter is `%(K)s` in the
statement; a `V` that parses as JSON is passed as JSON, otherwise as a string. With `--user` it
reads another developer's database in a read-only transaction, where their private records,
personal and of their private projects, are not there at all. The tables are in [model.md](model.md#the-tables). A Cypher statement is
answered with the replacement: for one field of one record, `kb show REF --field F --json`.

```sh
kb query "SELECT id, title FROM records WHERE external_id = %(k)s" -p k=SHOP-1700
kb query "SELECT kind, count(*) FROM records WHERE archived_at IS NULL GROUP BY kind"
kb query "UPDATE records SET summary = 'one line' WHERE id = 412"   # rows: 1 on stderr
```

## Odoo sources

One table per Odoo server, `[sources.odoo.<name>]`, each bound to one kb scope. A source takes
every key it leaves out from the defaults above. Two servers for two projects:

```toml
[scopes]
shop = "~/projects/shop"
warehouse = "~/projects/warehouse"

[sources.odoo.shop]
enabled = true
url = "https://odoo.shop.example.com"
database = "prod"
username = "rpc-service"          # the RPC login, a service account will do
assignee_login = "me@example.com" # whose open tasks to pull; empty = the RPC user
project_id = 12                   # 0 = every project the user is assigned in
scope = "shop"

[sources.odoo.warehouse]
enabled = true
url = "https://erp.warehouse.example.org"
database = "main"
username = "me@example.org"
password_file = "~/.config/kb/odoo-auth-warehouse"
scope = "warehouse"
```

```sh
(umask 077; printf '%s\n' 'the-password' > ~/.config/kb/odoo-auth)
(umask 077; printf '%s\n' 'the-other-password' > ~/.config/kb/odoo-auth-warehouse)
cd ~/projects/shop && kb sync odoo
```

Every source reads its own `password_file`; the default path suits one source only, so a second
source names a file of its own. A flat `[sources.odoo]` table, the form before named sources,
still loads: as the one source `default`.

`kb sync odoo` syncs the enabled source bound to the scope of the current directory (the same
rule as every other command), so the session hook of each project pulls that project's Odoo and
no other. Outside every scope, or in a scope no enabled source is bound to, it prints nothing
and exits 0. `--scope S` syncs the source bound to `S` instead (it says so on stderr when there
is none), and `--all` syncs every enabled source, one after the other; a source bound to `global`
syncs only through these two. With more than one source enabled, each line names its source:
`odoo (warehouse): 4 open tasks, …`. Under `--json` a sync prints the result of its source with
`source` and `scope`; `--all` prints `{"sources": [...]}`, a failed source as `{"source",
"scope", "error"}`. Reasoning: [adr/0010](adr/0010-one-odoo-source-per-scope.md).

A sync logs in over JSON-RPC (`common.login`; with `assignee_login` set a `res.users`
`search_read` on that login gives the uid, else the RPC user's own; then `object.execute_kw` on
`project.task`: `fields_get` on the optional fields, `search_read` with
`[["user_ids","in",[uid]],["is_closed","=",false],"|",["stage_id","=",false],["stage_id.fold","=",false]]`
plus `project_id` when set (from Odoo 17 `is_closed` is the task's state alone and a move into a
folded stage keeps the state, so a task in a folded stage counts as closed too), and where the task
has `question_ids`, a `search_read` of `project.task.question` rows in state `open` for those
tasks).

Every Odoo gives `id`, `name`, `stage_id`, `date_assign`, `date_deadline` and `create_date`. The
optional fields are read only where `fields_get` lists them, since a `search_read` naming a field
the model lacks fails as a whole; an Odoo without them syncs as before. `parent_id`,
`depend_on_ids` and the hours (`allocated_hours` from Odoo 17, `planned_hours` before) are fields
of the core project app, so any Odoo brings links and estimates; the rest come with OCA project_key and an AI-driven project module:

| Odoo field | On the kb record |
| --- | --- |
| `key` (OCA project_key) | the key in the title and `external_id`; else the id |
| `module_names` (technical names, `, `-separated) | an area tag per module whose name is an area of the scope's vocabulary; a module without one is skipped, never added |
| `task_type` | `bug` and `feature` become the type tags of the same name; the other types have none |
| `parent_id` | `PART_OF` from the task to its parent |
| `depend_on_ids` (blocked by) | `BLOCKS` from each blocker to the task |
| `allocated_hours`, else `planned_hours` | `estimate`, hours; none at 0 |
| `brief` (a computed Markdown text) | `brief`, shown by `kb show` and searched by `kb search` |
| `question_ids` (presence only) | `open_questions`: the task's question rows in state `open` |

Where the task has `decision_record_ids` (asked for presence only, in the same `fields_get`),
the Odoo has decision records, and the sync reads them too, every one of the source's project
whoever wrote it (every project's at `project_id = 0`): a `search_read` of
`project.decision.record` for `key`, `name`, `state`, `date_accepted`, `task_ids`,
`module_names`, `superseded_by_id`, `amends_ids` and `write_date`, then a `read` of
`body_markdown` for the records whose id or `write_date` differs from the one kb stored, and a
`search_read` of `project.task` for the keys of their tasks (with `active_test` off; a task the
user may not read keeps its id). An Odoo without the model syncs its tasks as before and says
nothing more. The decision records get a line of their own,
`odoo: 12 decision records, 1 new, 2 updated, 1 archived`, and `decisions` under `--json`.

| Odoo field | On the `adr` record |
| --- | --- |
| `key`, `name` | `external_id`, what the record is matched by, and the title `<key> <name>` |
| `state` | `state`; superseded and retired are archived, draft and accepted live |
| `date_accepted` | `accepted_on` |
| `body_markdown` | the body, refreshed whenever Odoo's changes |
| `task_ids` | `task_keys`: the tasks' keys |
| `module_names` | an area tag per module whose name is an area of the scope's vocabulary, as a task's |
| `superseded_by_id` | `SUPERSEDES` from the replacement to the record |
| `amends_ids` | `RELATED` from the record to each record it amends |

What this means for the records, and what kb refuses to write on them:
[model.md](model.md#decision-records).

`kb sync odoo --dry-run` runs the whole sync in a transaction it rolls back and prints what it
would do, record by record: `new <title>: <what it arrives with>`, `[id] <key>: <change>; ...`,
`[id] <key>: closed in Odoo` (`dry_run: true` and `changes` under `--json`). It writes nothing, a
failure included.

### Another Odoo behind a source

A sync closes the tasks its answer leaves out, so an answer of the wrong Odoo or project would
close them all. The status record of a source keeps where its records came from: `url`,
`database`, `project` (with `project_id` set: the project's `key`, else its name) and the user
whose tasks they are. A sync refuses an answer, writes nothing but the failure, and says why, when:

- the url, the database or the project is not what it was;
- it has none of the live decision records kb holds, or none of the open tasks (from two on: the
  last one may well be closed). Open tasks that are all gone are taken when a decision record kb
  holds is in the answer, or when the source and the user are those of before and the answer has
  other tasks in it, but not when the ids have just become those of another database;
- the project of `project_id` cannot be read and the answer is empty, also for one task.

```text
kb sync odoo: refused, this looks like another Odoo or project: project was SHOP, is OTHER. …
```

A move to a new database, or a project renamed that has no key, is a change you mean:

```sh
kb sync odoo --dry-run      # the reasons, then what taking the answer would do, record by record
kb sync odoo --new-source   # take it; from here on it is the source the next syncs compare with
```

While a sync is refused, tie a record to a task by its key (`kb promote <id> SHOP-12`), not by a
bare id: which database that id belongs to is only known once the answer is taken.

Tasks and decision records are matched by their key, so they keep their kb records when a new
database gives them other ids. A sync sees that the ids are new ones by the records it finds by
their key: a record filed under a bare id of the old database is then matched to no task and stays
untracked. An Odoo without project keys has nothing but the ids: after a move that changes them,
the dry run shows one task taking another's record.
Reasoning: [adr/0019](adr/0019-a-sync-refuses-another-odoos-answer.md).

A source owns the Tasks with `source = odoo` in its scope and no others: what one sync matches,
closes and reports below stays inside its scope, so two sources never touch each other's records,
even where their servers hand out the same numeric id. A record moved to another scope leaves its
source behind.

A row matches every existing Task with `source = odoo` in the source's scope whose `external_id`
is its `key` or its numeric id (a migrated `[odoo:NNN]` item; several items may point at one
ticket); each gets the update and its `external_id` normalised to the key. A new row becomes a Task
in the source's scope: title `<key> <name>` (cut to 120 chars), body = the form URL (written once;
later only that first line changes, when the task's id or the source's `url` does), `stage`, `soft`
schedule with `due = date_deadline` when set (else `age`), `anchor = date_assign` (fallback
`create_date`, both read as UTC and turned into a kb-timezone date), `days = work`. On later runs only `sched`, `due`, `anchor`, `stage`, the tags from modules
and type, `brief`, `estimate` and `open_questions` are refreshed, and the title only on records the
sync itself created (`origin = odoo-sync`) and nobody edited: a migrated, promoted, hand-added or
edited record keeps its title forever, and its body is the user's (the brief lives beside it).

Tags: the sync adds the tags its row maps to and remembers in `odoo_tags` the ones it added; a
tag in `odoo_tags` Odoo no longer names is taken away. A tag added by hand is never taken away,
even when Odoo named it too, and one the sync added and the user took off comes back while Odoo
names it.

Links: the parent and the blockers are drawn only between tasks of the result (my open tasks): a
blocker assigned to someone else, or closed, has no record to link. The edges carry
`origin: odoo-sync`; one is removed when Odoo drops the link while both tasks are still in the
result. An edge to a task gone from the result stays (the sync cannot tell a dropped link from a
closed task), and one drawn by hand is never touched. A task an open task blocks is silent
([model.md](model.md#schedules-and-urgency)), so `kb today` and `kb next` leave it out until its
blockers are done.

Every matched or created record gets `synced_at`; a record with `synced_at` that vanishes from the
result gets a `done` event `closed in Odoo`. Odoo-sourced records of the scope the sync has never
seen (promoted, migrated) are left alone and listed as `n untracked odoo records (not in the result
set): <up to 8 ids, … and N more>` when their number differs from the previous run (the count lives
in the Meta node). A row the mapping rejects (no dates) is skipped and named in the summary; its
records stay as they are, neither refreshed nor closed.

Each source's outcome lands in its own `(:Meta {name: "odoo_sync:<name>"})`: `at`, `ok`, `error`,
`count` (kept from the last good run when the failure came before any row was fetched), `url`,
`database` and `project` ([another Odoo](#another-odoo-behind-a-source)), `ok_at`
(the last successful run, which a failure keeps: the time of the copy kb holds), and from a
successful run `decision_model` (whether the Odoo has `project.decision.record`) and `decisions`
(how many records of the project it gave; absent without the model). A failure prints one line on
stderr, the next source still runs, and the exit is 0; `kb today` then starts with
`Odoo: sync failed at <at>, data as of <ok_at>: <error>` (`Odoo (<name>): …` with more than one
source enabled; `data as of an earlier sync` for a status from before `ok_at` was kept). It shows the status of the source bound to the scope it shows, and of every enabled
source outside every scope; under `--json`, `odoo` is the status of the one source the view
shows and `odoo_sources` lists every one. The single `(:Meta {name: "odoo_sync"})` of the
configs before named sources is read as the status of the source `default` until that source's
first sync renames it; under any other name it is ignored. A source renamed in the config starts
a status record of its own and keeps its records, which belong to its scope, not its name.

A matched record that was closed with `kb done` while Odoo still lists the task is reopened by the
next sync: `done` cannot silence an Odoo task, `snooze` or `archive` can. An unchanged row moves
`synced_at` only, never `updated_at`. The password file must be mode 0600 or 0400; a FUSE or exFAT
mount (a synced Drive folder) refuses chmod, so keep it on a local filesystem.

## Git sources

One table per repository, `[sources.git.<name>]`, each bound to one kb scope: the decision
records of a project in git mode (with a `prefix`), the project's
[domain glossary](#the-glossary) (with a `glossary`, `CONTEXT.md` by default) and its
[update notes](#update-notes) (`.kb/updates`, read by every source). Keys a table leaves out
come from the defaults above. `kb scope adr NAME PREFIX --git` and
`kb scope glossary NAME` write one for you ([Registering a project](#registering-a-project)).

```toml
[scopes]
kb = "~/projects/kb"
shop = "~/projects/shop"

[sources.git.kb]
enabled = true
scope = "kb"          # path left out: the scope's [scopes] path, its primary one
prefix = "KB"         # KB-ADR-11 for docs/adr/0011-<slug>.md; CONTEXT.md read too

[sources.git.shop]
enabled = true
scope = "shop"        # no prefix: its decision records live elsewhere (Odoo, kb)
glossary = "docs/glossary.md"
```

`kb sync git` syncs the enabled source bound to the scope of the current directory, with the
same `--scope`, `--all`, `--dry-run` and `--json` as `kb sync odoo`: outside every scope, or in
a scope no git source is bound to, it prints nothing and exits 0, so a project's session hook
can run it beside `kb sync odoo`. Per source it reads the decision records first, then the
glossary, then the update notes, in one transaction, and prints a line for each:
`git: 11 decision records, 1 new, 0 updated, 0 archived` when the source has a prefix,
`git: 16 terms, 1 new, 2 updated, 0 archived` when it has a glossary and
`git: 3 update notes, 1 new, 0 updated, 1 closed, 0 archived` when the repository has notes or
the sync changed an update task (`git (<name>): …` with more than one source enabled), with
`skipped: <what> (<why>); …` after the counts when something was skipped and, on the terms line,
`warnings: …` when the file holds lines kb could not read. A source with a prefix whose
repository has no glossary file prints the decision record line alone, until the missing file
archives terms; without a prefix the terms line ends in `no CONTEXT.md at origin/main`. Under
`--json` the decision records' counts stay at the top level, the terms' are under `terms` (with
`warnings` and `missing`) and the update notes' under `updates` (`count`, `created`, `updated`,
`closed`, `archived`, `skipped`, `changes`). A failure is one line on stderr, the next source
still runs, and the exit is 0.

The sync reads the files with git itself, at `origin/<default branch>` as the checkout last
fetched it: the default branch is `refs/remotes/origin/HEAD`, which a clone sets (`git remote
set-head origin --auto` sets it on a checkout that lacks it). It never reads the working tree, a
local commit or another branch, and fetches only with `--fetch`: `git fetch --quiet origin
<default branch>` in the checkout first, at most 10 seconds and never a prompt for credentials.
A failed fetch is one line on stderr, `kb sync git: fetch failed, reading what the checkout has:
<why>`, the sync goes on, and the exit stays 0; under `--json` each source carries
`fetch: {ok, error}`. Each Markdown file directly under `docs/adr`
whose name starts with its number (`0011-<slug>.md`) is a record, `<prefix>-ADR-<number>`; a
README or a template is not. The title is the first `#` heading without its number (the slug's
words without a heading), the body what follows it. The front matter, between the first two
`---` lines:

```yaml
---
state: accepted          # draft | accepted | superseded | retired; required
date: 2026-12-10         # the day it was accepted: accepted_on
supersedes: [5]          # the records this one replaces: SUPERSEDES from this one
amends: [0009-the-odoo-sync.md]   # RELATED from this one; a number, a file name or a key
modules: [sale_stock]    # module names: an area tag each, where the name is an area
areas: [kb]              # area tags of the scope's vocabulary, for repos without modules
tasks: [SHOP-1204]       # task keys: task_keys
---
```

kb reads a flat mapping: `key: value`, `key: [a, b]` and `key:` followed by `- item` lines,
with `#` comments. A file without a known `state`, with a front matter kb cannot read or a key
it does not know, or whose number another file has too, is skipped and named; its record, if
it has one, stays as it is. A file gone from the branch archives its record (`gone from
origin/main`).

### The glossary

A project keeps its domain language in a Markdown file of its repository, `CONTEXT.md` at the
root by default: the canonical terms, what each means, and the words to avoid. The file is the
truth and changes in the same pull requests as the code; kb reads it at the default branch,
like `docs/adr`, into one read-only record of kind `term` per term, so `kb context` and
`kb search` hand an agent a task's terms
([model.md](model.md#glossary-terms), [adr/0012](adr/0012-the-glossary-stays-in-git-and-kb-reads-it-per-term.md)).

```markdown
# Shop Domain Language

The words the shop uses. Lines before the first term are the intro, not a term.

## Selling

**Quotation**:
A priced offer to a customer, before it is confirmed.
_Model_: `shop.quote` + its PDF report (shop_sale)
_Avoid_: offer, estimate
_Areas_: shop_sale, crm

**SO remainder** (agreed 2026-11-03, built in SHOP-12):
What is left of a sales order once part of it shipped. See SHOP-ADR-3.
```

- **A term** is a line `**Name**:` or `**Name** (annotation):` alone. Its block runs to the
  next term or the next Markdown heading; nothing inside a fenced code block is a heading.
- **The record**: title the name (cut to 120 characters), key `<scope>:term:<name>`
  (`external_id`, so `kb show shop:term:Quotation` works; the name is case-sensitive), slug
  `<scope>_term_<name>`, body the block, with `(<annotation>)` as its first line when there is
  one and `Section: <heading>` as its last when a `##` (or deeper) heading is above it; a `#`
  heading is the file's title, no section.
- **Area tags**: every module-like area of the scope's vocabulary (a name with `_`, as a
  module's technical name has) whose name appears in the term as a whole word (case as written;
  `_` and `-` belong to a word, so `shop_sale` is not `sale`), and the names on an optional
  `_Areas_:` line (comma or space separated). A plain word area (`crm`, `pipeline`, `home`) is
  prose as often as it is the area, so only the `_Areas_:` line gives it. A name there outside the
  vocabulary is a warning naming the term; the term keeps its other areas. Synced tags are
  remembered in `synced_tags` and follow the file; a tag added by hand stays.
- **Links**: `RELATED` from the term to every record in its scope and `global` whose key it
  names, a task's (`SHOP-12`) or a decision record's (`SHOP-ADR-3`, `SHOP-ADR-03` read as
  `SHOP-ADR-3`); a key kb does not hold is skipped. The edges carry `origin: glossary-sync` and
  are rebuilt on every sync: one to a record the term no longer names is removed.
- **What the file changes**: an edited term is updated; a renamed one is a new record and the old
  name's record is archived (`gone from origin/main`), as is a deleted one, and a term that
  comes back is unarchived. A file absent at the branch holds no term, so every term record of
  the scope is archived.
- **What kb cannot read** is named in the sync's line: a name the file holds twice
  (`skipped: Quotation (twice)`, both left out and the record kept as it is), and a line that
  starts with `**` but is no term heading (`warnings: line 12 is no term heading: …`, a
  definition on the heading's own line or a missing colon), whose term is not read.

### Update notes

A pull request that the project's developers must act on (a new dependency, a dump to restore, a
setup script to run again) carries a note in `.kb/updates/` of the repository, merged with the
change. `kb sync git` reads the notes at the default branch, like `docs/adr`, and makes each one
a task in the developer's own kb, loud from the day it arrives
([model.md](model.md#update-tasks), [adr/0016](adr/0016-environment-updates-are-notes-in-the-project-repository.md)).

```markdown
---
title: Move the dev database to PostgreSQL 18
summary: the dev shell now starts PostgreSQL 18
pull_only: false
---
The dev shell starts PostgreSQL 18 from this commit on. After the pull:

1. `nix develop`, once: it builds the new server.
2. Restore the latest dump into it: `scripts/restore-dump.sh`.
```

- **The file**: `.kb/updates/<YYYY-MM-DD>-<slug>.md`, the slug lower case letters, digits and
  `-`, directly in the directory; any other file there (a `README.md`) is not a note. The file
  name is the note's identity.
- **The front matter**, the same flat mapping as a decision record's: `title`, one line,
  required; `summary`, one line; `pull_only`, `true` (the default: pulling the commit is the
  whole update) or `false` (steps follow the pull, so only `kb done` closes the task). A file
  without a front matter, without a title, with another key or a `pull_only` that is neither
  `true` nor `false` is skipped and named (`skipped: <file> (<why>)`); its task stays as it is.
- **The body** is the instruction, written to the assistant that will do the update: what
  changed and what to run after the pull. It is the task's body.
- **The commit**: the one that added the file to the default branch (the oldest, when it was
  added again; a renamed file is a new note), recorded on the task when the sync creates it.
- **What the sync does**: a new note is a new task; an edited note rewrites the title, summary,
  body and `pull_only` of an open task; a note gone from the branch archives its open task
  (`gone from origin/main`); a task done or archived is never touched again. Then each open task
  with `pull_only` whose commit the checkout's `HEAD` holds (`git merge-base --is-ancestor`) is
  closed: a `done` event, `pulled: HEAD holds <commit>`.

## Decision records

A project in kb mode keeps its decision records in kb alone. `[adr.prefixes]` gives a scope its
key prefix (`kb scope adr NAME PREFIX` writes the line):

```toml
[adr.prefixes]
personal = "ME"
garden = "GDN"
```

`kb add "Title" --kind adr --scope garden --tag AREA` then creates `GDN-ADR-<n> Title`, `n` one
above the highest number a record with that prefix carries or the prefix ever issued. A scope
without a prefix is refused, naming this setting. The key is kb's to issue: `--source` and
`--external-id` do not apply. Every scope may be named, `global` and `personal` too, and no
prefix may be given twice, a git source's included. The rest is in
[model.md](model.md#decision-records); the reasoning in
[adr/0011](adr/0011-kb-holds-every-decision-record.md).

### Whether the copy can be read

kb holds a copy of each project's decision records, made by its last sync, so an empty search can
mean "no record says so" or "kb has no copy". `kb adr check [--scope S]` tells them apart, one
line per problem, those that stop a reader first:

- `decision records unavailable: …` (exit 1): no source of decision records is set for the scope
  (an Odoo source, a git source with a prefix, or a kb prefix); a source has never synced, or
  never successfully; its Odoo has no `project.decision.record`; its last successful sync is older
  than `[adr] stale_hours` (24 by default); kb holds no record of the scope though a source is
  set and no sync said that source has none.
- `decision records may be out of date: …` (exit 0): the last sync failed, and the copy from the
  last successful one is younger than `stale_hours`; or the scope holds records of a source with
  no status yet (a git source synced by a kb that kept none), a copy of unknown age until its
  next sync. Reads go on on that copy.

Each line names the fix. Nothing wrong prints `decision records available: <n> of <scope>`
(nothing with `--quiet`); `--json` gives `scope`, `count`, `configured`, `available`,
`unavailable` and `out_of_date`. A zero is no problem in kb mode, or when the source's last
successful sync saw no record: a project without decision records yet. The git sync keeps its
own status the same way, `(:Meta {name: "git_sync:<name>"})` with `at`, `ok`, `error`, `ok_at`
and `decisions`.

The reads say it too, on stderr after their output, each line as `kb <command>: <problem>`:
`kb search --kind adr` and `kb show` of a decision record (or of a decision record key kb does
not hold) for the scope they read, `kb context` for the record's scope when that scope has a
source of decision records. A reader that meets a `decision records unavailable` line knows the
answer it got is no answer.
