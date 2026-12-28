# Install, upgrade, footprint

What `kb-setup` writes and where, how to upgrade, and what kb needs from the network. kb runs one
of two ways: on its own PostgreSQL on your machine, for you alone, or on a team server where every
developer has a database and reads the others'. The team server itself is set up once, by whoever
runs it: [server.md](server.md). Back to the [README](../README.md).

You need Nix with flakes on a Linux with systemd; kb is developed and tested on Ubuntu.

## On your own machine

```sh
nix profile install github:okolovmark/kb
kb-setup --local          # your login name is your handle; --user HANDLE picks another
kb status
```

`kb-setup --local` makes a PostgreSQL cluster of kb's own under `~/.local/share/kb/postgres`: the
data directory is named after the PostgreSQL major (`18`), and the directory above it, 0700, holds
the socket. PostgreSQL listens on no network port, and only your login user gets in, by peer
authentication over the socket: no password, no TLS. A systemd user unit,
`kb-local-postgresql.service`, runs it through `kb postgres`, so an upgraded kb starts its own
PostgreSQL binary; it starts with your user session. `kb-setup --local` then makes the role
`kb_<handle>` and its database and puts the schema in place, as below. It is safe to re-run.

| Path | Content |
| --- | --- |
| `~/.config/kb/config.toml` | the config; `[server] host` (the socket directory), `port`, `user` and `local = true` written by kb-setup ([configuration.md](configuration.md)) |
| `~/.local/share/kb/postgres/18/` | the PostgreSQL data directory; `pg_hba.conf` and `pg_ident.conf` let in your login user alone |
| `~/.config/systemd/user/kb-local-postgresql.service` | the unit; `journalctl --user -u kb-local-postgresql` has its log |
| `~/.claude/settings.json` | the kb plugin on `CLAUDE_CODE_PLUGIN_DIRS` (below) |

There is nobody else's kb in local mode: `--user`, `HANDLE:ID`, `kb search --team`, `kb admin`
without `--host` and `kb passwd` say so and stop. Everything else works as on a team server.

## With a team server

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
no data directory. `--dry-run [--home DIR]` prints what it would write and touches nothing, with
`--local` too.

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

### Your password

```sh
kb passwd
```

