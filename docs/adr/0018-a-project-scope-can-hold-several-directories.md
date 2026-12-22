---
state: accepted
date: 2026-12-22
amends: [3]
areas: [kb]
---
# 0018 A project scope can hold several directories

Date: 2026-12-22
Status: accepted; amends [0003](0003-one-database-with-scopes.md) (`[scopes]` maps a project
name to one directory or several; the cwd inside any of them selects the project)

## Context

0003 maps a project scope to one directory: the cwd inside it selects the scope, and the scope's
tag vocabulary (0007) and its git source (0011) are read from it. A project that moves to the
next major version of its platform gets a second checkout beside the first, a new repository or
a new tree, and both are worked on for months: fixes land in the old one while the port grows in
the new one. It is still one project: its tickets sync into one scope (one Odoo source per
scope, 0010), its pinned rules, decision records and migration notes are the same, and its
sessions should see them from either checkout.

A second scope for the new checkout splits all of that: the tickets sync into one of the two,
the pinned rules and records of the other are out of view (a project session sees its scope plus
`global`), and joining them later means rewriting the scope of every record. Registering the new
checkout under the old name was refused: `kb scope add` exited 6 for a name that pointed
elsewhere, and `--force` re-pointed it, dropping the old checkout out of the scope.

## Decision

**A `[scopes]` entry names one directory or several.** A string is one directory, as every
config before had it; an array is several: `shop = ["~/projects/shop-16", "~/projects/shop-20"]`.
A directory belongs to one scope. The cwd inside any directory of a scope selects it, by the rule
0003 had for one: the longest directory that contains the cwd wins, whichever scope it belongs
to, so a scope registered inside another's directory still wins there.

**The first directory is the primary.** Where a scope needs one path it takes the primary: its
`.kb/tags.toml` (0007), and the checkout its git source reads when the source names no `path`
(0011), so a scope reads the decision records, the glossary and the update notes of one
repository, from whichever directory a session starts. A git source's `path` overrides it, as
before. Whether a scope is private (0014) and which Odoo source it has (0010) belong to the
scope, never to one of its directories.

**`kb scope add NAME PATH` on an existing name adds PATH**, after the others, or first with
`--primary` (which also moves a directory the scope has already). `--force` keeps its meaning:
PATH alone. A PATH that is another scope's is refused, with `--force` or without, as before.
`kb scope remove NAME PATH` takes one directory out; the scope's only directory is refused,
since a scope taken out of `[scopes]` leaves its records and sources behind, and that stays a
hand edit. kb writes the array only while a scope has more than one directory: a config whose
scopes have one each reads the same to every kb, older ones included.

## Consequences

- A project's checkout for a new platform version joins the scope of the old one with one
  command (`kb scope add NAME` inside it). Sessions in either see the same tickets, rules and
  records, and what they write lands in the one scope.
- The two checkouts share one tag vocabulary, the primary's: a module that exists only in the new
  tree is an area once the primary's `.kb/tags.toml` names it. When the old checkout is retired,
  `kb scope remove` takes it out and the next directory becomes the primary.
- A config with an array does not load in kb 1.0.1 and older (`scopes.NAME: expected path
  string, got list`): kb is upgraded on a machine before a second directory is added there.
- `kb scope list` prints a line per directory, the primary marked when there are several; under
  `--json`, `path` and `exists` stay the primary's, with every directory in `dirs` beside them.

## Alternatives considered

| Option | Why not |
| --- | --- |
| A second scope for the new checkout | Splits one project's tickets, rules and records between two views; joining them later rewrites `scope` on records. |
| A scope that also shows another scope's records (an alias, a parent) | A second kind of view for every query to get right, where 0003 keeps one filter; the records still live in two scopes. |
| Tags and git source read from the directory the cwd is in | One scope would check its areas against a different vocabulary and read different decision records depending on where a session started. |
| A table per scope (`[scopes.NAME]` with `dirs` and `primary`) | Every config of today changes shape; the order of an array already says which directory is first. |
