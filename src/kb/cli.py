"""kb command line: records, tasks, standup, sync, search; the team server's admin."""

import contextlib
import contextvars
import dataclasses
import datetime as dt
import functools
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, TypeVar

import click
import psycopg

from kb import (
    admin,
    adr,
    adr_check,
    calendar,
    consolidate,
    db,
    glossary,
    local,
    records,
    scopes,
    similar,
    sync_git,
    sync_odoo,
    tags,
    team,
    updates,
    urgency,
)
from kb import (
    backup as backup_mod,
)
from kb.changes import Change
from kb.config import (
    Config,
    ConfigError,
    GitSource,
    OdooSource,
    Server,
    config_path,
    dump_toml,
    load,
    render_default,
    to_plain,
)
from kb.db import DbError, Tx
from kb.runner import Runner, SubprocessRunner, format_process_error
from kb.setup import write_private

T = TypeVar("T")

# beyond click's 1 (error) and 2 (usage): the two refusals an agent is expected to act on
EXIT_TAGS = 4
EXIT_SIMILAR = 5
# kb scope: a path in no scope (which), a NAME or PATH already taken (add)
EXIT_NO_SCOPE = 3
EXIT_SCOPE_CONFLICT = 6
# the database errors a command turns into one line
DB_ERRORS = (psycopg.Error, DbError)
# the handle whose database this command reads, printed in its ids ([ivan:369]); None: your own
READING: contextvars.ContextVar[str | None] = contextvars.ContextVar("reading", default=None)


def kb_version() -> str:
    """Installed kb version, ``0+unknown`` when kb is not installed as a package."""
    try:
        return version("kb")
    except PackageNotFoundError:
        return "0+unknown"


def build_rev() -> str | None:
    """The commit the installed kb was built from (``KB_BUILD_REV``, set by the flake's wrapper).

    pyproject's version is never bumped per release, so this is what tells two builds apart; a
    dirty tree gives ``<rev>-dirty``. None in the dev shell, where kb runs the working tree.
    """
    return os.environ.get("KB_BUILD_REV") or None


def version_text() -> str:
    """``0.1.0 (d37ecb6)``: the version, then the build's commit when the wrapper names one."""
    rev = build_rev()
    return f"{kb_version()} ({rev})" if rev else kb_version()


def rid(record_id: int) -> str:
    """A record's id as this command prints it: ``369`` in your own kb, ``ivan:369`` in ivan's."""
    handle = READING.get()
    return f"{handle}:{record_id}" if handle else str(record_id)


@dataclass
class App:
    """Per-invocation state shared by the commands: --json, config, runner, whose kb is read."""

    as_json: bool = False
    runner: Runner = field(default_factory=SubprocessRunner)
    home: Path = field(default_factory=Path.home)
    _cfg: Config | None = None
    # --user HANDLE or a HANDLE:REF: another developer's database, read only
    other: str | None = None

    @property
    def cfg(self) -> Config:
        """Config loaded once from the file; a ConfigError becomes a click error."""
        if self._cfg is None:
            try:
                self._cfg = load(home=self.home)
            except ConfigError as exc:
                raise click.ClickException(str(exc)) from exc
        return self._cfg

    def emit(self, data: dict[str, Any], text: str) -> None:
        """Print *data* as indented JSON under --json, else *text* (nothing when it is empty)."""
        if self.as_json:
            if self.other is not None:
                data = {"user": self.other, **data}
            click.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        elif text:
            click.echo(text)

    @property
    def session(self) -> str | None:
        """``KB_SESSION`` from the environment: the session id events are tagged with."""
        return os.environ.get("KB_SESSION") or None

    def current_session(
        self, tx: Tx, scopes: list[str] | None, at: dt.datetime
    ) -> records.Record | None:
        """The Session record this write belongs to (``KB_SESSION``, else the latest open one
        in the view); None when there is none."""
        return records.current_session(tx, scopes, at=at, env_id=self.session)

    def stamp_of(self, current: records.Record | None) -> str | None:
        """What ``Event.session`` gets: the resolved session's id, else the raw ``KB_SESSION``."""
        return current.session_id if current is not None else self.session

    def connect(self, handle: str | None = None) -> psycopg.Connection[Any]:
        """A connection to your database, or to *handle*'s."""
        return db.connect(self.cfg, handle=handle)

    def write(self, fn: Callable[[Tx], T]) -> T:
        """Run *fn* in one transaction on your own database; refused while reading another's."""
        if self.other is not None:
            raise click.ClickException(
                f"{self.other}'s kb is read-only to you: writes go to your own kb, without "
                "--user and without a HANDLE: before the id"
            )
        with self.connect() as conn, db.transaction(conn) as tx:
            return fn(tx)

    def read(self, fn: Callable[[Tx], T]) -> T:
        """Run *fn* in one read-only transaction on the database this command reads."""
        with self.connect(self.other) as conn, db.transaction(conn, read_only=True) as tx:
            return fn(tx)

    def reading(self, handle: str | None) -> None:
        """Read *handle*'s kb from here on (None: your own); a second, different one is refused."""
        if handle is None or handle == self.cfg.server.user:
            return
        db.check_handle(handle)
        if self.cfg.server.local:
            raise click.ClickException(
                f"local mode has no team server: only your own kb is here, not {handle}'s"
            )
        if self.other is not None and self.other != handle:
            raise click.UsageError(f"one kb per command: {self.other} and {handle} named")
        self.other = handle
        READING.set(handle)

    def ref(self, text: str) -> str:
        """*text* without a ``HANDLE:`` in front; the handle, when there is one, is the kb read.

        A glossary term's key starts with its scope (``proj:term:Quotation``), never a handle:
        a scope name, global and personal in front stay part of the ref."""
        handle, sep, rest = text.partition(":")
        if (
            sep
            and rest
            and db.HANDLE_RE.fullmatch(handle)
            and handle not in ("global", "personal", *self.cfg.scopes)
        ):
            with cli_errors():
                self.reading(handle)
            return rest
        return text


pass_app = click.make_pass_decorator(App)


class TagRefusal(click.ClickException):
    """A tag outside the vocabulary, or no area tag where one is needed: exit 4."""

    exit_code = EXIT_TAGS


@contextmanager
def cli_errors() -> Iterator[None]:
    """Turn subprocess, database and file errors into one-line click errors."""
    try:
        yield
    except tags.TagError as exc:
        raise TagRefusal(str(exc)) from exc
    except tags.VocabularyError as exc:
        raise click.ClickException(str(exc)) from exc
    except subprocess.CalledProcessError as exc:
        raise click.ClickException(format_process_error(exc)) from exc
    except FileNotFoundError as exc:
        raise click.ClickException(f"not found: {exc.filename or exc}") from exc
    except psycopg.errors.InsufficientPrivilege as exc:
        raise click.ClickException(f"not allowed: {db.first_line(exc)}") from exc
    except psycopg.errors.ReadOnlySqlTransaction as exc:
        raise click.ClickException(f"read-only: {db.first_line(exc)}") from exc
    # TimeoutError and PermissionError (chmod on a FUSE mount) are OSErrors too
    except (
        *DB_ERRORS,
        ValueError,
        OSError,
        backup_mod.BackupError,
        admin.AdminError,
    ) as exc:
        message = db.first_line(exc) if isinstance(exc, psycopg.Error) else str(exc)
        raise click.ClickException(message) from exc


@click.group(help="kb: personal knowledge graph and todo on the team's PostgreSQL.")
@click.version_option(version_text(), prog_name="kb")
@click.option("--json", "as_json", is_flag=True, help="Structured output as JSON where available.")
@click.pass_context
def main(ctx: click.Context, as_json: bool) -> None:
    """Root group: creates the App unless a test injected one, records --json."""
    logging.getLogger("psycopg").setLevel(logging.ERROR)
    if ctx.obj is None:
        ctx.obj = App()
    ctx.obj.as_json = as_json
    READING.set(ctx.obj.other)


# --- status -----------------------------------------------------------------------------


@main.command(
    help="Server, database, schema, counter, team, versions; exit 1 when the server is "
    "unreachable or the schema is missing or older than this kb (run kb-setup)."
)
@pass_app
def status(app: App) -> None:
    """Print where kb connects and what it finds there; exit 1 when unhealthy."""
    cfg = app.cfg
    server = cfg.server
    info: dict[str, Any] = {
        "server": db.describe(server) if server.host else None,
        "user": server.user or None,
        "database": db.database_name(server.user) if server.user else None,
        "reachable": False,
        "schema_ok": None,
        "counter": None,
        "records": None,
        "team": [],
        "local": server.local,
        "postgres": None,
        "kb": kb_version(),
        "kb_rev": build_rev(),
    }
    try:
        with app.connect() as conn, db.transaction(conn, read_only=True) as tx:
            info["reachable"] = True
            info["postgres"] = tx.value("SHOW server_version")
            info["schema_ok"] = db.schema_present(tx)
            if info["schema_ok"]:
                info["counter"] = db.counter_value(tx)
                info["records"] = records.count_records(tx)
            info["team"] = [db.handle_of(d) for d in db.team_databases(tx)]
    except (*DB_ERRORS, OSError) as exc:
        info["error"] = db.first_line(exc)
    lines = [
        f"server:       {info['server'] or 'not configured, run kb-setup'}"
        + (f" ({'reachable' if info['reachable'] else 'unreachable'})" if server.host else ""),
        f"database:     {info['database'] or '-'} as "
        f"{db.role_name(server.user) if server.user else '-'}",
        f"schema:       {_schema_line(info)}",
        f"counter:      {info['counter']}",
        f"records:      {info['records']}",
        "team:         "
        + ("- (local mode: no team)" if server.local else ", ".join(info["team"]) or "-"),
        f"postgres:     {info['postgres'] or '-'}",
        f"kb:           {version_text()}",
    ]
    app.emit(info, "\n".join(lines))
    if not info["reachable"] or not info["schema_ok"]:
        sys.exit(1)


def _schema_line(info: dict[str, Any]) -> str:
    if "error" in info:
        return f"error: {info['error']}"
    if info["schema_ok"] is None:
        return "unknown"
    return "ok" if info["schema_ok"] else "missing or older than this kb, run kb-setup"


# --- config -----------------------------------------------------------------------------


@main.group(help="Show or initialise the config file.")
def config() -> None:
    """Group for the config subcommands."""
    pass


@config.command("show", help="Print the effective config (defaults merged with the file).")
@pass_app
def config_show(app: App) -> None:
    """Print the effective config as TOML, or as JSON under --json."""
    app.emit(to_plain(app.cfg), dump_toml(app.cfg).rstrip("\n"))


@config.command("init", help="Write the default config file if absent; never overwrites.")
@pass_app
def config_init(app: App) -> None:
    """Write the default config file; an existing file is left untouched."""
    path = config_path(app.home)
    if path.exists():
        click.echo(f"{path} exists, not overwritten")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_default())
    click.echo(f"wrote {path}")


class ScopeTakenError(click.ClickException):
    """NAME or PATH is already taken in [scopes]: exit 6."""

    exit_code = EXIT_SCOPE_CONFLICT


@main.group(
    "scope",
    help="Project scopes in [scopes]: register a directory, take one out, list, find a path's, "
    "give one a decision-record key prefix or a glossary.",
)
def scope_group() -> None:
    """Group for the scope subcommands."""
    pass


@scope_group.command(
    "add",
    help="Register PATH as a directory of scope NAME in [scopes]: a new scope, or one more "
    "directory of NAME; safe to re-run.",
)
@click.argument("name")
@click.argument("path", default=".")
@click.option("--force", is_flag=True, help="Make PATH NAME's one directory instead.")
@click.option(
    "--primary",
    is_flag=True,
    help="Make PATH NAME's primary directory, the one its git source and tags are read from.",
)
@click.option(
    "--private", "private", is_flag=True, help="Hide NAME from the team too (kb scope private)."
)
@pass_app
def scope_add(app: App, name: str, path: str, *, force: bool, primary: bool, private: bool) -> None:
    """Insert or rewrite NAME's entry of [scopes]; every other line of the file stays as it is.

    Exit 0 when added or already there, 6 when PATH already belongs to another scope (even
    with --force). --private marks NAME private in the database first: with the server out of
    reach nothing is written, so no scope is registered unhidden.
    """
    file = config_path(app.home)
    target = scopes.normalise(path, app.home, Path.cwd())
    before = file.read_text() if file.exists() else None
    try:
        text, outcome = scopes.add(before, name, target, app.home, force=force, primary=primary)
    except scopes.ScopeConflictError as exc:
        raise ScopeTakenError(str(exc)) from exc
    except scopes.ScopeNameError as exc:
        raise click.UsageError(str(exc)) from exc
    hidden: int | None = None
    if private:
        with cli_errors():
            _, hidden = app.write(lambda tx: db.set_private(tx, outcome.name, True))
    if outcome.action != "exists":
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        # the loaded config predates the write; nothing else in this run reads it again
        app._cfg = None
        load(path=file, home=app.home)  # a bad write fails here, loudly, not in the next command
    lines = {
        "added": f"scope {outcome.name} added: {outcome.path} ({file})",
        "extended": f"scope {outcome.name} also covers {outcome.path} "
        f"({directories(outcome.paths)}) ({file})",
        "primary": f"scope {outcome.name}'s primary directory is now {outcome.path} "
        f"({directories(outcome.paths)})",
        "updated": f"scope {outcome.name} now points at {outcome.path}",
        "exists": f"scope {outcome.name} already {outcome.path}",
    }
    line = lines[outcome.action]
    data: dict[str, Any] = {
        "action": outcome.action,
        "name": outcome.name,
        "path": outcome.path,
        "paths": list(outcome.paths),
        "file": str(file),
    }
    if private:
        data["private"] = True
        line += f"\n{private_line(outcome.name, hidden or 0)}"
    app.emit(data, line)


def directories(paths: tuple[str, ...]) -> str:
    """A scope's directories counted, with its primary: ``2 directories, primary ~/a``."""
    if len(paths) == 1:
        return f"1 directory: {paths[0]}"
    return f"{len(paths)} directories, primary {paths[0]}"


@scope_group.command(
    "remove",
    help="Take PATH out of the directories of scope NAME in [scopes]; the scope and its other "
    "directories stay. Safe to re-run.",
)
@click.argument("name")
@click.argument("path")
@pass_app
def scope_remove(app: App, name: str, path: str) -> None:
    """Rewrite NAME's entry of [scopes] without PATH; every other line of the file stays.

    Exit 0 when removed or not NAME's anyway, 6 when PATH is NAME's only directory (a scope
    keeps one), 2 for a NAME not in [scopes]. Nothing is written unless the new file loads.
    """
    file = config_path(app.home)
    target = scopes.normalise(path, app.home, Path.cwd())
    before = file.read_text() if file.exists() else None
    try:
        text, outcome = scopes.remove(before, name, target, app.home)
    except scopes.ScopeConflictError as exc:
        raise ScopeTakenError(str(exc)) from exc
    except scopes.ScopeNameError as exc:
        raise click.UsageError(str(exc)) from exc
    if outcome.action != "absent":
        _write_loading(app, file, text)
    line = (
        f"scope {outcome.name} no longer covers {outcome.path} ({directories(outcome.paths)})"
        if outcome.action == "removed"
        else f"scope {outcome.name} does not cover {outcome.path} ({directories(outcome.paths)})"
    )
    app.emit(
        {
            "action": outcome.action,
            "name": outcome.name,
            "path": outcome.path,
            "paths": list(outcome.paths),
            "file": str(file),
        },
        line,
    )


def private_line(name: str, hidden: int) -> str:
    """What ``kb scope private`` says of NAME once it is private."""
    return f"scope {name} is private: the team sees none of it ({hidden} records hidden now)"


def check_privacy_scope(app: App, name: str) -> None:
    """NAME must be a project scope this machine knows: in [scopes], or the scope of a record
    of yours. global and personal never change."""
    if name in ("global", db.PERSONAL):
        raise click.UsageError(
            f"scope {name!r} cannot change: personal is always private, global always shared"
        )
    if name in app.cfg.scopes:
        return
    with cli_errors():
        found = app.read(
            lambda tx: tx.value("SELECT 1 FROM records WHERE scope = %(s)s LIMIT 1", {"s": name})
        )
    if found is None:
        raise click.UsageError(f"scope {name!r} is not in [scopes] and holds no record")


@scope_group.command(
    "private",
    help="Hide scope NAME from the team: its records, their events, links and search index, "
    "and the name itself; safe to re-run.",
)
@click.argument("name")
@pass_app
def scope_private(app: App, name: str) -> None:
    """Add NAME to private_scopes in your database; its records' flag follows at once."""
    check_privacy_scope(app, name)
    with cli_errors():
        changed, hidden = app.write(lambda tx: db.set_private(tx, name, True))
    app.emit(
        {"action": "private" if changed else "exists", "name": name, "records": hidden},
        private_line(name, hidden) if changed else f"scope {name} is already private",
    )


@scope_group.command(
    "share",
    help="Show scope NAME to the team again, every record with its whole history; safe to re-run.",
)
@click.argument("name")
@pass_app
def scope_share(app: App, name: str) -> None:
    """Take NAME out of private_scopes in your database; its records' flag follows at once."""
    if name in ("global", db.PERSONAL):
        raise click.UsageError(
            f"scope {name!r} cannot change: personal is always private, global always shared"
        )
    with cli_errors():
        changed, shown = app.write(lambda tx: db.set_private(tx, name, False))
    app.emit(
        {"action": "shared" if changed else "exists", "name": name, "records": shown},
        f"scope {name} is shared: the team reads its {shown} records again"
        if changed
        else f"scope {name} is not private",
    )


@scope_group.command(
    "adr",
    help="Give scope NAME its decision-record key prefix: in [adr.prefixes], or with --git as "
    "the git source [sources.git.NAME]; safe to re-run.",
)
@click.argument("name")
@click.argument("prefix")
@click.option("--git", "git", is_flag=True, help="Read NAME's records from its docs/adr in git.")
@click.option("--force", is_flag=True, help="Rewrite the prefix NAME already has.")
@pass_app
def scope_adr(app: App, name: str, prefix: str, git: bool, force: bool) -> None:
    """Write one line of [adr.prefixes] or one [sources.git.NAME] table; the rest stays.

    Exit 0 when written or already there; 6 when NAME has another prefix (without --force),
    keeps its records the other way, or the file would not load with it (PREFIX another
    source's); 2 for a prefix kb cannot take or a NAME that is no scope. Nothing is written
    unless the new file loads.
    """
    file = config_path(app.home)
    before = file.read_text() if file.exists() else None
    try:
        text, outcome = scopes.set_adr(before, name, prefix, git=git, force=force)
    except scopes.PrefixConflictError as exc:
        raise ScopeTakenError(str(exc)) from exc
    except scopes.ScopeNameError as exc:
        raise click.UsageError(str(exc)) from exc
    if outcome.action != "exists":
        _write_loading(app, file, text)
    how = "from git" if git else "in kb"
    words = {
        "added": f"keys its decision records {how} as {outcome.prefix}-ADR-<n> ({file})",
        "updated": f"now keys its decision records {how} as {outcome.prefix}-ADR-<n>",
        "exists": f"already keys its decision records {how} as {outcome.prefix}-ADR-<n>",
    }
    app.emit(
        {
            "action": outcome.action,
            "name": outcome.name,
            "prefix": outcome.prefix,
            "mode": outcome.mode,
            "file": str(file),
        },
        f"scope {outcome.name} {words[outcome.action]}",
    )


