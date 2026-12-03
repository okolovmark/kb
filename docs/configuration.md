# Configuration

Every key of `config.toml`, the environment variables that override it, a project's tag
vocabulary, and the optional Odoo source. Back to the [README](../README.md).

`~/.config/kb/config.toml`, override with `KB_CONFIG`. Missing file = defaults; unknown keys and
wrong types are errors. `kb config init` writes this file, `kb config show` prints the effective
one:

```toml
[general]
timezone = "Asia/Manila"

[neo4j]
bolt_port = 7687
http_port = 7474
data_dir = "~/.local/share/kb"          # neo4j/{data,logs,run,import,plugins,conf} under it
start_timeout = 30                       # seconds the hook / kb-setup waits for bolt
heap_max = "512m"
pagecache = "128m"
tx_log_preallocate = false               # true: Neo4j's 256 MiB empty log per database

[scopes]                                 # name = absolute path; cwd inside -> that scope
# my-project = "~/projects/my-project"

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

The scope of every enabled Odoo source must be `global` or a `[scopes]` name, and no two enabled
sources may share one; both are checked when the config loads. A disabled source is not checked.

### Registering a project

`kb scope add NAME [PATH]` writes `NAME = "PATH"` into `[scopes]` (PATH defaults to the current
directory and is stored with `~` for your home). It changes one line and leaves every other line
and comment of the file as it was, so a hand-edited config stays readable.
- **Re-running is safe.** The same pair again exits 0 and writes nothing.
- **A name that already points elsewhere** exits 6. Add `--force` to rewrite that one line.
- **A directory that already belongs to another scope** exits 6 even with `--force`. Renaming a scope
  would leave its records behind, so do that by hand.
- **Reserved names:** `global`, `personal` and `all` are kb's own and cannot be taken.

`kb scope list` prints every scope with its path and marks a path that no longer exists.
`kb scope which [PATH]` prints the scope a directory is in (the longest matching path wins, the
same rule every command uses for the current directory) and exits 3 when it is in none, which is
how a project's session hook can tell that the project is not registered yet.

## Environment

- `KB_CONFIG` — the config file to read instead of `~/.config/kb/config.toml`.
- `KB_NEO4J_AUTH` — the auth file path; an absent auth file means connect without auth.
- `KB_TODAY=YYYY-MM-DD` — overrides today's date (what would the standup say on Monday?). Events
  written under it carry that date too, at the real time of day.
- `KB_SESSION=<id>` — tags every event the process writes with that session id, and decides which
  session record a write belongs to (see [model.md](model.md)).
- `CLAUDE_CODE_SESSION_ID=<id>` — read, never set by kb: Claude Code exports it into every command
  it runs, and a write with no `KB_SESSION` belongs to the session carrying it (see
  [model.md](model.md)).

When nothing listens on the bolt port every command fails in under a second with `neo4j-kb is not
reachable on bolt://127.0.0.1:<port>: kb status / kb service start`; `today`, `next`, `index` and
`sync odoo` print that line on stderr and exit 0.

## .kb/tags.toml

A project's area tags, in its repository: `<[scopes] path>/.kb/tags.toml`. The project owns the
file and changes it like code; kb only reads it, and `kb tags init` writes a seed when there is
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

## Raw Cypher

`kb query "<cypher>" [-p K=V ...]` runs raw Cypher, read or write: one JSON object per record on
stdout, update counters on stderr. A `V` that parses as JSON is passed as JSON, otherwise as a
string.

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
`depend_on_ids` and `planned_hours` are fields of the core project app (Odoo 16), so any Odoo
brings links and estimates; the rest come with OCA project_key and an AI-driven project module:

| Odoo field | On the kb record |
| --- | --- |
| `key` (OCA project_key) | the key in the title and `external_id`; else the id |
| `module_names` (technical names, `, `-separated) | an area tag per module whose name is an area of the scope's vocabulary; a module without one is skipped, never added |
| `task_type` | `bug` and `feature` become the type tags of the same name; the other types have none |
| `parent_id` | `PART_OF` from the task to its parent |
| `depend_on_ids` (blocked by) | `BLOCKS` from each blocker to the task |
| `planned_hours` | `estimate`, hours; none at 0 |
| `brief` (a computed Markdown text) | `brief`, shown by `kb show` and searched by `kb search` |
| `question_ids` (presence only) | `open_questions`: the task's question rows in state `open` |

`kb sync odoo --dry-run` runs the whole sync in a transaction it rolls back and prints what it
would do, record by record: `new <title>: <what it arrives with>`, `[id] <key>: <change>; ...`,
`[id] <key>: closed in Odoo` (`dry_run: true` and `changes` under `--json`). It writes nothing, a
failure included.

A source owns the Tasks with `source = odoo` in its scope and no others: what one sync matches,
closes and reports below stays inside its scope, so two sources never touch each other's records,
even where their servers hand out the same numeric id. A record moved to another scope leaves its
source behind.

A row matches every existing Task with `source = odoo` in the source's scope whose `external_id`
is its `key` or its numeric id (a migrated `[odoo:NNN]` item; several items may point at one
ticket); each gets the update and its `external_id` normalised to the key. A new row becomes a Task
in the source's scope: title `<key> <name>` (cut to 120 chars), body = the form URL (written once,
never again), `stage`, `soft` schedule with `due = date_deadline` when set (else `age`),
`anchor = date_assign` (fallback `create_date`, both read as UTC and turned into a kb-timezone
date), `days = work`. On later runs only `sched`, `due`, `anchor`, `stage`, the tags from modules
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
`count` (kept from the last good run when the failure came before any row was fetched). A failure
prints one line on stderr, the next source still runs, and the exit is 0; `kb today` then starts
with `Odoo: sync failed, data as of <at>: <error>` (`Odoo (<name>): …` with more than one source
enabled). It shows the status of the source bound to the scope it shows, and of every enabled
source outside every scope; under `--json`, `odoo` is the status of the one source the view
shows and `odoo_sources` lists every one. The single `(:Meta {name: "odoo_sync"})` of the
configs before named sources is read as the status of the source `default` until that source's
first sync renames it; under any other name it is ignored. A source renamed in the config starts
a status record of its own and keeps its records, which belong to its scope, not its name.

A matched record that was closed with `kb done` while Odoo still lists the task is reopened by the
next sync: `done` cannot silence an Odoo task, `snooze` or `archive` can. An unchanged row moves
`synced_at` only, never `updated_at`. The password file must be mode 0600 or 0400; a FUSE or exFAT
mount (a synced Drive folder) refuses chmod, so keep it on a local filesystem.
