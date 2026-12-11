"""kb command line: service and store (phase 0); records, tasks, standup, sync, migration."""

import contextlib
import datetime as dt
import errno
import functools
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, TypeVar

import click
from neo4j import Driver, ManagedTransaction
from neo4j.exceptions import DriverError, Neo4jError
from neo4j.graph import Node, Relationship
from neo4j.graph import Path as GraphPath
from neo4j.time import Date, DateTime, Duration, Time

from kb import (
    adr,
    adr_check,
    calendar,
    consolidate,
    db,
    glossary,
    migrate,
    migrate_journal,
    migrate_nodes,
    records,
    scopes,
    service,
    similar,
    sync_git,
    sync_odoo,
    tags,
    urgency,
)
from kb.changes import Change
from kb.config import (
    Config,
    ConfigError,
    GitSource,
    OdooSource,
    config_path,
    dump_toml,
    load,
    render_default,
    to_plain,
)
from kb.paths import Paths, neo4j_package, neo4j_version
from kb.runner import Runner, SubprocessRunner, format_process_error

T = TypeVar("T")

# beyond click's 1 (error) and 2 (usage): the two refusals an agent is expected to act on
EXIT_TAGS = 4
EXIT_SIMILAR = 5
# kb scope: a path in no scope (which), a NAME or PATH already taken (add)
EXIT_NO_SCOPE = 3
EXIT_SCOPE_CONFLICT = 6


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


@dataclass
class App:
    """Per-invocation state shared by the commands: --json, config, runner, readiness waiter."""

    as_json: bool = False
    runner: Runner = field(default_factory=SubprocessRunner)
    home: Path = field(default_factory=Path.home)
    waiter: Callable[[], None] | None = None
    _cfg: Config | None = None

    @property
    def cfg(self) -> Config:
        """Config loaded once from the file; a ConfigError becomes a click error."""
        if self._cfg is None:
            try:
                self._cfg = load(home=self.home)
            except ConfigError as exc:
                raise click.ClickException(str(exc)) from exc
        return self._cfg

    @property
    def paths(self) -> Paths:
        """Filesystem layout for the loaded config."""
        return Paths.from_config(self.cfg, self.home)

    def driver(self) -> Driver:
        """A new driver for the configured bolt port; fails fast when nothing listens on it."""
        port = self.cfg.neo4j.bolt_port
        if not db.bolt_open(db.BOLT_HOST, port):
            raise click.ClickException(
                f"neo4j-kb is not reachable on {db.bolt_uri(port)}: kb status / kb service start"
            )
        return db.connect(self.cfg, auth_file=self.paths.auth_file)

    def package(self) -> Path:
        """The neo4j store path from KB_NEO4J_PACKAGE; a click error when it is unset."""
        try:
            return neo4j_package()
        except RuntimeError as exc:
            raise click.ClickException(str(exc)) from exc

    def wait(self) -> None:
        """Block until the database answers after a start; tests inject a fake."""
        if self.waiter is not None:
            self.waiter()
        else:
            service.wait_until_ready(self.cfg, self.paths.auth_file)

    def emit(self, data: dict[str, Any], text: str) -> None:
        """Print *data* as indented JSON under --json, else *text* (nothing when it is empty)."""
        if self.as_json:
            click.echo(json.dumps(data, ensure_ascii=False, indent=2))
        elif text:
            click.echo(text)

    @property
    def session(self) -> str | None:
        """``KB_SESSION`` from the environment: the session id events are tagged with."""
        return os.environ.get("KB_SESSION") or None

    def current_session(
        self, tx: ManagedTransaction, scopes: list[str] | None, at: dt.datetime
    ) -> records.Record | None:
        """The Session record this write belongs to (``KB_SESSION``, else the latest open one
        in the view); None when there is none."""
        return records.current_session(tx, scopes, at=at, env_id=self.session)

    def stamp_of(self, current: records.Record | None) -> str | None:
        """What ``Event.session`` gets: the resolved session's id, else the raw ``KB_SESSION``."""
        return current.session_id if current is not None else self.session

    def write(self, fn: Callable[[ManagedTransaction], T]) -> T:
        """Run *fn* in one managed write transaction on a fresh driver."""
        with self.driver() as driver, driver.session(database=db.DATABASE) as session:
            return session.execute_write(fn)

    def read(self, fn: Callable[[ManagedTransaction], T]) -> T:
        """Run *fn* in one managed read transaction on a fresh driver."""
        with self.driver() as driver, driver.session(database=db.DATABASE) as session:
            return session.execute_read(fn)


pass_app = click.make_pass_decorator(App)


class TagRefusal(click.ClickException):
    """A tag outside the vocabulary, or no area tag where one is needed: exit 4."""

    exit_code = EXIT_TAGS


@contextmanager
def cli_errors() -> Iterator[None]:
    """Turn subprocess, driver and file errors into one-line click errors."""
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
    # TimeoutError and PermissionError (chmod on a FUSE mount) are OSErrors too
    except (Neo4jError, DriverError, ValueError, OSError, service.RestoreError) as exc:
        raise click.ClickException(str(exc)) from exc