@scope_group.command(
    "glossary",
    help="Read scope NAME's domain glossary from its repository, one term record per term: the "
    "git source [sources.git.NAME] with that glossary file; safe to re-run.",
)
@click.argument("name")
@click.option(
    "--file",
    "glossary_file",
    default="CONTEXT.md",
    show_default=True,
    help="The glossary's path in the repository.",
)
@pass_app
def scope_glossary(app: App, name: str, glossary_file: str) -> None:
    """Write one [sources.git.NAME] table (enabled, scope NAME, the glossary); a prefix and a
    path already in it stay, and the rest of the file too.

    Exit 0 when written or already there; 6 when the file would not load with it (another
    enabled git source bound to NAME); 2 for a NAME that is no scope or a path that is no file
    of the repository. Nothing is written unless the new file loads.
    """
    file = config_path(app.home)
    before = file.read_text() if file.exists() else None
    try:
        text, outcome = scopes.set_glossary(before, name, glossary_file)
    except scopes.ScopeNameError as exc:
        raise click.UsageError(str(exc)) from exc
    if outcome.action != "exists":
        _write_loading(app, file, text)
    words = {
        "added": f"reads its glossary from git: {outcome.glossary} ({file})",
        "updated": f"now reads its glossary from git: {outcome.glossary}",
        "exists": f"already reads its glossary from git: {outcome.glossary}",
    }
    app.emit(
        {
            "action": outcome.action,
            "name": outcome.name,
            "glossary": outcome.glossary,
            "file": str(file),
        },
        f"scope {outcome.name} {words[outcome.action]}",
    )


def _write_loading(app: App, file: Path, text: str) -> None:
    """Write *text* to the config *file* only when it loads; ScopeTakenError (exit 6) naming
    why it does not, the file left as it was."""
    file.parent.mkdir(parents=True, exist_ok=True)
    trial = file.with_name(f"{file.name}.new")
    trial.write_text(text)
    try:
        load(path=trial, home=app.home)
    except ConfigError as exc:
        trial.unlink()
        reason = str(exc).replace(str(trial), str(file))
        raise ScopeTakenError(f"{file} would not load with it, nothing written: {reason}") from exc
    trial.replace(file)
    # the loaded config predates the write; nothing else in this run reads it again
    app._cfg = None


@scope_group.command(
    "list",
    help="Every scope in [scopes]: name, directories, whether each exists, whether it is private.",
)
@pass_app
def scope_list(app: App) -> None:
    """One line per directory, the scope's name on its first (its primary, marked when it has
    others); a missing directory and a private scope are marked. Under --json ``path`` and
    ``exists`` are the primary's and ``dirs`` holds every one. Which scopes are private is your
    database's: with the server out of reach the list says it does not know (``private`` null
    under --json)."""
    try:
        with app.connect() as conn, db.transaction(conn, read_only=True) as tx:
            hidden: set[str] | None = set(db.private_scopes(tx))
    except DB_ERRORS as exc:
        hidden = None
        unknown = db.first_line(exc) if isinstance(exc, psycopg.Error) else str(exc)
    rows = []
    for name, paths in app.cfg.scopes.items():
        dirs = [{"path": scopes.display(p, app.home), "exists": p.exists()} for p in paths]
        rows.append(
            {
                "name": name,
                "path": dirs[0]["path"],
                "exists": dirs[0]["exists"],
                "dirs": dirs,
                "private": None if hidden is None else name in hidden,
            }
        )
    width = max((len(r["name"]) for r in rows), default=0)
    out: list[str] = []
    for r in rows:
        for i, d in enumerate(r["dirs"]):
            marks = "" if d["exists"] else "  (missing)"
            if i == 0 and len(r["dirs"]) > 1:
                marks += "  (primary)"
            if i == 0 and r["private"]:
                marks += "  (private)"
            out.append(f"{r['name'] if i == 0 else '':<{width}}  {d['path']}{marks}")
    text = "\n".join(out)
    if rows and hidden is None:
        text += f"\nwhich are private is unknown: {unknown}"
    app.emit({"scopes": rows}, text or "no scopes configured: kb scope add NAME PATH")


@scope_group.command("which", help="The scope PATH (default: the cwd) is in; exit 3 if none.")
@click.argument("path", default=".")
@pass_app
def scope_which(app: App, path: str) -> None:
    """Print the scope name; the longest matching directory wins, of whichever scope, as
    everywhere in kb."""
    target = scopes.normalise(path, app.home, Path.cwd())
    name = scopes.scope_of(app.cfg.scopes, target)
    if name is None:
        if app.as_json:
            click.echo(json.dumps({"scope": None, "path": scopes.display(target, app.home)}))
        else:
            click.echo(f"{scopes.display(target, app.home)} is in no scope", err=True)
        click.get_current_context().exit(EXIT_NO_SCOPE)
    app.emit({"scope": name, "path": scopes.display(target, app.home)}, name)


# --- query ------------------------------------------------------------------------------

# what a Cypher statement starts with, or the arrow of a pattern in it; kb query answers it with
# the replacement instead of a syntax error. SQL's WITH and MERGE INTO are SQL.
CYPHER = (
    r"^\s*((optional\s+)?match\s*\(|merge\s*\(|create\s*\(|unwind\s|return\s|return$"
    r"|detach\s+delete\s|call\s+db\.)"
    r"|\)-\[|\]->|<-\["
)


def looks_like_cypher(text: str) -> bool:
    return re.search(CYPHER, text, re.IGNORECASE) is not None


@main.command(
    help="Run SQL on your kb (read or write; another's with --user, read only): one JSON object "
    "per row on stdout, the rows a write touched on stderr. Tables: records, events, links "
    "(docs/model.md); a parameter is %(K)s with -p K=V. One field of one record: kb show REF "
    "--field F --json."
)
@click.argument("statement")
@click.option(
    "-p",
    "--param",
    "params",
    multiple=True,
    metavar="K=V",
    help="Query parameter %(K)s; V is parsed as JSON when it is valid JSON, else a string. "
    "Repeatable.",
)
@click.option("--user", "user", metavar="HANDLE", help="Read HANDLE's kb instead (read only).")
@pass_app
def query(app: App, statement: str, params: tuple[str, ...], user: str | None) -> None:
    """Run SQL: one JSON object per row on stdout, the rows touched on stderr when any."""
    if looks_like_cypher(statement):
        raise click.ClickException(
            "kb query takes SQL now (PostgreSQL), not Cypher. One field of one record: kb show "
            "REF --field F --json (REF an id, a slug or a key such as a ticket's). Tables: "
            'records, events, links; e.g. kb query "SELECT id, title FROM records WHERE '
            'external_id = %(k)s" -p k=KEY (docs/model.md)'
        )
    parameters = parse_params(params) or None
    with cli_errors():
        app.reading(user)
        read_only = app.other is not None
        with app.connect(app.other) as conn, db.transaction(conn, read_only=read_only) as tx:
            tx.cur.execute(statement, parameters)  # type: ignore[arg-type]
            rows = tx.cur.fetchall() if tx.cur.description else []
            touched = tx.cur.rowcount if not tx.cur.description else 0
    for row in rows:
        click.echo(json.dumps({k: to_jsonable(v) for k, v in row.items()}, ensure_ascii=False))
    if touched > 0:
        click.echo(f"rows: {touched}", err=True)


def parse_params(pairs: tuple[str, ...]) -> dict[str, Any]:
    """``K=V`` pairs to a parameter dict; V is JSON when it parses, else the raw string."""
    parameters: dict[str, Any] = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep or not key:
            raise click.BadParameter(f"expected K=V, got {pair!r}", param_hint="--param")
        try:
            parameters[key] = json.loads(raw)
        except json.JSONDecodeError:
            parameters[key] = raw
    return parameters


_CONVERTERS: tuple[tuple[Any, Callable[[Any], Any]], ...] = (
    ((str, int, float, bool, type(None)), lambda v: v),
    ((dt.date, dt.datetime, dt.time), lambda v: v.isoformat()),
    (dt.timedelta, lambda v: v.total_seconds()),
    (Decimal, lambda v: int(v) if v == v.to_integral_value() else float(v)),
    (dict, lambda v: {k: to_jsonable(x) for k, x in v.items()}),
    ((list, tuple), lambda v: [to_jsonable(x) for x in v]),
)


def to_jsonable(value: Any) -> Any:
    """Database values to plain JSON: dates and times as ISO text, numerics as numbers,
    arrays and jsonb as they are; anything else via str()."""
    for types, convert in _CONVERTERS:
        if isinstance(value, types):
            return convert(value)
    return str(value)


# --- your password, local PostgreSQL ------------------------------------------------------


@main.command(
    help="A new generated password for your role on the team server, written to your password "
    "file ([server] password_file, 0600) and never printed; your other machines need that file."
)
@pass_app
def passwd(app: App) -> None:
    """Change your own password: staged beside the file, set on the server, then moved in."""
    cfg = app.cfg
    server = cfg.server
    if server.local:
        raise click.ClickException(
            "local mode has no password: kb's own PostgreSQL lets in only this machine's user"
        )
    if not server.host or not server.user:
        raise click.ClickException(
            "no kb server configured: run kb-setup --host HOST --user HANDLE"
        )
    path = server.password_file
    staged = path.with_name(path.name + ".new")
    role = db.role_name(server.user)
    with cli_errors():
        if staged.exists() and settle_staged(cfg, path, staged):
            app.emit(
                {"role": role, "password_file": str(path), "adopted": True},
                f"an earlier kb passwd stopped after the server took its password: moved it "
                f"from {staged} into {path}\n"
                "your other machines still have the old one: copy this file there, 0600",
            )
            return
        password = admin.new_password()
        write_private(staged, password + "\n")
        try:
            with db.connect(cfg, autocommit=True) as conn:
                admin.change_own_password(conn, password)
        except BaseException:
            # the server may have taken it before the answer was lost: the staged file is
            # kept unless it is proven useless, and the next kb passwd settles it
            if not settle_staged(cfg, path, staged, quiet=True):
                raise
        else:
            # the server has the new one now: the file follows, in one rename
            staged.replace(path)
        with db.connect(cfg, autocommit=True) as conn:
            conn.execute("SELECT 1")
    app.emit(
        {"role": role, "password_file": str(path)},
        f"new password for {role}, written to {path} (0600), not printed\n"
        "your other machines still have the old one: copy this file there, 0600",
    )


def logs_in(cfg: Config, password: str | None) -> bool | None:
    """Whether *password* opens your database: True, False when the server refuses it, None when
    the server cannot be asked."""
    if password is None:
        return False
    server = cfg.server
    params = db.conninfo(
        server,
        user=db.role_name(server.user),
        dbname=db.database_name(server.user),
        password=password,
    )
    try:
        with psycopg.connect(**params):
            return True
    except psycopg.OperationalError as exc:
        return False if "password authentication failed" in str(exc) else None


def settle_staged(cfg: Config, path: Path, staged: Path, *, quiet: bool = False) -> bool:
    """A staged password from a kb passwd that did not finish: moved in when the server takes it
    (True), removed when the old file still works, else kept and named (a ClickException).
    *quiet*: a staged password the server refuses is removed without a word (False)."""
    if logs_in(cfg, db.read_password(staged)):
        staged.replace(path)
        return True
    old = logs_in(cfg, db.read_password(path))
    if old:
        staged.unlink(missing_ok=True)
        return False
    if quiet and old is False:
        staged.unlink(missing_ok=True)
        return False
    raise click.ClickException(
        f"neither {path} nor {staged} (from a kb passwd that did not finish) logs in now; both "
        "are kept: run kb passwd again when the server answers, or ask the admin for "
        "kb admin passwd"
    )


@main.command(
    "postgres",
    hidden=True,
    help="Run kb's own PostgreSQL in the foreground (local mode); the user unit "
    f"{local.UNIT} runs it.",
)
@pass_app
def postgres_cmd(app: App) -> None:
    paths = local.paths(app.home)
    try:
        version = local.major(app.runner)
        local.serve_check(paths, version)
    except local.LocalError as exc:
        click.echo(f"Error: {exc}", err=True)
        click.get_current_context().exit(local.EXIT_NO_CLUSTER)
    argv = local.serve_argv(paths, version)
    os.execvp(argv[0], argv)  # noqa: S606 - PostgreSQL, from KB_PG_BIN


# --- backup / restore -------------------------------------------------------------------


@main.command(
    help="Dump your database into [backup].dir (pg_dump, kb keeps running); prints the file."
)
@pass_app
def backup(app: App) -> None:
    """Dump your own database; print the dump path."""
    with cli_errors():
        target = backup_mod.backup(app.runner, app.cfg, dt.date.today())
    app.emit({"file": str(target)}, str(target))


@main.command(
    help="Dump your database to [backup].dir/pre-restore-<date>.dump, then load FILE in place of "
    "its tables in one transaction: a load that fails changes nothing."
)
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@pass_app
def restore(app: App, file: Path) -> None:
    """Safety dump, load FILE, put the team's access back; print what was restored."""

    dropped: list[bool] = []

    def drop_policies() -> None:
        with app.connect() as conn:
            db.drop_team_policies(conn)
        dropped.append(True)

    with cli_errors():
        try:
            safety = backup_mod.restore(
                app.runner,
                app.cfg,
                file,
                today=dt.date.today(),
                report=lambda line: click.echo(line, err=True),
                before_load=drop_policies,
            )
        except BaseException:
            # the policies come back whether the load went through or not (docs/adr/0015);
            # the load's own error is the one reported
            if dropped:
                try:
                    with app.connect() as conn:
                        db.bootstrap_schema(conn)
                except (*DB_ERRORS, OSError) as exc:
                    click.echo(
                        f"kb restore: the team's read access is not back ({db.first_line(exc)}): "
                        "run kb-setup",
                        err=True,
                    )
            raise
        with app.connect() as conn:
            db.bootstrap_schema(conn)
    # the safety path was already reported on stderr before the load
    app.emit({"restored": str(file), "pre_restore_dump": str(safety)}, f"restored {file}")


# --- phase 1 helpers --------------------------------------------------------------------


def json_option(f: Callable[..., Any]) -> Callable[..., Any]:
    """A per-command ``--json`` that turns on ``App.as_json`` (``kb --json <cmd>`` works too)."""

    @click.option("--json", "as_json", is_flag=True, help="Structured output as JSON.")
    @functools.wraps(f)
    def wrapper(*args: Any, as_json: bool, **kwargs: Any) -> Any:
        if as_json:
            click.get_current_context().find_object(App).as_json = True
        return f(*args, **kwargs)

    return wrapper


def scope_option(f: Callable[..., Any]) -> Callable[..., Any]:
    """``--scope S``: the view is S plus global; default the cwd scope, everything outside."""
    return click.option(
        "--scope", "scope_flag", help="View: S plus global; default: the cwd scope, else all."
    )(f)


def user_option(f: Callable[..., Any]) -> Callable[..., Any]:
    """``--user HANDLE``: read that developer's kb, read only (a ``HANDLE:`` before an id does
    the same); their private records (personal, private projects) are never visible."""

    @click.option(
        "--user",
        "user",
        metavar="HANDLE",
        help="Read HANDLE's kb instead of yours (read only; HANDLE:ID does the same).",
    )
    @functools.wraps(f)
    def wrapper(*args: Any, user: str | None, **kwargs: Any) -> Any:
        if user:
            app = click.get_current_context().find_object(App)
            with cli_errors():
                app.reading(user)
        return f(*args, **kwargs)

    return wrapper


def ref_view(app: App, flag: str | None) -> list[str] | None:
    """The view a record named by REF is looked up in: yours as kb show has always had it, every
    scope another developer lets you see (their private ones never) unless --scope says."""
    if app.other is None:
        return view_scopes(app.cfg, flag)[0]
    return [flag, "global"] if flag else None


def parse_date(text: str, flag: str) -> dt.date:
    """``YYYY-MM-DD`` only; natural language stays with the caller."""
    try:
        return dt.date.fromisoformat(text)
    except ValueError as exc:
        raise click.BadParameter(f"expected YYYY-MM-DD, got {text!r}", param_hint=flag) from exc


def scope_names(cfg: Config) -> tuple[str, ...]:
    return ("global", "personal", *cfg.scopes)


def check_scope(cfg: Config, name: str) -> str:
    if name not in scope_names(cfg):
        raise click.BadParameter(
            f"unknown scope {name!r}; one of {', '.join(scope_names(cfg))}", param_hint="--scope"
        )
    return name


def cwd_scope(cfg: Config) -> str | None:
    """The ``[scopes]`` name one of whose directories contains the cwd (the longest directory
    wins), else None."""
    return scopes.scope_of(cfg.scopes, Path.cwd())


def resolve_scope(cfg: Config, flag: str | None) -> str | None:
    """``--scope`` wins over the cwd; None outside every configured path."""
    return check_scope(cfg, flag) if flag else cwd_scope(cfg)


def view_scopes(cfg: Config, flag: str | None) -> tuple[list[str] | None, str]:
    """The scope filter for today/next/index: ``(scopes or None for all, label)``."""
    scope = resolve_scope(cfg, flag)
    if scope is None:
        return None, "all"
    if scope == "global":
        return ["global"], "global"
    return [scope, "global"], scope


def odoo_sources_of_view(
    cfg: Config, scopes: list[str] | None, label: str
) -> dict[str, OdooSource]:
    """The enabled Odoo sources a view speaks for: the one bound to its scope, every one in the
    view of all scopes."""
    enabled = cfg.sources.enabled_odoo()
    if scopes is None:
        return enabled
    return {name: source for name, source in enabled.items() if source.scope == label}


def odoo_label(cfg: Config, source: str) -> str:
    """`` (<name>)`` after ``odoo`` in a line about one source, once more than one is enabled."""
    return f" ({source})" if len(cfg.sources.enabled_odoo()) > 1 else ""


def write_scope(cfg: Config, flag: str | None) -> str:
    scope = resolve_scope(cfg, flag)
    if scope is None:
        raise click.UsageError("outside every configured scope, pass --scope")
    return scope


def read_body(body: str | None, body_file: Path | None) -> str | None:
    """``--body TEXT`` (``-`` = stdin) or ``--body-file F``; None when neither was given."""
    if body is not None and body_file is not None:
        raise click.UsageError("--body and --body-file are exclusive")
    if body_file is not None:
        return body_file.read_text()
    if body == "-":
        return sys.stdin.read()
    return body


def split_links(
    links: list[records.Link], scopes: list[str] | None
) -> tuple[list[records.Link], int]:
    """(links whose other record is in the view, count of the hidden ones)."""
    shown = [lk for lk in links if scopes is None or lk.other.scope in scopes]
    return shown, len(links) - len(shown)


def hidden_line(count: int) -> str:
    return f"{count} linked records in other scopes (hidden)"


def peer_suffix(rec: records.Record) -> str:
    """`` (from ivan)`` after a direct task's title, `` (to petra)``; nothing after any other."""
    note = team.peer_note(rec)
    return f" ({note})" if note else ""


def record_line(rec: records.Record, extra: str = "") -> str:
    slug = f"  ({rec.slug})" if rec.slug else ""
    return f"[{rid(rec.id)}] {records.display_title(rec)}{slug}{extra}"


def emit_record(app: App, rec: records.Record, extra: str = "", **more: Any) -> None:
    app.emit({**rec.to_json(), **more}, record_line(rec, extra))


