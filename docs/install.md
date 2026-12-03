# Install, upgrade, footprint

What `kb-setup` writes and where, how to upgrade, what the database costs on disk and in memory,
and the commands that manage the service. Back to the [README](../README.md).

## Install

```sh
nix profile install github:okolovmark/kb
kb-setup                                                      # idempotent; --dry-run [--home DIR] prints unit + conf, touches nothing
```

`kb-setup` writes the files below, sets the initial password, enables the unit, waits for bolt and
a `RETURN 1`, then creates the schema (constraints `record_id`, `record_slug`, `counter_name`,
`meta_name`, `session_id`; full-text index `record_text` on title, summary, body and brief; range indexes
`record_kind`, `record_scope`, `record_external_id`, `event_kind`) and the `Counter` node (value
264, first allocated id 265). A re-run rewrites what changed and restarts a running service only
when the unit or conf changed.

| Path | Content |
| --- | --- |
| `~/.config/kb/config.toml` | default config, written only if absent |
| `~/.config/kb/neo4j-auth` | `neo4j:<password>`, generated on the first run, 0600 |
| `~/.config/kb/odoo-auth` | the Odoo password, one line, 0600; written by hand when an Odoo source is enabled (a second source names a file of its own) |
| `~/.config/systemd/user/neo4j-kb.service` | `ExecStart=<neo4j store path>/bin/neo4j console`, `Environment=NEO4J_CONF=<conf dir>`, `SuccessExitStatus=143`, `WantedBy=default.target` |
| `~/.local/share/kb/neo4j/conf/` | rendered `neo4j.conf` (package defaults + kb keys) and the package `server-logs.xml`, `user-logs.xml` |
| `~/.local/share/kb/neo4j/{data,logs,run,import,plugins}` | the writable `server.directories.*`, 0700; tx logs under `data/transactions` |
| `~/.local/share/kb/neo4j-pkg` | indirect nix GC root for the neo4j package the unit runs |
| `~/kb-backups/` | dumps; created by the first `kb backup` / `kb restore`, 0700 |
| `~/.claude/settings.json` | `env.CLAUDE_CODE_PLUGIN_DIRS` gets the kb plugin folder, when `~/.claude` exists (below) |

Neo4j is `pkgs.neo4j` from the flake's nixpkgs pin (`nix build .#neo4j`); its store path is baked
into the `kb` and `kb-setup` wrappers as `KB_NEO4J_PACKAGE` and written into the unit.
Neo4j Browser: `http://127.0.0.1:7474`, user `neo4j`, password from `neo4j-auth`.
A user service stops with the last login session unless `loginctl enable-linger $USER`.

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

`kb status` prints the unit state, bolt, the schema, the counter and the versions; the kb line,
like `kb --version`, names the commit the installed build comes from (`0.1.0 (d37ecb6)`,
`kb_rev` under `--json`), which the flake's wrapper sets as `KB_BUILD_REV`. It exits 1 when
the unit is not active, bolt is unreachable, the schema is missing a constraint or index, the
full-text index has an older definition, or the unit runs an older neo4j than the installed
package.

`kb service start|stop|restart` drives `systemctl --user` on `neo4j-kb.service`; `start` and
`restart` return once the database answers. `kb service logs [-n N] [-f]` is
`journalctl --user -u neo4j-kb.service`, 200 lines by default.

Every command that starts the service waits for bolt and a `RETURN 1`, up to `start_timeout`, then
points at the journal.

`kb config show` prints the effective config as TOML and `kb config init` writes the default file,
never overwriting one that exists. The keys themselves are in
[configuration.md](configuration.md).

## Backup and restore

```sh
kb backup                 # stop, neo4j-admin database dump, start
kb restore FILE           # stop, dump the current database, load FILE, start
```

`backup` prints `<backup.dir>/kb-YYYY-MM-DD.dump`, suffixed `-2`, `-3`, … on the same day.
`restore` first dumps the current database to `<backup.dir>/pre-restore-YYYY-MM-DD.dump` (the path
goes to stderr), then runs `neo4j-admin database load`. Backup is manual, with no timer.

