---
state: accepted
date: 2026-12-10
amends: [5, 10]
areas: [kb]
---
# 0011 kb holds every decision record

Date: 2026-12-10
Status: accepted; amends [0005](0005-records-events-and-links-in-the-graph.md) and
[0010](0010-one-odoo-source-per-scope.md); amended by
[0019](0019-a-sync-refuses-another-odoos-answer.md) (a record is matched by its key in every mode)

## Context

Decision records lived as Markdown files in each repository's `docs/adr`, numbered by hand. Two
branches took the same number, a record needed a commit and a pull request of its own, and an
agent read a project's records from the files of whatever branch it stood on. The user decided
that a project keeps its decision records in one of three places, its mode:

- **odoo**: an Odoo model beside the project's tasks (`project.decision.record`), with
  server-issued keys like the tasks' (`<project key>-ADR-<n>`) and four states: draft,
  accepted, superseded (naming its replacement) and retired.
- **git**: the repository's `docs/adr`, each file with a YAML front matter carrying the same
  fields, read from the default branch. Public repositories stay here.
- **kb**: kb alone, for projects without a repository and for the `global` and `personal`
  scopes.

In every mode agents read the records the same way, through kb (`kb search --kind adr`,
`kb context`, `kb show <key>`), and write them where the mode keeps them. Before this change kb
knew none of it: the `decision` kind holds decisions below the bar of a record, written by hand.

## Decision

- **A kind of its own, `adr`.** `(:Record:Adr)`, beside `decision`, which stays as it is. Its
  key is `external_id`, `<prefix>-ADR-<n>`, and its title `<key> <title>`; `state` is draft,
  accepted, superseded or retired; `source` is `odoo`, `git` or `manual`; `accepted_on` is the
  day it was accepted and `task_keys` the keys of its tasks. A replacement `SUPERSEDES` what it
  replaces, an amendment is `RELATED` to what it amends. Every command that takes a REF takes a
  key too (`kb show SHOP-ADR-42`), tasks' keys included; a key several records in the view
  carry is refused, naming them.
- **The state decides what an agent sees.** A draft is live and marked `(draft)` wherever its
  title is printed (search, context, show); an accepted record is live; a superseded or retired
  one is archived, so search finds it only with `--all` and context leaves it out.
- **A synced record is a read-only copy.** Its source is the truth and kb writes only to the
  truth of each mode: `edit` of its title, body or state, `append`, `archive`, `supersede` and
  `merge` refuse it, naming where it is changed. The sync owns its title, body, state and
  archive. Tags and the summary stay kb's: a tag added by hand is never taken away, the ones
  the sync added (`synced_tags`) follow the source, as a task's do (0009).
- **Odoo: the same command, the same source.** `kb sync odoo` reads the decision records of the
  source's project as well, every one, whoever wrote it: the tasks it pulls are the user's, a
  project's decisions bind everyone in it. An Odoo with the model is known by the task field
  `decision_record_ids` in the `fields_get` the sync already asks; an Odoo without it syncs its
  tasks as before, silently. `project_id = 0` reads every project's records. The small fields
  are read every run; the body and the task keys only for a record whose `write_date` moved
  since kb stored it. A record gone from Odoo (only a draft can be deleted) is archived. The
  sync only reads.
- **Git: `kb sync git`, one source per scope.** `[sources.git.<name>]` names a checkout (the
  scope's `[scopes]` path by default), a scope and a key prefix. The sync reads
  `docs/adr/<number>-<slug>.md` at `origin/<default branch>` (`origin/HEAD`) through git: it
  never fetches, and never reads the working tree or another branch, so a record in kb is a
  record merged. The key is `<prefix>-ADR-<number of the file>`. The front matter is a flat
  mapping, `state`, `date`, `supersedes`, `amends`, `modules`, `areas` and `tasks`, read by kb
  itself. A file without a state, with a front matter kb cannot read, or sharing its number
  with another file is skipped and named; a file gone from the branch is archived.
- **kb mode: kb issues the key.** `[adr.prefixes]` gives a scope its prefix. `kb add --kind
  adr` takes the next number of that prefix: one above the highest any record carries or the
  prefix ever issued (a Meta node whose write lock the add takes first, so two adds at once
  queue). A scope without a prefix is refused with the setting to add. A new record is
  accepted, `--draft` makes a draft, and `kb edit --state` moves it; superseded only through
  `kb supersede OLD NEW`, which names the replacement.
- **A prefix is a key space.** No prefix is given twice among the enabled git sources and the
  kb-mode prefixes, checked when the config loads.
- **Knowledge, not compost.** `kb context` lists decision records with the other knowledge
  records sharing an area or a type, and `kb search --kind adr` finds them. `kb consolidate`
  never merges, condenses or archives one, and the duplicate check of `kb add` compares a
  decision record with decision records only: a note on its subject is context, not a
  duplicate of a record nobody may append to.

## Consequences

- A project in Odoo mode needs nothing new: its session hook already runs `kb sync odoo`. A
  project in git mode adds `kb sync git` to its hook.
- kb sees `origin` as of the last fetch: a record merged upstream arrives after the next
  `git fetch` in the checkout.
- A file without front matter is skipped, and named in every sync's summary, until it gets one.
- The first sync of an Odoo with the model reads every body; later runs read the bodies of the
  records that changed. A change of the area vocabulary re-tags the records at the next sync,
  since the modules are read every run.
- An unchanged decision record is not written at all, not even `synced_at`.
- The record JSON of every kind gains `state`, `accepted_on`, `task_keys`, `synced_tags`,
  `odoo_id` and `odoo_write_date`, empty outside decision records (from kb 1.3.0 a synced task
  has its `odoo_id` too, for its link).
- A checkout whose clone left `origin/HEAD` unset fails its sync, naming
  `git remote set-head origin --auto`; the other sources still run and the exit stays 0.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Reuse the `decision` kind | It holds decisions below the bar of a record, written by hand; states, keys and read-only copies would change it for all of them. |
| Read the working tree, or the branch checked out | An uncommitted edit or an unmerged branch would reach agents as an accepted record. |
| `git fetch` before reading | A network call at every session start, and a session offline fails; the user chose the default branch as the checkout knows it. |
| A YAML library | A dependency for a flat mapping of scalars and lists. |
| Read every body at every sync | Every session start would carry every record's body over RPC; `write_date` says which changed. |
| Ask `ir.model` whether the model exists | A call more per sync, and read access to `ir.model`; the task field is part of the model's contract and the sync asks `fields_get` anyway. |
| Read only the decision records the user wrote | A decision binds the whole project, whoever wrote it. |
| Let kb write to a synced copy | The next change in the source would overwrite the edit without a word; the truth is where the record is changed. |
