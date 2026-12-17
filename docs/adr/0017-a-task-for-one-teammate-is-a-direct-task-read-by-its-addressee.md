---
state: accepted
date: 2026-12-17
amends: [13, 14]
areas: [kb]
---
# 0017 A task for one teammate is a direct task, read by its addressee

Date: 2026-12-17
Status: accepted; amends [0013](0013-one-postgresql-server-a-database-per-developer.md) (a
private record has one named reader: the developer its `peer` names) and
[0014](0014-a-project-scope-can-be-private.md) (the private flag follows the peer as well as the
scope)

## Context

A developer who finds something another developer's assistant should do (a stale pinned rule in
their kb, a record to fix) writes it to them in the team chat. The text is written for the other
assistant already ("the ids below are records in your kb"), but it reaches that assistant only if
its developer pastes it in, and the answer travels back the same way: two people copy one
assistant's words to the other. Nothing records whether it was done.

Measured on the team's server (2026-12-17): of the five other people with a kb there, four ran 100
to 118 sessions each in the last 30 days. One review of the team's kbs went out as four chat messages, a
list of record ids each; one developer archived all nine records named the next day and answered
in the chat with a report their assistant wrote; whether the others acted cannot be told from
anything kb or the chat holds. About five such messages went out in three weeks.

Two channels already bring work into a developer's kb, both by reading, never by writing it: the
Odoo sync (tasks assigned in a tracker) and the update notes of 0016 (one note for every
developer). A ticket is heavy for "unpin two records", and an update note goes to everyone. Every
kb is written by its owner alone (0013), and 0016 rejected writing a task into another developer's
kb for that reason.

## Decision

**A direct task is a task in the sender's own kb, with one addressee.** `kb add TITLE --to HANDLE`
makes it: kind task, origin `sent`, the addressee's handle in a new column `peer`. Only a task:
something to do, which ends done or declined. The addressee is another developer of the team whose
role can log in; yourself, a handle not on the team, another kind, a schedule flag, `--source` and
`--external-id` are refused. One sender, one addressee: the same text for three people is three
tasks, and the addressee cannot forward one.

**Both records are private to the two of them.** A trigger of its own, `records_private_peer`,
which fires after 0014's `records_private` and writes the whole flag, sets it on every record with
a peer, whatever its scope, so the team reads neither. It is a trigger apart so that an older kb's
`kb-setup`, which writes `records_private` and its function again, leaves it in place; and
`kb-setup` now refuses a database whose schema is newer than its own. The team's
policy on `records`, and the look-ups of `events` and `links`, let a reader see a private record
whose peer is the reader (`'kb_' || peer = current_user`): the addressee reads the sender's record
and its history, the sender reads the addressee's copy and its history. The search index keeps the
record's flag as before and the policy on it is unchanged: no direct task is ever a search hit, not
even for its peer, who reads it by id. Nobody writes another developer's database; 0013's write
rule stands, its read rule gains one named reader. Two records merge only when they have the same
peer (a merge moves the history), and neither side can promote a direct task to a ticket: it
stays tied to the other developer's record.

**The addressee's kb keeps a copy, by reading.** `kb sync team` reads every other kb of the team.
For each open task sent to me it makes a copy of my own: origin `team-sync`, source `team` (a new
source: the truth is another developer's kb), `external_id` `<sender>:<id>`, the sender in `peer`,
the sender's title, summary, body and tags, in the scope of the sender's scope's name when I have
one, else `global` (never my `personal`). The copy is loud from its first day, as an update task
is (age, every threshold zero, `days = any`): a colleague's request waits at the top of the
standup until it is done or declined. The sender's later edits of the title, summary and body
reach an open copy, except a field I edited by hand (tags and scope stay as the copy got them);
the sender's record closed (done or archived) before the copy withdraws it (archived,
`withdrawn by <sender>`). A sender's record I can no longer read leaves my copy as it is: a
teammate's kb that reads empty for a moment (a restore between its steps) or a policy an older kb
wrote must never close a colleague's task. A copy done or archived is never touched again: a retry
is a new task. A copy deleted by raw SQL comes back at the next sync. One sync at a time per kb
(an advisory lock): two sessions syncing at once would make the same copy twice.

**The sender's record follows the copy.** It is on the sender's standup from its first day, on
any day and in any scope, and loud after ten working days (age,
`{"whisper": 0, "normal": 0, "loud": 10}`, `days = any`). The same sync,
reading my copies in the addressees' kbs, closes my record when its copy is done (`done by
<addressee>: <their comment>`), and when the copy is declined (archived with a reason) keeps it
open, appends `declined by <addressee>: <reason>` to its body once, and makes it loud: what to do
next is the sender's call. A copy superseded or merged away reads the same way, its note as the
reason (`superseded by [n]`, `merged into [n]`). A snoozed or edited copy changes nothing on the sender's side.

**Each side hears it once and the work waits for a yes.** The sync prints a line per new copy and
per sent task closed, declined or withdrawn, so the session it ran in names each once; the kb
plugin runs it every 30 minutes and toasts each sent task answered and each copy withdrawn in that
run, and each open copy once. `kb inbox` lists the
open copies (a session hook prints them, as it prints update tasks), `kb sent` the sent tasks and
where each stands in its addressee's kb: not delivered and why, with them, done, declined. The
copy's text is a colleague's instructions: the assistant names the sender and acts on its
developer's yes, never on its own.

**Version 4 of the schema** adds `peer`. A kb older than that holds no direct tasks: a sync reads
nothing from it, and `kb sent` says a task sent to it is not delivered because its kb predates
direct tasks.

## Consequences

- A remark for a teammate's assistant reaches it without a person in between, and its answer comes
  back to the sender's kb on its own; the chat keeps discussions, people without kb, secrets and
  anything without an action.
- Privacy is to the two developers, not from the server: its superuser reads everything (0013).
- A task sent to a developer who has not upgraded kb waits, named undelivered, until they do.
- Ten separate tasks to one developer are ten loud tasks on their standup: related items go in one
  task.
- Each sync connects to every other kb of the team; at five developers it is a handful of
  connections per run.
- The policies of `records`, `events` and `links` name `peer`, which `records_view` now includes
  so a reader's search still reads the index alone; a raw `UPDATE` of `peer` moves a record in or
  out of the team's view and its search rows with it, as a change of scope does.
- A sender who deletes their record by raw SQL leaves the addressee's copy open: the addressee
  declines it. An older kb's `kb-setup` run on a version-4 database (on a second machine, say)
  keeps every direct task private but writes the policies without the peer: the two stop reading
  each other's records until the newer kb's `kb-setup` runs again; no copy is closed meanwhile.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Keep writing in the chat | Two people copy one assistant's text to the other, and nothing tracks whether it was done. |
| A ticket in the tracker, assigned to the teammate (it reaches their kb through the Odoo sync) | Heavy for a two-line request: a board item with its own process, visible to everyone the board is. |
| An inbox table in every database that the team may insert into | It breaks 0013's write rule, which 0016 upheld: a colleague's raw write would reach your database. |
| A direct task readable by the whole team | Simpler (no policy change), declined: a remark on someone's work stays between the two of them. |
| Forwarding a copy to a third developer | The third developer would have to read a record addressed to someone else: a wider policy for a case a decline with a reason covers. |
| The sender sets the copy's urgency or a deadline | A colleague's priorities would rank above the addressee's own; every copy is loud, and that is the one rule. |
