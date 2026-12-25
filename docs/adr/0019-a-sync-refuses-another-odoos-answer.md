---
state: accepted
date: 2026-12-25
amends: [10, 11]
areas: [kb]
---
# 0019 A sync refuses another Odoo's answer

Date: 2026-12-25
Status: accepted; amends [0010](0010-one-odoo-source-per-scope.md) (a source remembers which Odoo
and project its records came from) and [0011](0011-kb-holds-every-decision-record.md) (a decision
record is matched by its key in every mode, by its Odoo id only when the key alone changed)

## Context

A sync takes its answer as the whole truth: an open task the answer leaves out is closed, a
decision record it leaves out is archived. That holds while the source stays the same Odoo and
project. A company that moves to a new major version with a fresh database keeps the keys of its
tasks and decision records and the URL, and every id changes. Two things then go wrong at the
next session start, whose hook runs the sync:

- the old `project_id` names another project, or none. The answer is empty or somebody else's,
  and every task of the scope is closed and every decision record archived;
- with the right project, decision records were matched by their Odoo id, and the new ids are the
  old ids of other records: one decision got the title and the text of another.

## Decision

**A key is the identity, an id is not.** Decision records are matched by `external_id`, as the
git sync does. Tasks were already matched by key; their body starts with a link the sync wrote,
and that one line follows the task's id and the source's URL.

**The status of a source keeps where its records came from**: the URL, the database, the project
by its key, or its name where it has none, and the user whose tasks they are. A sync compares the
answer with it before it writes, and refuses when:

- the URL, the database or the project is another one;
- the answer has none of the live decision records kb holds;
- the answer has none of the open tasks kb holds, and nothing else says that the source is the one
  of before: a decision record kb holds, or all of the status and an answer with other tasks in it.
  Finishing every task between two syncs is a normal day. When the ids have just become those of
  another database, neither counts;
- the project of `project_id` cannot be read and the answer is empty.

One record alone may have gone, so the second and the third rule start at two; the last one holds
from the first record on, because a wrong `project_id` looks the same. A refusal is a
failure like any other: nothing written, one line at the session start, `kb today` says it.

**`--new-source` takes the answer**, after a dry run that shows the reasons and every change. From
then on the new Odoo is the one compared with.

**The ids say when the database is a new one.** Most of the tasks found by their key have another
id than the one kb stored (the decision records are asked where no task is found: a short table
can be numbered the same again). From that time on, an id kb was given before names something else
and matches no task. No refusal is needed for it, so a move that keeps the
URL, the database name and the project's key just goes on.

## Consequences

- After a move that changes the URL or the database name each developer changes the config, looks
  at the dry run and runs `--new-source` once.
- A sync asks two calls more: whether `project.project` has a key, and the project's row.
- A project that gets another key, or another name where it has no key, is refused until
  `--new-source`. Its decision records keep theirs when the id and the name are the same.
- Somebody without decision records who closes their last two or more tasks between two syncs is
  refused until they have a task again, or until `--new-source`. So is somebody whose project
  cannot be read, with their last one.
- The first sync of a kb with this rule has no status to compare with: there a changed answer
  without decision records and without any of two or more open tasks needs `--new-source`. The same
  holds when a project that could not be read becomes readable at that very sync.
- Two machines on one kb name the Odoo the same way in their configs: with two URLs for it, each is
  refused after the other has synced.
- A record promoted by a bare id while the sync is refused counts as given before the move, and
  gets a second record beside it. Promote by the key.
- An Odoo without keys cannot be told apart by its ids; the dry run is all there is.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Compare the `database.uuid` | Only an administrator may read `ir.config_parameter`; a developer's sync runs with their own rights. |
| Refuse only an empty answer | The old `project_id` can name a project with tasks of its own. |
| Never close more than a share of the tasks at once | A sprint that ends closes many; the share is a guess, the identity is a fact. |
| Ask in the config for the project's key | One more setting to get wrong, and an old config would have no protection. |
