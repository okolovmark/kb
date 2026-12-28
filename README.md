# kb

Your notes, your todo and your session history in one store: on a PostgreSQL of its own on your
machine, or on your team's, where it is yours to write and your teammates' to read.

```console
$ kb today
kb today 2026-09-15 (acme-erp)
[283] L4 scream  file the quarterly return           · T-0
[144] L3 loud    chase the supplier price list       · 16 working days since 2026-08-20
[207] L2 normal  write up the migration decision     · T-5
+17 quiet (whisper), kb next
```

Nothing above was typed into a list that morning. The deadline counts down on its own, the untouched
thread gets louder as it ages, and the quiet ones stay quiet until they are worth the attention.

## Why it exists

A flat list of todos lies to you. Everything on it looks equally urgent, so you re-read all of it
every morning and re-decide what matters. kb keeps the decision inside the task instead. A tax
payment screams on its due date and never before. A weekend chore appears on Saturday and goes quiet
on Monday. A ticket grows louder the longer it sits on you. None of them shout on a day off.

The same store holds what you know, not only what you owe. A note, a rule you want followed, a
reference and the session you learned it in are all records, linked to each other, searchable in one
place, and small enough to hand to an assistant at the start of every session. And with a team,
what one developer learned the others can read: every kb is on one server, each developer writes
their own, and the database lets nobody else write it.

## Highlights

- **Urgency is computed, never maintained.** Five levels from silence to a scream, derived from the
  schedule, the events and a working-day calendar. `kb why <id>` prints the arithmetic.
- **Five kinds of schedule**, because "due" is not one thing: a hard deadline, a soft plan, a
  recurring window, an ageing thread, and a one-off notice that waits, off the standup, until you
  dismiss it.
- **Scopes keep work and life apart.** A personal record never appears in a project session, and a
  command reaching across scopes refuses by name instead of leaking the title. On the server, no
  other developer sees it at all, nor a project you made private (`kb scope private NAME`).
- **The team's kbs, read-only.** `kb show ivan:369`, `kb search --user ivan …`, or
  `kb search --team …` across everyone's. The database enforces it: a role per developer, and
  row-level security hiding the personal records and the private projects from the rest.
- **Updates the team must act on, tracked.** A pull request that needs every developer to do
  something after the pull carries a note in `.kb/updates/`; each developer's kb makes it a loud
  task, the assistant offers to do it, and the developer's own pull closes it. `kb updates --team`
  shows who has not updated yet.
- **A task for one teammate, from kb to kb.** `kb add ... --to ivan` writes it in your kb; ivan's
  kb takes a loud copy at its next `kb sync team`, his assistant offers it, and when he closes or
  declines it your record follows. Only the two of you read it; `kb sent` shows where each stands.
- **Sessions are records too.** What you did, what it touched and what it opened form one subgraph.
- **Context by area.** Records carry area tags from a vocabulary the project keeps in its own repo;
  `kb context <task>` lists what is known about those areas, and the rules for the kind of work
  the task does, before the work starts, and `kb add` refuses a record that duplicates an open
  one.
- **Search that finds what Lucene found.** kb's own BM25 per field, in plain SQL, measured equal to
  the Lucene index it replaces.
- **Raw SQL whenever you want it.** `kb query` reads and writes your own kb; the commands are a
  convenience, not a cage.
- **Installed through Nix, the server too.** One `nix profile install`, one `kb-setup --local`
  for kb on its own PostgreSQL on your machine; or one `kb-setup` against a team server, which is
  a Nix configuration for a plain Linux box. A `kb backup` moves a kb from either to the other.

## Install

On your own machine, for you alone (Nix with flakes, a Linux with systemd):

```sh
nix profile install github:okolovmark/kb
kb-setup --local
kb status
```

`kb-setup --local` makes a PostgreSQL cluster of kb's own under `~/.local/share/kb/postgres`, run
by a systemd user unit, reachable only by your login user over a unix socket: no server, no
password, no network port. With a team server instead:

```sh
nix profile install github:okolovmark/kb
kb-setup --host kb.example.invalid --user ivan --sslrootcert server.crt   # asks for the password
kb status
```

The server's admin gives you, in person, a handle, a password and a copy of the server's
certificate (`kb admin add-user`, [docs/server.md](docs/server.md)); `kb passwd` changes the
password later. `kb-setup` is idempotent and safe to re-run. It
writes the `[server]` table of `~/.config/kb/config.toml`, the password and the certificate beside it,
connects as you over TLS and puts the schema of your database in place, plus the kb plugin on
`CLAUDE_CODE_PLUGIN_DIRS` in `~/.claude/settings.json` when Claude Code is installed (a standup
pane and a session journal; `--no-claude-plugin` skips it). `kb status` exits non-zero whenever
the server cannot be reached or something needs `kb-setup` again, an upgrade included. The details
are in [docs/install.md](docs/install.md).

