---
state: accepted
date: 2026-12-15
amends: [11]
areas: [kb]
---
# 0016 Environment updates are notes in the project repository

Date: 2026-12-15
Status: accepted; amends [0011](0011-kb-holds-every-decision-record.md) (`kb sync git --fetch`
fetches the default branch first when asked)

## Context

Each developer of a project runs a development environment from the project's repository. Some
changes merged there need every developer to act: pull, then rebuild a shell, restore a dump,
rerun a setup script. The team announced these in a chat. Nothing tracked who had acted, an
announcement scrolled away, and the assistant that does the work in a session never saw it.

Every developer has a kb of their own, which reads the project's repository at the default
branch at session start (`kb sync git`: 0011, 0012), and nobody writes another developer's kb
(0013).

## Decision

**An update is a note in the project's repository.** A pull request that teammates must act on
carries `.kb/updates/<YYYY-MM-DD>-<slug>.md`: a front matter with `title` (required), `summary`
and `pull_only` (default true), and a body written to the assistant: what changed, what to run
after the pull. It is reviewed and merged with the change it describes. A file kb cannot read is
skipped and named in every sync, as a decision record without a state is.

**Each developer's kb turns each note into a task of its own.** `kb sync git` reads the notes at
`origin/<default branch>`, as it reads `docs/adr` and the glossary, and keeps one task per note
in the source's scope: key `<scope>:update:<file stem>`, source `git`, origin `update-sync`, the
commit that added the file to the default branch in `git_commit` and `pull_only` beside it
(schema version 3). The task is an age task with every threshold at zero working days and
`days = any`: loud from its first day, on any day, through the urgency function as it is (0002).
A note is a task once: a task done or archived is never opened again; an edited note rewrites
the title, summary and body of an open task only, a field edited by hand excepted; a note gone
from the branch archives its open task.

**The pulled commit closes it.** Every `kb sync git` closes each open task with `pull_only`
whose commit the checkout's `HEAD` holds (`git merge-base --is-ancestor`), with a `done` event
naming the commit. A note with `pull_only: false` has steps after the pull that no commit proves:
`kb done` closes it.

**The assistant hears it first, the developer decides.** `kb updates [--json]` lists the open
update tasks of the scope; a project's session hook prints them, and the assistant offers the
update and does it on the developer's yes. The kb plugin runs `kb sync git --fetch` and
`kb updates --json` every 30 minutes of a session and toasts each update it has not toasted yet,
so a note merged mid-session reaches the developer too. `--fetch` fetches the default branch
first, at most 10 seconds, and the sync goes on with what the checkout has when the fetch fails;
without the flag the sync fetches nothing, as before.

**The team view reads, never writes.** `kb updates --team` reads every developer's open update
tasks through the team's read-only access (0013), a block per developer: the updates, or
`up to date`. A kb that cannot be read, its schema older than update notes included, is named
unreadable, never up to date.

## Consequences

- No database is written by anyone but its owner, and a release asks nothing of a lead: merging
  the note is the announcement.
- A note reaches a developer at the first sync after a fetch brought it: the session start reads
  the default branch as last fetched, the plugin fetches every 30 minutes.
- Closing on the commit trusts the pull: a note whose steps after the pull matter says
  `pull_only: false`.
- A checkout on a branch without the commit (a feature branch) keeps the task open until that
  branch holds it.
- Schema version 3 needs `kb-setup` after the upgrade. Until it runs, that developer's sync of a
  repository with notes fails on the missing columns, and the team view names their kb
  unreadable.
- A task done or archived stays so: a note withdrawn and merged again does not bring it back. A
  task deleted with raw SQL comes back at the next sync.
- The record JSON of every kind gains `git_commit` and `pull_only`, empty outside update tasks.

## Alternatives considered

| Option | Why not |
| --- | --- |
| A team lead writes the task into each developer's kb | It breaks one database per developer (0013): every kb would take writes from another role, and every release would need an action from the lead. |
| An announcement in the team chat | Nothing tracks who acted, and nothing is there for the assistant to read or do. |
| A session hook that warns when the checkout is behind origin | It says that something changed, not what to do, and tracks nothing. |
| Close on `kb done` only | Every update would wait on a word from each developer; the pull is the common case and proves itself. |
| Fetch at every sync | A network call at every session start, and an offline session waiting on it (0011); `--fetch` and the plugin's half-hourly run cover it. |
| The commit in an event's payload, no schema change | `kb updates` and the team view would read the events of every task; a column says it on the record. |
