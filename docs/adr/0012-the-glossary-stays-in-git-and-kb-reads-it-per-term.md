---
state: accepted
date: 2026-12-10
amends: [11]
areas: [kb]
---
# 0012 The glossary stays in git and kb reads it per term

## Context

A project keeps its domain language in a glossary, `CONTEXT.md` at the root of its repository:
each canonical term, what it means, the model or module behind it and the words to avoid. An
agent pointed at the file reads all of it or none: a long glossary (over a hundred terms) costs
its whole length in every session that opens it, and an agent that skips it uses the words the
project chose to avoid. kb already hands a task its knowledge by area
(`kb context`, 0007, 0008), and since 0011 the decision records of every project as well; the
glossary was the one piece of a project's knowledge kb could not reach.

Since 0011 a project may keep its decision records in its Odoo. The glossary could have gone
the same way, or into kb as hand-written notes.

## Decision

- **The glossary stays in git.** The file is the truth. A term changes in the same pull request
  as the code that gives it its meaning, is reviewed with that code, and ships with it; a
  glossary in Odoo or in kb would change on its own schedule and drift from the code it
  describes. Decision records record why a choice was made at a moment, so they can live beside
  the tasks; a glossary describes the code as it is, so it lives with the code.
- **kb reads it per term.** `kb sync git` reads the file of each git source, one record of the
  new kind `term` (label `Term`) per term: a line `**Name**:` or `**Name** (annotation):`, its
  block running to the next term or heading. A term is identified by its name within its scope
  (`external_id` `<scope>:term:<name>`, a form no task's or decision record's key can take); its
  body is the block, with the annotation as its first line and its section as its last. A
  record per term is what lets `kb context` hand a task the few terms of its areas instead of
  the whole file, and `kb search --kind term` find one.
- **Areas and links come from the text.** A term carries every module-like area of the scope's
  vocabulary (a name with `_`, as a module's technical name has) its text names as a whole word,
  and the names of an optional `_Areas_:` line; a plain word area such as `pipeline` or `home`
  is prose as often as the area, so only `_Areas_` gives it. A name there
  outside the vocabulary is a warning, never a new area (0007). It is `RELATED` to the tasks
  and decision records in its view whose keys it names, edges of their own origin
  (`glossary-sync`), rebuilt on every sync, never touching the decision records' (`git-sync`).
- **Read-only.** A term record is a copy: `edit` of its title or body, `append`, `archive`,
  `supersede`, `merge`, `done`, `skip`, `snooze` and `promote` refuse it, naming the glossary
  file and the next `kb sync git`; `kb add` does not take the kind. Tags and the summary stay
  kb's, as on a synced decision record (0011).
- **Merged only.** The file is read at `origin/<default branch>` as last fetched, through git,
  like `docs/adr` (0011): never the working tree, a local commit or another branch, so a term in
  kb is one merged. A term gone from the file, renamed or deleted, is archived; one that comes
  back is unarchived. A file absent at the branch holds no term.
- **One git source reads both.** `[sources.git.<name>]` gains `glossary`, the file's path in the
  repository (`CONTEXT.md` by default, empty for none), and its `prefix` becomes optional (empty:
  no `docs/adr`); an enabled source reads at least one of them. `kb scope glossary NAME` writes
  such a source for a scope whose decision records live elsewhere.

## Consequences

- A git source of the configs before this reads `CONTEXT.md` too, when its repository has one;
  one whose repository has none prints its decision record line alone, as before.
- A project whose decision records live in Odoo or kb gets a git source with no prefix, for the
  glossary alone; its session hook adds `kb sync git`.
- A term stays out of `kb index`, the standup and `kb consolidate`: it is reference, read when a
  task's areas call for it, not a rule for every session nor compost to merge.
- A rename is an archive and a new record: the name is the identity, and the file does not say
  that two names are one term.
- A name the file holds twice is skipped and named in every sync until it is fixed, its record
  kept; a bold line that is no term heading is a warning naming its line.
- The record JSON is unchanged: a term uses `synced_tags`, `external_id` and `origin` as they are.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Move the glossary to Odoo, beside the decision records | It would change apart from the code it describes and miss the review of the pull request that changes its meaning. |
| One record for the whole file | `kb context` would hand every task every term, which is what reading the file already did. |
| Terms written by hand in kb | A second copy to keep in step with the file, by people who edit the file. |
| Read the working tree | An unmerged rename would reach every agent as the project's language. |
| Match area names case-insensitively | Prose words ("Odoo", "Home") would tag terms with the built-in areas of the same name. |
| A term's key without its scope | Two projects use the same words; the key must not collide across scopes. |
