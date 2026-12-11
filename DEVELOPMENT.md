# Development

Building, testing and changing kb, and where the code lives. Back to the [README](README.md).

```sh
nix develop                           # Python 3.14 venv: kb editable from src/, pytest, ruff, uv; PostgreSQL 18 and openssl on PATH; KB_PG_BIN set
pytest                                # 417 tests; one throwaway PostgreSQL per run on a unix socket in a temp dir, ~60 s
ruff check . && ruff format --check .
claude plugin test claude-plugin      # the Claude Code plugin; claude plugin validate claude-plugin checks its manifest and hooks
uv lock                               # after editing dependencies; uv.lock is what the flake builds (UV_NO_SYNC=1 in the shell)
```

`nix develop` outside the checkout needs `REPO_ROOT=/path/to/kb` exported (the editable install
resolves `$REPO_ROOT/src`); `pytest` finds `src/` through `pythonpath` in pyproject.toml from any cwd.
`nix build` reads the git tree, not the working directory: a new file is invisible to it until
`git add`, and the build succeeds without it (the wrapper then fails on import).

The tests share one PostgreSQL, set up as the team server is: `kb_team` and `kb_admin` by
`admin.init_roles`, then the developer `mark` (the CLI's user) by `admin.add_user`, which makes
the role, the database and its schema. The `kb_env` fixture empties mark's tables, resets the
counter to 264 and points the CLI at a config with mark's `[server]`, scope `proj` and
`KB_TODAY=2026-09-14` before each test; reader tests connect as `ivan`, a second developer, to
mark's database (`test_team.py`); `test_server.py` runs `kb-server init` on a temp directory and a
second PostgreSQL on the files it renders, TLS and all; the scope's `.kb/tags.toml` defines the area `demo`, and the test helpers give an
`add` without `--tag` the built-in area `tooling` (`conftest.with_area`), so only the tag tests
meet the refusal. The fake Odoo of `test_sync_odoo.py` has no `project.decision.record` unless a
test installs it (the `odoo_adr` fixture), so every older sync test is also the case of an Odoo
without decision records; the git tests of `test_adr.py` and `test_glossary.py` push to a bare
`origin` in the test's temporary directory and clone it into the `proj` checkout. The search eval of ADR 0006 holds employer content and is never committed; it runs against a
migrated copy of a real store, outside the repository.

## Layout

```
flake.nix          uv2nix build: packages.{default,kb,postgresql}, apps.{default,kb-setup}, devShells.default
pyproject.toml     project, dev group, ruff and pytest config; uv.lock is the source of truth
src/kb/            cli.py (click group, every command), setup.py (kb-setup), config.py,
                   db.py (connection, schema, row-level security, the search trigger, counter, meta),
                   admin.py (roles: kb_team, kb_admin, a developer's role and database),
                   backup.py (pg_dump / pg_restore), server.py (kb-server: the box's init, roles,
                   backups, health), runner.py (subprocess seam), records.py (records, events,
                   links, the BM25 search, task bookkeeping),
                   similar.py (duplicate check), tags.py (vocabulary), consolidate.py (proposals),
                   urgency.py (levels, pure), calendar.py (working days, today), sync_odoo.py,
                   sync_git.py (docs/adr and the glossary at the default branch), adr.py
                   (decision records: keys, the upsert both syncs share), adr_check.py
                   (whether a scope's copy of them can be read), glossary.py
                   (CONTEXT.md read per term), changes.py (a sync's change lines),
                   migrate_neo4j.py (the one-time copy of a Neo4j store)
tests/             pytest; conftest starts the throwaway PostgreSQL and adds the developers
server/            the team server: a system-manager flake (module.nix: the units that run
                   kb-server and PostgreSQL), server.toml.example; nix build ./server#systemConfigs.default
docs/              install.md, configuration.md, model.md, server.md, migration.md, adr/ (decision records)
claude-plugin/     the Claude Code plugin: hooks/ (standup pane with notices, session journal),
                   skills/kb-consolidate (review and apply kb consolidate with the user)
```
