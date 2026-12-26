---
state: accepted
date: 2026-12-03
amends: [5]
areas: [kb]
---
# 0010 One Odoo source per scope

Date: 2026-12-03
Status: accepted; amends [0005](0005-records-events-and-links-in-the-graph.md); amended by
[0011](0011-kb-holds-every-decision-record.md) (the Odoo source brings its project's decision
records too, and git sources are bound to a scope the same way) and by
[0019](0019-a-sync-refuses-another-odoos-answer.md) (a source remembers its Odoo and project, and
refuses the answer of another)

## Context

The sync had one `[sources.odoo]` for the whole machine, with one `scope` for the tasks it
created. Every project's SessionStart hook runs `kb sync odoo`, so every project synced that one
server: a second project on the machine pulled the first project's Odoo, and its own tasks never
arrived. A second server could not be configured at all. The sync also matched, closed and
reported every `source = odoo` task in every scope, and two servers hand out the same numeric
task ids.

The user chose how a plain `kb sync odoo` picks its server: the source bound to the scope of the
current directory, never every source, so that a session never calls another company's Odoo;
`--all` syncs every one.

A dry run against an Odoo 20 source then showed a gap in what the sync reads as open. From Odoo
17 `project.task.is_closed` is the task's state alone (`1_done`, `1_canceled`), and moving a task
into a folded stage (Delivered, Canceled) keeps the state it had. Filtered on `is_closed = false`,
the dry run reported four delivered tasks as open: three done records would have been reopened
and one imported as new. Up to Odoo 16 `is_closed` is the stage's fold.

## Decision

- **Named sources.** One table per Odoo server, `[sources.odoo.<name>]`; a source takes every key
  it leaves out from the defaults. The flat `[sources.odoo]` of earlier configs still loads, as the
  one source `default`. Flat keys beside named tables are an error: they belong to no source.
- **One enabled source per scope.** An enabled source's `scope` must be set, to `global` or a
  `[scopes]` name, and two enabled sources on one scope are a config error. Both are checked when
  the config loads; a disabled source is not checked, so a stale one breaks no other command. Each
  source reads its own `password_file`.
- **A source owns the odoo tasks of its scope, and no others.** A sync reads, matches (by key or
  numeric id), creates, closes and reports only the `source = odoo` tasks of its source's scope.
  Ownership follows the scope, not the source's name: nothing on a record names its source.
- **A plain `kb sync odoo` syncs the source of the cwd scope.** The scope is resolved as for every
  other command (0003): the cwd inside a `[scopes]` path, `--scope` over it. A scope no enabled
  source is bound to, or a cwd outside every scope, is a silent no-op with exit 0, since the hook
  runs the sync in every project; `--scope S` naming a scope without a source says so on stderr.
  `--all` syncs every enabled source in turn and excludes `--scope`. A failing source stops none
  of the others, and the exit stays 0.
- **Status per source.** Each source's outcome is its own `(:Meta {name: "odoo_sync:<name>"})`.
  `kb today` shows the status of the source bound to the scope it shows, and of every enabled
  source outside every scope; once more than one source is enabled, every line names its source
  (`odoo (<name>): …`). `kb today --json` keeps `odoo` for the one source a view shows and adds
  `odoo_sources`; a sync's JSON gains `source` and `scope`, and `--all` prints
  `{"sources": [...]}`. The single `odoo_sync` record of earlier configs is read as the status of
  `default` until that source's first sync renames it.

### A task in a folded stage is closed

- **The search asks for the stage too.** A task is open only when it is not closed and its stage is
  unfolded or absent: `["is_closed","=",false], "|", ["stage_id","=",false],
  ["stage_id.fold","=",false]` beside the assignee and the project filter. A task in a folded stage
  drops out of the result, and its record is closed like any vanished task (`closed in Odoo`). Odoo
  still decides whether a ticket is open (0005); kb reads that decision from the state and the
  fold together.
- **One domain for every version.** Up to 16 `is_closed` is the fold itself, so the added test
  changes nothing there, and the sync needs no version check.

## Consequences

- Each project's session hook pulls that project's Odoo and no other; a project no source is bound
  to syncs nothing.
- A source bound to `global` never syncs from a directory, since no directory resolves to
  `global`: only `--scope global` and `--all` reach it.
- Colliding numeric ids of two servers stay apart; both isolation tests fail when the scope filter
  is removed.
- Nothing checks that two sources name different password files: a second source left on the
  default path logs in with the first one's password.
- A renamed source keeps its records, which belong to its scope, and starts a status record of its
  own. The old `odoo_sync` record is read only by a source named `default`; under any other name it
  is ignored.
- A record moved to another scope leaves its source behind: the source no longer matches it, and a
  ticket still open comes back as a new record in the source's scope.
- Outside every scope with more than one source enabled, `kb today --json` has `odoo: null`; the
  statuses are in `odoo_sources`.
- On Odoo 17+ a task moved into a folded stage with its state left open is closed in kb at the next
  sync; a done or canceled task in an unfolded stage stays closed through `is_closed`.

## Alternatives considered

| Option | Why not |
| --- | --- |
| One `[sources.odoo]` for the machine, as before | Every project's hook synced the same server: a second project's tasks never arrived, and a second server could not be configured. |
| A plain `kb sync odoo` syncs every enabled source | Every session would call every server. The user chose the cwd scope's source, so a session never calls another company's Odoo, and `--all` for every one. |
| Every source matches and closes every `source = odoo` task, as before | Two servers hand out the same numeric ids: one source would match and update the other's records by id, and close those missing from its own result. |
| Several enabled sources on one scope | A sync closes every synced odoo task of its scope that is missing from its result, so two sources on one scope would close each other's records. |
| `is_closed = false` alone, as before | On Odoo 17+ a delivered task keeps an open state: the dry run against an Odoo 20 source read four delivered tasks as open. |
| Fix the data only: state done on the delivered tasks, closing writes that set the state | Done as well (the user chose both), but any other move into a folded stage would leave a task open to `is_closed` again. |
