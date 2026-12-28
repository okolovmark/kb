# The model

Records and their properties, the five kinds of schedule and the urgency each produces, events,
relationships, decision records, glossary terms, update tasks, direct tasks, sessions, the team's
kbs, the tables, and the commands that work on them. Back to the [README](../README.md).

Records are addressed by id, slug or key (`external_id`: a ticket's `SHOP-1204`, a decision
record's `SHOP-ADR-42`, a glossary term's `shop:term:Quotation`); a key several records in the
view carry is refused, naming them. Ids and slugs are your kb's own: `[369]` is a record of yours,
`[ivan:369]` one of ivan's ([The team's kbs](#the-teams-kbs)).
Mutating commands print `[id] title (slug)`; `--json` (before or after the command name) prints
the record instead. Errors are one line, exit 1 (usage errors 2; 4 when a tag is refused, 5 when
`add` finds a duplicate). Every command takes `--help`.

## Records

Every record is a row of `records` whose `kind` is one of `task`, `note`, `howto`, `feedback`,
`reference`, `decision`, `adr`, `term`, `session`. Its columns: `id` (from the counter), `slug` (unique; derived from the
title for every kind but Task), `kind`, `scope` (`global`, `personal` or a `[scopes]` name), `title`
(120 chars), `summary` (optional one line; `index` prints it in place of the title, `show` under
it), `body` (markdown), `created_at`, `updated_at`, `pinned` (default true for Feedback),
`pin_level` (`critical` | `normal` on a pinned record, absent otherwise; a record pinned before the
levels has none and counts as normal), `tags`, `source` (`manual` | `odoo` | `git` | `team`),
`external_id`,
`journal_ref`, `archived_at`, `done_at`, and on synced tasks `stage`, `synced_at`, `origin`
(`odoo-sync` on records the sync created) and, where the Odoo has them, `brief` (the task as
Markdown), `estimate` (hours), `open_questions` and `odoo_tags` (the tags the sync gave the record,
the only ones it takes away again): [configuration.md](configuration.md#odoo-sources). A decision
record has properties of its own: [Decision records](#decision-records); a glossary term comes
from its repository only: [Glossary terms](#glossary-terms); an update task carries `git_commit`
and `pull_only`: [Update tasks](#update-tasks); a direct task carries `peer`, the other developer:
[Direct tasks](#direct-tasks).

`kb add TITLE` creates one, a task unless `--kind` says otherwise (any kind but `term`, which
`kb sync git` writes, and `session`, which `kb session open` does), with the scope from `--scope`,
else the cwd inside a directory of a `[scopes]` project, else an error. Its other flags: `--body TEXT|-`,
`--body-file F`, `--summary S`, `--slug S`, `--pin/--no-pin`, `--critical` (pinned at level
critical, implies `--pin`; neither applies to a task), `--tag T` (repeatable, from the
scope's vocabulary, one area required: see [Tags](#tags)), `--link REL:REF` (repeatable), the
schedule flags below, `--source odoo --external-id X`, `--journal-ref R`, `--distinct` (see
[Duplicates](#duplicates)) and `--draft` (a decision record in draft: see
[Decision records](#decision-records)).

- `kb append REF TEXT` — body += `**<today>:** TEXT`. An empty or blank TEXT is refused (exit 2).
- `kb edit REF [--title T] [--summary S] [--body TEXT|-] [--body-file F] [--tag T] [--untag T]
  [--state S]` — `--summary ""` clears the summary; `--state` moves a decision record kept in kb;
  `--tag` adds a tag from the vocabulary of the record's scope, `--untag` removes one (never the
  last area tag of a record that needs one); with no flag it opens `$EDITOR` on the body. An
  `edited` event, carrying the previous values, is written only when something changed. On a task it
  resets `skips` and `backlog`.
- `kb pin REF [--critical | --normal]` — `pinned = true` at that level, normal by default;
  `--normal` demotes a critical record. A task is refused. `kb unpin REF` — `pinned = false`,
  `pin_level` removed. A change writes an `edited` event whose payload names the changed fields
  with their `before` and `after` values; an unchanged state writes nothing and prints
  `already pinned <level>` / `already unpinned` (`written: false` under `--json`, which also
  carries the `before` state).
- `kb show REF` — header (`pinned: critical | normal | no`), the summary when set, schedule, `urgency: L<n> <name> — <reason>`,
  on a synced task `estimate: <h>h  open questions: <n>` (`-` for none), on a decision record
  `state: <state>  accepted: <date>  tasks: <keys>`, body, the synced task's
  brief under `brief:`, links, last 10 events. On a session it adds the state line (`session: <id>  opened: …
  open|closed: …`) and groups its `OPENED_IN` / `TOUCHED` neighbours as `created here:` /
  `touched here:`.
- `kb show REF --field F [--field G ...] [--json]` — only those fields of the record, whole: one
  alone as it is (a body at full length, a list one item a line), several as `F: value` lines,
  `{"F": ..., "G": ...}` under `--json`; any column of `records` (`id`, `title`, `body`, `brief`,
  `tags`, `external_id`, …). A plain read: no window bookkeeping, nothing written. A ticket's
  record by its key: `kb show SHOP-1204 --field id --json`.
- `kb search QUERY [--scope S] [--kind K] [--all] [--limit N] [--user H | --team]` — the words of
  QUERY over title, summary, body and a synced task's brief, printing `[id] kind slug title  score`
  (a draft decision record's title ends in `(draft)`). A word is a run of letters, digits and `_`,
  joined by a single `.`, `'`, `’` or `:` between two of them (`stock.picking`, `can't`), lowered;
  a hyphen, a slash or a `+` splits. The ranking is BM25 (k1 1.2, b 0.75) per field, the four
  fields' scores summed, which is Lucene's: on the labelled set of ADR 0006 it finds what the
  Neo4j full-text index found, 37 of 47 real queries and 9 of 12 paraphrases with a hit in the
  top 5 ([adr/0013](adr/0013-one-postgresql-server-a-database-per-developer.md)). There is no
  query syntax: quotes, `field:`, `AND`, `OR` and `*` are words or nothing. Archived records only
  with `--all`. Search matches words, so a caller writes the
  query and 2-3 rephrasings of it into one query (synonyms, the words a title would use, an
  identifier also as words). On the labelled set of ADR 0006, rephrasings an LLM wrote and
  joined to the query raised hits in the top 5 from 37 to 43 of 47 real queries and from 9 to 11
  of 12 paraphrases, with none lost (2026-12-11). The help and the `kb index` header say so;
  kb calls no model itself, because the caller is one.
- `kb archive REF --reason T` — hidden from today, next, search and index, found again with
  `--all`. Archiving an archived record prints a message and writes no event.
- `kb supersede OLD NEW` — `NEW -[SUPERSEDES]-> OLD`, OLD archived, `superseded` events on both.
- `kb merge DUP KEEP` — move DUP's events and edges onto KEEP, archive DUP (`merged into [keep]`),
  a `merged` event on KEEP.
- `kb promote REF KEY` — tasks only: `source = odoo`, `external_id = KEY`. The ticket itself is
  created elsewhere; notes and howtos link to a task with `kb link`.
- `kb index [--scope S] [--budget N] [--kinds K,...]` — the memory index a session hook prints:
  a header, `## Pinned` (pinned records of the scope plus global, critical ones first, then by
  id), then `## Recent` (the rest by `updated_at`), as lines `- [id] slug — summary` (the title
  when there is no summary, cut at 160 characters with `…`); a critical record reads
  `- [id] CRITICAL slug — summary`. Every record line starts with `- [`, which is how a hook
  finds the Pinned rules. Kinds default to `feedback,note,howto,reference,decision`: no decision
  records, no glossary terms. N is the
  total line budget, pinned first, so a short budget drops normal rules before critical ones
  (`[index].budget_lines`, N >= 1). `--json` prints `{date, scope, pinned, recent}`, each entry
  `{id, kind, scope, slug, title, summary, pin_level}`, cut where the text is cut; on an error
  `{error, pinned: [], recent: []}`. Exit 0 always.

## Tags

Two kinds: an **area** names a module or subsystem and pulls context (`kb context`); a **type**
says what kind of work a record is (`bug`, `feature`, `refactor`, `review`, `testing`, `docs`,
`config`, `research`, `discussion`, `cleanup`, `migration`, `data_fix`) and pulls the knowledge
records of that type from any area, so a rule about migrations reaches every task tagged
`migration`. The vocabulary is closed. Reasoning:
[adr/0007](adr/0007-area-tags-from-a-repo-owned-closed-vocabulary.md),
[adr/0008](adr/0008-type-tags-pull-knowledge-by-topic.md).

- **Areas.** A project scope's areas come from `.kb/tags.toml` at its `[scopes]` directory, the
  primary one of a scope with several (format in
  [configuration.md](configuration.md#kbtagstoml)), plus kb's built-in areas: `kb`,
  `claude_setup`, `tooling`, `odoo`, `workflow`, `writing`, `career`, `finance`, `home`.
  `global` and `personal` records use the built-in areas only.
- **Checked on write.** `add` and `edit --tag` refuse a tag outside the vocabulary of the
  record's scope (exit 4, listing the valid tags); tags are lowered. Tags a record already
  carries stay, whatever they are.
- **One area required.** `kb add` refuses a record without an area tag (exit 4), for every kind
  but a session and outside the personal scope. A task synced from Odoo arrives with the areas
  named like its modules and the type tag of its task type (`bug`, `feature`), and without an
  area when none of its modules is one; tagging one (`edit --tag` alone) does not stop its title from
  following Odoo.
- `kb tags [--scope S]` — the vocabulary of S (default the cwd scope): the file in use, areas and
  types with how many records in the view carry each, and the tags in use outside the vocabulary.
- `kb tags init [--scope S]` — writes a seed `.kb/tags.toml` at the project's root; an existing
  file is left alone.
- `kb context REF [--scope S]` — what to read before working on a record: its area tags, its type
  tags (a `types:` line, only when it has some), then every knowledge record (note, feedback, howto,
  reference, decision, the live decision records, `adr`, a draft marked `(draft)`, and the live
  glossary terms, `term`) in the view
  sharing an area or a type, as `[id] kind title — summary`, most shared areas first, then most
  shared types, then critical, then pinned, then most recently updated, then the other open tasks in
  its areas (types pull no tasks). `--json` prints `{id, kind, scope, title, areas, types,
  knowledge, tasks}`, each knowledge entry with its `state` (a decision record's, else null) and the
  `areas` and `types` it shares. A record without an area tag is refused (exit 4) with the `kb edit
  REF --tag AREA` that fixes it.

## Duplicates

Before `kb add` creates a record it searches the view for open records of the same family (a
task against tasks; a decision record against decision records; other knowledge against notes,
howtos, feedback, references and decisions): the
words of the title and summary, BM25-ranked over the title, summary and body of the records, the
top 20, then a cosine of the two
records' title and summary words, each word weighted by its rarity among all records. At 0.40 or
more the add is refused with exit 5:

```
similar: [412] task The export cron has no savepoint per batch
hint: kb append 412 TEXT, or re-run with --distinct
```

up to three `similar:` lines on stderr, or `{"similar": [{id, kind, scope, slug, title,
similarity}]}` under `--json`. Nothing is written. `--distinct` creates the record anyway and
records `{"distinct": true, "similar": [ids]}` on its `created` event.

`kb sync odoo` runs the same check when it creates a task for a new ticket, against open tasks
that are not Odoo tasks, and prints once
`possible duplicate: [new] <title> ~ [old] <title>: kb promote <old> <KEY>, then kb merge <new> <old>`
(`possible_duplicates` under `--json`). The threshold and its measurement:
[adr/0006](adr/0006-search-stays-lexical-with-the-summary-indexed.md).

## Consolidation

`kb consolidate [--scope S]` proposes and writes nothing: for notes, references, feedback and
howtos in the view,

- **merge** — records whose titles and summaries pass the duplicate threshold and whose area tags
  are the same set; the kept one is critical, else pinned, else the longest, else the oldest.
  Commands:
  `kb edit <keep> --body-file <merged.md>`, then `kb merge <dup> <keep>`.
- **condense** — a body of 10 KB or more, with its count of dated paragraphs. Command:
  `kb edit <id> --body-file <condensed.md>`; the `edited` event keeps the full previous body.
- **archive** — a record a live record `SUPERSEDES` (decisions included, the only case a decision
  appears), and a note of finished work: every task it is linked to closed 14 days ago or more, the
  note unchanged since, no live knowledge record linked to it.

Each proposal carries its records, a reason and the commands. Tasks, sessions, decision records
(`adr`) and glossary terms (`term`) never appear; a decision is never merged or condensed. The plugin skill `kb-consolidate`
puts the proposals in front of the user and applies only what they approve.

## Schedules and urgency

A Task carries its schedule as properties: `sched` plus

| `sched` | Set by | Properties | Level |
| --- | --- | --- | --- |
| `hard` | `--due DATE` | `due` | whisper T-14, normal T-7, loud T-2, scream from T-0 on; snooze ignored from the due date |
| `soft` | `--plan DATE` | `due` | as hard until the date, then normal with `decide: rebalance or done (T+n)` |
| `age` | no flag | `anchor` (default today) | working days since the anchor: whisper 5, normal 10, loud 15, never screams |
| `window` | `--window weekend\|sat,sun\|RRULE` | `window_rrule`, `anchor` (rrule start), `skips`, `backlog` | normal inside a window, silent outside; an untouched window counts as skipped when the next standup runs (`today`, `next` and `show` write the `skip`); backlog after 2 skips; nothing is counted while snoozed |
| `once` | `--once` | | a notice for the user: normal until `kb notices dismiss` closes it, never on the standup (`today`, `next`), only in `kb notices`; not lowered by the day fit; snooze respected |

Shared: `days` (`work` / `off` / `any`, default by scope: project work, personal off, global any;
a mismatch with today lowers the level by one except at scream), `repeat`
(`calendar:<rrule>` or `interval:<N>`, with `--due`/`--plan`; `done` moves `due` to the first
occurrence after max(today, due), or today + N, and keeps the task open; a `COUNT`/`UNTIL` rule with
nothing left closes the task with the note `recurrence exhausted`), `snoozed_until`, `escalation`
(JSON overrides: `whisper`, `normal`, `loud`, `skips_to_backlog`). Thresholds come from
`[escalation.*]`. `done`, `snooze` and `edit` reset `skips` and `backlog`.

Working days are Monday to Friday minus the public holidays of `[calendar] country`, plus whatever
`extra_days_off` lists.

- `kb done REF [COMMENT]` — a `done` event. Recurring and window tasks advance and stay open, and
  print the next date; the rest get `done_at`. A second `done` on the same day, or inside an
  already closed window, is a no-op.
- `kb skip REF` — window tasks only: close the current (or last) window, `skips += 1`, backlog at
  the threshold.
- `kb snooze REF [DATE]` — silent until DATE, tomorrow by default; refused on or past a hard
  deadline.
- `kb today [--scope S] [--record-shown]` — the standup: `kb today <date> (<scope>)`, the Odoo line
  when the last sync failed, every open task at level 2..4 as `[id] L<n> <name>  <title>  ·
  <reason>`, then `+N quiet (whisper), kb next`, then the sessions closed without a summary in the
  last 7 days. `--record-shown` writes a `shown` event per printed task. `once` tasks (notices) are
  left out of the list, the `--json` tasks and the `quiet` count. `--json` also carries `others`:
  every open task below normal, whisper and silent, listed or not; and each task's `odoo_url`,
  where a task tracked in Odoo opens there, null on any other (`kb show --json` has it too): the
  link the sync wrote in its body, or for a promoted one the id the last sync stored with the
  source's url, while the task is open. Exit 0 always.
- `kb next [--scope S] [--all]` — like today, down to whisper (`--all`: down to silent, every open
  task), notices left out as well; writes no `shown` events, though the lazy window `skip`s still
  happen.
- `kb notices [--scope S]` — how many notices (`once` tasks at normal) wait, never their text:
  `N notices wait: kb notices show prints them, kb notices dismiss <id> closes one`, or
  `no notices`; `{scope, count, ids}` under `--json`. Writes nothing; exit 0 always. Notices are
  the user's to read: the kb plugin's pane lists them above the standup, a card each with a
  dismiss button, and its band shows the count; their text never enters the assistant's context.
- `kb notices show [--scope S]` — prints `kb notices <date> (<scope>)` and each waiting notice as
  `[id] title` with its body indented; `{date, scope, notices: [{id, scope, title, body}]}` under
  `--json`. Writes nothing: a notice stays until it is dismissed.
- `kb notices dismiss REF [--scope S]` — closes one notice: a `done` event with the note
  `dismissed`, then `done_at`; prints `[id] title  · dismissed`, the record under `--json`. Refuses
  (exit 1) a record that is not a `once` task, one done already or archived, and one outside the
  scope view.
- `kb why REF` — the level computation spelled out: schedule, thresholds and their source, calendar,
  snooze, the blocking tasks, day fit, result.

**Blocked.** A task an open task `BLOCKS` (one neither done nor archived) is silent, with the
reason `blocked by [id], ...`, whatever its schedule says: `today` and `next` leave it out,
`next --all` lists it. Like a snooze, it cannot silence the scream of a hard deadline that has
come. Once every blocker is done the task's own level is back; a `window` task counts the
windows it was blocked through as skipped, so it may come back in the backlog. Reasoning:
[adr/0009](adr/0009-the-odoo-sync-brings-the-task-agent-layer.md).

## Events and relationships

Events are rows of `events` (`record_id`, `kind`, `at`, `note`, `payload`, `session`), newest
first by `at` and then by the order they were written; kinds:
`created`, `edited` (payload: the changed fields and their `before` values; `pin` and `unpin` add
their `after` values), `done`, `skip` (one
per record and window, keyed on the window's last day), `snooze`, `shown`, `synced`, `promoted`,
`archived`, `superseded`, `merged`, `linked`, `opened`, `closed` (payload as `edited`, when the close
wrote a title or a body).

Relationships between records are a closed vocabulary: `RELATED`, `SUPERSEDES`, `BLOCKS`,
`OPENED_IN`, `TOUCHED`, `PART_OF`, each with `created_at`. `kb link A TYPE B` and
`kb unlink A TYPE B` manage them by hand; a type outside the vocabulary is an error. `kb sync odoo`
draws `PART_OF` (child to parent) and `BLOCKS` (blocker to blocked) between synced tasks, marked
`origin: odoo-sync`, and removes only edges it marked; it and `kb sync git` (`origin: git-sync`)
draw `SUPERSEDES` and `RELATED` between decision records the same way, and `kb sync git` draws
`RELATED` from a glossary term to the records whose keys it names (`origin: glossary-sync`).
`kb graph REF --depth N` walks them (a recursive query over `links`): every record within N hops,
once, at its shortest hop. The reasoning is in
[adr/0005-records-events-and-links-in-the-graph.md](adr/0005-records-events-and-links-in-the-graph.md)
and [adr/0013](adr/0013-one-postgresql-server-a-database-per-developer.md).

## Decision records

A decision record is a record of kind `adr`, beside `decision`, which holds the
decisions below the bar of a record. A project keeps its decision records in one of three
places, and kb holds a copy of every one, so they are read the same way: `kb search --kind adr`,
`kb context`, `kb show <key>`. Reasoning: [adr/0011](adr/0011-kb-holds-every-decision-record.md).

| Mode | Where the record is written | `source` | How it reaches kb |
| --- | --- | --- | --- |
| odoo | `project.decision.record` in the project's Odoo | `odoo` | `kb sync odoo`, with the tasks |
| git | `docs/adr/<n>-<slug>.md` on the repository's default branch | `git` | `kb sync git` |
| kb | kb alone | `manual` | `kb add --kind adr` |

Its own properties: `external_id`, the key `<prefix>-ADR-<n>` (the title is `<key> <title>`),
`state`, `accepted_on` (the day it was accepted), `task_keys` (the keys of its tasks),
`synced_tags` (the area tags a sync gave it, the only ones it takes away again), and on an Odoo
copy `odoo_id` and `odoo_write_date` (when either moves, the sync reads the body again). A sync
matches a record by its key, and by its Odoo id when the key alone changed.
A replacement `SUPERSEDES` what it replaces; an amendment is `RELATED` to what it amends.

| State | In kb |
| --- | --- |
| `draft` | live, `(draft)` after its title in search, context, show and every `[id] title` line |
| `accepted` | live |
| `superseded` | archived, `SUPERSEDES` from its replacement |
| `retired` | archived |

An archived record is found with `kb search --all` and left out of `kb context`. A synced record
(odoo, git) is a read-only copy: the sync writes its title, body, state and archive, and `edit`
of its title, body or state, `append`, `archive`, `supersede`, `merge`, `done`, `skip`, `snooze`
and `promote` refuse it, naming where it is changed. Its tags and summary are kb's: `edit --tag` and `--summary` work, and a tag
added by hand stays. A record gone from its source is archived (`gone from Odoo`,
`gone from origin/main`). An unchanged record is not written at all. What each sync reads:
[configuration.md](configuration.md#odoo-sources) and
[configuration.md](configuration.md#git-sources).

A copy kb cannot vouch for is said, never served as an empty answer: `kb adr check` names a scope
without a source of decision records, a source that never synced, an Odoo without the model, an
empty copy no sync explains and a copy older than `[adr] stale_hours` as `decision records
unavailable` (exit 1), a failed sync with a younger copy as `decision records may be out of date`,
and `kb search --kind adr`, `kb show` of a decision record and `kb context` print the same lines
on stderr ([configuration.md](configuration.md#whether-the-copy-can-be-read)).

In kb mode kb issues the key, from the scope's prefix in `[adr.prefixes]`
([configuration.md](configuration.md#decision-records)):

- `kb add TITLE --kind adr --tag AREA [--draft]` — `<prefix>-ADR-<n> TITLE`, `n` one above the
  highest number a record with that prefix carries or the prefix ever issued. Accepted, with
  `accepted_on` today; `--draft` makes a draft. A scope without a prefix is refused (exit 1),
  naming the setting.
- `kb edit REF --state S` — `draft`, `accepted` (dates `accepted_on` the first time), `retired`
  (archived), or `superseded`, refused until a record supersedes it: `kb supersede OLD NEW`
  draws the edge, archives OLD and makes it superseded. Back to draft or accepted, an archived
  record is live again. `--title` keeps the key at the head of the title.

## Glossary terms

A glossary term is a record of kind `term`: one term of a project's domain
glossary, the Markdown file its repository keeps (`CONTEXT.md` at the root by default), read by
`kb sync git` from the default branch. The file is the truth and changes with the code; kb holds
a copy per term so `kb context` hands an agent the terms of a task's areas and
`kb search --kind term` finds one. Reasoning:
[adr/0012](adr/0012-the-glossary-stays-in-git-and-kb-reads-it-per-term.md); the file's format
and what the sync reads: [configuration.md](configuration.md#the-glossary).

- **Identity**: the term's name within its scope, case-sensitive. `external_id` is
  `<scope>:term:<name>`, which no task's or decision record's key can be; the title is the name,
  the slug `<scope>_term_<name>`, `source` is `git`, `origin` `glossary-sync`.
- **Body**: the term's block, its annotation as a first line `(<annotation>)`, its section as a
  last line `Section: <heading>`.
- **Tags**: the scope's module-like areas (a name with `_`) named in the term, and those on its
  `_Areas_:` line;
  `synced_tags` holds the ones the sync gave, the only ones it takes away again.
- **Links**: `RELATED` to the tasks and decision records in its scope and `global` whose keys
  it names, rebuilt on every sync.
- **Live or archived**: a term gone from the file (deleted, or renamed: the new name is a new
  record) is archived, `gone from origin/main`; back in the file, it is live again.

A term is a read-only copy: `edit` of its title or body, `append`, `archive`, `supersede`,
`merge`, `done`, `skip`, `snooze` and `promote` refuse it, naming the glossary. Its tags and
summary are kb's: `edit --tag` and `--summary` work, and a tag added by hand stays. `kb add`
does not take the kind. Terms stay out of `kb index` (unless `--kinds` names `term`), of
`kb today` and `kb next`, and of `kb consolidate`; `kb context` lists the live ones with the
other knowledge, and `kb add`'s duplicate check never compares a note with one.

## Update tasks

An update task is a task `kb sync git` makes from an update note of a project's repository,
`.kb/updates/<YYYY-MM-DD>-<slug>.md` at the default branch: something every developer does after a
pull request lands (format: [configuration.md](configuration.md#update-notes)). Each developer's
own kb holds their own task, closed by their own pull. Reasoning:
[adr/0016](adr/0016-environment-updates-are-notes-in-the-project-repository.md).

- **Identity**: the note's file name within its scope. `external_id` is
  `<scope>:update:<file stem>` (`kb show proj:update:2026-12-15-postgres-18`), `source` `git`,
  `origin` `update-sync`, no slug.
- **From the note**: title, summary and body; `pull_only` (true unless the note says false);
  `git_commit`, the commit that added the note to the default branch.
- **Loud from the first day**: `sched` age anchored on the day it was made, `escalation`
  `{"whisper": 0, "normal": 0, "loud": 0}` and `days = any`, so it is L3 on the standup from day
  0, on working and off days alike. Tags `tooling` and `config`.
- **Created once**: an edited note rewrites the title, summary, body and `pull_only` of an open
  task, except a field edited by hand (`kb edit`, `kb append`), which stays; a task done or
  archived is never opened, changed or made again. A note gone from the branch archives its open
  task, `gone from origin/main`.
- **Closed by the pull**: every `kb sync git` closes each open task with `pull_only` whose
  `git_commit` the checkout's `HEAD` holds, with a `done` event noted
  `pulled: HEAD holds <commit>` (the full commit in its payload). With `pull_only` false the task
  stays open until `kb done`. It is a task like any other: `snooze`, `done` and `archive` work.

`kb updates [--scope S] [--team] [--json]` lists the open update tasks of the view (S plus
`global`; default the cwd scope, every scope outside one), oldest first:

```
kb updates 2026-12-15 (proj)
[412] Move the dev database to PostgreSQL 18  · 2026-12-15, pull only
[413] Re-run the project setup  · 2026-12-15, steps after the pull
```

`no open updates` when there are none. `kb show <id>` has the instructions. `--json` prints

```json
{
  "date": "2026-12-15",
  "scope": "proj",
  "updates": [
    {
      "id": 412,
      "key": "proj:update:2026-12-15-postgres-18",
      "scope": "proj",
      "title": "Move the dev database to PostgreSQL 18",
      "summary": "the dev shell now starts PostgreSQL 18",
      "created": "2026-12-15",
      "pull_only": true,
      "commit": "3f0c2a9d4b7e5c1a8f6d2e0b9c4a7f1e3d5b8c2a"
    }
  ]
}
```

`created` is the day the task was made, in kb's timezone; `commit` is null for a note whose
commit git did not name. Exit 0 always, so a session hook can call it: an error is one line on
stderr, or `{"error": "...", "updates": []}` under `--json`.

`--team` reads every developer of the team (the list `kb status` shows, you included) through
the team's read-only access, a block each by handle: `<handle>: up to date`, `<handle>: n open`
and a line per update (`[ivan:412] …`), or `<handle>: unreadable: <why>` for a kb that cannot be
read, its schema older than update notes included, which is never counted as up to date. Under
`--json`: `{date, scope, team: [{user, readable, updates}]}`, each update with its `ref`
(`ivan:412`, your own as the bare id), and `{user, readable: false, error}` for an unreadable
kb; on an error of your own kb, `{"error": "...", "team": []}`. Local mode has no team:
`--team` refuses there.

The kb plugin runs `kb sync git --fetch` and then `kb updates --json` every 30 minutes of a
session and shows a toast for each open update it has not shown in that session.

## Direct tasks

A direct task is a task one developer writes in their own kb for one other developer of the team,
its addressee, whose kb takes a copy of its own; only the two of them read either. Reasoning:
[adr/0017](adr/0017-a-task-for-one-teammate-is-a-direct-task-read-by-its-addressee.md).

- **Sending**: `kb add TITLE --to HANDLE` with the usual `--body`, `--body-file`, `--summary`,
  `--tag`, `--scope` and `--link`. The record is a task, origin `sent`, the addressee in `peer`,
  `sched` age with `escalation` `{"whisper": 0, "normal": 0, "loud": 10}` and `days = any`: on the
  standup from its first day, loud after ten working days. The duplicate check leaves out direct
  tasks to other developers: the same text to two of them is two tasks. Refused: yourself, a handle not on the team (or whose
  role cannot log in), another `--kind`, a schedule flag (`--due`, `--plan`, `--window`, `--once`,
  `--repeat`, `--anchor`, `--days`, `--escalation`), `--source`, `--external-id`, local mode.
- **The copy**: `kb sync team` makes one for each open task sent to me: origin `team-sync`, source
  `team`, `external_id` `<sender>:<id>` (`kb show ivan:312` reads the sender's record), the sender
  in `peer`, the sender's title, summary, body and tags, in the scope of the sender's scope's name
  if I have one, else `global`. Loud from its first day: `escalation`
  `{"whisper": 0, "normal": 0, "loud": 0}`, `days = any`.
- **Private to the two of them**: a record with a peer is private whatever its scope (the trigger
  `records_private_peer`); the team's policies show a private record, its events and its links to
  the developer its `peer` names, and to nobody else. No direct task is a search hit, its peer's
  search included. `kb merge` merges two records only when they have the same peer, and
  `kb promote` refuses a direct task on either side.
- **The sender's side, as the addressee acts**: the copy done (`kb done ID "comment"`) closes the
  sender's record, `done by <addressee>: <comment>`; the copy declined (`kb archive ID --reason`)
  keeps it open, appends `declined by <addressee>: <reason>` to its body once and makes it loud; a
  snoozed or edited copy changes nothing there. A copy superseded or merged away reads as declined,
  its note (`superseded by [n]`, `merged into [n]`) as the reason.
- **The addressee's side, as the sender acts**: an edit of the sender's title, summary or body
  reaches an open copy, except a field its addressee edited by hand (`kb edit`, `kb append`); tags
  and scope stay as the copy got them. The sender's record closed (done or archived) withdraws an
  open copy (`withdrawn by <sender>`); a sender's record the addressee can no longer read leaves
  the copy as it is. A copy done or archived is never touched again; a retry is a new task. A copy
  deleted by raw SQL comes back at the next sync.

`kb sync team [--json]` reads every other kb of the team and writes only yours, one sync at a
time per kb (an advisory lock: a second waits for the first, as in `kb sync git` and
`kb sync odoo`; two at once would each make the same record). It prints, when
there is anything to say, a count line and a line per change:

```
team: 1 from teammates open, 1 new, 0 updated, 0 withdrawn; sent: 2 open, 1 done, 0 declined
  new Unpin [517] and archive [495]: from ivan
  [298] ivan:2701: done by ivan: unpinned 517, archived 495
```

A kb that cannot be read is named after `unreadable:`; one older than direct tasks holds none and
is skipped without a word. Exit 0 always, an error one line on stderr (`{"error"}` under
`--json`); local mode is silent.

`kb inbox [--scope S] [--json]` lists the open copies of the view, oldest first
(`[2701] from ivan: Unpin [517]  · 2026-12-17`, or `no direct tasks from teammates`); `--json`
prints `{date, scope, inbox: [{id, from, key, scope, title, summary, created}]}`. Exit 0 always,
as a session hook calls it: an error is one stderr line, or `{"error", "inbox": []}`.

`kb sent [--all] [--scope S] [--json]` lists the open tasks you sent (`--all`: the closed ones too)
and where each stands, read from its addressee's kb: `not delivered yet: <handle> has not synced
since (last kb session: <date>)`, `not delivered: <why>` (not on the team, their kb cannot be read
or predates direct tasks), `with <handle> since <date> as [<handle>:<id>]`,
`done by <handle>: kb sync team closes it here`, `declined by <handle>: <reason>`; a closed one by
what it was closed with. `--json`: `{date, scope, sent: [{id, to, title, created, open, state}]}`.

`kb today` marks a direct task after its title, `(from ivan)` or `(to petra)` (`peer` under
`--json`), and `kb show` adds a line `direct task: from ivan`. The kb plugin runs `kb sync team`
after the update check every 30 minutes and shows a toast for each sent task a teammate answered
and each copy its sender withdrew in that run, and each open copy it has not shown in that
session.

## Scopes and the view

The scope filter of `today`, `next`, `search` and `index`: `--scope S` shows S plus `global`;
without the flag, the cwd inside a `[scopes]` directory selects that project (a project may have
several directories, each selecting it: [adr/0018](adr/0018-a-project-scope-can-hold-several-directories.md)),
and outside every directory everything is shown, `personal` included. `add` outside every
directory needs `--scope`.

The same view rules every command that takes a REF (`show`, `links`, `graph`, `log`, `why`,
`done`, `skip`, `snooze`, `append`, `edit`, `pin`, `unpin`, `archive`, `supersede`, `merge`,
`link`, `unlink`, `promote`, and the `--link` targets of `add`), each of which accepts `--scope S`: a record outside
the view is refused with `not visible in this scope: [id] is in scope <s>; rerun with --scope <s>`
(exit 1, no title printed), reads and writes alike. `links`, `graph` and the link section of `show`
hide neighbours outside the view and end with `n linked records in other scopes (hidden)`
(`hidden_links` under `--json`).

## The team's kbs

Every developer has a database of their own on the team server, `kb_<handle>`, and writes only
that one. Every other one they read: `--user HANDLE` on `show`, `search`, `links`, `graph`, `log`,
`context` and `query`, or `HANDLE:REF` for the record (`kb show ivan:369`, `kb links ivan:369`),
which prints the other kb's ids the same way (`[ivan:412]`). A write never reaches another kb:
`kb append ivan:369 …` is refused (`no record ivan:369 in your kb: …`), and so is `kb link` to one;
the database refuses raw SQL the same way. In your own kb, `kb merge` keeps private and shared
apart: a private record (personal, or of a private scope) merges into a private one only, or its
history would reach the team. A glossary key starts with a scope, never a handle
(`proj:term:Quotation` is yours).

In another developer's kb you see their project and global records, every scope of them unless
`--scope` says; their private records, personal and of the projects they made private, are not
there for you at all: not the records, not their events, not a link to or from one, not a word of
them in the search, whose statistics are counted without them, not even which scopes are private.
A link from one of their records to a private one is no link to you (no `hidden` line). The rule is
the database's, row-level security, not kb's:
[adr/0013](adr/0013-one-postgresql-server-a-database-per-developer.md),
[adr/0014](adr/0014-a-project-scope-can-be-private.md).

### Private projects

`kb scope private NAME` hides a project scope of yours from the team: its records, their events,
every link with an end in it, its search index, and the name itself. `kb scope share NAME` shows it
again, every record with its whole history. `kb scope add NAME PATH --private` registers a scope
hidden from the start. A new scope is shared unless said; `global` is always shared and `personal`
always private. Nothing else changes for you: the project's directories, sources, sessions and
view work as before, and `kb scope list` marks it `(private)`. Privacy is the scope's, so it
covers every directory of the scope, one added later included.

The database keeps the list (`private_scopes`, yours alone) and writes every record's `private`
flag from its scope, a raw write included; the team's policies test the flag. Privacy is per
scope: a record you write to `global` from a private project's session is shared.

`kb search --team QUERY` asks your kb and every other one you may read and merges them by
reciprocal rank: every kb's first hit, then every kb's second, yours first among equals. A line is
`[ivan:369] kind slug title  rrf`; `--json` adds `user`, `ref` and `rrf` to each hit. A kb that does
not answer is named on stderr and left out.

## The tables

What `kb query` reads and writes ([configuration.md](configuration.md#raw-sql)); dates are
`timestamptz` in UTC, days are `date`.

| Table | Rows |
| --- | --- |
| `records` | one per record: the columns of [Records](#records) and of each kind (`sched`, `due`, `window_rrule`, `anchor`, `days`, `repeat`, `snoozed_until`, `skips`, `backlog`, `escalation`; `state`, `accepted_on`, `task_keys`, `synced_tags`; `session_id`, `opened_at`, `closed_at`, `reason`, `no_summary`, `title_hint`; `git_commit`, `pull_only`; …), `tags` a `text[]`, `private` (hidden from the team: written by a trigger from the scope, never by hand) |
| `events` | one per event: `record_id`, `kind`, `at`, `note`, `payload` (JSON text: `payload::jsonb`), `session`, `skip_window` (a skip's window, one skip per window) |
| `links` | one per relationship: `a`, `type`, `b` (`kb link A TYPE B`), `created_at`, `origin` |
| `postings`, `field_lengths` | the search index: a term's count per record and field, each field's length, the record's `private`; written by a trigger from the record's text, so a raw `UPDATE` is indexed as it commits |
| `meta`, `counters` | the syncs' state and the id counter; not the team's to read |
| `private_scopes` | one per project scope you made private (`scope`, `since`); not the team's to read |

```sql
SELECT r.id, r.title FROM links l JOIN records r ON r.id = l.b
WHERE l.a = 412 AND l.type = 'RELATED';                    -- what 412 relates to
SELECT kind, at, payload::jsonb FROM events WHERE record_id = 412 ORDER BY at DESC, id DESC;
```

## Sessions

A Session is the record of one Claude session: the hooks build the skeleton, Claude writes the
body. Its slug is `<YYYY-MM-DD>-<n>`, where `n` is the lowest number no record of that date carries,
counted across every scope rather than per scope, so a second scope's first session of the day takes
the next free number. Its own properties: `session_id` (Claude's id, unique among sessions),
`source` (`startup` | `resume` | `clear` | `compact` | `fork` | `migrated`), `opened_at`,
`closed_at`, `reason` (the SessionEnd reason), `no_summary` and `title_hint`. The title is the intent, the body
the narrative in the old journal shape (Intent / Tags / Files touched / Done / Decisions / Open
threads).

- `kb session open --scope S --id SESSION_ID --source SRC [--title T]` — the SessionStart hook.
  Creates the Session record for that id (slug `<date>-<n>`, an `opened` event) or, when the id is
  already there, leaves it as it is, so resume and compact re-enter the same session; a closed one
  is re-opened, and a placeholder title takes the new source. `--title` is the session's title in
  the app, stored as `title_hint` (120 characters, the record's own title untouched); a later open
  with another one updates it.
- `kb session close [--id SESSION_ID] [--reason R] [--body TEXT|-|--body-file F] [--title T]` — the
  SessionEnd hook plus Claude's summary: `closed_at`, `reason` and a `closed` event on the first
  call. `--body` and `--title` write the narrative, then or any time later; `no_summary` follows the
  body being empty, so a later `--body-file` clears it. The body given replaces the one there, the
  session's notes included; the event of the call (`closed` or `edited`) keeps the old text in its
  `before`.
- `kb session note [--id SESSION_ID] TEXT | --body-file F` — body += `**<today>:** TEXT`, an
  `edited` event, and `no_summary` cleared. An empty note is an error.
- `kb session current [--scope S]` — `[id] slug (open since <ts>)` of the current session; exit 1
  with `no open session` when there is none.
- `kb session list [--scope S] [--limit N] [--open]` — newest opened first, as
  `[id] slug  title  · opened <ts>  open|closed <ts>  · N created / M touched`.

### The current session

Every command that writes an event stamps the event with the session it belongs to and links the
record to it: a record created now gets `(record)-[:OPENED_IN]->(session)`, a record merely touched
gets `(session)-[:TOUCHED]->(record)`, one edge per pair. Which session that is:

1. `KB_SESSION` in the environment: the Session carrying that `session_id`, whatever its scope. The
   hook exports it, so this is the normal path. An id no session carries links nothing, silently.
2. `CLAUDE_CODE_SESSION_ID`: the agent's own session, open or closed. Claude Code puts this in the
   environment of every command it runs, while `KB_SESSION` only ever reaches a hook's own
   process - so for everything an agent types itself, this is the step that answers. An id no
   session carries falls through to the guess below.
3. Otherwise the most recently opened Session still open and not archived, inside the view scopes
   (`--scope S` = S + global, else the cwd scope + global), opened within the last 24 hours.
4. Otherwise nothing: the event carries no session, no edge is written, and no command fails.

Step 3 is a guess, and it is wrong whenever more than one session is live in a scope: they all
resolve to whichever opened last, so one agent's notes land in another's journal. It is wrong
again right after `session close` - the closed session drops out and the next write picks up
whoever is still running. A session opened in `global` sits inside every project's view, so it
outranks an older project session too. Steps 1 and 2 are the answer, and between them they cover
the hook and the agent.

A session the caller owns is returned whether it is open or closed: a note written after the
journal belongs to the session that earned it, not to whoever is still running.

`--id` is a REF like any other, with one exception: **a session whose id is the caller's
`KB_SESSION` is addressable from any cwd** by `session open`, `close`, `note` and `current`. It is
this process's own session, and the hook that opened it knew the scope better than the directory
does. Every other session obeys the view and is refused without printing its title. All four
commands share the rule deliberately: were `open` alone to ignore the view, a session opened in one
scope and resumed from another cwd would reopen and then refuse to close, so it would stay open,
keep winning the 24-hour fallback and never reach the no-summary line. Export `KB_SESSION` around
the hook's `session open` call; without it a cross-scope resume is refused loudly instead of
leaving behind a session nothing can close.

**`OPENED_IN` is single-valued on write.** A record is created once, in one session, so writing
one moves it: `kb link <record> OPENED_IN <session>` drops the record's edge to any other session
and says `(moved from [id])`. Re-pointing a record at the session that really created it is that
one command, with no `unlink` behind it. The one place two survive is a merge - `records merge`
carries the absorbed record's `OPENED_IN` onto the survivor, which genuinely then holds two
histories.

`Event.session` still carries the raw `KB_SESSION` when it names no session record, since it
answers which process wrote the event, not which record was open. `no_summary` follows the body
whichever command writes it, `session note`, `session close --body`, `edit --body` or `append`.