def stamp(at: dt.datetime | None) -> str:
    return f"{at.astimezone(dt.UTC):%Y-%m-%d %H:%M}Z" if at else "-"


def touch_session(
    tx: Tx,
    current: records.Record | None,
    at: dt.datetime,
    *record_ids: int,
    created: bool = False,
) -> None:
    """Link the records to the current session: ``OPENED_IN`` for a record created now,
    ``TOUCHED`` otherwise; nothing without a session."""
    if current is None:
        return
    for rid in record_ids:
        records.attach(tx, current, rid, "OPENED_IN" if created else "TOUCHED", at)


def build_schedule(
    *,
    kind: str,
    scope: str,
    today: dt.date,
    due: str | None,
    plan: str | None,
    window: str | None,
    once: bool,
    repeat: str | None,
    anchor: str | None,
    days: str | None,
    escalation: str | None,
) -> dict[str, Any] | None:
    """Schedule properties from the add flags; None for a non-task kind (which allows none)."""
    given = [
        n
        for n, v in (("--due", due), ("--plan", plan), ("--window", window), ("--once", once))
        if v
    ]
    if kind != "task":
        if given or repeat or anchor or days or escalation:
            raise click.UsageError(f"schedule flags apply to tasks only, not to a {kind}")
        return None
    if len(given) > 1:
        raise click.UsageError(f"{given[0]} and {given[1]} are exclusive")
    if repeat and not (due or plan):
        raise click.UsageError("--repeat requires --due or --plan (a window recurs by its rrule)")
    sched: dict[str, Any] = {"days": days or records.default_days(scope)}
    if due:
        sched.update(sched="hard", due=parse_date(due, "--due"))
    elif plan:
        sched.update(sched="soft", due=parse_date(plan, "--plan"))
    elif window:
        # the rrule starts today in the kb timezone; created_at is UTC and may be a day off
        sched.update(sched="window", window_rrule=records.window_rrule(window), anchor=today)
    elif once:
        sched["sched"] = "once"
    else:
        sched.update(sched="age", anchor=parse_date(anchor, "--anchor") if anchor else today)
    if anchor and sched["sched"] != "age":
        raise click.UsageError("--anchor applies to age tasks (no --due/--plan/--window/--once)")
    if repeat:
        sched["repeat"] = records.check_repeat(repeat)
    if escalation:
        sched["escalation"] = records.check_escalation(escalation)
    return sched


def parse_link(spec: str) -> tuple[str, str]:
    rel, sep, ref = spec.partition(":")
    if not sep or not rel or not ref:
        raise click.BadParameter(f"expected REL:REF, got {spec!r}", param_hint="--link")
    return records.check_rel_type(rel), ref


# --- add / append / edit ----------------------------------------------------------------


# sessions: kb session open; glossary terms: kb sync git, from the repository's CONTEXT.md
ADD_KINDS = tuple(k for k in records.KINDS if k not in ("session", "term"))


class SimilarRecordsError(Exception):
    """The duplicate check found similar open records; the transaction writes nothing."""

    def __init__(self, found: list[similar.Similar]) -> None:
        super().__init__(f"{len(found)} similar records")
        self.found = found


def similar_line(found: similar.Similar) -> str:
    rec = found.record
    return f"similar: [{rec.id}] {rec.kind} {rec.title}"


def refuse_similar(app: App, found: list[similar.Similar]) -> None:
    """Up to SHOWN lines and the hint on stderr, or ``{"similar": [...]}``; exit 5."""
    if app.as_json:
        click.echo(json.dumps({"similar": [f.to_json() for f in found]}, ensure_ascii=False))
    else:
        for line in map(similar_line, found):
            click.echo(line, err=True)
        click.echo(
            f"hint: kb append {found[0].record.id} TEXT, or re-run with --distinct", err=True
        )
    click.get_current_context().exit(EXIT_SIMILAR)


def adr_prefix(
    app: App,
    kind: str,
    scope: str,
    *,
    draft: bool,
    source: str,
    external_id: str | None,
) -> str | None:
    """The key prefix a new decision record of *scope* gets, None for any other kind; a scope
    without one is refused, naming the setting that gives it one."""
    if kind != "adr":
        if draft:
            raise click.UsageError("--draft applies to --kind adr")
        return None
    if source != "manual" or external_id:
        raise click.UsageError(
            "--source and --external-id do not apply to an adr: kb issues its key, and a synced "
            "one comes from kb sync odoo or kb sync git"
        )
    prefix = app.cfg.adr.prefixes.get(scope)
    if not prefix:
        raise click.ClickException(
            f"scope {scope} has no key prefix for decision records; set one in "
            f'{config_path(app.home)}: [adr.prefixes] {scope} = "PREFIX"'
        )
    return prefix


@main.command(help="Create a record (a task unless --kind); prints [id] title (slug).")
@click.argument("title")
@click.option("--kind", "-k", type=click.Choice(ADD_KINDS), default="task", show_default=True)
@click.option("--scope", "scope_flag", help="global, personal or a [scopes] name; default: cwd.")
@click.option("--body-file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--body", help="Body text; '-' reads stdin.")
@click.option("--summary", help="One line shown by index and show.")
@click.option("--slug", help="Non-task kinds only; derived from the title when omitted.")
@click.option("--pin/--no-pin", "pin", default=None, help="Default: pinned for feedback only.")
@click.option("--critical", is_flag=True, help="Pinned at level critical (implies --pin).")
@click.option(
    "--tag",
    "tag_names",
    multiple=True,
    help="Repeatable; from the scope's vocabulary (kb tags). One area tag is required except "
    "in the personal scope.",
)
@click.option("--link", "links", multiple=True, metavar="REL:REF", help="Repeatable.")
@click.option("--due", metavar="DATE", help="Hard deadline (screams on and after the date).")
@click.option("--plan", metavar="DATE", help="Soft date (asks to rebalance or close after it).")
@click.option("--window", metavar="W", help="weekend | sat,sun | RRULE (FREQ=...).")
@click.option(
    "--once",
    is_flag=True,
    help="A notice for the user, off the standup: kb notices show prints it, "
    "kb notices dismiss closes it.",
)
@click.option("--repeat", metavar="R", help="calendar:<rrule> | interval:<N>d, with --due/--plan.")
@click.option("--anchor", metavar="DATE", help="Age anchor (default today).")
@click.option("--days", type=click.Choice(records.DAYS), help="Default: work/off/any by scope.")
@click.option("--escalation", metavar="JSON", help='e.g. {"whisper": 3, "loud": 1}.')
@click.option(
    "--source", type=click.Choice(records.ADD_SOURCES), default="manual", show_default=True
)
@click.option("--external-id", help="e.g. KIO-1700 with --source odoo.")
@click.option("--journal-ref", metavar="R", help="e.g. journal/2026-09-10.")
@click.option(
    "--distinct",
    is_flag=True,
    help="Create it although similar open records exist (exit 5 otherwise); the created "
    "event names them.",
)
@click.option(
    "--draft",
    is_flag=True,
    help="--kind adr only: a draft decision record; without it the record is accepted.",
)
@click.option(
    "--to",
    "to",
    metavar="HANDLE",
    help="A direct task for another developer of the team: their kb takes a loud copy at its "
    "next kb sync team, only the two of you read it, and it closes here when they close theirs "
    "(kb sent lists them; docs/adr/0017).",
)
@json_option
@pass_app
def add(
    app: App,
    *,
    title: str,
    kind: str,
    scope_flag: str | None,
    body_file: Path | None,
    body: str | None,
    summary: str | None,
    slug: str | None,
    pin: bool | None,
    critical: bool,
    tag_names: tuple[str, ...],
    links: tuple[str, ...],
    due: str | None,
    plan: str | None,
    window: str | None,
    once: bool,
    repeat: str | None,
    anchor: str | None,
    days: str | None,
    escalation: str | None,
    source: str,
    external_id: str | None,
    journal_ref: str | None,
    distinct: bool,
    draft: bool,
    to: str | None,
) -> None:
    """Check the tags, refuse when similar open records exist (unless --distinct), then create
    the record, its created event and any --link edges in one transaction. A decision record
    (``--kind adr``) gets the next key of its scope's prefix: ``<prefix>-ADR-<n> <title>``.
    ``--to`` makes a direct task: an age task on the standup at once, loud after ten working
    days, its addressee in ``peer``."""
    cfg = app.cfg
    scope = write_scope(cfg, scope_flag)
    if to is not None:
        check_direct(
            cfg,
            kind=kind,
            schedule_flags={
                "--due": due,
                "--plan": plan,
                "--window": window,
                "--once": once,
                "--repeat": repeat,
                "--anchor": anchor,
                "--days": days,
                "--escalation": escalation,
            },
            source=source,
            external_id=external_id,
        )
    prefix = adr_prefix(app, kind, scope, draft=draft, source=source, external_id=external_id)
    scopes, _ = view_scopes(cfg, scope_flag)
    today = calendar.today(cfg)
    at = calendar.now(app.cfg)
    text = read_body(body, body_file) or ""
    with cli_errors():
        schedule = (
            team.sent_schedule(today)
            if to is not None
            else build_schedule(
                kind=kind,
                scope=scope,
                today=today,
                due=due,
                plan=plan,
                window=window,
                once=once,
                repeat=repeat,
                anchor=anchor,
                days=days,
                escalation=escalation,
            )
        )
        link_specs = [parse_link(spec) for spec in links]
        if slug and kind == "task":
            raise click.UsageError("--slug applies to non-task kinds")
        if pin is not None and kind == "task":
            raise click.UsageError("--pin/--no-pin apply to non-task kinds")
        if critical and kind == "task":
            raise click.UsageError("--critical applies to non-task kinds")
        if critical and pin is False:
            raise click.UsageError("--critical and --no-pin are exclusive")
        vocab = tags.load(cfg, scope)
        unique_tags = vocab.check(list(tag_names))
        tags.require_area(vocab, kind, unique_tags, "kb add")
        clean_summary = records.check_summary(summary)

        def work(tx: Tx) -> records.Record:
            current = app.current_session(tx, scopes, at)
            if to is not None:
                team.check_addressee(tx, cfg.server.user, to)
            found = similar.find(
                tx,
                similar.Corpus.load(tx),
                title=title,
                summary=clean_summary,
                kind=kind,
                scopes=scopes,
            )
            # the same text to another developer is a task of its own (docs/adr/0017)
            found = [f for f in found if f.record.peer in (None, to)]
            if found and not distinct:
                raise SimilarRecordsError(found)
            key, extra = external_id, None
            if prefix is not None:
                key = adr.issue_key(tx, prefix)
                extra = {"state": "draft" if draft else "accepted"}
                if not draft:
                    extra["accepted_on"] = today
            rec = records.create(
                tx,
                kind=kind,
                scope=scope,
                title=f"{key} {title}" if prefix is not None else title,
                at=at,
                body=text,
                summary=clean_summary,
                slug=slug,
                pinned=pin,
                pin_level="critical" if critical else None,
                tags=unique_tags,
                source=source,
                external_id=key,
                journal_ref=journal_ref,
                schedule=schedule,
                session=app.stamp_of(current),
                payload=(
                    {"distinct": True, "similar": [f.record.id for f in found]}
                    if distinct
                    else None
                ),
                origin=team.SENT if to is not None else None,
                extra={**(extra or {}), "peer": to} if to is not None else extra,
            )
            for rel, ref in link_specs:
                target = records.resolve(tx, ref, scopes)
                records.link(tx, rec, rel, target, at)
                records.add_event(
                    tx,
                    rec.id,
                    "linked",
                    at,
                    payload={"type": rel, "target": target.id},
                    session=app.stamp_of(current),
                )
                # linking from add touches the target, exactly as kb link does
                touch_session(tx, current, at, target.id)
            touch_session(tx, current, at, rec.id, created=True)
            return rec

        try:
            rec = app.write(work)
        except SimilarRecordsError as refused:
            refuse_similar(app, refused.found)
            return
    emit_record(app, rec, peer_suffix(rec))


def check_direct(
    cfg: Config,
    *,
    kind: str,
    schedule_flags: dict[str, Any],
    source: str,
    external_id: str | None,
) -> None:
    """``kb add --to``: a task of kb's own, with the schedule every direct task has."""
    if cfg.server.local:
        raise click.ClickException("local mode has no team server: a direct task needs one")
    if kind != "task":
        raise click.UsageError(f"--to sends a task, not a {kind}")
    given = [flag for flag, value in schedule_flags.items() if value]
    if given:
        raise click.UsageError(
            f"--to and {given[0]} are exclusive: a direct task is on the addressee's standup, "
            "loud, from its first day"
        )
    if source != "manual" or external_id:
        raise click.UsageError("--to sends a task of kb's own: no --source, no --external-id")


@main.command(help="Append a dated paragraph to the body.")
@click.argument("ref")
@click.argument("text")
@scope_option
@json_option
@pass_app
def append(app: App, ref: str, text: str, scope_flag: str | None) -> None:
    """body += ``\\n\\n**<today>:** TEXT``; edited event."""
    # an empty text would date a paragraph that says nothing
    if not text.strip():
        raise click.UsageError("the text is empty; nothing appended")
    scopes, _ = view_scopes(app.cfg, scope_flag)
    cfg = app.cfg
    today = calendar.today(cfg)
    at = calendar.now(cfg)

    def work(tx: Tx) -> records.Record:
        rec = records.resolve(tx, ref, scopes)
        records.read_only(rec, "append to")
        current = app.current_session(tx, scopes, at)
        records.add_event(
            tx,
            rec.id,
            "edited",
            at,
            payload={"fields": ["body"], "append": True, "before": {"body": rec.body}},
            session=app.stamp_of(current),
        )
        touch_session(tx, current, at, rec.id)
        # a paragraph is a summary: appending to a session clears its no-summary flag
        extra = {"no_summary": False} if rec.kind == "session" else {}
        return records.touch(tx, rec.id, at, body=append_paragraph(rec.body, today, text), **extra)

    with cli_errors():
        rec = app.write(work)
    emit_record(app, rec)


def edited_tags(
    cfg: Config, rec: records.Record, add_tags: tuple[str, ...], drop_tags: tuple[str, ...]
) -> list[str]:
    """The record's tags after --untag and --tag. Added tags must be in the vocabulary of the
    record's scope; tags it already carries stay whatever they are. Removing the last area
    tag from a record that needs one is refused."""
    if not add_tags and not drop_tags:
        return rec.tags
    vocab = tags.load(cfg, rec.scope)
    added = vocab.check(list(add_tags))
    dropped = {t.strip().lower() for t in drop_tags}
    result = [t for t in rec.tags if t not in dropped]
    result += [t for t in added if t not in result]
    if (
        tags.requires_area(rec.kind, rec.scope)
        and vocab.area_tags(rec.tags)
        and not vocab.area_tags(result)
    ):
        raise tags.TagError(
            f"[{rec.id}] would be left without an area tag; add another with --tag AREA first; "
            f"{vocab.listing()}"
        )
    return result


def check_state(app: App, rec: records.Record, state: str | None) -> None:
    """``edit --state`` takes a decision record, and superseded only once one replaces it."""
    if state is None:
        return
    if rec.kind != "adr":
        raise records.RecordError(f"[{rec.id}] is a {rec.kind}; --state is a decision record's")
    if state != "superseded" or rec.state == "superseded":
        return
    links = app.read(lambda tx: records.links_of(tx, rec.id))
    if not any(lk.type == "SUPERSEDES" and lk.direction == "<-" for lk in links):
        raise records.RecordError(
            f"[{rec.id}] names no replacement: kb supersede {rec.id} NEW draws it and makes it "
            "superseded"
        )


def keyed_title(rec: records.Record, title: str | None) -> str | None:
    """A decision record's title keeps its key at the head, given or not."""
    if title is None or rec.kind != "adr" or not rec.external_id:
        return title
    return f"{rec.external_id} {' '.join(title.split()).removeprefix(rec.external_id).strip()}"


def append_paragraph(body: str, today: dt.date, text: str) -> str:
    """body += ``\\n\\n**<today>:** TEXT``."""
    paragraph = f"**{today}:** {text}"
    return f"{body}\n\n{paragraph}" if body else paragraph


@main.command(
    help="Change the title, summary, body, tags or a decision record's state; with no flag, open "
    "$EDITOR on the body."
)
@click.argument("ref")
@click.option("--title")
@click.option("--summary", help="One line; an empty string clears it.")
@click.option("--body-file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--body", help="Body text; '-' reads stdin.")
@click.option(
    "--tag", "add_tags", multiple=True, help="Add a tag from the record's vocabulary; repeatable."
)
@click.option("--untag", "drop_tags", multiple=True, help="Remove a tag; repeatable.")
@click.option(
    "--state",
    type=click.Choice(records.ADR_STATES),
    help="A decision record kept in kb: superseded and retired archive it, draft and accepted "
    "bring it back; superseded needs its replacement first (kb supersede OLD NEW).",
)
@scope_option
@json_option
@pass_app
def edit(
    app: App,
    ref: str,
    *,
    title: str | None,
    summary: str | None,
    body_file: Path | None,
    body: str | None,
    add_tags: tuple[str, ...],
    drop_tags: tuple[str, ...],
    state: str | None,
    scope_flag: str | None,
) -> None:
    """Write only what changed; an edited event only when something did. A synced copy (a
    decision record, a glossary term) takes tags and a summary only: its title, body and state
    are its source's."""
    scopes, _ = view_scopes(app.cfg, scope_flag)
    at = calendar.now(app.cfg)
    today = calendar.today(app.cfg)
    new_body = read_body(body, body_file)
    with cli_errors():
        rec = app.read(lambda tx: records.resolve(tx, ref, scopes))
        nothing = title is None and summary is None and new_body is None and state is None
        editor = nothing and not add_tags and not drop_tags
        if editor or title is not None or new_body is not None or state is not None:
            records.read_only(rec, "change")
        check_state(app, rec, state)
        new_tags = edited_tags(app.cfg, rec, add_tags, drop_tags)
        if editor:
            edited = click.edit(rec.body, extension=".md")
            new_body = edited if edited is not None else rec.body
            if new_body.endswith("\n") and not rec.body.endswith("\n"):
                new_body = new_body.rstrip("\n")
        changes: dict[str, Any] = {}
        title = keyed_title(rec, title)
        if title is not None and records.check_title(title) != rec.title:
            changes["title"] = records.check_title(title)
        if summary is not None and records.check_summary(summary) != rec.summary:
            changes["summary"] = records.check_summary(summary)
        if new_body is not None and new_body != rec.body:
            changes["body"] = new_body
        if new_tags != rec.tags:
            changes["tags"] = new_tags
        if state is not None:
            changes.update(adr.state_changes(rec, state, at, today))
        if not changes:
            emit_record(app, rec, "  unchanged")
            return

        before = {field_name: getattr(rec, field_name) for field_name in changes}
        if rec.kind == "task":
            # an edit is a sign of life: the window count starts over, like done and snooze
            changes.update(skips=0, backlog=False)
        if rec.kind == "session" and "body" in changes:
            # the summary flag follows the body however the body was written
            changes["no_summary"] = not changes["body"].strip()

        def work(tx: Tx) -> records.Record:
            current = app.current_session(tx, scopes, at)
            records.add_event(
                tx,
                rec.id,
                "edited",
                at,
                payload={"fields": sorted(before), "before": before},
                session=app.stamp_of(current),
            )
            touch_session(tx, current, at, rec.id)
            return records.touch(tx, rec.id, at, **changes)

        rec = app.write(work)
    emit_record(app, rec)