@click.group(help="kb: personal knowledge graph and todo on Neo4j.")
@click.version_option(version_text(), prog_name="kb")
@click.option("--json", "as_json", is_flag=True, help="Structured output as JSON where available.")
@click.pass_context
def main(ctx: click.Context, as_json: bool) -> None:
    """Root group: creates the App unless a test injected one, records --json."""
    # the driver asks the server for no notifications; this catches any that slip through
    logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)
    if ctx.obj is None:
        ctx.obj = App()
    ctx.obj.as_json = as_json


# --- status -----------------------------------------------------------------------------


@main.command(
    help="Service, bolt, schema, counter, versions; exit 1 when the service is down, the "
    "schema is incomplete or stale, or the unit runs an older neo4j than the installed package."
)
@pass_app
def status(app: App) -> None:
    """Print unit, bolt, schema, counter, versions; exit 1 when unhealthy, incomplete or stale."""
    cfg = app.cfg
    with cli_errors():
        state = service.unit_state(app.runner)
    reachable = db.bolt_open(db.BOLT_HOST, cfg.neo4j.bolt_port)
    pkg = _neo4j_package_or_none()
    unit_pkg = service.unit_exec_package(app.paths.unit_file)
    # after `nix profile upgrade` the unit still runs the old store path until kb-setup
    upgrade_pending = pkg is not None and unit_pkg is not None and pkg != unit_pkg
    info: dict[str, Any] = {
        "unit": state,
        "bolt": db.bolt_uri(cfg.neo4j.bolt_port),
        "bolt_reachable": reachable,
        "schema_ok": None,
        "schema_stale": [],
        "constraints": [],
        "counter": None,
        "neo4j": neo4j_version(pkg) if pkg else "unknown",
        "package": str(pkg) if pkg else None,
        "unit_package": str(unit_pkg) if unit_pkg else None,
        "upgrade_pending": upgrade_pending,
        "kb": kb_version(),
        "kb_rev": build_rev(),
    }
    if reachable:
        _probe_schema(app, info)
    lines = [
        f"unit:         {info['unit']}",
        f"bolt:         {info['bolt']} {'reachable' if reachable else 'unreachable'}",
        f"schema:       {_schema_line(info)}",
        f"counter:      {info['counter']}",
        f"neo4j:        {info['neo4j']}",
        f"kb:           {version_text()}",
    ]
    if upgrade_pending:
        lines.append(
            f"upgrade:      unit runs {neo4j_version(unit_pkg)}, package is "
            f"{neo4j_version(pkg)}: run kb-setup"
        )
    app.emit(info, "\n".join(lines))
    # an incomplete or stale schema is as actionable as a pending upgrade: a release that adds
    # a constraint or changes the full-text index leaves the database behind until kb-setup
    # runs, and nothing else says so
    unhealthy = state != "active" or not reachable or upgrade_pending
    if unhealthy or info["schema_ok"] is False or info["schema_stale"]:
        sys.exit(1)


def _probe_schema(app: App, info: dict[str, Any]) -> None:
    try:
        with app.driver() as driver:
            info["constraints"] = sorted(db.constraint_names(driver))
            info["schema_ok"] = db.schema_present(driver)
            info["schema_stale"] = db.stale_indexes(driver)
            info["counter"] = db.counter_value(driver)
    except (Neo4jError, DriverError, ValueError) as exc:
        info["error"] = str(exc)


def _schema_line(info: dict[str, Any]) -> str:
    if "error" in info:
        return f"error: {info['error']}"
    if info["schema_ok"] is None:
        return "unknown"
    if not info["schema_ok"]:
        return "incomplete, run kb-setup"
    if info["schema_stale"]:
        return f"stale ({', '.join(info['schema_stale'])}), run kb-setup"
    return "ok"


def _neo4j_package_or_none() -> Path | None:
    try:
        return neo4j_package()
    except RuntimeError:
        return None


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
    path = app.paths.config_file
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
    help="Project scopes in [scopes]: register, list, find a path's, give one a decision-record "
    "key prefix or a glossary.",
)
def scope_group() -> None:
    """Group for the scope subcommands."""
    pass