## Everyday use

```sh
kb add "pay the quarterly tax" --due 2026-10-15               # deadline: screams from the day itself
kb add "write the channel post" --window weekend              # only on Saturday and Sunday
kb add "clean the filter" --plan 2026-09-20 --repeat interval:30d   # 30 days after each time you finish
kb add "review the distributor PR"                            # no schedule: ages in working days

kb today                     # the standup: everything at normal or above
kb next                      # the same, down to a whisper
kb next --all                # every open task, the silent ones too
kb notices show              # the one-off notices (--once), kept off the standup
kb notices dismiss 301       # close one once read (the plugin pane has a dismiss button)
kb why 144                   # why this one is loud today
kb done 283 "shipped in the September release"
kb snooze 144 2026-09-19
```

Outside the personal scope every record names at least one area (`--tag`): one of the project's,
from its `.kb/tags.toml`, or a built-in one. `kb tags` lists them. A record too close to an open
one is refused with the match (exit 5); `kb append` adds to that one, `--distinct` creates it
anyway.

Facts are the same command with a kind:

```sh
kb add "Payment terms are shared across companies" --kind reference --tag billing \
  --summary "One term record serves every company, since the 2026 cleanup." --body-file note.md
kb search "payment terms shared across companies billing"   # the words, plus a rephrasing or two
kb show reference_payment_terms       # by slug or by id
kb links reference_payment_terms      # what it relates to, blocks or supersedes
kb show 412 --field body --json       # one field, whole

kb search --team "payment terms"      # every developer's kb, merged
kb show ivan:369                      # a record of ivan's kb, read-only
```

A rule an assistant must follow every session is a pinned record: feedback is pinned when it is
created, `kb pin` pins anything else. Pins have two levels. The few rules that must never be
missed are critical (`kb add ... --critical`, or `kb pin <id> --critical`): `kb index` prints them
first, marked `CRITICAL`, so a session start short on room drops the normal ones before them.
`kb pin <id> --normal` demotes one, `kb unpin <id>` takes it off the list.

Every command explains itself with `--help`, and `kb --help` lists them all. Worth knowing beyond the
above: `append` and `edit` grow a record, `archive`, `supersede` and `merge` retire one without
deleting anything, `skip` closes a missed window, `promote` ties a thread to a ticket, `index` prints
the summary an assistant reads at session start, `context` lists what is known about a task's
areas, `consolidate` proposes merges, condensing and archiving of knowledge records (and writes
nothing), `tags` shows the vocabulary, `session` manages the session record, `sync odoo` and
`sync git` pull tickets, decision records, a project's glossary and its update notes in,
`updates` lists the open update tasks (`--team`: everyone's), `sync team`, `inbox` and `sent`
carry direct tasks between teammates' kbs, `backup` and `restore`
handle the dumps, `query` takes SQL, `passwd` changes your password on a team server, and
`admin` adds and removes the team's developers and resets their passwords.

## How it is organised

A **record** is a row with an id, a title, a markdown body and a scope. Its kind is one of `task`,
`note`, `howto`, `feedback`, `reference`, `decision`, `adr`, `term` or `session`. Ids are never
reused, and everything except a task also carries a slug you can type instead of the number; a
ticket or a decision record also answers to its key (`kb show SHOP-ADR-42`), a glossary term to
`<scope>:term:<name>`.

A **decision record** (`adr`) is written where its project keeps them, in an Odoo, in the
repository's `docs/adr` or in kb alone, and kb holds a copy of every one: draft, accepted,
superseded or retired, the last two archived. `kb context` lists the live ones with the other
knowledge, and a synced copy is read-only. A copy that cannot be read (no source, a sync that
never ran or keeps failing, a copy older than a day) is said: `kb adr check`, and a line on
stderr after every read of decision records, so an empty answer is never taken for "no record".

A **glossary term** (`term`) is one entry of a project's domain glossary, the `CONTEXT.md` its
repository keeps beside the code. `kb sync git` reads the file from the default branch, one
read-only record per term, tagged with the areas the term names and linked to the tasks and
decision records whose keys it mentions, so `kb context` hands an agent the words of a task's
areas before the work starts.

An **update task** is a task `kb sync git` makes from a note of a project's `.kb/updates/`, merged
with the change it describes: loud from its first day, in every developer's own kb, and closed
by the sync once the checkout's `HEAD` holds the commit that added the note (or by `kb done` when
the note says there are steps after the pull). `kb updates` lists yours, `kb updates --team`
everyone's.