# --- show / search / links / graph / log ------------------------------------------------


ShowRead = tuple[records.Record, list[records.Event], list[records.Link], list[int]]


def _show_read(app: App, work: Callable[[Tx], ShowRead], ref: str, flag: str | None) -> ShowRead:
    """``kb show``'s read; a decision record read, or a decision record key not found, is
    followed by what is wrong with the copy of its scope (warn_decision_records). In your own
    kb it is a write (a task's window bookkeeping runs on the way); in another's a plain read."""
    try:
        with cli_errors():
            found = app.read(work) if app.other is not None else app.write(work)
    except click.ClickException:
        if app.other is None and records.ADR_KEY.match(ref.strip().upper()):
            warn_decision_records(app, resolve_scope(app.cfg, flag), "kb show")
        raise
    rec = found[0]
    if rec.kind == "adr" and app.other is None:
        warn_decision_records(app, rec.scope, "kb show")
    return found


def field_text(value: Any) -> str:
    """One field as ``kb show --field`` prints it: text as it is, a list one item a line, a
    date ISO, nothing for an empty one."""
    if value is None:
        return ""
    if isinstance(value, list):
        return "\n".join(str(v) for v in value)
    if isinstance(value, dt.date | dt.datetime):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def show_fields(app: App, ref: str, scopes: list[str] | None, wanted: tuple[str, ...]) -> None:
    """``kb show REF --field F ...``: the fields whole, one alone as it is, several as
    ``F: value`` lines, an object of them under --json. A plain read: nothing is written."""
    unknown = [f for f in wanted if f not in records.RECORD_COLUMNS]
    if unknown:
        raise click.BadParameter(
            f"no field {unknown[0]!r}; one of {', '.join(sorted(records.RECORD_COLUMNS))}",
            param_hint="--field",
        )
    with cli_errors():
        rec = app.read(lambda tx: records.resolve(tx, ref, scopes))
    values = {f: getattr(rec, f) for f in wanted}
    if app.as_json:
        app.emit({f: to_jsonable(v) for f, v in values.items()}, "")
    elif len(wanted) == 1:
        click.echo(field_text(values[wanted[0]]))
    else:
        click.echo("\n".join(f"{f}: {field_text(v)}" for f, v in values.items()))


@main.command(
    help="Header, schedule, urgency, body, links and the last 10 events. REF is an id, a slug, "
    "a key (a ticket's, a decision record's) or HANDLE:REF in another developer's kb. --field F "
    "prints only that field, whole (repeatable; --json gives an object of them)."
)
@click.argument("ref")
@click.option(
    "--field",
    "wanted",
    multiple=True,
    metavar="F",
    help="Only this field of the record: id, title, summary, body, brief, tags, external_id, ...",
)
@scope_option
@user_option
@json_option
@pass_app
def show(app: App, ref: str, wanted: tuple[str, ...], scope_flag: str | None) -> None:
    """Print one record; a task's window bookkeeping runs on the way (your own kb only)."""
    ref = app.ref(ref)
    scopes = ref_view(app, scope_flag)
    cfg = app.cfg
    today = calendar.today(cfg)
    at = calendar.now(cfg)
    if wanted:
        show_fields(app, ref, scopes, wanted)
        return

    def work(tx: Tx) -> ShowRead:
        rec = records.resolve(tx, ref, scopes)
        events = records.events_of(tx, rec.id)
        if rec.kind == "task" and app.other is None:
            rec, events = records.settle_window(
                tx, rec, events=events, today=today, cfg=cfg, at=at, session=app.session
            )
        blocked_by = records.blockers(tx, [rec.id]).get(rec.id, [])
        return rec, events, records.links_of(tx, rec.id), blocked_by

    rec, events, links, blocked_by = _show_read(app, work, ref, scope_flag)
    links, hidden = split_links(links, scopes)
    urgency_info = (
        urgency.as_json(rec, today, cfg, events, blocked_by=blocked_by)
        if rec.kind == "task"
        else None
    )
    if app.as_json:
        app.emit(
            {
                **rec.to_json(),
                "odoo_url": sync_odoo.task_url(rec, cfg),
                "urgency": urgency_info,
                "links": [
                    {
                        "type": lk.type,
                        "direction": lk.direction,
                        "id": lk.other.id,
                        "title": lk.other.title,
                    }
                    for lk in links
                ],
                "hidden_links": hidden,
                "events": [e.to_json() for e in events[:10]],
            },
            "",
        )
        return
    lines = [
        f"[{rid(rec.id)}] {records.display_title(rec)}",
        *([rec.summary] if rec.summary else []),
        f"kind: {rec.kind}  scope: {rec.scope}  slug: {rec.slug or '-'}  "
        f"tags: {', '.join(rec.tags) or '-'}  pinned: {rec.pin_level or 'no'}  "
        f"source: {rec.source}"
        + (f"  external: {rec.external_id}" if rec.external_id else "")
        + (f"  stage: {rec.stage}" if rec.stage else ""),
    ]
    if rec.kind == "task":
        lines.append(f"schedule: {urgency.schedule_line(rec)}")
        lines += [f"direct task: {team.peer_note(rec)}"] if rec.peer is not None else []
        if urgency_info and rec.done_at is None:
            lines.append(
                f"urgency: {urgency.describe(urgency_info['level'], urgency_info['reason'])}"
            )
        if rec.estimate is not None or rec.open_questions is not None:
            hours = "-" if rec.estimate is None else f"{rec.estimate:g}h"
            asked = "-" if rec.open_questions is None else rec.open_questions
            lines.append(f"estimate: {hours}  open questions: {asked}")
    if rec.kind == "session":
        lines.append(session_state_line(rec))
    if rec.kind == "adr":
        lines.append(
            f"state: {rec.state or '-'}  accepted: {rec.accepted_on or '-'}  "
            f"tasks: {', '.join(rec.task_keys) or '-'}"
        )
    meta = f"created: {stamp(rec.created_at)}  updated: {stamp(rec.updated_at)}"
    if rec.archived_at:
        meta += f"  archived: {stamp(rec.archived_at)}"
    if rec.journal_ref:
        meta += f"  journal: {rec.journal_ref}"
    lines.append(meta)
    if rec.body:
        lines += ["", rec.body.rstrip("\n")]
    if rec.brief:
        lines += ["", "brief:", rec.brief.rstrip("\n")]
    lines += link_section(rec, links, hidden)
    if events:
        lines += ["", "events:"]
        lines += [f"  {event_line(e)}" for e in events[:10]]
    click.echo("\n".join(lines))


def session_state_line(rec: records.Record) -> str:
    state = f"closed: {stamp(rec.closed_at)}" if rec.closed_at else "open"
    line = f"session: {rec.session_id}  opened: {stamp(rec.opened_at)}  {state}"
    if rec.reason:
        line += f"  reason: {rec.reason}"
    if rec.no_summary:
        line += "  no summary"
    if rec.title_hint:
        line += f"\ntitle hint: {rec.title_hint}"
    return line


def link_section(rec: records.Record, links: list[records.Link], hidden: int) -> list[str]:
    """The ``links:`` lines; a session's OPENED_IN / TOUCHED neighbours come first, grouped as
    ``created here`` / ``touched here``."""
    out: list[str] = []
    rest = links
    if rec.kind == "session":
        created = [lk for lk in links if lk.type == "OPENED_IN" and lk.direction == "<-"]
        touched = [lk for lk in links if lk.type == "TOUCHED" and lk.direction == "->"]
        rest = [lk for lk in links if lk not in created and lk not in touched]
        for title, group in (("created here:", created), ("touched here:", touched)):
            if group:
                out += ["", title, *(f"  {record_line(lk.other)}" for lk in group)]
    if rest or hidden:
        out += [
            "",
            "links:",
            *(f"  {lk.type} {lk.direction} {record_line(lk.other)}" for lk in rest),
        ]
        if hidden:
            out.append(f"  {hidden_line(hidden)}")
    return out


def event_line(event: records.Event) -> str:
    parts = [stamp(event.at), event.kind]
    if event.note:
        parts.append(event.note)
    if event.payload:
        parts.append(event.payload)
    if event.session:
        parts.append(f"session={event.session}")
    return "  ".join(parts)


# reciprocal rank fusion (kb search --team): a hit at rank r of one kb scores 1 / (RRF_K + r)
RRF_K = 60


@dataclass(frozen=True)
class Hit:
    """One search hit: whose kb (None: yours), the record, its score there and its rank."""

    user: str | None
    record: records.Record
    score: float
    rank: int

    @property
    def ref(self) -> str:
        return f"{self.user}:{self.record.id}" if self.user else str(self.record.id)

    @property
    def rrf(self) -> float:
        return 1 / (RRF_K + self.rank)


def fuse(lists: list[list[Hit]], limit: int) -> list[Hit]:
    """The hits of several kbs as one list by reciprocal rank fusion: every kb's first hit, then
    every kb's second, ...; your own kb first among equals, then by handle."""
    merged = [hit for hits in lists for hit in hits]
    merged.sort(key=lambda h: (-h.rrf, h.user is not None, h.user or "", -h.score, h.record.id))
    return merged[:limit]


@main.command(
    help="Full-text search over title, summary, body and a synced brief: the words of QUERY, "
    "BM25-ranked (Lucene's ranking, no query syntax). It matches words, not meaning: put the "
    "query and 2-3 rephrasings of it into one QUERY (synonyms, the words a title would use, an "
    "identifier also written as words). --user HANDLE searches another developer's kb, --team "
    "yours and everyone's, merged."
)
@click.argument("query_text", metavar="QUERY")
@click.option("--scope", "scope_flag")
@click.option("--kind", type=click.Choice(records.KINDS))
@click.option("--all", "include_archived", is_flag=True, help="Include archived records.")
@click.option("--limit", default=20, show_default=True)
@click.option("--team", is_flag=True, help="Every kb you can read, yours included, merged.")
@user_option
@json_option
@pass_app
def search(
    app: App,
    *,
    query_text: str,
    scope_flag: str | None,
    kind: str | None,
    include_archived: bool,
    limit: int,
    team: bool,
) -> None:
    """Lines ``[id] kind slug title  score``; the scope filter of today/index applies."""
    cfg = app.cfg
    if team and app.other is not None:
        raise click.UsageError("--team searches every kb, --user one: pick one")
    if team and cfg.server.local:
        raise click.ClickException("local mode has no team server: kb search without --team")
    if app.other is not None and scope_flag:
        scopes: list[str] | None = [scope_flag, "global"]
    else:
        scopes, _label = view_scopes(cfg, scope_flag)

    def run(tx: Tx) -> list[tuple[records.Record, float]]:
        return records.search(
            tx, query_text, scopes=scopes, kind=kind, include_archived=include_archived, limit=limit
        )

    if not team:
        with cli_errors():
            found = app.read(run)
        hits = [Hit(app.other, r, s, i) for i, (r, s) in enumerate(found, 1)]
    else:
        hits = fuse(team_search(app, run), limit)
    if app.as_json:
        app.emit(
            {
                "hits": [
                    {
                        **h.record.to_json(),
                        "score": h.score,
                        **(
                            {"user": h.user or cfg.server.user, "ref": h.ref, "rrf": h.rrf}
                            if team
                            else {}
                        ),
                    }
                    for h in hits
                ]
            },
            "",
        )
    elif hits:
        click.echo(
            "\n".join(
                f"[{h.ref}] {h.record.kind} {h.record.slug or '-'} "
                f"{records.display_title(h.record)}  "
                + (f"{h.rrf:.4f}" if team else f"{h.score:.2f}")
                for h in hits
            )
        )
    if kind == "adr" and app.other is None:
        warn_decision_records(app, resolve_scope(cfg, scope_flag), "kb search")


def team_search(
    app: App, run: Callable[[Tx], list[tuple[records.Record, float]]]
) -> list[list[Hit]]:
    """*run* in your kb and in every other kb you may read; a kb that fails is named on stderr
    and left out."""
    me = app.cfg.server.user
    with cli_errors(), app.connect() as conn, db.transaction(conn, read_only=True) as tx:
        own = run(tx)
        others = [db.handle_of(d) for d in db.team_databases(tx) if db.handle_of(d) != me]
    lists = [[Hit(None, r, s, i) for i, (r, s) in enumerate(own, 1)]]
    for handle in others:
        try:
            with app.connect(handle) as conn, db.transaction(conn, read_only=True) as tx:
                found = run(tx)
        except (*DB_ERRORS, OSError) as exc:
            click.echo(f"kb search --team: {handle}: {db.first_line(exc)}", err=True)
            continue
        lists.append([Hit(handle, r, s, i) for i, (r, s) in enumerate(found, 1)])
    return lists


@main.command(help="Relationships of a record, grouped by type, with direction.")
@click.argument("ref")
@scope_option
@user_option
@json_option
@pass_app
def links(app: App, ref: str, scope_flag: str | None) -> None:
    ref = app.ref(ref)
    scopes = ref_view(app, scope_flag)
    with cli_errors():
        rec, found = app.read(lambda tx: _with_links(tx, ref, scopes))
    shown, hidden = split_links(found, scopes)
    lines = [f"{lk.type} {lk.direction} {record_line(lk.other)}" for lk in shown]
    if hidden:
        lines.append(hidden_line(hidden))
    app.emit(
        {"id": rec.id, "links": [link_json(lk) for lk in shown], "hidden_links": hidden},
        "\n".join(lines),
    )


def _with_links(
    tx: Tx, ref: str, scopes: list[str] | None
) -> tuple[records.Record, list[records.Link]]:
    rec = records.resolve(tx, ref, scopes)
    return rec, records.links_of(tx, rec.id)


def link_json(link: records.Link) -> dict[str, Any]:
    return {
        "type": link.type,
        "direction": link.direction,
        "hop": link.hop,
        "id": link.other.id,
        "slug": link.other.slug,
        "title": link.other.title,
    }


@main.command(help="Records within N hops over the vocabulary, grouped by hop and type.")
@click.argument("ref")
@click.option("--depth", default=2, show_default=True, type=click.IntRange(1, 6))
@scope_option
@user_option
@json_option
@pass_app
def graph(app: App, ref: str, depth: int, scope_flag: str | None) -> None:
    ref = app.ref(ref)
    scopes = ref_view(app, scope_flag)

    def work(tx: Tx) -> tuple[records.Record, list[records.Link]]:
        rec = records.resolve(tx, ref, scopes)
        return rec, records.graph_of(tx, rec.id, depth)

    with cli_errors():
        rec, found = app.read(work)
    shown, hidden = split_links(found, scopes)
    lines: list[str] = []
    for hop in sorted({lk.hop for lk in shown}):
        lines.append(f"hop {hop}:")
        lines += [
            f"  {lk.type} {lk.direction} {record_line(lk.other)}" for lk in shown if lk.hop == hop
        ]
    if hidden:
        lines.append(hidden_line(hidden))
    app.emit(
        {
            "id": rec.id,
            "depth": depth,
            "nodes": [link_json(lk) for lk in shown],
            "hidden_links": hidden,
        },
        "\n".join(lines),
    )


@main.command(help="Events of a record, newest first.")
@click.argument("ref")
@click.option("--limit", default=20, show_default=True)
@scope_option
@user_option
@json_option
@pass_app
def log(app: App, ref: str, limit: int, scope_flag: str | None) -> None:
    ref = app.ref(ref)
    scopes = ref_view(app, scope_flag)

    def work(tx: Tx) -> tuple[records.Record, list[records.Event]]:
        rec = records.resolve(tx, ref, scopes)
        return rec, records.events_of(tx, rec.id, limit)

    with cli_errors():
        rec, events = app.read(work)
    app.emit(
        {"id": rec.id, "events": [e.to_json() for e in events]},
        "\n".join(event_line(e) for e in events),
    )


# --- done / skip / snooze ---------------------------------------------------------------