Both commands start the service again even when neo4j-admin fails; its output is captured and the
last 20 lines appear only on failure. `database load` runs with `--overwrite-destination`, which
empties the store before reading the archive, so a failed load puts the pre-restore dump back
before the error is reported; if that fails too, the error names the dump to load by hand.

## Upgrade

```sh
nix profile upgrade kb --refresh
kb-setup          # rewrites the unit for the new store path, restarts, re-runs the schema
```

Without `--refresh` the upgrade re-locks the commit nix already fetched and rebuilds the old code
while printing "upgrading"; `kb --version` names the commit the installed build comes from.

Until then `kb status` exits 1 with `upgrade: unit runs <old>, package is <new>: run kb-setup`.
A release that adds a constraint or an index exits 1 the same way, through `schema: incomplete,
run kb-setup`: a database keeps the schema it was bootstrapped with until `kb-setup` runs again.
A release that changes the full-text index (properties or analyzer) says `schema: stale
(record_text), run kb-setup` (`schema_stale` under `--json`); `kb-setup` drops the index,
creates the new one, waits for it and prints `schema:   rebuilt record_text on its new
definition`. Search keeps answering from the old index until then. `CREATE … IF NOT EXISTS`
alone would never replace it: [adr/0006](adr/0006-search-stays-lexical-with-the-summary-indexed.md).

## Footprint (measured 2026-09-15, 412 records)

`neo4j console` is two JVMs: the bootloader (`-Xmx128m`, 183 MB RSS) and the server (heap 512m +
page cache 128m, 976 MB RSS); the unit's cgroup sits at 1.17 GB idle.

Neo4j's own default preallocates 256 MiB per transaction log (`db.tx_log.preallocate`), one per
database: 515 MB of zeros beside a 4.5 MB graph. kb turns it off (`[neo4j] tx_log_preallocate =
false`, the default since 2026-10-21), so a log grows with what is written. The point of
preallocation is to avoid fragmentation and keep write latency predictable; at this size neither
effect is measurable.

An install set up with preallocation on keeps its two 256 MiB files after the switch: neither
`kb-setup` nor a restart shrinks them (measured 2026-10-21: both still 268435456 bytes after the
restart, holding 23.6 MiB and 27 KB of log). A file is replaced only when it rotates, at
`db.tx_log.rotation.size` (256 MiB) of content; the rotation truncates it to what was written.

To get the space back sooner, force that rotation (checked on a scratch copy with Neo4j 2026.07.0,
2026-10-21: counts unchanged, `neo4j-admin database check` clean for both databases):

1. `kb backup`.
2. Add `db.tx_log.rotation.size=128k` and `db.tx_log.rotation.retention_policy=keep_none` to
   `neo4j/conf/neo4j.conf`, then `kb service restart`. Community Edition cannot change either
   setting live.
3. `neo4j`: any kb write rotates it.
4. `system`: it rotates only past 256 KiB of log (128k is the floor, rounded up to two 128 KiB
   segments), so it takes about 130 `CREATE USER` / `DROP USER` pairs of a throwaway user run
   against the `system` database.
5. `kb-setup`: it re-renders the conf without the two lines and restarts. The checkpoint at that
   stop deletes an old file under `keep_none` once a transaction has landed in the new one;
   otherwise it stays, already cut to its content, until a later pruning.

Done on the live install 2026-10-21: `~/.local/share/kb` went from 531 MB to 43 MB. `system`
rotated after 124 pairs and its old file was deleted. `neo4j` kept its old file at its 24.8 MB of
log, because the one write landed before the rotation. The three restarts (backup, temporary conf,
`kb-setup`) were 20 to 27 s each, and node and relationship counts were unchanged.

`neo4j-admin database dump` and `load` do not help: the dump carries the 256 MiB log byte for
byte, and the load writes it back.

`systemctl start` returns 3 to 4 s before bolt listens; a stop takes about 10 s. A stop during boot
ends the bootloader with exit 143, which the unit counts as success.