A **direct task** is a task for one other developer of the team: `kb add ... --to HANDLE` writes
it in your kb, theirs keeps a loud copy (`kb sync team`), and your record closes when they do
theirs, or turns loud with their reason when they decline it. Only the two of you read either.
`kb inbox` lists the ones sent to you, `kb sent` the ones you sent; in Claude Code the band's
`inbox` button lists the first, its `sent` button the second with where each stands.

A **scope** is `global`, `personal`, or the name of a project you configured, with one directory
or several (a project's checkout for a new version of its platform beside the old one, say). What
you see depends on where you stand: inside a project you see that project plus `global`, and
`--scope personal` is how you look at the rest. The team reads every scope of yours but `personal` and the
projects you made private.

**Events** are rows of their own, so a record carries its own history: every edit, completion, skip,
snooze and sync, each one stamped with the session that wrote it.

**Relationships** come from a closed vocabulary: `RELATED`, `SUPERSEDES`, `BLOCKS` and `PART_OF`,
plus `OPENED_IN` and `TOUCHED`, which a session uses to say what it created and what it changed.
A task an open task blocks stays silent until its blockers are done.

**Tags** are closed too. An area tag names a module or subsystem and pulls context; a type tag
(`bug`, `migration`, `data_fix`, …) says what kind of work it is and pulls the knowledge records
of the same type, whatever their area. A project's areas live in
`.kb/tags.toml` in its repository, so a team shares one list and changes it by pull request.

The urgency table, the working-day calendar and the session rules are in
[docs/model.md](docs/model.md).

## Configuration

`~/.config/kb/config.toml`, written by `kb config init`, printed by `kb config show`. Unknown keys
and wrong types are errors, so a typo is loud. The keys most people touch:

| Key | Default | Decides |
| --- | --- | --- |
| `general.timezone` | `Asia/Manila` | which day "today" means |
| `scopes` | empty | project name to directory, or to several (the first is the primary), the map behind the scope view; `kb scope add NAME` registers the current directory, as one more directory of an existing NAME |
| `calendar.country` | `PH` | whose public holidays are not working days |
| `escalation.*` | 14/7/2 calendar days, 5/10/15 working days | when each schedule starts speaking up |
| `sources.odoo.<name>.enabled` | `false` | pull your open tickets in as tasks, with their areas, links, brief and estimate where the Odoo has them, and the project's decision records; one source per Odoo, each bound to a scope |
| `sources.git.<name>.enabled` | `false` | pull a repository's `docs/adr` in as decision records (with a `prefix`), its glossary as terms (`glossary`, `CONTEXT.md` by default) and its update notes (`.kb/updates`) as loud tasks, from the default branch; one source per scope; `kb scope adr NAME PREFIX --git` and `kb scope glossary NAME` write one |
| `adr.prefixes` | empty | scope to key prefix: `kb add --kind adr` there issues `<prefix>-ADR-<n>`; `kb scope adr NAME PREFIX` writes one |
| `adr.stale_hours` | `24` | how old a synced copy of decision records may be before `kb adr check` and the reads call it unavailable |
| `server.host`, `server.user` | empty | the team server and your handle; `kb-setup` writes them |
| `server.local` | `false` | kb on its own PostgreSQL on this machine; `kb-setup --local` writes it |

Every key, the Odoo sources and the per-record overrides are in
[docs/configuration.md](docs/configuration.md).

## Backups

A team server dumps every developer's kb and the roles each night
([docs/server.md](docs/server.md)). Your own, whenever you like:

```sh
kb backup                                     # pg_dump to ~/kb-backups/kb_<you>-<date>.dump
kb restore ~/kb-backups/kb_ivan-2026-12-11.dump
```

`restore` dumps the current database before it loads anything and loads in one transaction, so a
truncated archive cannot cost you the store. The same dump moves a kb between a team server and
your own machine, either way ([docs/install.md](docs/install.md#moving-between-a-team-server-and-your-own-machine)).

## More

- [docs/model.md](docs/model.md) — records, tags, duplicates, schedules, urgency, decision records,
  glossary terms, update tasks, sessions
- [docs/configuration.md](docs/configuration.md) — every config key, `.kb/tags.toml`, the Odoo and
  git sources, the glossary file, update notes
- [docs/install.md](docs/install.md) — what is written where, upgrading, footprint
- [docs/server.md](docs/server.md) — the team server: setting it up, developers, backups, alerts
- [docs/adr/](docs/adr/) — why the hard-to-reverse choices were made
- [DEVELOPMENT.md](DEVELOPMENT.md) — building, testing and changing kb

A personal project: no support promised, no contributions expected.