@main.command(help="Close a task (recurring and window tasks advance and stay open).")
@click.argument("ref")
@click.argument("comment", required=False)
@scope_option
@json_option
@pass_app
def done(app: App, ref: str, comment: str | None, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    cfg = app.cfg
    today = calendar.today(cfg)
    at = calendar.now(cfg)

    def work(tx: Tx) -> tuple[records.Record, dt.date | None, bool]:
        rec = records.resolve(tx, ref, scopes)
        records.read_only(rec, "change")
        if rec.kind != "task":
            raise records.RecordError(f"[{rec.id}] is a {rec.kind}; done applies to tasks")
        current = app.current_session(tx, scopes, at)
        rec, nxt, written = records.mark_done(
            tx, rec, comment=comment, today=today, cfg=cfg, at=at, session=app.stamp_of(current)
        )
        if written:
            touch_session(tx, current, at, rec.id)
        return rec, nxt, written

    with cli_errors():
        rec, nxt, written = app.write(work)
    if not written:
        emit_record(app, rec, "  already done", next=None, written=False)
        return
    extra = f"  · next {nxt}" if nxt else "  · done"
    emit_record(app, rec, extra, next=nxt.isoformat() if nxt else None, written=True)


@main.command(help="Skip the current (or last) window of a window task.")
@click.argument("ref")
@scope_option
@json_option
@pass_app
def skip(app: App, ref: str, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    cfg = app.cfg
    today = calendar.today(cfg)
    at = calendar.now(cfg)

    def work(tx: Tx) -> tuple[records.Record, dt.date | None]:
        rec = records.resolve(tx, ref, scopes)
        records.read_only(rec, "change")
        current = app.current_session(tx, scopes, at)
        rec, end = records.skip_window(
            tx, rec, today=today, cfg=cfg, at=at, session=app.stamp_of(current)
        )
        if end is not None:
            touch_session(tx, current, at, rec.id)
        return rec, end

    with cli_errors():
        rec, end = app.write(work)
    if end is None:
        emit_record(app, rec, "  window already closed", skipped=None)
        return
    state = "  · backlog" if rec.backlog else ""
    emit_record(
        app,
        rec,
        f"  · skipped window ending {end}, skips {rec.skips}{state}",
        skipped=end.isoformat(),
    )


@main.command(help="Silence a task until DATE (default tomorrow); never past a hard deadline.")
@click.argument("ref")
@click.argument("until", required=False)
@scope_option
@json_option
@pass_app
def snooze(app: App, ref: str, until: str | None, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    cfg = app.cfg
    today = calendar.today(cfg)
    at = calendar.now(cfg)
    if until is None or until == "tomorrow":
        target = today + dt.timedelta(days=1)
    else:
        target = parse_date(until, "UNTIL")

    def work(tx: Tx) -> records.Record:
        rec = records.resolve(tx, ref, scopes)
        records.read_only(rec, "change")
        current = app.current_session(tx, scopes, at)
        rec = records.snooze(tx, rec, target, today=today, at=at, session=app.stamp_of(current))
        touch_session(tx, current, at, rec.id)
        return rec

    with cli_errors():
        rec = app.write(work)
    emit_record(app, rec, f"  · snoozed until {target}")


# --- today / next / why -----------------------------------------------------------------


NO_SUMMARY_DAYS = 7
NO_SUMMARY_SLUGS = 3


def no_summary_line(pending: list[records.Record]) -> str:
    """``N sessions without summary: <slugs> — write them: kb session close ...``.

    At most ``NO_SUMMARY_SLUGS`` slugs: a backlog of twenty must not push the standup's tasks
    off the screen.
    """
    noun = "session" if len(pending) == 1 else "sessions"
    sid = pending[0].session_id if len(pending) == 1 else "<session_id>"
    named = pending[:NO_SUMMARY_SLUGS]
    slugs = ", ".join(s.slug or "-" for s in named)
    if len(pending) > len(named):
        slugs += f" … and {len(pending) - len(named)} more"
    return (
        f"{len(pending)} {noun} without summary: {slugs} — "
        f"write them: kb session close --id {sid} --body-file <f>"
    )


def standup(
    app: App,
    scope_flag: str | None,
    *,
    min_level: int,
    record_shown: bool,
    name: str,
    sessions_line: bool = False,
) -> None:
    """Shared body of ``today`` and ``next``; never exits non-zero (the hook depends on it).

    ``--once`` notices are left out of the list, the counts and ``--record-shown``: they show
    only through ``kb notices``, which the user reads and dismisses in the kb pane.
    """
    try:
        cfg = app.cfg
        scopes, label = view_scopes(cfg, scope_flag)
        today = calendar.today(cfg)
        at = calendar.now(cfg)
        sources = odoo_sources_of_view(cfg, scopes, label)

        def work(
            tx: Tx,
        ) -> tuple[
            dict[str, dict[str, Any] | None], list[records.Assessment], list[records.Record]
        ]:
            statuses = {source: sync_odoo.read_status(tx, source) for source in sources}
            tasks = [t for t in records.open_tasks(tx, scopes) if t.sched != "once"]
            rows = records.assess(tx, tasks, today=today, cfg=cfg, at=at, session=app.session)
            if record_shown:
                for row in rows:
                    if row.level >= urgency.NORMAL:
                        records.add_event(tx, row.task.id, "shown", at, session=app.session)
            pending = (
                records.sessions_without_summary(
                    tx, scopes, at - dt.timedelta(days=NO_SUMMARY_DAYS)
                )
                if sessions_line
                else []
            )
            return statuses, rows, pending

        statuses, rows, pending = app.write(work)
    except (click.ClickException, *DB_ERRORS, OSError, ValueError) as exc:
        message = exc.message if isinstance(exc, click.ClickException) else str(exc)
        if app.as_json:
            click.echo(json.dumps({"error": message, "tasks": []}))
        else:
            click.echo(f"kb {name}: {message}", err=True)
        return
    shown = [r for r in rows if r.level >= min_level]
    quiet = sum(1 for r in rows if r.level == urgency.WHISPER) if min_level > urgency.WHISPER else 0
    # every open task below normal, listed or not: what the panes fold under "others"
    others = sum(1 for r in rows if r.level < urgency.NORMAL)
    shown_status = {
        source: {
            **status,
            "source": source,
            "at": stamp(status.get("at")),
            "ok_at": stamp(status["ok_at"]) if status.get("ok_at") else None,
        }
        for source, status in statuses.items()
        if status is not None
    }
    failed = [status for status in shown_status.values() if status.get("ok") is False]
    if app.as_json:
        # odoo: the status of the one source the view shows; odoo_sources: every one it shows
        only = next(iter(statuses)) if len(statuses) == 1 else None
        app.emit(
            {
                "date": today.isoformat(),
                "scope": label,
                "odoo": shown_status.get(only) if only else None,
                "odoo_sources": list(shown_status.values()),
                "tasks": [
                    {
                        "id": r.task.id,
                        "level": r.level,
                        "name": r.name,
                        "reason": r.reason,
                        "title": r.task.title,
                        "peer": team.peer_note(r.task),
                        "odoo_url": sync_odoo.task_url(r.task, cfg),
                        "scope": r.task.scope,
                        "sched": r.task.sched,
                        "due": r.task.due.isoformat() if r.task.due else None,
                    }
                    for r in shown
                ],
                "quiet": quiet,
                "others": others,
                "no_summary": [
                    {
                        "id": s.id,
                        "slug": s.slug,
                        "session_id": s.session_id,
                        "closed_at": stamp(s.closed_at),
                    }
                    for s in pending
                ],
            },
            "",
        )
        return
    lines = [f"kb {name} {today} ({label})"]
    lines += [
        f"Odoo{odoo_label(cfg, status['source'])}: sync failed at {status['at']}, data as of "
        f"{status['ok_at'] or 'an earlier sync'}: {status.get('error')}"
        for status in failed
    ]
    lines += [
        f"[{r.task.id}] L{r.level} {r.name}  {r.task.title}{peer_suffix(r.task)}  · {r.reason}"
        for r in shown
    ]
    if quiet:
        lines.append(f"+{quiet} quiet (whisper), kb next")
    if pending:
        lines.append(no_summary_line(pending))
    click.echo("\n".join(lines))


@main.command(help="The standup: every open task at level normal or above; exit 0 always.")
@click.option("--scope", "scope_flag")
@click.option("--record-shown", is_flag=True, help="Write a shown event per printed task.")
@json_option
@pass_app
def today(app: App, scope_flag: str | None, record_shown: bool) -> None:
    standup(
        app,
        scope_flag,
        min_level=urgency.NORMAL,
        record_shown=record_shown,
        name="today",
        sessions_line=True,
    )


@main.command("next", help="Like today, down to whisper level; writes no shown events.")
@click.option("--scope", "scope_flag")
@click.option("--all", "everything", is_flag=True, help="Down to silent: every open task.")
@json_option
@pass_app
def next_(app: App, scope_flag: str | None, everything: bool) -> None:
    min_level = urgency.SILENT if everything else urgency.WHISPER
    standup(app, scope_flag, min_level=min_level, record_shown=False, name="next")


# --- notices ----------------------------------------------------------------------------


def due_notices(
    tx: Tx,
    scopes: list[str] | None,
    *,
    today: dt.date,
    cfg: Config,
    at: dt.datetime,
    session: str | None,
) -> list[records.Assessment]:
    """The open ``--once`` tasks that wait; a snoozed one waits from its date on."""
    once = [t for t in records.open_tasks(tx, scopes) if t.sched == "once"]
    rows = records.assess(tx, once, today=today, cfg=cfg, at=at, session=session)
    return [r for r in rows if r.level >= urgency.NORMAL]


def notices_line(count: int) -> str:
    if not count:
        return "no notices"
    noun = "1 notice waits" if count == 1 else f"{count} notices wait"
    return f"{noun}: kb notices show prints them, kb notices dismiss <id> closes one"


@main.group(
    "notices",
    invoke_without_command=True,
    help="How many --once notices wait, never their text; exit 0 always. show prints them, "
    "dismiss closes one.",
)
@scope_option
@json_option
@click.pass_context
def notices_group(ctx: click.Context, scope_flag: str | None) -> None:
    """The count the kb band shows; the kb pane lists them with ``show`` and closes one with
    ``dismiss``."""
    if ctx.invoked_subcommand is not None:
        return
    app = ctx.find_object(App)
    try:
        cfg = app.cfg
        scopes, label = view_scopes(cfg, scope_flag)
        today = calendar.today(cfg)
        at = calendar.now(cfg)
        rows = app.read(
            lambda tx: due_notices(tx, scopes, today=today, cfg=cfg, at=at, session=app.session)
        )
    except (click.ClickException, *DB_ERRORS, OSError, ValueError) as exc:
        message = exc.message if isinstance(exc, click.ClickException) else str(exc)
        if app.as_json:
            click.echo(json.dumps({"error": message, "count": 0, "ids": []}))
        else:
            click.echo(f"kb notices: {message}", err=True)
        return
    app.emit(
        {"scope": label, "count": len(rows), "ids": [r.task.id for r in rows]},
        notices_line(len(rows)),
    )


@notices_group.command("show", help="Print the waiting --once notices; writes nothing.")
@scope_option
@json_option
@pass_app
def notices_show(app: App, scope_flag: str | None) -> None:
    cfg = app.cfg
    scopes, label = view_scopes(cfg, scope_flag)
    today = calendar.today(cfg)
    at = calendar.now(cfg)
    with cli_errors():
        rows = app.read(
            lambda tx: due_notices(tx, scopes, today=today, cfg=cfg, at=at, session=app.session)
        )
    lines = [f"kb notices {today} ({label})"]
    for row in rows:
        lines.append(f"[{row.task.id}] {row.task.title}")
        lines += [f"  {line}" if line else "" for line in row.task.body.splitlines()]
    if not rows:
        lines.append("no notices")
    app.emit(
        {
            "date": today.isoformat(),
            "scope": label,
            "notices": [
                {"id": r.task.id, "scope": r.task.scope, "title": r.task.title, "body": r.task.body}
                for r in rows
            ],
        },
        "\n".join(lines),
    )


@notices_group.command(
    "dismiss", help="Close one open --once notice: a done event noted dismissed."
)
@click.argument("ref")
@scope_option
@json_option
@pass_app
def notices_dismiss(app: App, ref: str, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    cfg = app.cfg
    today = calendar.today(cfg)
    at = calendar.now(cfg)

    def work(tx: Tx) -> records.Record:
        rec = records.resolve(tx, ref, scopes)
        if rec.kind != "task" or rec.sched != "once":
            what = f"a {rec.kind}" if rec.kind != "task" else f"a task on schedule {rec.sched}"
            raise records.RecordError(f"[{rec.id}] is {what}; dismiss applies to --once notices")
        if rec.done_at is not None or rec.archived_at is not None:
            state = "done already" if rec.done_at is not None else "archived"
            raise records.RecordError(f"[{rec.id}] is {state}; dismiss applies to open notices")
        current = app.current_session(tx, scopes, at)
        rec, _, written = records.mark_done(
            tx, rec, comment="dismissed", today=today, cfg=cfg, at=at, session=app.stamp_of(current)
        )
        if not written:
            raise records.RecordError(f"[{rec.id}] was already closed today")
        touch_session(tx, current, at, rec.id)
        return rec

    with cli_errors():
        rec = app.write(work)
    emit_record(app, rec, "  · dismissed")


def update_line(entry: dict[str, Any], ref: str) -> str:
    """``[id] title  · <created>, pull only | steps after the pull``."""
    return f"[{ref}] {entry['title']}  · {entry['created']}, {updates.kind_of(entry['pull_only'])}"


def team_updates(app: App, scopes: list[str] | None) -> list[dict[str, Any]]:
    """Every developer's open update tasks, yours from your own kb, the others' read through the
    team's read-only access: one block each by handle, ``readable`` false with the reason for a
    kb that cannot be read."""
    cfg = app.cfg
    me = cfg.server.user
    with app.connect() as conn, db.transaction(conn, read_only=True) as tx:
        own = updates.open_updates(tx, scopes)
        handles = {db.handle_of(d) for d in db.team_databases(tx)} | {me}
    blocks: list[dict[str, Any]] = []
    for handle in sorted(handles):
        if handle == me:
            found = own
        else:
            try:
                with app.connect(handle) as conn, db.transaction(conn, read_only=True) as tx:
                    found = updates.open_updates(tx, scopes)
            except (*DB_ERRORS, OSError) as exc:
                blocks.append({"user": handle, "readable": False, "error": updates.unreadable(exc)})
                continue
        prefix = "" if handle == me else f"{handle}:"
        blocks.append(
            {
                "user": handle,
                "readable": True,
                "updates": [
                    {**updates.entry(rec, cfg), "ref": f"{prefix}{rec.id}"} for rec in found
                ],
            }
        )
    return blocks


def team_lines(blocks: list[dict[str, Any]]) -> list[str]:
    """A block per developer: ``<handle>: up to date``, ``<handle>: unreadable: <why>``, or
    ``<handle>: n open`` and a line per update."""
    lines: list[str] = []
    for block in blocks:
        if not block["readable"]:
            lines.append(f"{block['user']}: unreadable: {block['error']}")
            continue
        found = block["updates"]
        if not found:
            lines.append(f"{block['user']}: up to date")
            continue
        lines.append(f"{block['user']}: {len(found)} open")
        lines += [f"  {update_line(e, e['ref'])}" for e in found]
    return lines


@main.command(
    "updates",
    help="Open update tasks: the notes of the project's .kb/updates (kb sync git) whose commit "
    "this checkout does not hold yet, or whose steps after the pull are not done; kb show <id> "
    "has the instructions. --team: every developer's, read-only, a block each. Exit 0 always.",
)
@click.option(
    "--scope", "scope_flag", help="View: S plus global; default: the cwd scope, else all."
)
@click.option("--team", is_flag=True, help="Every developer of the team, read-only.")
@json_option
@pass_app
def updates_cmd(app: App, scope_flag: str | None, team: bool) -> None:
    """Exit 0 always, as the session hooks call it: an error is one stderr line, or
    ``{"error", "updates": []}`` (``"team": []`` with --team) under --json."""
    cfg = app.cfg
    if team and cfg.server.local:
        raise click.ClickException("local mode has no team server: kb updates without --team")
    scopes, label = view_scopes(cfg, scope_flag)
    today = calendar.today(cfg)
    head = f"kb updates {today} ({label})"
    try:
        if team:
            blocks = team_updates(app, scopes)
        else:
            found = app.read(lambda tx: updates.open_updates(tx, scopes))
    except (click.ClickException, *DB_ERRORS, OSError, ValueError) as exc:
        message = exc.message if isinstance(exc, click.ClickException) else db.first_line(exc)
        if app.as_json:
            click.echo(json.dumps({"error": message, "team" if team else "updates": []}))
        else:
            click.echo(f"kb updates: {message}", err=True)
        return
    base = {"date": today.isoformat(), "scope": label}
    if team:
        app.emit({**base, "team": blocks}, "\n".join([f"{head}, the team", *team_lines(blocks)]))
        return
    entries = [updates.entry(rec, cfg) for rec in found]
    lines = [update_line(e, str(e["id"])) for e in entries] or ["no open updates"]
    app.emit({**base, "updates": entries}, "\n".join([head, *lines]))


def inbox_entry(rec: records.Record, cfg: Config) -> dict[str, Any]:
    """One open direct task from a teammate, as ``kb inbox --json`` prints it."""
    return {
        "id": rec.id,
        "from": rec.peer,
        "key": rec.external_id,
        "scope": rec.scope,
        "title": rec.title,
        "summary": rec.summary,
        "created": calendar.local_date(rec.created_at, cfg).isoformat() if rec.created_at else None,
    }


@main.command(
    "inbox",
    help="Open direct tasks teammates sent you (docs/adr/0017), oldest first: kb show <id> has "
    'the text; do it and kb done <id> "what was done", or decline it with kb archive <id> '
    '--reason "why"; the sender reads either. Exit 0 always.',
)
@scope_option
@json_option
@pass_app
def inbox_cmd(app: App, scope_flag: str | None) -> None:
    """Exit 0 always, as the session hooks call it: an error is one stderr line, or
    ``{"error", "inbox": []}`` under --json."""
    cfg = app.cfg
    scopes, label = view_scopes(cfg, scope_flag)
    today = calendar.today(cfg)
    try:
        found = app.read(lambda tx: team.inbox(tx, scopes))
    except (click.ClickException, *DB_ERRORS, OSError, ValueError) as exc:
        message = exc.message if isinstance(exc, click.ClickException) else db.first_line(exc)
        if app.as_json:
            click.echo(json.dumps({"error": message, "inbox": []}))
        else:
            click.echo(f"kb inbox: {message}", err=True)
        return
    entries = [inbox_entry(rec, cfg) for rec in found]
    lines = [f"[{e['id']}] from {e['from']}: {e['title']}  · {e['created']}" for e in entries] or [
        "no direct tasks from teammates"
    ]
    app.emit(
        {"date": today.isoformat(), "scope": label, "inbox": entries},
        "\n".join([f"kb inbox {today} ({label})", *lines]),
    )


@main.command(
    "sent",
    help="Direct tasks you sent (docs/adr/0017) and where each stands in its addressee's kb: "
    "not delivered and why, with them, done, declined. --all: the closed ones too.",
)
@click.option("--all", "every", is_flag=True, help="The closed ones too.")
@scope_option
@json_option
@pass_app
def sent_cmd(app: App, every: bool, scope_flag: str | None) -> None:
    cfg = app.cfg
    if cfg.server.local:
        raise click.ClickException("local mode has no team server: no direct tasks")
    scopes, label = view_scopes(cfg, scope_flag)
    today = calendar.today(cfg)
    me = cfg.server.user

    def mine(tx: Tx) -> tuple[list[records.Record], dict[int, str | None], list[str]]:
        found = team.sent_records(tx, scopes, every=every)
        closed = [rec.id for rec in found if not team.is_open(rec)]
        return (
            found,
            team.closing_notes(tx, closed),
            [db.handle_of(d) for d in db.team_databases(tx)],
        )

    with cli_errors():
        found, notes, handles = app.read(mine)
        waiting: dict[str, list[int]] = {}
        for rec in found:
            if team.is_open(rec):
                waiting.setdefault(rec.peer or "", []).append(rec.id)
        peers = team.read_team(app.connect, set(waiting) & set(handles), me, waiting)

    def day(at: dt.datetime) -> str:
        return calendar.local_date(at, cfg).isoformat()

    entries = [
        {
            "id": rec.id,
            "to": rec.peer,
            "title": rec.title,
            "created": day(rec.created_at) if rec.created_at else None,
            "open": team.is_open(rec),
            "state": team.state(rec, peers.get(rec.peer or ""), day, notes.get(rec.id)),
        }
        for rec in found
    ]
    lines = [f"[{e['id']}] to {e['to']}: {e['title']}  · {e['state']}" for e in entries] or [
        "no direct tasks sent" + ("" if every else " that are open")
    ]
    app.emit(
        {"date": today.isoformat(), "scope": label, "sent": entries},
        "\n".join([f"kb sent {today} ({label})", *lines]),
    )


@main.command(help="Spell out how a task's level is computed today.")
@click.argument("ref")
@scope_option
@json_option
@pass_app
def why(app: App, ref: str, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    cfg = app.cfg
    today = calendar.today(cfg)

    def work(tx: Tx) -> tuple[records.Record, list[records.Event], list[int]]:
        rec = records.resolve(tx, ref, scopes)
        if rec.kind != "task":
            raise records.RecordError(f"[{rec.id}] is a {rec.kind}; why applies to tasks")
        blocked_by = records.blockers(tx, [rec.id]).get(rec.id, [])
        return rec, records.events_of(tx, rec.id), blocked_by

    with cli_errors():
        rec, events, blocked_by = app.read(work)
    lines = urgency.explain(rec, today, cfg, events, blocked_by=blocked_by)
    app.emit(
        {
            **urgency.as_json(rec, today, cfg, events, blocked_by=blocked_by),
            "id": rec.id,
            "explanation": lines,
        },
        "\n".join([record_line(rec), *lines]),
    )


# --- archive / supersede / merge / link / unlink / promote ------------------------------


@main.command(help="Hide a record from today, next, search and index (found with --all).")
@click.argument("ref")
@click.option("--reason", required=True)
@scope_option
@json_option
@pass_app
def archive(app: App, ref: str, reason: str, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    at = calendar.now(app.cfg)

    def work(tx: Tx) -> tuple[records.Record, bool]:
        rec = records.resolve(tx, ref, scopes)
        records.read_only(rec, "retire or supersede")
        if rec.archived_at is not None:
            return rec, False
        current = app.current_session(tx, scopes, at)
        records.add_event(tx, rec.id, "archived", at, note=reason, session=app.stamp_of(current))
        touch_session(tx, current, at, rec.id)
        return records.touch(tx, rec.id, at, archived_at=at), True

    with cli_errors():
        rec, written = app.write(work)
    emit_record(app, rec, "  · archived" if written else "  already archived", written=written)


@main.command(
    help="NEW supersedes OLD: SUPERSEDES edge new->old, OLD archived (a decision record: "
    "superseded)."
)
@click.argument("old")
@click.argument("new")
@scope_option
@json_option
@pass_app
def supersede(app: App, old: str, new: str, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    at = calendar.now(app.cfg)

    def work(tx: Tx) -> tuple[records.Record, records.Record]:
        old_rec, new_rec = records.resolve(tx, old, scopes), records.resolve(tx, new, scopes)
        records.read_only(old_rec, "supersede")
        current = app.current_session(tx, scopes, at)
        sid = app.stamp_of(current)
        records.link(tx, new_rec, "SUPERSEDES", old_rec, at)
        records.add_event(
            tx, old_rec.id, "superseded", at, note=f"superseded by [{new_rec.id}]", session=sid
        )
        records.add_event(
            tx, new_rec.id, "superseded", at, note=f"supersedes [{old_rec.id}]", session=sid
        )
        touch_session(tx, current, at, old_rec.id, new_rec.id)
        # a decision record kept in kb follows its archive: superseded
        state = {"state": "superseded"} if old_rec.kind == "adr" else {}
        return (
            records.touch(tx, old_rec.id, at, archived_at=at, **state),
            records.touch(tx, new_rec.id, at),
        )

    with cli_errors():
        old_rec, new_rec = app.write(work)
    app.emit(
        {"old": old_rec.to_json(), "new": new_rec.to_json()},
        f"{record_line(new_rec)}  supersedes  {record_line(old_rec)}",
    )


@main.command(help="Move DUP's events and edges onto KEEP; DUP is archived.")
@click.argument("dup")
@click.argument("keep")
@scope_option
@json_option
@pass_app
def merge(app: App, dup: str, keep: str, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    at = calendar.now(app.cfg)

    def work(tx: Tx) -> tuple[records.Record, records.Record, int]:
        dup_rec, keep_rec = records.resolve(tx, dup, scopes), records.resolve(tx, keep, scopes)
        if dup_rec.id == keep_rec.id:
            raise records.RecordError("DUP and KEEP are the same record")
        records.read_only(dup_rec, "retire or supersede")
        records.check_mergeable(dup_rec, keep_rec)
        current = app.current_session(tx, scopes, at)
        sid = app.stamp_of(current)
        moved = records.move_edges_and_events(tx, dup_rec, keep_rec)
        records.add_event(tx, keep_rec.id, "merged", at, note=f"merged [{dup_rec.id}]", session=sid)
        records.add_event(
            tx, dup_rec.id, "archived", at, note=f"merged into [{keep_rec.id}]", session=sid
        )
        touch_session(tx, current, at, dup_rec.id, keep_rec.id)
        return (
            records.touch(tx, dup_rec.id, at, archived_at=at),
            records.touch(tx, keep_rec.id, at),
            moved,
        )

    with cli_errors():
        dup_rec, keep_rec, moved = app.write(work)
    app.emit(
        {"dup": dup_rec.to_json(), "keep": keep_rec.to_json(), "edges_moved": moved},
        f"{record_line(dup_rec)}  merged into  {record_line(keep_rec)}  ({moved} edges moved)",
    )


@main.command(
    help="Create A -[TYPE]-> B (RELATED, SUPERSEDES, BLOCKS, OPENED_IN, TOUCHED, PART_OF)."
)
@click.argument("a")
@click.argument("rel_type", metavar="TYPE")
@click.argument("b")
@scope_option
@json_option
@pass_app
def link(app: App, a: str, rel_type: str, b: str, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    at = calendar.now(app.cfg)

    def work(tx: Tx) -> tuple[records.Record, records.Record, str, bool, list[int]]:
        rel = records.check_rel_type(rel_type)
        rec_a, rec_b = records.resolve(tx, a, scopes), records.resolve(tx, b, scopes)
        created, displaced = records.link(tx, rec_a, rel, rec_b, at)
        if created:
            current = app.current_session(tx, scopes, at)
            records.add_event(
                tx,
                rec_a.id,
                "linked",
                at,
                payload={"type": rel, "target": rec_b.id},
                session=app.stamp_of(current),
            )
            touch_session(tx, current, at, rec_a.id, rec_b.id)
        return rec_a, rec_b, rel, created, displaced

    with cli_errors():
        rec_a, rec_b, rel, created, displaced = app.write(work)
    state = "" if created else "  (already linked)"
    # OPENED_IN is single-valued, so naming a new session MOVED the record out of its old one -
    # say which, or the repair looks like it did nothing to the edge that was wrong.
    if displaced:
        state += "  (moved from " + ", ".join(f"[{sid}]" for sid in displaced) + ")"
    app.emit(
        {"a": rec_a.id, "type": rel, "b": rec_b.id, "created": created, "displaced": displaced},
        f"{record_line(rec_a)} -[{rel}]-> {record_line(rec_b)}{state}",
    )


@main.command(help="Remove A -[TYPE]-> B.")
@click.argument("a")
@click.argument("rel_type", metavar="TYPE")
@click.argument("b")
@scope_option
@json_option
@pass_app
def unlink(app: App, a: str, rel_type: str, b: str, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    at = calendar.now(app.cfg)

    def work(tx: Tx) -> tuple[records.Record, records.Record, str, int]:
        rel = records.check_rel_type(rel_type)
        rec_a, rec_b = records.resolve(tx, a, scopes), records.resolve(tx, b, scopes)
        removed = records.unlink(tx, rec_a, rel, rec_b)
        if removed:
            current = app.current_session(tx, scopes, at)
            records.add_event(
                tx,
                rec_a.id,
                "linked",
                at,
                payload={"type": rel, "target": rec_b.id, "removed": True},
                session=app.stamp_of(current),
            )
            touch_session(tx, current, at, rec_a.id, rec_b.id)
        return rec_a, rec_b, rel, removed

    with cli_errors():
        rec_a, rec_b, rel, removed = app.write(work)
    state = "" if removed else "  (no such link)"
    app.emit(
        {"a": rec_a.id, "type": rel, "b": rec_b.id, "removed": removed},
        f"{record_line(rec_a)} -[{rel}]-> {record_line(rec_b)} removed{state}",
    )


@main.command(help="Mark a task as tracked in Odoo: source=odoo, external_id=KEY.")
@click.argument("ref")
@click.argument("key")
@scope_option
@json_option
@pass_app
def promote(app: App, ref: str, key: str, scope_flag: str | None) -> None:
    """Tasks only: the sync matches odoo records by the Task label, a promoted note would be
    duplicated as a Task on the next run."""
    scopes, _ = view_scopes(app.cfg, scope_flag)
    at = calendar.now(app.cfg)

    def work(tx: Tx) -> records.Record:
        rec = records.resolve(tx, ref, scopes)
        records.read_only(rec, "change")
        if rec.peer is not None:
            raise records.RecordError(
                f"[{rec.id}] is a direct task ({team.peer_note(rec)}): it stays tied to the "
                "other developer's record; a ticket goes on a task of your own"
            )
        if rec.kind != "task":
            raise records.RecordError(
                f"[{rec.id}] is a {rec.kind}; promote is for tasks, notes/howtos link with kb link"
            )
        current = app.current_session(tx, scopes, at)
        records.add_event(tx, rec.id, "promoted", at, note=key, session=app.stamp_of(current))
        touch_session(tx, current, at, rec.id)
        # the id is of the ticket it had before, if any: the next sync writes the new one's
        return records.touch(tx, rec.id, at, source="odoo", external_id=key, odoo_id=None)

    with cli_errors():
        rec = app.write(work)
    emit_record(app, rec, f"  · odoo {key}")


def pin_state(rec: records.Record) -> dict[str, Any]:
    return {"pinned": rec.pinned, "pin_level": rec.pin_level}


def set_pin(
    app: App, ref: str, scope_flag: str | None, level: str | None
) -> tuple[records.Record, dict[str, Any], bool]:
    """Pin at *level*, or unpin with None: ``(record, state before, written)``. An unchanged
    state writes nothing; a change writes an ``edited`` event with the changed fields' before
    and after values."""
    scopes, _ = view_scopes(app.cfg, scope_flag)
    at = calendar.now(app.cfg)

    def work(tx: Tx) -> tuple[records.Record, dict[str, Any], bool]:
        rec = records.resolve(tx, ref, scopes)
        if level is not None and rec.kind == "task":
            raise records.RecordError(f"[{rec.id}] is a task; pin is for non-task kinds")
        before = pin_state(rec)
        after = {"pinned": level is not None, "pin_level": level}
        changed = sorted(k for k in after if after[k] != before[k])
        if not changed:
            return rec, before, False
        current = app.current_session(tx, scopes, at)
        records.add_event(
            tx,
            rec.id,
            "edited",
            at,
            payload={
                "fields": changed,
                "before": {k: before[k] for k in changed},
                "after": {k: after[k] for k in changed},
            },
            session=app.stamp_of(current),
        )
        touch_session(tx, current, at, rec.id)
        return records.touch(tx, rec.id, at, **after), before, True

    with cli_errors():
        return app.write(work)


@main.command(
    help="Pin a record: kb index prints it under Pinned, critical ones first. Normal unless "
    "--critical; --normal demotes a critical one."
)
@click.argument("ref")
@click.option("--critical/--normal", "critical", default=False, help="The level; default normal.")
@scope_option
@json_option
@pass_app
def pin(app: App, ref: str, critical: bool, scope_flag: str | None) -> None:
    level = "critical" if critical else "normal"
    rec, before, written = set_pin(app, ref, scope_flag, level)
    if not written:
        extra = f"  already pinned {level}"
    elif before["pinned"]:
        extra = f"  · pinned {level} (was {before['pin_level']})"
    else:
        extra = f"  · pinned {level}"
    emit_record(app, rec, extra, written=written, before=before)


@main.command(help="Unpin a record: it leaves Pinned and loses its level.")
@click.argument("ref")
@scope_option
@json_option
@pass_app
def unpin(app: App, ref: str, scope_flag: str | None) -> None:
    rec, before, written = set_pin(app, ref, scope_flag, None)
    extra = f"  · unpinned (was {before['pin_level']})" if written else "  already unpinned"
    emit_record(app, rec, extra, written=written, before=before)


# --- session ----------------------------------------------------------------------------


HOOK_SOURCES = tuple(s for s in records.SESSION_SOURCES if s != "migrated")


@main.group(
    "session", help="Session records: the hooks open and close them, Claude writes the body."
)
def session_group() -> None:
    """Group for the session subcommands."""
    pass


def own_session_scopes(
    app: App, session_id: str | None, scopes: list[str] | None
) -> list[str] | None:
    """The view an id is looked up in: None (every scope) for this process's own session.

    A session whose id is the caller's ``KB_SESSION`` is addressable wherever the cwd sits —
    it is this process's own, and the hook that opened it knew the scope better than the
    directory does. Anything else obeys the view of ADR 0003. The rule has to be the same for
    open, close, note and current, or a session resumed from another cwd reopens but cannot be
    closed, and then stays open forever winning the fallback.
    """
    return None if session_id is not None and session_id == app.session else scopes


def resolve_session(
    tx: Tx,
    app: App,
    session_id: str | None,
    scopes: list[str] | None,
    at: dt.datetime,
) -> records.Record:
    """``--id`` names the session; without it the current one; an error when there is none.

    An id is a REF like any other, except this process's own session: see
    :func:`own_session_scopes`.
    """
    if session_id:
        rec = records.session_by_id(tx, session_id, own_session_scopes(app, session_id, scopes))
        if rec is None:
            raise records.RecordError(f"no session {session_id}")
        return rec
    rec = app.current_session(tx, scopes, at)
    if rec is None:
        raise records.RecordError("no open session")
    return rec


def session_line(rec: records.Record) -> str:
    return f"[{rec.id}] {rec.slug}"


def placeholder_title(slug: str | None, source: str | None) -> str:
    """``session <date> <n> (<source>)``: the title a session carries until Claude writes one."""
    date, _, n = (slug or "").rpartition("-")
    return f"session {date} {n} ({source})"


@session_group.command(
    "open", help="Open the session record for Claude's session id (re-open a closed one)."
)
@scope_option
@click.option("--id", "session_id", required=True, help="Claude's session id.")
@click.option(
    "--source", type=click.Choice(HOOK_SOURCES), required=True, help="The SessionStart matcher."
)
@click.option(
    "--title",
    "title_hint",
    help="The session's title in the app; stored as title_hint, the record's title is not set.",
)
@json_option
@pass_app
def session_open(
    app: App, *, scope_flag: str | None, session_id: str, source: str, title_hint: str | None
) -> None:
    """Idempotent on the id: an open record is left alone (but for a new title hint), a closed
    one loses its closed_at."""
    cfg = app.cfg
    hint = " ".join((title_hint or "").split())[: records.TITLE_MAX] or None
    scope = write_scope(cfg, scope_flag)
    scopes, _ = view_scopes(cfg, scope_flag)
    today = calendar.today(cfg)
    at = calendar.now(cfg)

    def work(tx: Tx) -> tuple[records.Record, str]:
        rec = records.session_by_id(tx, session_id, own_session_scopes(app, session_id, scopes))
        if rec is not None and rec.closed_at is None:
            if hint is not None and hint != rec.title_hint:
                rec = records.touch(tx, rec.id, at, title_hint=hint)
            return rec, "open"
        if rec is not None:
            records.add_event(tx, rec.id, "opened", at, note=source, session=session_id)
            changes: dict[str, Any] = {"closed_at": None, "reason": None, "source": source}
            if hint is not None:
                changes["title_hint"] = hint
            # the placeholder names the source, so a reopen from another matcher must rewrite
            # it; a title Claude has written is the session's own and survives
            if rec.title == placeholder_title(rec.slug, rec.source):
                changes["title"] = placeholder_title(rec.slug, source)
            rec = records.touch(tx, rec.id, at, **changes)
            return rec, "reopened"
        slug = records.next_session_slug(tx, today)
        rec = records.create(
            tx,
            kind="session",
            scope=scope,
            title=placeholder_title(slug, source),
            at=at,
            slug=slug,
            source=source,
            session=session_id,
            extra={
                "session_id": session_id,
                "opened_at": at,
                "no_summary": False,
                "title_hint": hint,
            },
        )
        records.add_event(tx, rec.id, "opened", at, note=source, session=session_id)
        return rec, "created"

    with cli_errors():
        rec, state = app.write(work)
    app.emit({**rec.to_json(), "state": state}, session_line(rec))


@session_group.command(
    "close", help="Close the session (idempotent); --body/--title write the summary, now or later."
)
@click.option("--id", "session_id", help="Claude's session id; default: the current session.")
@click.option("--reason", help="The SessionEnd reason.")
@click.option("--body-file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--body", help="Body text; '-' reads stdin.")
@click.option("--title", help="The intent, 120 characters.")
@scope_option
@json_option
@pass_app
def session_close(
    app: App,
    *,
    session_id: str | None,
    reason: str | None,
    body_file: Path | None,
    body: str | None,
    title: str | None,
    scope_flag: str | None,
) -> None:
    """First close: closed_at, reason, a closed event; later calls only update body/title/reason."""
    scopes, _ = view_scopes(app.cfg, scope_flag)
    at = calendar.now(app.cfg)
    text = read_body(body, body_file)

    def work(tx: Tx) -> tuple[records.Record, str]:
        rec = resolve_session(tx, app, session_id, scopes, at)
        # the session doing the closing, which is null when a person closes one by hand
        sid = app.stamp_of(app.current_session(tx, scopes, at))
        changes: dict[str, Any] = {}
        if title is not None and records.check_title(title) != rec.title:
            changes["title"] = records.check_title(title)
        if text is not None and text != rec.body:
            changes["body"] = text
        no_summary = not changes.get("body", rec.body).strip()
        # the journal replaces the notes of the whole session: the event keeps what stood there
        before = {name: getattr(rec, name) for name in changes}
        if rec.closed_at is None:
            payload = {"fields": sorted(before), "before": before} if before else None
            records.add_event(tx, rec.id, "closed", at, note=reason, payload=payload, session=sid)
            rec = records.touch(
                tx, rec.id, at, closed_at=at, reason=reason, no_summary=no_summary, **changes
            )
            return rec, "closed"
        if reason is not None and reason != rec.reason:
            changes["reason"], before["reason"] = reason, rec.reason
        if not changes:
            return rec, "already closed"
        records.add_event(
            tx,
            rec.id,
            "edited",
            at,
            payload={"fields": sorted(before), "before": before},
            session=sid,
        )
        return records.touch(tx, rec.id, at, no_summary=no_summary, **changes), "updated"

    with cli_errors():
        rec, state = app.write(work)
    extra = {"closed": "  · closed", "updated": "  · updated", "already closed": "  already closed"}
    text_state = extra[state] + (", no summary" if state == "closed" and rec.no_summary else "")
    app.emit({**rec.to_json(), "state": state}, session_line(rec) + text_state)


@session_group.command("note", help="Append a dated paragraph to the session body.")
@click.argument("text", required=False)
@click.option("--id", "session_id", help="Claude's session id; default: the current session.")
@click.option("--body-file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@scope_option
@json_option
@pass_app
def session_note(
    app: App,
    *,
    text: str | None,
    session_id: str | None,
    body_file: Path | None,
    scope_flag: str | None,
) -> None:
    """body += ``**<today>:** TEXT``; an edited event; the session is no longer without summary."""
    if (text is None) == (body_file is None):
        raise click.UsageError("pass TEXT or --body-file, one of them")
    cfg = app.cfg
    scopes, _ = view_scopes(cfg, scope_flag)
    today = calendar.today(cfg)
    at = calendar.now(cfg)
    note = text if text is not None else body_file.read_text().rstrip("\n")  # type: ignore[union-attr]
    # an empty note would date a paragraph that says nothing and clear no_summary with it
    if not note.strip():
        raise click.UsageError("the note is empty")

    def work(tx: Tx) -> records.Record:
        rec = resolve_session(tx, app, session_id, scopes, at)
        records.add_event(
            tx,
            rec.id,
            "edited",
            at,
            payload={"fields": ["body"], "append": True, "before": {"body": rec.body}},
            session=app.stamp_of(app.current_session(tx, scopes, at)),
        )
        return records.touch(
            tx, rec.id, at, body=append_paragraph(rec.body, today, note), no_summary=False
        )

    with cli_errors():
        rec = app.write(work)
    app.emit(rec.to_json(), session_line(rec))


@session_group.command(
    "current", help="[id] slug (open since ...) of the current session; exit 1 when none."
)
@scope_option
@json_option
@pass_app
def session_current(app: App, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    at = calendar.now(app.cfg)
    with cli_errors():
        rec = app.read(lambda tx: app.current_session(tx, scopes, at))
    if rec is None:
        raise click.ClickException("no open session")
    state = (
        f"closed {stamp(rec.closed_at)}" if rec.closed_at else f"open since {stamp(rec.opened_at)}"
    )
    app.emit(rec.to_json(), f"{session_line(rec)} ({state})")


@session_group.command(
    "list", help="Sessions in the view, newest first: slug, title, opened/closed, link counts."
)
@scope_option
@click.option("--limit", default=20, show_default=True, type=click.IntRange(min=1))
@click.option("--open", "open_only", is_flag=True, help="Open sessions only.")
@json_option
@pass_app
def session_list(app: App, *, scope_flag: str | None, limit: int, open_only: bool) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)

    def work(
        tx: Tx,
    ) -> tuple[list[records.Record], dict[int, tuple[int, int]]]:
        rows = records.sessions(tx, scopes, limit=limit, open_only=open_only)
        return rows, records.session_link_counts(tx, [r.id for r in rows])

    with cli_errors():
        rows, counts = app.read(work)
    lines = []
    for rec in rows:
        opened, touched = counts[rec.id]
        state = f"closed {stamp(rec.closed_at)}" if rec.closed_at else "open"
        lines.append(
            f"[{rec.id}] {rec.slug}  {rec.title}  · opened {stamp(rec.opened_at)}  {state}  "
            f"· {opened} created / {touched} touched"
        )
    app.emit(
        {
            "sessions": [
                {**r.to_json(), "opened_in": counts[r.id][0], "touched": counts[r.id][1]}
                for r in rows
            ]
        },
        "\n".join(lines),
    )


# --- sync -------------------------------------------------------------------------------


@main.group(help="Pull records from external sources.")
def sync() -> None:
    """Group for the sync subcommands."""
    pass


class _DryRun(Exception):  # noqa: N818 - a rollback carrying its result, not an error
    """Raised inside the sync's transaction to roll it back with the result in hand."""

    def __init__(self, result: sync_odoo.SyncResult, previous_untracked: int | None) -> None:
        super().__init__("dry run")
        self.result = result
        self.previous_untracked = previous_untracked


@sync.command(
    "odoo",
    help="Upsert my open Odoo tasks as Task records and the project's decision records as Adr "
    "records, from the source bound to the cwd scope; exit 0 on any failure.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print what one sync would change, record by record, and write nothing.",
)
@click.option("--scope", "scope_flag", help="The source bound to this scope; default: the cwd's.")
@click.option("--all", "every", is_flag=True, help="Every enabled source, one after the other.")
@click.option(
    "--new-source",
    is_flag=True,
    help="Take the answer of another Odoo or project than the last sync's, which is refused.",
)
@json_option
@pass_app
def sync_odoo_cmd(
    app: App, dry_run: bool, scope_flag: str | None, every: bool, new_source: bool
) -> None:
    """The enabled source bound to the cwd scope (``--scope``'s): none is silent, as the session
    hook runs this in every project. ``--all``: every enabled source. Per source, a failure is
    Meta ok=false and one stderr line, the next source still runs, and the exit is 0. A dry run
    reads Odoo, runs the whole upsert in a transaction it rolls back, and records nothing, not
    even a failure. An answer that looks like another Odoo's or project's (sync_odoo.compare) is a
    failure unless ``--new-source`` takes it; a dry run says so and shows what it would do."""
    if every and scope_flag:
        raise click.UsageError("--all and --scope are exclusive")
    if every and new_source:
        raise click.UsageError("--new-source is for one source: --scope, not --all")
    cfg = app.cfg
    at = calendar.now(cfg)
    chosen = cfg.sources.enabled_odoo()
    if not every:
        scope = resolve_scope(cfg, scope_flag)
        chosen = {name: source for name, source in chosen.items() if source.scope == scope}
        if not chosen and scope_flag:
            click.echo(f"kb sync odoo: no enabled source has the scope {scope_flag!r}", err=True)
    outcomes = [
        _sync_source(app, name, source, at, dry_run=dry_run, new_source=new_source)
        for name, source in chosen.items()
    ]
    if app.as_json:
        if every:
            app.emit({"sources": [data for _, data in outcomes]}, "")
        else:
            for lines, data in outcomes:
                if lines is not None:  # a failure said so on stderr, as before
                    app.emit(data, "")
        return
    text = "\n".join(line for lines, _ in outcomes for line in lines or [])
    if text:
        click.echo(text)


def _sync_source(
    app: App, name: str, source: OdooSource, at: dt.datetime, *, dry_run: bool, new_source: bool
) -> tuple[list[str] | None, dict[str, Any]]:
    """One source's sync: its summary lines and JSON. A failure gives None for the lines and
    the error in the JSON, after Meta ok=false (not in a dry run) and one stderr line."""
    cfg = app.cfg
    label = odoo_label(cfg, name)
    tag = {"source": name, "scope": source.scope}
    rows: list[dict[str, Any]] | None = None
    try:
        password = sync_odoo.read_password(source.password_file)
        known = app.read(lambda tx: sync_odoo.known_decisions(tx, source.scope))
        fetched = sync_odoo.fetch(source, password, known)
        rows = fetched.tasks

        def work(tx: Tx) -> tuple[sync_odoo.SyncResult, int | None]:
            db.lock_sync(tx, "odoo")
            previous = sync_odoo.read_status(tx, name) or {}
            held = sync_odoo.read_held(tx, name, source.scope, fetched)
            compared = sync_odoo.compare(source, fetched, held, at)
            if compared.doubts and not (dry_run or new_source):
                why = "; ".join(compared.doubts)
                raise sync_odoo.RefusedError(
                    f"refused, this looks like another Odoo or project: {why}. "
                    "Check the source in the config and kb sync odoo --dry-run; if the change is "
                    "right, kb sync odoo --new-source"
                )
            result = sync_odoo.upsert(
                tx,
                fetched.tasks,
                cfg,
                source,
                held,
                at=at,
                session=app.session,
                ids_since=compared.came_from["ids_since"],
            )
            result.doubts = compared.doubts
            if fetched.decisions is not None:
                result.decisions = sync_odoo.upsert_decisions(
                    tx, fetched.decisions, cfg, source, held, at=at, session=app.session
                )
            if dry_run:
                raise _DryRun(result, previous.get("untracked"))
            sync_odoo.write_meta(
                tx,
                name,
                at,
                ok=True,
                error=None,
                count=len(fetched.tasks),
                untracked=len(result.untracked),
                decisions=result.decisions.count if result.decisions is not None else None,
                came_from=compared.came_from,
            )
            return result, previous.get("untracked")

        try:
            result, previous_untracked = app.write(work)
        except _DryRun as planned:
            result, previous_untracked = planned.result, planned.previous_untracked
    except (
        sync_odoo.SyncError,
        click.ClickException,
        *DB_ERRORS,
        OSError,
        ValueError,
    ) as exc:
        message = exc.message if isinstance(exc, click.ClickException) else str(exc)
        if not dry_run:
            taken = rows is not None and not isinstance(exc, sync_odoo.RefusedError)
            _record_sync_failure(app, name, at, message, len(rows or []) if taken else None)
        click.echo(f"kb sync odoo{label}: {message}", err=True)
        return None, {**tag, "error": message}
    if dry_run:
        lines, data = result.dry_run(previous_untracked=previous_untracked, label=label)
        return lines, {**tag, **data}
    lines = result.summary(previous_untracked=previous_untracked, label=label)
    return lines, {**tag, **result.to_json()}


def _record_sync_failure(
    app: App, source: str, at: dt.datetime, error: str, count: int | None
) -> None:
    """Meta ok=false with the error; ``count`` only when the rows were fetched. Best effort."""
    with contextlib.suppress(click.ClickException, *DB_ERRORS, OSError, ValueError):
        app.write(
            lambda tx: sync_odoo.write_meta(tx, source, at, ok=False, error=error, count=count)
        )


# the branch read, then its decision records, terms and update notes
GitResults = tuple[str, adr.Result | None, glossary.Result | None, updates.Result]


class _GitDryRun(Exception):  # noqa: N818 - a rollback carrying its result, not an error
    """Raised inside a git sync's transaction to roll it back with the results in hand."""

    def __init__(self, results: GitResults) -> None:
        super().__init__("dry run")
        self.results = results


@sync.command(
    "git",
    help="Upsert the decision records of a repository's docs/adr, the terms of its glossary "
    "(CONTEXT.md) and its update notes (.kb/updates) as loud tasks, read at "
    "origin/<default branch>, from the source bound to the cwd scope; close the update tasks "
    "whose commit HEAD holds; exit 0 on any failure.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print what one sync would change, record by record, and write nothing.",
)
@click.option(
    "--fetch",
    "do_fetch",
    is_flag=True,
    help="git fetch origin <default branch> first (10 s at most); a failed fetch is one line "
    "on stderr and the sync reads what the checkout has.",
)
@click.option("--scope", "scope_flag", help="The source bound to this scope; default: the cwd's.")
@click.option("--all", "every", is_flag=True, help="Every enabled source, one after the other.")
@json_option
@pass_app
def sync_git_cmd(
    app: App, dry_run: bool, do_fetch: bool, scope_flag: str | None, every: bool
) -> None:
    """The enabled git source bound to the cwd scope (``--scope``'s): none is silent, as a
    session hook runs this in every project. ``--all``: every enabled source. A failure is one
    stderr line per source, the next one still runs, and the exit is 0."""
    if every and scope_flag:
        raise click.UsageError("--all and --scope are exclusive")
    cfg = app.cfg
    at = calendar.now(cfg)
    chosen = cfg.sources.enabled_git()
    if not every:
        scope = resolve_scope(cfg, scope_flag)
        chosen = {name: source for name, source in chosen.items() if source.scope == scope}
        if not chosen and scope_flag:
            click.echo(f"kb sync git: no enabled source has the scope {scope_flag!r}", err=True)
    label = len(cfg.sources.enabled_git()) > 1
    outcomes = [
        _sync_git_source(app, name, source, at, dry_run=dry_run, label=label, do_fetch=do_fetch)
        for name, source in chosen.items()
    ]
    if app.as_json:
        if every:
            app.emit({"sources": [data for _, data in outcomes]}, "")
        else:
            for lines, data in outcomes:
                if lines is not None:
                    app.emit(data, "")
        return
    text = "\n".join(line for lines, _ in outcomes for line in lines or [])
    if text:
        click.echo(text)


def _git_fetch(cfg: Config, source: GitSource, head: str) -> dict[str, Any]:
    """``--fetch``: the source's checkout fetched from origin; a failure is one stderr line,
    and the sync goes on with what the checkout has."""
    try:
        error = sync_git.fetch_origin(sync_git.checkout(cfg, source))
    except sync_git.SyncError as exc:
        error = str(exc)
    if error is not None:
        click.echo(
            f"kb sync {head}: fetch failed, reading what the checkout has: {error}", err=True
        )
    return {"ok": error is None, "error": error}


def _sync_git_source(
    app: App,
    name: str,
    source: GitSource,
    at: dt.datetime,
    *,
    dry_run: bool,
    label: bool,
    do_fetch: bool = False,
) -> tuple[list[str] | None, dict[str, Any]]:
    """One git source's sync, its decision records (with a prefix), its glossary (when it
    names one) and its update notes in one transaction: its lines and JSON; a failure gives
    None for the lines, the error in the JSON and one stderr line. A source with a prefix says
    nothing of a glossary file its repository lacks, until that archives terms; a repository
    without update notes says nothing of them."""
    cfg = app.cfg
    head = f"git ({name})" if label else "git"
    tag: dict[str, Any] = {"source": name, "scope": source.scope}
    if do_fetch:
        tag["fetch"] = _git_fetch(cfg, source, head)
    today = calendar.today(cfg)
    try:

        def work(tx: Tx) -> GitResults:
            db.lock_sync(tx, "git")
            # read under the lock: a branch read before another session's fetch lacks the notes
            # that session just made tasks of, and would archive them for good
            fetched = sync_git.fetch(cfg, source)
            ref, path = fetched.ref, fetched.path

            def holds(commit: str) -> bool:
                return path is not None and sync_git.is_ancestor(path, commit)

            decisions = terms = None
            if fetched.files is not None:
                decisions = sync_git.upsert(
                    tx, fetched.files, cfg, source, ref=ref, at=at, session=app.session
                )
            if source.glossary:
                terms = sync_git.upsert_terms(
                    tx, fetched.glossary, cfg, source, ref=ref, at=at, session=app.session
                )
            notes = updates.upsert(
                tx,
                fetched.notes,
                scope=source.scope,
                where=ref,
                today=today,
                at=at,
                session=app.session,
                holds=holds,
            )
            if dry_run:
                raise _GitDryRun((ref, decisions, terms, notes))
            sync_git.write_meta(
                tx,
                name,
                at,
                ok=True,
                error=None,
                decisions=decisions.count if decisions is not None else None,
            )
            return ref, decisions, terms, notes

        try:
            ref, decisions, terms, notes = app.write(work)
        except _GitDryRun as planned:
            ref, decisions, terms, notes = planned.results
    except (
        sync_git.SyncError,
        click.ClickException,
        *DB_ERRORS,
        OSError,
        ValueError,
    ) as exc:
        message = exc.message if isinstance(exc, click.ClickException) else str(exc)
        if not dry_run:
            with contextlib.suppress(click.ClickException, *DB_ERRORS, OSError, ValueError):
                app.write(lambda tx: sync_git.write_meta(tx, name, at, ok=False, error=message))
        click.echo(f"kb sync {head}: {message}", err=True)
        return None, {**tag, "error": message}
    new = {
        c.id: c.key
        for result in (decisions, terms, notes)
        if result is not None
        for c in result.changes
        if c.kind == "new"
    }
    lines: list[str] = ["dry run: nothing written"] if dry_run else []
    data: dict[str, Any] = {**tag, "ref": ref}
    if decisions is not None:
        shown, part = _git_result(decisions, head, new, dry_run=dry_run)
        lines += shown
        data.update(part)
    if terms is not None:
        shown, data["terms"] = _git_result(terms, head, new, dry_run=dry_run)
        if not (terms.missing and not terms.changes and decisions is not None):
            lines += shown
    shown, data["updates"] = _git_result(notes, head, new, dry_run=dry_run)
    if notes.said:
        lines += shown
    if dry_run:
        data["dry_run"] = True
    return lines, data


def _git_result(
    result: adr.Result | updates.Result, head: str, new: dict[int, str], *, dry_run: bool
) -> tuple[list[str], dict[str, Any]]:
    """The lines and JSON of one result of a git sync: its count line, and in a dry run a line
    per change, a new record's id (rolled back) named by its key."""
    if not dry_run:
        return [result.line(head)], result.to_json()
    order = {"new": 0, "updated": 1, "closed": 2, "archived": 3}

    def named(text: str) -> str:
        return sync_odoo.RECORD_REF.sub(
            lambda m: f"[new {new[int(m[1])]}]" if int(m[1]) in new else m[0], text
        )

    shown = [
        Change(None if c.id in new else c.id, c.key, c.title, c.kind, list(map(named, c.what)))
        for c in sorted(result.changes, key=lambda c: order[c.kind])
    ]
    data = {
        **result.to_json(),
        "created": [c.key for c in shown if c.kind == "new"],
        "changes": [c.to_json() for c in shown],
    }
    return [result.line(head), *(c.line() for c in shown)], data


@sync.command(
    "team",
    help="Direct tasks (docs/adr/0017): copy the tasks teammates sent you into your kb, loud, "
    "refresh and withdraw them as their senders edit and close theirs, and close the tasks you "
    "sent once their copy is done (or make them loud once it is declined); reads every other "
    "kb of the team, writes only yours; exit 0 on any failure.",
)
@json_option
@pass_app
def sync_team_cmd(app: App) -> None:
    """Exit 0 always, as the session hooks run it in every project: a failure is one stderr
    line, or ``{"error"}`` under --json. Local mode has no team: silent. The count line is
    printed when there is something to say, with a line per change."""
    cfg = app.cfg
    if cfg.server.local:
        if app.as_json:
            click.echo(json.dumps({"error": "local mode has no team server"}))
        return
    me = cfg.server.user
    today = calendar.today(cfg)
    at = calendar.now(cfg)
    try:
        with app.connect() as conn, db.transaction(conn, read_only=True) as tx:
            handles = [db.handle_of(d) for d in db.team_databases(tx)]
            sent = team.open_sent_by_peer(tx)
        peers = team.read_team(app.connect, handles, me, sent)
        result = app.write(
            lambda tx: team.upsert(
                tx,
                peers,
                known_scopes=[*cfg.scopes, "global"],
                today=today,
                at=at,
                session=app.session,
            )
        )
    except (click.ClickException, *DB_ERRORS, OSError, ValueError) as exc:
        message = exc.message if isinstance(exc, click.ClickException) else db.first_line(exc)
        if app.as_json:
            click.echo(json.dumps({"error": message}))
        else:
            click.echo(f"kb sync team: {message}", err=True)
        return
    said = result.open or result.sent_open or result.changes or result.unreadable
    app.emit(result.to_json(), "\n".join(result.lines("team")) if said else "")


# --- index ------------------------------------------------------------------------------


INDEX_KINDS = "feedback,note,howto,reference,decision"
INDEX_SUMMARY_MAX = 160


def parse_kinds(text: str) -> list[str]:
    """``--kinds a,b,c`` -> distinct valid kinds, in order."""
    kinds = list(dict.fromkeys(k.strip() for k in text.split(",") if k.strip()))
    if not kinds:
        raise click.BadParameter("at least one kind", param_hint="--kinds")
    for kind in kinds:
        if kind not in records.KINDS:
            raise click.BadParameter(
                f"unknown kind {kind!r}; one of {', '.join(records.KINDS)}", param_hint="--kinds"
            )
    return kinds


def index_line(rec: records.Record) -> str:
    """``- [id] slug — summary`` (cut at 160 characters with ``…``), the title without one; a
    critical record reads ``- [id] CRITICAL slug — summary``. Every line starts ``- [``, which
    is how a session hook finds the Pinned rules."""
    text = rec.summary or rec.title
    if len(text) > INDEX_SUMMARY_MAX:
        text = text[:INDEX_SUMMARY_MAX].rstrip() + "…"
    marker = "CRITICAL " if rec.pin_level == "critical" else ""
    return f"- [{rec.id}] {marker}{rec.slug or '-'} — {text}"


def index_entry(rec: records.Record) -> dict[str, Any]:
    return {
        "id": rec.id,
        "kind": rec.kind,
        "scope": rec.scope,
        "slug": rec.slug,
        "title": rec.title,
        "summary": rec.summary,
        "pin_level": rec.pin_level,
    }


@main.command(
    help="The memory index a session hook prints: pinned records (critical first), then recent "
    "ones."
)
@click.option("--scope", "scope_flag")
@click.option(
    "--budget", type=click.IntRange(min=1), help="Max lines; default [index].budget_lines."
)
@click.option("--kinds", default=INDEX_KINDS, show_default=True, help="Comma-separated kinds.")
@json_option
@pass_app
def index(app: App, scope_flag: str | None, budget: int | None, kinds: str) -> None:
    """Header, ``## Pinned``, ``## Recent``, at most *budget* lines in total; exit 0 always.
    ``--json`` carries the records those lines print."""
    kind_list = parse_kinds(kinds)

    def failed(message: str, header: str | None = None) -> None:
        if app.as_json:
            click.echo(json.dumps({"error": message, "pinned": [], "recent": []}))
            return
        if header:
            click.echo(header)
        click.echo(f"kb index: {message}", err=True)

    try:
        cfg = app.cfg
        budget = budget or cfg.index.budget_lines
        scopes, label = view_scopes(cfg, scope_flag)
        today = calendar.today(cfg)
    except click.ClickException as exc:
        failed(exc.message)
        return
    header = (
        f"# kb index {today} ({label}) — generated, do not edit; write with kb add/append, "
        "read with kb show <id|slug>, search with kb search (the query plus 2-3 rephrasings)"
    )

    def work(tx: Tx) -> tuple[int, list[records.Record], list[records.Record]]:
        return (
            records.count_records(tx),
            records.pinned(tx, scopes, kind_list),
            records.recent(tx, scopes, kind_list, budget),
        )

    try:
        total, pins, recents = app.read(work)
    except (click.ClickException, *DB_ERRORS, OSError, ValueError) as exc:
        failed(exc.message if isinstance(exc, click.ClickException) else str(exc), header)
        return
    # (line, section, record) so the budget cuts the JSON exactly where it cuts the text
    rows: list[tuple[str, str, records.Record | None]] = [(header, "", None)]
    if total and pins:
        rows += [("", "", None), ("## Pinned", "", None)]
        rows += [(index_line(r), "pinned", r) for r in pins]
    if total and recents and len(rows) + 3 <= budget:
        rows += [("", "", None), ("## Recent", "", None)]
        rows += [(index_line(r), "recent", r) for r in recents]
    rows = rows[:budget]
    app.emit(
        {
            "date": today.isoformat(),
            "scope": label,
            **{
                section: [index_entry(r) for _, sec, r in rows if r is not None and sec == section]
                for section in ("pinned", "recent")
            },
        },
        "\n".join(line for line, _, _ in rows),
    )


# --- tags / context / consolidate ------------------------------------------------------


OTHER_TAGS_SHOWN = 20


def vocabulary_scope(cfg: Config, flag: str | None) -> str:
    """The scope whose vocabulary a command reads: --scope, else the cwd's; an error outside."""
    scope = resolve_scope(cfg, flag)
    if scope is None:
        raise click.UsageError("outside every configured scope, pass --scope")
    return scope


def tag_line(name: str, count: int, description: str, builtin: bool) -> str:
    return f"  {name:<22} {count:>4}  {description}{'  (built-in)' if builtin else ''}"


@main.group(
    "tags",
    invoke_without_command=True,
    help="The tags a scope may use, with use counts and the .kb/tags.toml in use.",
)
@click.option("--scope", "scope_flag", help="Default: the cwd scope.")
@json_option
@click.pass_context
def tags_group(ctx: click.Context, scope_flag: str | None) -> None:
    """Areas (the project file's, then the built-in ones), types, and tags outside both."""
    if ctx.invoked_subcommand is not None:
        return
    app = ctx.find_object(App)
    cfg = app.cfg
    scope = vocabulary_scope(cfg, scope_flag)
    scopes, _ = view_scopes(cfg, scope)
    with cli_errors():
        vocab = tags.load(cfg, scope)
        counts = app.read(lambda tx: records.tag_counts(tx, scopes))
    areas = [
        {"name": n, "description": d, "origin": vocab.origin(n), "count": counts.get(n, 0)}
        for n, d in vocab.areas.items()
    ]
    types = [
        {"name": n, "description": d, "count": counts.get(n, 0)} for n, d in tags.TYPE_TAGS.items()
    ]
    other = sorted(
        ({"name": n, "count": c} for n, c in counts.items() if n not in vocab.valid),
        key=lambda t: (-t["count"], t["name"]),
    )
    if vocab.file is not None:
        source = str(vocab.file)
    elif vocab.path is not None:
        source = f"no {vocab.path}, built-in areas only (kb tags init writes one)"
    else:
        source = "built-in areas"
    lines = [f"kb tags {scope}: {source}", "areas:"]
    lines += [
        tag_line(a["name"], a["count"], a["description"], a["origin"] == "built-in") for a in areas
    ]
    lines += ["types:", *(tag_line(t["name"], t["count"], t["description"], False) for t in types)]
    if other:
        shown = ", ".join(f"{t['name']} {t['count']}" for t in other[:OTHER_TAGS_SHOWN])
        if len(other) > OTHER_TAGS_SHOWN:
            shown += f", … and {len(other) - OTHER_TAGS_SHOWN} more"
        lines.append(f"not in the vocabulary (records keep them, add/edit refuse them): {shown}")
    app.emit(
        {
            "scope": scope,
            "file": str(vocab.file) if vocab.file else None,
            "areas": areas,
            "types": types,
            "other": other,
        },
        "\n".join(lines),
    )


@tags_group.command(
    "init", help="Write a seed .kb/tags.toml at the scope's repo root; never overwrites."
)
@click.option("--scope", "scope_flag", help="A [scopes] project; default: the cwd scope.")
@json_option
@pass_app
def tags_init(app: App, scope_flag: str | None) -> None:
    cfg = app.cfg
    scope = vocabulary_scope(cfg, scope_flag)
    path = tags.tags_file(cfg, scope)
    if path is None:
        raise click.UsageError(
            f"scope {scope} has no repo root; .kb/tags.toml belongs to a [scopes] project"
        )
    if path.exists():
        app.emit({"file": str(path), "written": False}, f"{path} exists, not overwritten")
        return
    with cli_errors():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(tags.SEED)
    app.emit({"file": str(path), "written": True}, f"wrote {path}")


def shared_tags(rec: records.Record, wanted: list[str]) -> list[str]:
    return [t for t in rec.tags if t in wanted]


@main.command(
    help="What to read before working on a record: its area and type tags, the knowledge "
    "records (decision records and glossary terms included) sharing an area or a type, and the "
    "other open tasks in its areas. Exit 4 on a record with no area tag."
)
@click.argument("ref")
@scope_option
@user_option
@json_option
@pass_app
def context(app: App, ref: str, scope_flag: str | None) -> None:
    """``[id] kind title — summary`` per knowledge record, most shared areas first, then most
    shared types; bodies are read on demand with kb show. A type pulls knowledge only: a rule
    about a kind of work (a migration, a data fix) reaches a task in any module doing it."""
    cfg = app.cfg
    ref = app.ref(ref)
    scopes = ref_view(app, scope_flag)

    def work(
        tx: Tx,
    ) -> tuple[records.Record, list[str], list[str], list[records.Record], list[records.Record]]:
        rec = records.resolve(tx, ref, scopes)
        vocab = tags.load(cfg, rec.scope)
        areas = vocab.area_tags(rec.tags)
        if not areas:
            raise tags.TagError(
                f"[{rec.id}] has no area tag; tag it first: kb edit {rec.id} --tag AREA; "
                f"{vocab.listing()}"
            )
        types = vocab.type_tags(rec.tags)
        knowledge = records.tagged(tx, scopes, records.KNOWLEDGE_KINDS, areas + types)
        tasks = records.tagged(tx, scopes, ("task",), areas, open_only=True)
        return rec, areas, types, knowledge, [t for t in tasks if t.id != rec.id]

    with cli_errors():
        rec, areas, types, knowledge, tasks = app.read(work)
    knowledge = sorted(
        (k for k in knowledge if k.id != rec.id),
        key=lambda k: (
            -len(shared_tags(k, areas)),
            -len(shared_tags(k, types)),
            records.pin_rank(k),
            -(k.updated_at.timestamp() if k.updated_at else 0),
            k.id,
        ),
    )
    tasks.sort(key=lambda t: (-len(shared_tags(t, areas)), t.id))

    def knowledge_line(k: records.Record) -> str:
        text = f"  [{rid(k.id)}] {k.kind} {records.display_title(k)}"
        return text + (f" — {k.summary}" if k.summary else "")

    lines = [record_line(rec), f"areas: {', '.join(areas)}"]
    lines += [f"types: {', '.join(types)}"] if types else []
    lines += [f"knowledge ({len(knowledge)}):"]
    lines += [knowledge_line(k) for k in knowledge]
    lines += [f"open tasks ({len(tasks)}):", *(f"  [{rid(t.id)}] {t.title}" for t in tasks)]
    app.emit(
        {
            "id": rec.id,
            "kind": rec.kind,
            "scope": rec.scope,
            "title": rec.title,
            "areas": areas,
            "types": types,
            "knowledge": [
                {
                    "id": k.id,
                    "kind": k.kind,
                    "scope": k.scope,
                    "slug": k.slug,
                    "title": k.title,
                    "summary": k.summary,
                    "state": k.state,
                    "areas": shared_tags(k, areas),
                    "types": shared_tags(k, types),
                }
                for k in knowledge
            ],
            "tasks": [
                {"id": t.id, "scope": t.scope, "title": t.title, "areas": shared_tags(t, areas)}
                for t in tasks
            ],
        },
        "\n".join(lines),
    )
    # a scope that keeps no decision records says nothing here; kb adr check and an ADR search
    # name that case
    if app.other is None:
        warn_decision_records(app, rec.scope, "kb context", configured_only=True)


# --- decision records -------------------------------------------------------------------


def warn_decision_records(
    app: App, scope: str | None, command: str, *, configured_only: bool = False
) -> None:
    """After a read of decision records: what kb adr check finds wrong with the scope's copy,
    one ``<command>: <problem>`` line each on stderr, so an empty or old answer is never taken
    for "no record says so". ``configured_only``: silent for a scope without a source of them.
    Never fails the read it follows."""
    if scope is None:
        return
    cfg = app.cfg
    now = calendar.now(cfg)
    try:
        found = app.read(lambda tx: adr_check.check(tx, cfg, scope, now))
    except (*DB_ERRORS, OSError, ValueError):
        return
    if configured_only and not found.configured:
        return
    for line in found.lines:
        click.echo(f"{command}: {line}", err=True)


@main.group("adr", help="The decision records kb holds.")
def adr_group() -> None:
    """Group for the adr subcommands."""
    pass


@adr_group.command(
    "check",
    help="Whether the decision records of a scope can be read: a source of them is set, its "
    "last sync succeeded within [adr] stale_hours, and kb holds its records. One line per "
    "problem; exit 1 when they are unavailable, 0 when the last sync failed but the copy is "
    "younger than the limit.",
)
@click.option("--scope", "scope_flag", help="The scope to check; default: the cwd's.")
@click.option("--quiet", is_flag=True, help="Print nothing when nothing is wrong.")
@json_option
@pass_app
def adr_check_cmd(app: App, scope_flag: str | None, quiet: bool) -> None:
    """``decision records unavailable: …`` and ``decision records may be out of date: …`` lines,
    the ones that stop a reader first; ``decision records available: <n> of <scope>`` when
    there is none, unless ``--quiet``."""
    cfg = app.cfg
    scope = resolve_scope(cfg, scope_flag)
    if scope is None:
        raise click.UsageError("outside every scope: name one with --scope")
    now = calendar.now(cfg)
    with cli_errors():
        found = app.read(lambda tx: adr_check.check(tx, cfg, scope, now))
    lines = found.lines
    if not lines and not quiet:
        lines = [f"decision records available: {found.count} of {scope}"]
    app.emit(found.to_json(), "\n".join(lines))
    if not found.available:
        sys.exit(1)


@main.command(
    "consolidate",
    help="Propose merges, condensing and archiving of notes, references, feedback and howtos "
    "(a decision only for archive once superseded); writes nothing.",
)
@scope_option
@json_option
@pass_app
def consolidate_cmd(app: App, scope_flag: str | None) -> None:
    """Grouped by action, each with its reason and the commands that would apply it."""
    cfg = app.cfg
    scopes, label = view_scopes(cfg, scope_flag)
    today = calendar.today(cfg)
    with cli_errors():
        proposals = app.read(lambda tx: consolidate.propose(tx, cfg, scopes, today))
    counts = {
        a: sum(1 for p in proposals if p.action == a) for a in ("merge", "condense", "archive")
    }
    lines = [
        f"kb consolidate ({label}): "
        + ", ".join(f"{n} {a}" for a, n in counts.items())
        + " — proposals only, nothing written"
    ]
    for action in counts:
        group = [p for p in proposals if p.action == action]
        if not group:
            continue
        lines.append(f"{action}:")
        for prop in group:
            lines.append("  " + "  +  ".join(f"[{r.id}] {r.kind} {r.title}" for r in prop.records))
            lines.append(f"    {prop.reason}")
            lines += [f"    {c}" for c in prop.commands]
    app.emit({"scope": label, "proposals": [p.to_json() for p in proposals]}, "\n".join(lines))


# --- admin ------------------------------------------------------------------------------


@main.group(
    "admin",
    help="The team server's developers, as kb_admin (the server's admin runs these): a role and "
    "a database per developer. Connects to [server] host as kb_admin with the password in "
    "~/.config/kb/admin-auth (or --password-file).",
)
@click.option(
    "--password-file",
    type=click.Path(dir_okay=False, path_type=Path),
    help="kb_admin's password, one line; default ~/.config/kb/admin-auth.",
)
@click.option(
    "--host",
    help="The server, when the config has none yet (the admin's first add-user is their own).",
)
@click.pass_context
def admin_group(ctx: click.Context, password_file: Path | None, host: str | None) -> None:
    """Group for the admin subcommands."""
    ctx.meta["admin_password_file"] = password_file
    ctx.meta["admin_host"] = host


def admin_server(app: App) -> Server:
    """[server] of the config, with the group's --host when given."""
    host = click.get_current_context().meta.get("admin_host")
    server = app.cfg.server
    return dataclasses.replace(server, host=host) if host else server


def admin_connection(app: App) -> psycopg.Connection[Any]:
    """kb_admin's connection to the server's maintenance database, autocommit."""
    ctx = click.get_current_context()
    if app.cfg.server.local and not ctx.meta.get("admin_host"):
        raise click.ClickException(
            "local mode has no team server to administer (kb admin --host HOST names one)"
        )
    path = ctx.meta.get("admin_password_file") or app.home / ".config" / "kb" / "admin-auth"
    password = db.read_password(path)
    if password is None:
        raise click.ClickException(f"no {path}: kb_admin's password, one line, 0600")
    server = admin_server(app)
    if not server.host:
        raise click.ClickException("no kb server configured: kb admin --host HOST, or kb-setup")
    params = db.conninfo(server, user=db.ADMIN_ROLE, dbname="postgres", password=password)
    try:
        return psycopg.connect(**params, autocommit=True, row_factory=psycopg.rows.dict_row)
    except psycopg.OperationalError as exc:
        raise click.ClickException(
            f"kb server {db.describe(server)}: {db.first_line(exc)}"
        ) from exc


@admin_group.command(
    "add-user",
    help="A login role kb_HANDLE in kb_team and the database kb_HANDLE it owns, schema and the "
    "team's read access in place. Prints the password once: hand it over in person.",
)
@click.argument("handle")
@click.option(
    "--cert-out",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Also write the copy of the server's certificate to FILE, to hand over.",
)
@json_option
@pass_app
def admin_add_user(app: App, handle: str, cert_out: Path | None) -> None:
    server = admin_server(app)

    def connect_as(user: str, dbname: str, password: str) -> psycopg.Connection[Any]:
        return psycopg.connect(
            **db.conninfo(server, user=user, dbname=dbname, password=password), autocommit=True
        )

    host = server.host
    # the admin's own copy, which the TLS of this very connection is checked against
    cert = server.sslrootcert if not str(host).startswith("/") else None
    pem = cert.read_text() if cert is not None and cert.exists() else None
    if cert_out is not None and pem is None:
        # said before the developer exists, not after
        raise click.UsageError(
            "--cert-out: no copy of the server's certificate here to hand over "
            f"({cert or 'a unix socket has none'})"
        )
    with cli_errors():
        db.check_handle(handle)
        with admin_connection(app) as conn:
            made = admin.add_user(conn, handle, connect_as=connect_as)
    if pem is not None and cert_out is not None:
        with cli_errors():
            cert_out.write_text(pem)
    lines = [
        f"role:      {made.role} (in {db.TEAM_ROLE}: reads every other kb, writes only its own)",
        f"database:  {made.database}",
        f"password:  {made.password}",
        *(
            [
                f"cert:      {cert_out or cert} (sha256 {db.fingerprint(pem)})",
            ]
            if pem
            else []
        ),
        "",
        "Hand the password over in person, with the copy of the server's certificate; the "
        "password is stored nowhere. On their machine:",
        f"  kb-setup --host {host} --user {handle} --sslrootcert server.crt",
        "  (it asks for the password; the copy's sha256 it prints is the one above)",
        *(f"note: {n}" for n in made.notes),
        *(["", pem.rstrip()] if pem and cert_out is None else []),
    ]
    app.emit(
        {
            "handle": made.handle,
            "role": made.role,
            "database": made.database,
            "password": made.password,
            "certificate": pem,
            "certificate_sha256": db.fingerprint(pem) if pem else None,
            "notes": made.notes,
        },
        "\n".join(lines),
    )


@admin_group.command(
    "remove-user",
    help="kb_HANDLE can no longer log in and its open sessions end; its database stays, read by "
    "the team, written by nobody.",
)
@click.argument("handle")
@json_option
@pass_app
def admin_remove_user(app: App, handle: str) -> None:
    with cli_errors():
        db.check_handle(handle)
        if handle == app.cfg.server.user:
            raise click.ClickException("that is you: remove yourself from another admin's machine")
        with admin_connection(app) as conn:
            done = admin.remove_user(conn, handle)
    app.emit({"handle": handle, "done": done}, "\n".join(done))


@admin_group.command(
    "passwd",
    help="A new generated password for HANDLE; their open sessions end. Prints it once, to hand "
    "over in person, or with --out writes it to FILE (0600) and prints nothing of it.",
)
@click.argument("handle")
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the password to FILE (0600) instead of printing it: keeps it out of a transcript.",
)
@json_option
@pass_app
def admin_passwd(app: App, handle: str, out: Path | None) -> None:
    with cli_errors():
        db.check_handle(handle)
    if handle == app.cfg.server.user and not app.cfg.server.local:
        raise click.ClickException(
            "that is you: kb passwd changes your own password and writes your password file"
        )
    out_fd = open_new_private(out) if out is not None else None
    try:
        with cli_errors(), admin_connection(app) as conn:
            password, done = admin.set_password(conn, handle)
    except BaseException:
        if out is not None and out_fd is not None:
            os.close(out_fd)
            out.unlink(missing_ok=True)
        raise
    if out is not None and out_fd is not None:
        with os.fdopen(out_fd, "w") as fh:
            fh.write(password + "\n")
        shown = [f"password: written to {out} (0600)"]
    else:
        shown = [
            f"password: {password}",
            "",
            "Hand it over in person; it is stored nowhere. On their machine it replaces the one "
            "line of their password file ([server] password_file, ~/.config/kb/pg-auth), 0600.",
        ]
    app.emit(
        {
            "handle": handle,
            "role": db.role_name(handle),
            "password": None if out is not None else password,
            "file": str(out) if out is not None else None,
            "done": done,
        },
        "\n".join([*done, *shown]),
    )


def open_new_private(path: Path) -> int:
    """A new file at *path*, 0600, opened for writing before anything changes on the server: an
    existing file or a link there is refused, so the password lands nowhere else."""
    if not path.parent.is_dir():
        raise click.UsageError(f"--out: no directory {path.parent}")
    try:
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError as exc:
        raise click.UsageError(f"--out: {path} exists; name a new file") from exc
    except OSError as exc:
        raise click.UsageError(f"--out: {path}: {exc.strerror}") from exc


@admin_group.command("users", help="Every developer: role, whether it can log in, its database.")
@json_option
@pass_app
def admin_users(app: App) -> None:
    with cli_errors(), admin_connection(app) as conn:
        found = admin.users(conn)
    lines = [
        f"{u['role']:<24} {'login' if u['login'] else 'removed':<8} "
        f"{'database' if u['database'] else 'no database'}"
        for u in found
    ]
    app.emit({"users": found}, "\n".join(lines))