`kb passwd` gives your role a new generated password on the server and writes it to
`~/.config/kb/pg-auth` (0600); it never prints it. It is staged beside the file first, as
`pg-auth.new`, and moved in once the server has it. If it stops on the way (the network, Ctrl-C),
the staged file stays unless the old password is proven to still work, and the next `kb passwd`
moves it in when the server takes it. Your other
machines still have the old password: copy the file there. A password you forgot, or a file you
lost, is the admin's to reset (`kb admin passwd`, [server.md](server.md)). Passwords are always
generated, 20 characters of a 31-letter alphabet, about 99 bits; none is chosen by hand.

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
| band above the prompt | `N notices` when any wait, then the project list's counts (loud, normal, due, others, sessions without summary; notices are not among them) and a button per list: `project` opens the pane on the cwd scope's own tasks, `personal + global (N)` on the personal and global ones, N being how many are open, `inbox (N)` on the open direct tasks teammates sent you (there with a team server, empty or not), and `sent (N)` on the direct tasks you sent, N being how many are open (no button while you sent none, or kb has no team server) |
| pane, `/kb` | first, when any wait, the notices (`kb --json notices show`): a card each with the title, the whole body and `dismiss` (`kb notices dismiss <id>`); then one of two lists, `→ <the other list>` switching between them: the project list (`kb --json next --all` less the personal and global tasks; from a cwd in no scope, every project's) or the personal list (`kb --json next --all --scope personal`, which carries the global tasks), grouped by level, the others (every open task below normal, whisper and silent) folded; each task a card with `open in Odoo` (a task tracked there), `open`, `done` (asks yes/no), `snooze` (tomorrow), `+7d`, `skip` (window tasks); `open` shows the record in the same pane (`open in Odoo`, body, links to follow, events) and `← today` goes back; `/kb <id>` opens a record. `→ inbox` (and the band's `inbox` button) lists the open direct tasks teammates sent you (`kb --json inbox`): a card each with the sender, the day it came and `open`; `refresh` runs `kb sync team` first, `← inbox` goes back from a record. `→ sent` (and the band's `sent` button) lists the direct tasks you sent (`kb --json sent --all`, refreshed with the lists and after a team sync that answered one): a card each with the addressee, the day it went and where it stands in their kb, red when declined or not deliverable, yellow while not delivered yet, green when done; the closed ones folded under their count; `open` shows your record, `← sent` goes back, `→ project` returns to the lists |
| session row | this session in kb: `not closed` with what it touched (files from Edit/Write, commits from `git commit` output or `git log -1` after a quiet one, PR urls from `gh pr create`, kb writes from Bash, subagents included), `✓ closed`, or `closed` with `N new since closing`; `close session` sends Claude the full close as the person's words: open threads and lessons into kb, the repos checked, the journal written, the session archived when nothing is left to ask |
| `/journal`, tool `mcp__kb__write_journal` | the journal alone: one prompt-cached request over the session's own transcript and the notes its record holds (`kb session note`), then `kb session close --title … --body-file …`; the journal replaces the notes, and the event of the close keeps them |

kb runs in the session's project root, so the scope is the cwd scope. Tests: `claude plugin test
claude-plugin`.

## Checking on it

`kb status` prints the server (in local mode the socket directory) and whether it answers, your
database and role, the schema, the counter, the records, the team (every kb database you may read,
yours included; `- (local mode: no team)` on your own machine), PostgreSQL's
version and kb's own, `1.2.2 (d37ecb6)`: the commit the installed build comes from
(`--version` prints the same, `kb_rev` under `--json`). It exits 1 when the server cannot be
reached or the schema is missing or older than this kb (run `kb-setup`).

Without the server (no VPN, no network, or in local mode the unit not running) every command
fails within `[server] connect_timeout` seconds with one line naming the server; the standup and
the index print it on stderr and exit 0. There is no offline copy: the session goes without memory
until the server is back. In local mode `systemctl --user start kb-local-postgresql` brings it
back, and `journalctl --user -u kb-local-postgresql` says why it stopped.

## Backup and restore

```sh
kb backup                                 # pg_dump of your database to ~/kb-backups/kb_<you>-<date>.dump
kb restore ~/kb-backups/kb_ivan-2026-12-11.dump
```

`kb backup` dumps your own database (custom format, kb keeps running) into `[backup] dir`,
created 0700: personal records are in it. `kb restore` first dumps the database as it is to
`pre-restore-<date>.dump` (the path goes to stderr), then loads the file in place of its tables in
one transaction: a load that fails changes nothing. The team's read access is put back after it,
whether the load went through or not; while it runs the team reads nothing of your kb. A file
that is not a pg_dump custom-format dump is refused before anything is touched.

### Moving between a team server and your own machine

A dump is the same file either way. From a team server to your own machine:

```sh
kb backup                       # on the team server: ~/kb-backups/kb_ivan-<date>.dump
kb-setup --local --user ivan    # the same handle keeps HANDLE:ID references meaning the same
kb restore ~/kb-backups/kb_ivan-<date>.dump
```

From your own machine to a team server: `kb backup`, then `kb-setup --host … --user …` with the
account the admin made, and `kb restore` the file. Load a dump only into an empty kb: the restore
replaces every record, and nothing is merged or renumbered. The dump carries every scope you have,
personal ones included; which of your work records you may take with you is your employer's to
say, not kb's.
The server also dumps every kb database and the roles each night, kept 14 days
([server.md](server.md)); those are the admin's.

## Upgrade

```sh
nix profile upgrade kb --refresh
kb-setup          # brings your database's schema up to the new kb's
```

Without `--refresh` the upgrade re-locks the commit nix already fetched and rebuilds the old code
while printing "upgrading"; `kb --version` names the commit the installed build comes from.

In local mode an upgrade that keeps the PostgreSQL major needs nothing more: the unit runs the new
kb's binary. One that changes the major refuses to start on the old data directory and says so
(`kb status` cannot reach it). Move across with the kb you are leaving: `kb backup` before the
upgrade, then after it move `~/.local/share/kb/postgres/<old major>` out of that directory (a
renamed copy inside it is still found and refused), run `kb-setup --local` and `kb restore` the
dump.
A release that changes the schema makes `kb status` exit 1 with `schema: missing or older than
this kb, run kb-setup` until `kb-setup` runs; a teammate's kb that has not been upgraded yet is
still readable, though `kb updates --team` names one without the columns of update tasks
(schema 3) unreadable, and a direct task sent to one without `peer` (schema 4) waits, named not
delivered in `kb sent`. Upgrade kb on every machine you run `kb-setup` from: `kb-setup` refuses a
database whose schema is newer than its own kb's.

A scope with several directories (an array in `[scopes]`, which `kb scope add` writes for a
name that exists already) needs kb 1.1.0 or newer: 1.0.1 and older stop every command at
that config with `scopes.NAME: expected path string, got list`. Upgrade kb on a machine before
you add a second directory to a scope there. Nothing else changes: a config whose scopes have
one directory each reads the same to every kb, and the schema is not touched
([configuration.md](configuration.md#registering-a-project)).

From 1.1.0 on, the `[neo4j]` table a config kept from before the move to PostgreSQL is an
unknown key like any other, so such a config stops every command with `unknown key: neo4j`:
delete the table. `kb migrate neo4j` is gone with it.

## Footprint

With a team server, nothing on your machine but the package and three small files. In local mode
add the data directory, about the size of the database, and a PostgreSQL process. The search index
lives with the records: measured on the store of 2026-12-11 (2,258 records, 20,121 events, 5,392
links) the database is 92 MB, 64 MB of it the search index (484,119 postings), and a search over
it takes 4 ms (median, 10 ms p95) on the server, plus the network's round trip.
