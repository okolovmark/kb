# Moving from the local Neo4j store

Until the move to the team server ([adr/0013](adr/0013-one-postgresql-server-a-database-per-developer.md))
every developer's kb lived in a Neo4j of their own (`neo4j-kb.service`, a user unit). `kb migrate
neo4j` copies that store into your database on the server once. Back to the
[README](../README.md).

The imports of a file-based memory (`kb migrate state|nodes|journal`) were one-time steps of the
first install and are gone; a kb from before 2026-12 still has them.

## Before

1. **Take a Neo4j dump with the old kb**, before the package is upgraded: `kb backup` writes
   `~/kb-backups/kb-<date>.dump` (it stops the service for the dump and starts it again). Keep it:
   it is the store as it was, and the old kb can `kb restore` it.
2. **Get your database on the server.** The admin runs `kb admin add-user <you>` and hands you the
   password; then upgrade and connect:

```sh
nix profile upgrade kb --refresh
kb-setup --host <server> --user <you> --sslrootcert server.crt
```

The old `neo4j-kb.service` keeps running: the new kb neither stops nor removes it, and `kb-setup`
says it is still there. Run the copy right after `kb-setup`, before a Claude Code session opens.

## The copy

```sh
kb migrate neo4j --dry-run      # read, copy and check, then roll back
kb migrate neo4j
```

```text
records:  2258 in Neo4j (adr 127, decision 44, feedback 57, howto 32, note 73, reference 141, session 634, task 999, term 151); 2258 copied, 0 already here
links:    5392 (BLOCKS 14, OPENED_IN 1040, PART_OF 83, RELATED 1229, SUPERSEDES 5, TOUCHED 3021); 5392 copied
events:   20121; 20121 copied with their records
meta:     8; 8 copied
counter:  2498
check:    every record under its id, kind and time; the links and events of the records copied now: ok
export:   /home/you/kb-backups/neo4j-export-2026-12-11.json
```

- **What it reads.** The Neo4j on `127.0.0.1` at the old config's `[neo4j] bolt_port` (`--bolt-port`
  overrides it), with the password in `~/.config/kb/neo4j-auth` (`--auth-file`; absent: no auth).
  Read only: the service keeps running and its data is not touched.
- **The export.** Everything read goes first to `[backup] dir/neo4j-export-<date>.json` (0600:
  personal records are in it). `kb migrate neo4j --from-export FILE` reads that file instead of
  Neo4j, for a second run once the service is gone.
- **What it writes.** Every record under its own id, slug and key, with its events in their order,
  every link of kb's vocabulary, the meta rows (the syncs' state, the decision record numbers) and
  the id counter, raised to the store's. Personal records too: on the server only you see them.
  A relationship outside the vocabulary and a record property this kb does not know are named in
  the report (`skipped:`, `dropped:`), not copied silently.
- **The check.** Before the commit the database must hold every record of the store under its id,
  with its kind and creation time, and the links and events of the records copied now; a
  difference rolls the whole copy back and names it.
- **Run it before anything else writes.** The new database numbers its records from 265, like the
  store did: a session the plugin opened before the copy takes an id the store uses. The copy then
  stops, names those records and writes nothing; delete them (`kb query "DELETE FROM records WHERE
  id IN (...)"`) and run it again. A slug or a session id another record already has stops it the
  same way.
- **Running it again is safe.** A record of the store already in the database is left alone with
  its events and links, and so is a meta row: a second run copies nothing, a link removed since
  stays removed, and records you wrote since are kept. Search works at once: the database indexes
  every record as it is written.

## After

When `kb today`, `kb search` and `kb show` answer as before, retire the old store:

```sh
systemctl --user disable --now neo4j-kb.service
rm ~/.config/systemd/user/neo4j-kb.service && systemctl --user daemon-reload
```

Keep the Neo4j dump of step 1 and the JSON export as long as you like; the data directory
(`~/.local/share/kb/neo4j`, the `[neo4j] data_dir` of the old config) and `~/.config/kb/neo4j-auth`
can go once you are sure, and so can the `[neo4j]` table of the config.

## What changed for an agent

- `kb query` takes SQL. A Cypher statement is refused with the replacement; for one field of one
  record, `kb show REF --field F --json` (REF an id, a slug or a key).
- `kb search` takes words, BM25-ranked: no Lucene syntax (quotes, `field:`, `AND`/`OR`, `*`).
- `[369]` is a record of your kb; `[ivan:369]` one of ivan's, read with `kb show ivan:369`.
