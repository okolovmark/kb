# Install, upgrade, footprint

What `kb-setup` writes and where, how to upgrade, and what kb needs from the network. The team
server itself is set up once, by whoever runs it: [server.md](server.md). Back to the
[README](../README.md).

## Install

You need three things from the server's admin, handed over in person: your handle (lower case,
say `ivan`), the password `kb admin add-user ivan` printed, and a copy of the server's certificate
(`server.crt`, public, with its SHA-256 to compare).

```sh
nix profile install github:okolovmark/kb
kb-setup --host kb.example.invalid --user ivan --sslrootcert ~/Downloads/server.crt   # asks for the password
kb status
```

`kb-setup` is idempotent and safe to re-run with no arguments. It writes the `[server]` table of
the config (every other line of the file stays as it was), the password to
`~/.config/kb/pg-auth` (0600, asked once, `--password-stdin` reads it from stdin), the
certificate copy to `~/.config/kb/server.crt` (printing its SHA-256: the one the admin read out),
then connects as `kb_ivan` and puts the schema of the database
`kb_ivan` in place, or brings it up to this kb's version. Nothing runs on your machine: no service,
no data directory. `--dry-run [--home DIR]` prints what it would write and touches nothing.

| Path | Content |
| --- | --- |
| `~/.config/kb/config.toml` | the config; `[server] host`, `user` (and `port` when given) written by kb-setup ([configuration.md](configuration.md)) |
| `~/.config/kb/pg-auth` | your password, one line, 0600 |
| `~/.config/kb/server.crt` | a copy of the server's self-signed certificate; TLS checks the server and the name you connect by against it (`verify-full`); never fetched from the server |
| `~/.claude/settings.json` | the kb plugin on `CLAUDE_CODE_PLUGIN_DIRS` (below) |

The server checks everything else: your role may write only your own database, every other
developer's is read-only to you, and their personal records and private projects are not there
for you at all ([adr/0013](adr/0013-one-postgresql-server-a-database-per-developer.md),
[adr/0014](adr/0014-a-project-scope-can-be-private.md)).

## Claude Code plugin

`claude-plugin/` is a function-hooks plugin (Claude Code mods, early access), installed with the
package as `~/.nix-profile/share/kb/claude-plugin`. Claude Code loads it from the `env` block of
`~/.claude/settings.json`, and `kb-setup` puts it there (`--no-claude-plugin` skips the step):

```json
{ "env": { "CLAUDE_CODE_PLUGIN_DIRS": "~/.nix-profile/share/kb/claude-plugin" } }
```

The step keeps every other key and every other folder on the list, replaces an earlier kb plugin
path (a store path from `nix run`), and leaves a settings file that is not a JSON object untouched.
Without kb in the profile it registers the package's own folder (`KB_PLUGIN_DIR`, set by the
wrapper), which a garbage collection can remove: re-run `kb-setup` after `nix run`. The plugin loads
from the next Claude Code session.

| Piece | What it does |
| --- | --- |
| band above the prompt | `N notices` when any wait, then the project list's counts (loud, normal, due, others, sessions without summary; notices are not among them) and a button per list: `project` opens the pane on the cwd scope's own tasks, `personal + global (N)` on the personal and global ones, N being how many are open |
| pane, `/kb` | first, when any wait, the notices (`kb --json notices show`): a card each with the title, the whole body and `dismiss` (`kb notices dismiss <id>`); then one of two lists, `→ <the other list>` switching between them: the project list (`kb --json next --all` less the personal and global tasks; from a cwd in no scope, every project's) or the personal list (`kb --json next --all --scope personal`, which carries the global tasks), grouped by level, the others (every open task below normal, whisper and silent) folded; each task a card with `open`, `done` (asks yes/no), `snooze` (tomorrow), `+7d`, `skip` (window tasks); `open` shows the record in the same pane (body, links to follow, events) and `← today` goes back; `/kb <id>` opens a record |
| session row | this session in kb: `not closed` with what it touched (files from Edit/Write, commits from `git commit` output or `git log -1` after a quiet one, PR urls from `gh pr create`, kb writes from Bash, subagents included), `✓ closed`, or `closed` with `N new since closing`; `close session` sends Claude the full close as the person's words: open threads and lessons into kb, the repos checked, the journal written, the session archived when nothing is left to ask |
| `/journal`, tool `mcp__kb__write_journal` | the journal alone: one prompt-cached request over the session's own transcript, then `kb session close --title … --body-file …` |

kb runs in the session's project root, so the scope is the cwd scope. Tests: `claude plugin test
claude-plugin`.

## Checking on it

`kb status` prints the server and whether it answers, your database and role, the schema, the
counter, the records, the team (every kb database you may read, yours included), PostgreSQL's
version and kb's own, `0.1.0 (d37ecb6)`: the commit the installed build comes from
(`--version` prints the same, `kb_rev` under `--json`). It exits 1 when the server cannot be
reached or the schema is missing or older than this kb (run `kb-setup`).

Without the server (no VPN, no network) every command fails within `[server] connect_timeout`
seconds with one line naming the server; the standup and the index print it on stderr and exit
0. There is no offline copy: the session goes without memory until the server is back.

## Backup and restore

```sh
kb backup                                 # pg_dump of your database to ~/kb-backups/kb_<you>-<date>.dump
kb restore ~/kb-backups/kb_ivan-2026-12-11.dump
```

`kb backup` dumps your own database (custom format, kb keeps running) into `[backup] dir`,
created 0700: personal records are in it. `kb restore` first dumps the database as it is to
`pre-restore-<date>.dump` (the path goes to stderr), then loads the file in place of its tables in
one transaction: a load that fails changes nothing. The team's read access is put back after it.
A Neo4j dump from before the move is refused with the command that reads it (`kb migrate neo4j`).
The server also dumps every kb database and the roles each night, kept 14 days
([server.md](server.md)); those are the admin's.

## Upgrade

```sh
nix profile upgrade kb --refresh
kb-setup          # brings your database's schema up to the new kb's
```

Without `--refresh` the upgrade re-locks the commit nix already fetched and rebuilds the old code
while printing "upgrading"; `kb --version` names the commit the installed build comes from.
A release that changes the schema makes `kb status` exit 1 with `schema: missing or older than
this kb, run kb-setup` until `kb-setup` runs; a teammate's kb that has not been upgraded yet is
still readable.

## Footprint

Nothing on your machine but the package and three small files. The search index lives with the
records on the server: measured on the store of 2026-12-11 (2,258 records, 20,121 events, 5,392
links) the database is 92 MB, 64 MB of it the search index (484,119 postings), and a search over
it takes 4 ms (median, 10 ms p95) on the server, plus the network's round trip.