@scope_group.command("add", help="Register PATH as scope NAME in [scopes]; safe to re-run.")
@click.argument("name")
@click.argument("path", default=".")
@click.option("--force", is_flag=True, help="Point an existing NAME at PATH instead.")
@pass_app
def scope_add(app: App, name: str, path: str, force: bool) -> None:
    """Insert or rewrite one line of [scopes]; every other line of the file stays as it is.

    Exit 0 when added or already there, 6 when NAME points elsewhere (without --force) or
    PATH already belongs to another scope.
    """
    file = config_path(app.home)
    target = scopes.normalise(path, app.home, Path.cwd())
    before = file.read_text() if file.exists() else None
    try:
        text, outcome = scopes.add(before, name, target, app.home, force=force)
    except scopes.ScopeConflictError as exc:
        raise ScopeTakenError(str(exc)) from exc
    except scopes.ScopeNameError as exc:
        raise click.UsageError(str(exc)) from exc
    if outcome.action != "exists":
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        # the loaded config predates the write; nothing else in this run reads it again
        app._cfg = None
        load(path=file, home=app.home)  # a bad write fails here, loudly, not in the next command
    words = {"added": "added", "updated": "now points at", "exists": "already"}
    app.emit(
        {"action": outcome.action, "name": outcome.name, "path": outcome.path, "file": str(file)},
        f"scope {outcome.name} {words[outcome.action]} {outcome.path}"
        if outcome.action != "added"
        else f"scope {outcome.name} added: {outcome.path} ({file})",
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


@scope_group.command("list", help="Every scope in [scopes]: name, path, whether it exists.")
@pass_app
def scope_list(app: App) -> None:
    """One line per scope; a missing directory is marked."""
    rows = [
        {"name": name, "path": scopes.display(path, app.home), "exists": path.exists()}
        for name, path in app.cfg.scopes.items()
    ]
    width = max((len(r["name"]) for r in rows), default=0)
    text = "\n".join(
        f"{r['name']:<{width}}  {r['path']}{'' if r['exists'] else '  (missing)'}" for r in rows
    )
    app.emit({"scopes": rows}, text or "no scopes configured: kb scope add NAME PATH")


@scope_group.command("which", help="The scope PATH (default: the cwd) is in; exit 3 if none.")
@click.argument("path", default=".")
@pass_app
def scope_which(app: App, path: str) -> None:
    """Print the scope name; the longest matching path wins, as everywhere in kb."""
    target = scopes.normalise(path, app.home, Path.cwd())
    name = scopes.scope_of(app.cfg.scopes, target)
    if name is None:
        if app.as_json:
            click.echo(json.dumps({"scope": None, "path": scopes.display(target, app.home)}))
        else:
            click.echo(f"{scopes.display(target, app.home)} is in no scope", err=True)
        click.get_current_context().exit(EXIT_NO_SCOPE)
    app.emit({"scope": name, "path": scopes.display(target, app.home)}, name)


# --- service ----------------------------------------------------------------------------


@main.group("service", help="Control the neo4j-kb user service.")
def service_group() -> None:
    """Group for the neo4j-kb.service subcommands."""
    pass


def _service_action(name: str, help_text: str) -> Callable[[App], None]:
    @service_group.command(name, help=help_text)
    @pass_app
    def action(app: App) -> None:
        with cli_errors():
            service.systemctl(app.runner, name, service.UNIT_NAME)
            if name != "stop":
                app.wait()
            click.echo(service.unit_state(app.runner))

    return action


_service_action("start", "Start the service.")
_service_action("stop", "Stop the service.")
_service_action("restart", "Restart the service.")


@service_group.command("logs", help="Show the service journal.")
@click.option("-n", "lines", default=200, show_default=True, help="Lines to show.")
@click.option("-f", "--follow", is_flag=True, help="Keep following the journal.")
@pass_app
def service_logs(app: App, lines: int, follow: bool) -> None:
    """Show the unit journal; Ctrl-C ends --follow without an error."""
    try:
        with cli_errors():
            service.journalctl(app.runner, lines, follow)
    except KeyboardInterrupt:
        # Ctrl-C is how -f ends
        return


# --- query ------------------------------------------------------------------------------


@main.command(help="Run raw Cypher (read or write); one JSON object per record on stdout.")
@click.argument("cypher")
@click.option(
    "-p",
    "--param",
    "params",
    multiple=True,
    metavar="K=V",
    help="Query parameter; V is parsed as JSON when it is valid JSON, else a string. Repeatable.",
)
@pass_app
def query(app: App, cypher: str, params: tuple[str, ...]) -> None:
    """Run Cypher: one JSON object per record on stdout, update counters on stderr when any."""
    parameters = parse_params(params)
    try:
        with app.driver() as driver, driver.session(database=db.DATABASE) as session:
            result = session.run(cypher, parameters)
            for record in result:
                row = dict(zip(record.keys(), map(to_jsonable, record.values()), strict=True))
                click.echo(json.dumps(row, ensure_ascii=False))
            counters = result.consume().counters
    except (Neo4jError, DriverError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    if counters.contains_updates:
        click.echo(_counters_line(counters), err=True)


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


def _counters_line(counters: Any) -> str:
    names = (
        "nodes_created",
        "nodes_deleted",
        "relationships_created",
        "relationships_deleted",
        "properties_set",
        "labels_added",
        "labels_removed",
    )
    parts = [
        f"{n.replace('_', ' ')}: {getattr(counters, n)}" for n in names if getattr(counters, n)
    ]
    return ", ".join(parts)


_TEMPORAL = (Date, DateTime, Time, Duration)


def to_jsonable(value: Any) -> Any:
    """Driver values (graph, temporal, containers) to plain JSON; unknown types via str()."""
    for types, convert in _CONVERTERS:
        if isinstance(value, types):
            return convert(value)
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    return str(value)


def _node(node: Node) -> dict[str, Any]:
    return {
        "labels": sorted(node.labels),
        "element_id": node.element_id,
        "properties": {k: to_jsonable(v) for k, v in node.items()},
    }


def _relationship(rel: Relationship) -> dict[str, Any]:
    return {
        "type": rel.type,
        "element_id": rel.element_id,
        "start": rel.start_node.element_id if rel.start_node else None,
        "end": rel.end_node.element_id if rel.end_node else None,
        "properties": {k: to_jsonable(v) for k, v in rel.items()},
    }


def _path(path: GraphPath) -> dict[str, Any]:
    return {
        "nodes": [_node(n) for n in path.nodes],
        "relationships": [_relationship(r) for r in path.relationships],
    }


_CONVERTERS: tuple[tuple[Any, Callable[[Any], Any]], ...] = (
    (Node, _node),
    (Relationship, _relationship),
    (GraphPath, _path),
    (_TEMPORAL, lambda v: v.iso_format()),
    (dict, lambda v: {k: to_jsonable(x) for k, x in v.items()}),
    ((list, tuple), lambda v: [to_jsonable(x) for x in v]),
)


# --- backup / restore -------------------------------------------------------------------


@main.command(
    help="Stop the service, dump the database into [backup].dir, start it; prints the file."
)
@pass_app
def backup(app: App) -> None:
    """Stop, dump, start and wait for readiness; print the dump path."""
    with cli_errors():
        target = service.backup(
            app.runner, app.package(), app.paths, dt.date.today(), wait=app.wait
        )
    app.emit({"file": str(target)}, str(target))


@main.command(
    help="Stop the service, dump the current database to [backup].dir/pre-restore-<date>.dump, "
    "load FILE over it, start it. A failed load puts the pre-restore dump back."
)
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@pass_app
def restore(app: App, file: Path) -> None:
    """Stop, safety dump, load FILE, start and wait for readiness; print what was restored."""
    with cli_errors():
        safety = service.restore(
            app.runner,
            app.package(),
            app.paths,
            file,
            today=dt.date.today(),
            wait=app.wait,
            report=lambda line: click.echo(line, err=True),
        )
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
    """The ``[scopes]`` name whose path contains the cwd (the longest wins), else None."""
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


def record_line(rec: records.Record, extra: str = "") -> str:
    slug = f"  ({rec.slug})" if rec.slug else ""
    return f"[{rec.id}] {records.display_title(rec)}{slug}{extra}"


def emit_record(app: App, rec: records.Record, extra: str = "", **more: Any) -> None:
    app.emit({**rec.to_json(), **more}, record_line(rec, extra))


def stamp(at: dt.datetime | None) -> str:
    return f"{at.astimezone(dt.UTC):%Y-%m-%d %H:%M}Z" if at else "-"


def touch_session(
    tx: ManagedTransaction,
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
@click.option("--source", type=click.Choice(records.SOURCES), default="manual", show_default=True)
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
) -> None:
    """Check the tags, refuse when similar open records exist (unless --distinct), then create
    the record, its created event and any --link edges in one transaction. A decision record
    (``--kind adr``) gets the next key of its scope's prefix: ``<prefix>-ADR-<n> <title>``."""
    cfg = app.cfg
    scope = write_scope(cfg, scope_flag)
    prefix = adr_prefix(app, kind, scope, draft=draft, source=source, external_id=external_id)
    scopes, _ = view_scopes(cfg, scope_flag)
    today = calendar.today(cfg)
    at = calendar.now(app.cfg)
    text = read_body(body, body_file) or ""
    with cli_errors():
        schedule = build_schedule(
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

        def work(tx: ManagedTransaction) -> records.Record:
            current = app.current_session(tx, scopes, at)
            found = similar.find(
                tx,
                similar.Corpus.load(tx),
                title=title,
                summary=clean_summary,
                kind=kind,
                scopes=scopes,
            )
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
                extra=extra,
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
    emit_record(app, rec)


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

    def work(tx: ManagedTransaction) -> records.Record:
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

        def work(tx: ManagedTransaction) -> records.Record:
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


def _show_read(
    app: App, work: Callable[[ManagedTransaction], ShowRead], ref: str, flag: str | None
) -> ShowRead:
    """``kb show``'s read; a decision record read, or a decision record key not found, is
    followed by what is wrong with the copy of its scope (warn_decision_records)."""
    try:
        with cli_errors():
            found = app.write(work)
    except click.ClickException:
        if records.ADR_KEY.match(ref.strip().upper()):
            warn_decision_records(app, resolve_scope(app.cfg, flag), "kb show")
        raise
    rec = found[0]
    if rec.kind == "adr":
        warn_decision_records(app, rec.scope, "kb show")
    return found


@main.command(help="Header, schedule, urgency, body, links and the last 10 events.")
@click.argument("ref")
@scope_option
@json_option
@pass_app
def show(app: App, ref: str, scope_flag: str | None) -> None:
    """Print one record; a task's window bookkeeping runs on the way."""
    scopes, _ = view_scopes(app.cfg, scope_flag)
    cfg = app.cfg
    today = calendar.today(cfg)
    at = calendar.now(cfg)

    def work(tx: ManagedTransaction) -> ShowRead:
        rec = records.resolve(tx, ref, scopes)
        events = records.events_of(tx, rec.id)
        if rec.kind == "task":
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
        f"[{rec.id}] {records.display_title(rec)}",
        *([rec.summary] if rec.summary else []),
        f"kind: {rec.kind}  scope: {rec.scope}  slug: {rec.slug or '-'}  "
        f"tags: {', '.join(rec.tags) or '-'}  pinned: {rec.pin_level or 'no'}  "
        f"source: {rec.source}"
        + (f"  external: {rec.external_id}" if rec.external_id else "")
        + (f"  stage: {rec.stage}" if rec.stage else ""),
    ]
    if rec.kind == "task":
        lines.append(f"schedule: {urgency.schedule_line(rec)}")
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


@main.command(
    help="Full-text search over title, summary, body and a synced brief: Lucene syntax, and the "
    "words as plain text when Lucene cannot parse them. It matches words, not meaning: put the "
    "query and 2-3 rephrasings of it into one QUERY (synonyms, the words a title would use, an "
    "identifier also written as words)."
)
@click.argument("query_text", metavar="QUERY")
@click.option("--scope", "scope_flag")
@click.option("--kind", type=click.Choice(records.KINDS))
@click.option("--all", "include_archived", is_flag=True, help="Include archived records.")
@click.option("--limit", default=20, show_default=True)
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
) -> None:
    """Lines ``[id] kind slug title  score``; the scope filter of today/index applies.

    The query goes to Lucene as typed, so its syntax works; one Lucene rejects (a ``/``, an
    unbalanced quote) is searched again with the special characters escaped.
    """
    cfg = app.cfg
    scopes, _label = view_scopes(cfg, scope_flag)

    def run(text: str) -> list[tuple[records.Record, float]]:
        return app.read(
            lambda tx: records.search(
                tx, text, scopes=scopes, kind=kind, include_archived=include_archived, limit=limit
            )
        )

    plain = False
    with cli_errors():
        try:
            hits = run(query_text)
        except Neo4jError as exc:
            if not records.is_parse_error(exc):
                raise
            click.echo("kb search: not valid Lucene syntax, searched as plain text", err=True)
            plain = True
            hits = run(records.lucene_escape(query_text))
    app.emit(
        {"hits": [{**r.to_json(), "score": s} for r, s in hits], "plain_text": plain},
        "\n".join(
            f"[{r.id}] {r.kind} {r.slug or '-'} {records.display_title(r)}  {s:.2f}"
            for r, s in hits
        ),
    )
    if kind == "adr":
        warn_decision_records(app, resolve_scope(cfg, scope_flag), "kb search")


@main.command(help="Relationships of a record, grouped by type, with direction.")
@click.argument("ref")
@scope_option
@json_option
@pass_app
def links(app: App, ref: str, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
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
    tx: ManagedTransaction, ref: str, scopes: list[str] | None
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
@json_option
@pass_app
def graph(app: App, ref: str, depth: int, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)

    def work(tx: ManagedTransaction) -> tuple[records.Record, list[records.Link]]:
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
@json_option
@pass_app
def log(app: App, ref: str, limit: int, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)

    def work(tx: ManagedTransaction) -> tuple[records.Record, list[records.Event]]:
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

    def work(tx: ManagedTransaction) -> tuple[records.Record, dt.date | None, bool]:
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

    def work(tx: ManagedTransaction) -> tuple[records.Record, dt.date | None]:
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

    def work(tx: ManagedTransaction) -> records.Record:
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
            tx: ManagedTransaction,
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
    except (click.ClickException, Neo4jError, DriverError, OSError, ValueError) as exc:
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
    lines += [f"[{r.task.id}] L{r.level} {r.name}  {r.task.title}  · {r.reason}" for r in shown]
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
    tx: ManagedTransaction,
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
    except (click.ClickException, Neo4jError, DriverError, OSError, ValueError) as exc:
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

    def work(tx: ManagedTransaction) -> records.Record:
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


@main.command(help="Spell out how a task's level is computed today.")
@click.argument("ref")
@scope_option
@json_option
@pass_app
def why(app: App, ref: str, scope_flag: str | None) -> None:
    scopes, _ = view_scopes(app.cfg, scope_flag)
    cfg = app.cfg
    today = calendar.today(cfg)

    def work(tx: ManagedTransaction) -> tuple[records.Record, list[records.Event], list[int]]:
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

    def work(tx: ManagedTransaction) -> tuple[records.Record, bool]:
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

    def work(tx: ManagedTransaction) -> tuple[records.Record, records.Record]:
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

    def work(tx: ManagedTransaction) -> tuple[records.Record, records.Record, int]:
        dup_rec, keep_rec = records.resolve(tx, dup, scopes), records.resolve(tx, keep, scopes)
        if dup_rec.id == keep_rec.id:
            raise records.RecordError("DUP and KEEP are the same record")
        records.read_only(dup_rec, "retire or supersede")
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

    def work(tx: ManagedTransaction) -> tuple[records.Record, records.Record, str, bool, list[int]]:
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

    def work(tx: ManagedTransaction) -> tuple[records.Record, records.Record, str, int]:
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

    def work(tx: ManagedTransaction) -> records.Record:
        rec = records.resolve(tx, ref, scopes)
        records.read_only(rec, "change")
        if rec.kind != "task":
            raise records.RecordError(
                f"[{rec.id}] is a {rec.kind}; promote is for tasks, notes/howtos link with kb link"
            )
        current = app.current_session(tx, scopes, at)
        records.add_event(tx, rec.id, "promoted", at, note=key, session=app.stamp_of(current))
        touch_session(tx, current, at, rec.id)
        return records.touch(tx, rec.id, at, source="odoo", external_id=key)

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

    def work(tx: ManagedTransaction) -> tuple[records.Record, dict[str, Any], bool]:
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
    tx: ManagedTransaction,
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

    def work(tx: ManagedTransaction) -> tuple[records.Record, str]:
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

    def work(tx: ManagedTransaction) -> tuple[records.Record, str]:
        rec = resolve_session(tx, app, session_id, scopes, at)
        # the session doing the closing, which is null when a person closes one by hand
        sid = app.stamp_of(app.current_session(tx, scopes, at))
        changes: dict[str, Any] = {}
        if title is not None and records.check_title(title) != rec.title:
            changes["title"] = records.check_title(title)
        if text is not None and text != rec.body:
            changes["body"] = text
        no_summary = not changes.get("body", rec.body).strip()
        if rec.closed_at is None:
            records.add_event(tx, rec.id, "closed", at, note=reason, session=sid)
            rec = records.touch(
                tx, rec.id, at, closed_at=at, reason=reason, no_summary=no_summary, **changes
            )
            return rec, "closed"
        if reason is not None and reason != rec.reason:
            changes["reason"] = reason
        if not changes:
            return rec, "already closed"
        before = {name: getattr(rec, name) for name in changes}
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

    def work(tx: ManagedTransaction) -> records.Record:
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
        tx: ManagedTransaction,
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
@json_option
@pass_app
def sync_odoo_cmd(app: App, dry_run: bool, scope_flag: str | None, every: bool) -> None:
    """The enabled source bound to the cwd scope (``--scope``'s): none is silent, as the session
    hook runs this in every project. ``--all``: every enabled source. Per source, a failure is
    Meta ok=false and one stderr line, the next source still runs, and the exit is 0. A dry run
    reads Odoo, runs the whole upsert in a transaction it rolls back, and records nothing, not
    even a failure."""
    if every and scope_flag:
        raise click.UsageError("--all and --scope are exclusive")
    cfg = app.cfg
    at = calendar.now(cfg)
    chosen = cfg.sources.enabled_odoo()
    if not every:
        scope = resolve_scope(cfg, scope_flag)
        chosen = {name: source for name, source in chosen.items() if source.scope == scope}
        if not chosen and scope_flag:
            click.echo(f"kb sync odoo: no enabled source has the scope {scope_flag!r}", err=True)
    outcomes = [
        _sync_source(app, name, source, at, dry_run=dry_run) for name, source in chosen.items()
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
    app: App, name: str, source: OdooSource, at: dt.datetime, *, dry_run: bool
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

        def work(tx: ManagedTransaction) -> tuple[sync_odoo.SyncResult, int | None]:
            previous = sync_odoo.read_status(tx, name) or {}
            result = sync_odoo.upsert(tx, fetched.tasks, cfg, source, at=at, session=app.session)
            if fetched.decisions is not None:
                result.decisions = sync_odoo.upsert_decisions(
                    tx, fetched.decisions, cfg, source, at=at, session=app.session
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
            )
            return result, previous.get("untracked")

        try:
            result, previous_untracked = app.write(work)
        except _DryRun as planned:
            result, previous_untracked = planned.result, planned.previous_untracked
    except (
        sync_odoo.SyncError,
        click.ClickException,
        Neo4jError,
        DriverError,
        OSError,
        ValueError,
    ) as exc:
        message = exc.message if isinstance(exc, click.ClickException) else str(exc)
        if not dry_run:
            _record_sync_failure(app, name, at, message, len(rows) if rows is not None else None)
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
    with contextlib.suppress(click.ClickException, Neo4jError, DriverError, OSError, ValueError):
        app.write(
            lambda tx: sync_odoo.write_meta(tx, source, at, ok=False, error=error, count=count)
        )


class _GitDryRun(Exception):  # noqa: N818 - a rollback carrying its result, not an error
    """Raised inside a git sync's transaction to roll it back with the results in hand."""

    def __init__(self, decisions: adr.Result | None, terms: glossary.Result | None) -> None:
        super().__init__("dry run")
        self.decisions = decisions
        self.terms = terms


@sync.command(
    "git",
    help="Upsert the decision records of a repository's docs/adr and the terms of its glossary "
    "(CONTEXT.md), read at origin/<default branch> without a fetch, from the source bound to "
    "the cwd scope; exit 0 on any failure.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print what one sync would change, record by record, and write nothing.",
)
@click.option("--scope", "scope_flag", help="The source bound to this scope; default: the cwd's.")
@click.option("--all", "every", is_flag=True, help="Every enabled source, one after the other.")
@json_option
@pass_app
def sync_git_cmd(app: App, dry_run: bool, scope_flag: str | None, every: bool) -> None:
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
        _sync_git_source(app, name, source, at, dry_run=dry_run, label=label)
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


def _sync_git_source(
    app: App, name: str, source: GitSource, at: dt.datetime, *, dry_run: bool, label: bool
) -> tuple[list[str] | None, dict[str, Any]]:
    """One git source's sync, its decision records (with a prefix) and then its glossary (when
    it names one) in one transaction: its lines and JSON; a failure gives None for the lines,
    the error in the JSON and one stderr line. A source with a prefix says nothing of a
    glossary file its repository lacks, until that archives terms."""
    cfg = app.cfg
    head = f"git ({name})" if label else "git"
    tag = {"source": name, "scope": source.scope}
    try:
        fetched = sync_git.fetch(cfg, source)
        ref = fetched.ref

        def work(tx: ManagedTransaction) -> tuple[adr.Result | None, glossary.Result | None]:
            decisions = terms = None
            if fetched.files is not None:
                decisions = sync_git.upsert(
                    tx, fetched.files, cfg, source, ref=ref, at=at, session=app.session
                )
            if source.glossary:
                terms = sync_git.upsert_terms(
                    tx, fetched.glossary, cfg, source, ref=ref, at=at, session=app.session
                )
            if dry_run:
                raise _GitDryRun(decisions, terms)
            sync_git.write_meta(
                tx,
                name,
                at,
                ok=True,
                error=None,
                decisions=decisions.count if decisions is not None else None,
            )
            return decisions, terms

        try:
            decisions, terms = app.write(work)
        except _GitDryRun as planned:
            decisions, terms = planned.decisions, planned.terms
    except (
        sync_git.SyncError,
        click.ClickException,
        Neo4jError,
        DriverError,
        OSError,
        ValueError,
    ) as exc:
        message = exc.message if isinstance(exc, click.ClickException) else str(exc)
        if not dry_run:
            with contextlib.suppress(
                click.ClickException, Neo4jError, DriverError, OSError, ValueError
            ):
                app.write(lambda tx: sync_git.write_meta(tx, name, at, ok=False, error=message))
        click.echo(f"kb sync {head}: {message}", err=True)
        return None, {**tag, "error": message}
    new = {
        c.id: c.key
        for result in (decisions, terms)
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
    if dry_run:
        data["dry_run"] = True
    return lines, data


def _git_result(
    result: adr.Result, head: str, new: dict[int, str], *, dry_run: bool
) -> tuple[list[str], dict[str, Any]]:
    """The lines and JSON of one result of a git sync: its count line, and in a dry run a line
    per change, a new record's id (rolled back) named by its key."""
    if not dry_run:
        return [result.line(head)], result.to_json()
    order = {"new": 0, "updated": 1, "archived": 2}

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

    def work(tx: ManagedTransaction) -> tuple[int, list[records.Record], list[records.Record]]:
        return (
            records.count_records(tx),
            records.pinned(tx, scopes, kind_list),
            records.recent(tx, scopes, kind_list, budget),
        )

    try:
        total, pins, recents = app.read(work)
    except (click.ClickException, Neo4jError, DriverError, OSError, ValueError) as exc:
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
@json_option
@pass_app
def context(app: App, ref: str, scope_flag: str | None) -> None:
    """``[id] kind title — summary`` per knowledge record, most shared areas first, then most
    shared types; bodies are read on demand with kb show. A type pulls knowledge only: a rule
    about a kind of work (a migration, a data fix) reaches a task in any module doing it."""
    cfg = app.cfg
    scopes, _ = view_scopes(cfg, scope_flag)

    def work(
        tx: ManagedTransaction,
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
        text = f"  [{k.id}] {k.kind} {records.display_title(k)}"
        return text + (f" — {k.summary}" if k.summary else "")

    lines = [record_line(rec), f"areas: {', '.join(areas)}"]
    lines += [f"types: {', '.join(types)}"] if types else []
    lines += [f"knowledge ({len(knowledge)}):"]
    lines += [knowledge_line(k) for k in knowledge]
    lines += [f"open tasks ({len(tasks)}):", *(f"  [{t.id}] {t.title}" for t in tasks)]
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
    except Neo4jError, DriverError, OSError, ValueError:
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


# --- migrate ----------------------------------------------------------------------------


@main.group(help="One-off imports from the old memory files.")
def migrate_group() -> None:
    """Group for the migrate subcommands."""
    pass


main.add_command(migrate_group, "migrate")


@migrate_group.command("state", help="state.md items -> Task records with their ids kept.")
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--scope", "scope_flag", required=True)
@click.option("--dry-run", is_flag=True, help="Print the plan, write nothing.")
@click.option(
    "--counter",
    type=click.IntRange(min=0),
    help="Set the Counter to N afterwards (N >= the highest item id); default: raise only.",
)
@json_option
@pass_app
def migrate_state(
    app: App, file: Path, scope_flag: str | None, dry_run: bool, counter: int | None
) -> None:
    cfg = app.cfg
    scope = check_scope(cfg, scope_flag or "")
    items = migrate.parse(file.read_text())
    if not items:
        click.echo(f"{file}: no state items found")
        return
    with cli_errors():
        if dry_run:

            def plan_existing(tx: ManagedTransaction) -> set[int]:
                migrate.check_counter(tx, items, counter)
                return {i.id for i in items if records.exists(tx, i.id)}

            existing = app.read(plan_existing)
            plan = [
                migrate.plan_line(i) + ("  (exists, skip)" if i.id in existing else "")
                for i in items
            ]
            closed = sum(1 for i in items if i.closed_on and i.id not in existing)
            fresh = sum(1 for i in items if i.id not in existing)
            summary = f"would create {fresh} tasks ({closed} closed), skip {len(existing)}"
            if counter is not None:
                summary += f"; counter set to {counter}"
            app.emit(
                {"plan": plan, "would_create": fresh, "closed": closed, "skip": sorted(existing)},
                "\n".join([*plan, summary]),
            )
            return
        report = app.write(
            lambda tx: migrate.apply(tx, items, scope, cfg, session=app.session, counter=counter)
        )
    app.emit(report.to_json(), report.summary())


@migrate_group.command("nodes", help="Markdown memory nodes -> records; [[wikilinks]] -> RELATED.")
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--scope", "scope_flag", required=True, help="Default scope of every node.")
@click.option(
    "--scope-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Per-node scopes: lines 'slug scope', # comments.",
)
@click.option("--dry-run", is_flag=True, help="Print the plan and the report, write nothing.")
@click.option(
    "--report",
    "report_file",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the markdown report here instead of stdout.",
)
@json_option
@pass_app
def migrate_nodes_cmd(
    app: App,
    *,
    directory: Path,
    scope_flag: str,
    scope_file: Path | None,
    dry_run: bool,
    report_file: Path | None,
) -> None:
    """Every scope is checked before anything is written; one write transaction for the run."""
    cfg = app.cfg
    default_scope = check_scope(cfg, scope_flag)
    at = calendar.now(cfg)
    with cli_errors():
        if report_file is not None and not report_file.parent.is_dir():
            raise FileNotFoundError(errno.ENOENT, "no such directory", str(report_file.parent))
        nodes, no_frontmatter = migrate_nodes.load_dir(directory, cfg, at)
        overrides = migrate_nodes.read_scope_file(scope_file) if scope_file else {}
    for slug, scope in overrides.items():
        if scope not in scope_names(cfg):
            raise click.BadParameter(
                f"{slug}: unknown scope {scope!r}; one of {', '.join(scope_names(cfg))}",
                param_hint="--scope-file",
            )
    unknown = sorted(set(overrides) - {n.slug for n in nodes})
    if unknown:
        click.echo(
            f"scope file: {len(unknown)} slugs not in {directory}: {', '.join(unknown)}", err=True
        )
    if not nodes and not no_frontmatter:
        click.echo(f"{directory}: no node files found")
        return
    scopes = {n.slug: overrides.get(n.slug, default_scope) for n in nodes}
    with cli_errors():
        if dry_run:
            plan = app.read(lambda tx: migrate_nodes.resolve(tx, nodes, scopes, no_frontmatter))
            report = plan.report()
            text = [*(plan.line(n) for n in plan.nodes), "", report.markdown(), ""]
            app.emit(
                {"plan": [plan.line(n) for n in plan.nodes], **report.to_json()},
                "\n".join([*text, report.summary(dry_run=True)]),
            )
            return

        def work(tx: ManagedTransaction) -> migrate_nodes.Report:
            plan = migrate_nodes.resolve(tx, nodes, scopes, no_frontmatter)
            return migrate_nodes.apply(tx, plan, session=app.session, at=at)

        report = app.write(work)
    emit_report(app, report, report_file)


def emit_report(
    app: App, report: migrate_nodes.Report | migrate_journal.Report, report_file: Path | None
) -> None:
    """The markdown report into ``--report FILE`` (the summary on stdout), else both on stdout."""
    if report_file is not None:
        try:
            report_file.write_text(report.markdown() + "\n")
        except OSError as exc:
            # the records are in; say so before failing on the file
            app.emit(report.to_json(), report.summary())
            raise click.ClickException(f"report not written: {exc}") from exc
        app.emit(report.to_json(), report.summary())
    else:
        app.emit(report.to_json(), f"{report.markdown()}\n\n{report.summary()}")


@migrate_group.command(
    "journal", help="Journal day files -> Session records; [ID] and [[slug]] mentions -> edges."
)
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--scope", "scope_flag", required=True, help="Scope of every session.")
@click.option("--dry-run", is_flag=True, help="Print the plan and the report, write nothing.")
@click.option(
    "--report",
    "report_file",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the markdown report here instead of stdout.",
)
@json_option
@pass_app
def migrate_journal_cmd(
    app: App, *, directory: Path, scope_flag: str, dry_run: bool, report_file: Path | None
) -> None:
    """One write transaction for the run; the link pass covers sessions migrated earlier."""
    cfg = app.cfg
    scope = check_scope(cfg, scope_flag)
    with cli_errors():
        if report_file is not None and not report_file.parent.is_dir():
            raise FileNotFoundError(errno.ENOENT, "no such directory", str(report_file.parent))
        blocks, skipped_files = migrate_journal.load_dir(directory, cfg)
    if not blocks:
        click.echo(f"{directory}: no session blocks found")
        return
    with cli_errors():
        if dry_run:
            plan = app.read(lambda tx: migrate_journal.resolve(tx, blocks, skipped_files, cfg))
            report = plan.report()
            text = [*(plan.line(b) for b in blocks), "", report.markdown(), ""]
            app.emit(
                {"plan": [plan.line(b) for b in blocks], **report.to_json()},
                "\n".join([*text, report.summary(dry_run=True)]),
            )
            return

        def work(tx: ManagedTransaction) -> migrate_journal.Report:
            plan = migrate_journal.resolve(tx, blocks, skipped_files, cfg)
            return migrate_journal.apply(tx, plan, scope=scope, session=app.session)

        report = app.write(work)
    emit_report(app, report, report_file)
