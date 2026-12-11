"""kb-setup: connect this machine's kb to the team server; safe to re-run.

It writes the ``[server]`` table of the config (host, handle), the password the admin handed over
(0600) and the copy of the server's certificate that came with it, then connects as you, puts the
schema of your database in place or brings it up to this kb's version, and registers the Claude
Code plugin. Nothing runs
locally: no service, no data directory (docs/install.md).
"""

import json
import os
import re
import shutil
import sys
from pathlib import Path

import click
import psycopg

from kb import db
from kb.config import Config, ConfigError, config_path, load, render_default

# The Claude Code plugin the package ships, and where Claude Code reads plugin folders from: the
# env block of the user's settings (never a project's), a path list.
PLUGIN_ENV = "CLAUDE_CODE_PLUGIN_DIRS"
PLUGIN_TAIL = "share/kb/claude-plugin"
PROFILE_PLUGIN = "~/.nix-profile/" + PLUGIN_TAIL
# the user unit of the Neo4j store kb ran on before (docs/migration.md)
OLD_UNIT = Path(".config/systemd/user/neo4j-kb.service")
SECTION = re.compile(r"^\[server\]\s*(#.*)?$", re.MULTILINE)
NEXT_SECTION = re.compile(r"^\[", re.MULTILINE)


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def set_server_keys(text: str, values: dict[str, str | int]) -> str:
    """*text* (a config file) with the ``[server]`` keys of *values* set, every other line kept:
    an existing key's line is replaced, a missing one added under the table, a missing table
    appended."""
    rendered = {k: toml_string(v) if isinstance(v, str) else str(v) for k, v in values.items()}
    found = SECTION.search(text)
    if found is None:
        body = "".join(f"{k} = {v}\n" for k, v in rendered.items())
        return text.rstrip("\n") + ("\n\n" if text.strip() else "") + f"[server]\n{body}"
    start = found.end()
    nxt = NEXT_SECTION.search(text, start)
    end = nxt.start() if nxt else len(text)
    table = text[start:end]
    for key, value in rendered.items():
        line = re.compile(rf"^{re.escape(key)}\s*=.*$", re.MULTILINE)
        if line.search(table):
            table = line.sub(f"{key} = {value}", table, count=1)
        else:
            # right under the table's header line
            table = f"\n{key} = {value}" + table
    return text[:start] + table + text[end:]


def write_private(path: Path, text: str) -> None:
    """*text* into *path*, 0600 from the first byte."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    path.chmod(0o600)


def claude_plugin_dir(home: Path) -> str | None:
    """The plugin folder to register: the profile link, which survives an upgrade, when kb is in the
    profile; else this package's own (KB_PLUGIN_DIR, set by the wrapper), as under `nix run`."""
    if (home / ".nix-profile" / PLUGIN_TAIL / ".claude-plugin" / "plugin.json").is_file():
        return PROFILE_PLUGIN
    own = os.environ.get("KB_PLUGIN_DIR", "")
    return own if own and (Path(own) / ".claude-plugin" / "plugin.json").is_file() else None


def register_claude_plugin(home: Path, plugin_dir: str, *, dry_run: bool = False) -> str:
    """Put plugin_dir on CLAUDE_CODE_PLUGIN_DIRS in ~/.claude/settings.json; returns what happened.

    Other keys and other plugin folders are kept; an earlier kb plugin path (a store path, the
    profile link) is replaced, never doubled. A settings file that is not a JSON object is left as
    it is."""
    claude = home / ".claude"
    if not claude.is_dir():
        return "skipped: no ~/.claude (Claude Code not installed)"
    settings = claude / "settings.json"
    try:
        data = json.loads(settings.read_text()) if settings.exists() else {}
    except json.JSONDecodeError as exc:
        return f"skipped: {settings} is not valid JSON ({exc.msg}), left as it is"
    env = data.get("env", {}) if isinstance(data, dict) else None
    if not isinstance(env, dict):
        return f"skipped: {settings} has no JSON object for env, left as it is"
    current = [part for part in str(env.get(PLUGIN_ENV, "")).split(os.pathsep) if part]
    kept = [part for part in current if not part.rstrip("/").endswith("/" + PLUGIN_TAIL)]
    wanted = [*kept, plugin_dir]
    if wanted == current:
        return f"registered in {settings}"
    if not dry_run:
        env[PLUGIN_ENV] = os.pathsep.join(wanted)
        data["env"] = env
        settings.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return f"{'would add' if dry_run else 'added'} to {PLUGIN_ENV} in {settings}"


def claude_line(home: Path, *, dry_run: bool) -> str:
    """The summary line for the Claude Code plugin step."""
    plugin_dir = claude_plugin_dir(home)
    if plugin_dir is None:
        return "skipped: this kb package has no Claude Code plugin"
    try:
        return f"{plugin_dir}: {register_claude_plugin(home, plugin_dir, dry_run=dry_run)}"
    except OSError as exc:
        return f"skipped: {exc}"


def configure(
    home: Path, *, host: str | None, user: str | None, port: int | None, dry_run: bool
) -> tuple[Config, Path, bool]:
    """The config with [server] host / user / port as given; the file written unless *dry_run*.
    Returns (config, its path, whether the file changed)."""
    path = config_path(home)
    text = path.read_text() if path.exists() else render_default()
    values: dict[str, str | int] = {}
    if host is not None:
        values["host"] = host
    if user is not None:
        values["user"] = db.check_handle(user)
    if port is not None:
        values["port"] = port
    new = set_server_keys(text, values) if values else text
    changed = not path.exists() or new != text
    if changed and not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new)
        cfg = load(path=path, home=home)
    else:
        tmp = load(path=path, home=home) if path.exists() and not changed else None
        cfg = tmp or _load_text(new, home)
    return cfg, path, changed


def _load_text(text: str, home: Path) -> Config:
    """A config from *text* without writing it (a dry run): through a private temp file."""
    import tempfile  # noqa: PLC0415 - dry runs only

    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / "config.toml"
        probe.write_text(text)
        return load(path=probe, home=home)


def ensure_password(cfg: Config, *, password_stdin: bool) -> str:
    """The password file's password; asked for (or read from stdin) and written 0600 when the
    file is absent."""
    path = cfg.server.password_file
    existing = db.read_password(path)
    if existing is not None:
        return existing
    if password_stdin:
        password = sys.stdin.readline().strip()
    else:
        password = click.prompt(
            f"password of {db.role_name(cfg.server.user)} (from kb admin add-user)",
            hide_input=True,
        ).strip()
    if not password:
        raise click.ClickException("no password given")
    write_private(path, password + "\n")
    return password


def install_cert(cfg: Config, source: Path | None) -> str | None:
    """The copy of the server's certificate the admin handed over, to [server] sslrootcert;
    a line on what happened, with its fingerprint to compare with the admin's. Never fetched
    from the server: a first connection would trust whatever answered."""
    target = cfg.server.sslrootcert
    if source is not None:
        pem = source.read_text()
        try:
            db.fingerprint(pem)
        except ValueError as exc:
            raise click.ClickException(f"{source} is not a PEM certificate") from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o644)
        return f"{target} (copied from {source}; sha256 {db.fingerprint(pem)})"
    if str(cfg.server.host).startswith("/") or cfg.server.sslmode not in (
        "verify-ca",
        "verify-full",
    ):
        return None
    if not target.exists():
        raise click.ClickException(
            f"no {target}: the copy of the server's certificate the admin hands over with your "
            "password; pass it with --sslrootcert FILE"
        )
    return f"{target} (sha256 {db.fingerprint(target.read_text())})"


@click.command(help="Connect kb to the team's PostgreSQL as HANDLE; safe to re-run.")
@click.option("--host", help="The server's name or address (a directory: a unix socket).")
@click.option("--user", "user", metavar="HANDLE", help="Your handle: you are kb_HANDLE.")
@click.option("--port", type=int, help="Default 5432.")
@click.option(
    "--sslrootcert",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="The copy of the server's certificate from the admin; copied to [server] sslrootcert.",
)
@click.option(
    "--password-stdin", is_flag=True, help="Read the password from stdin instead of asking."
)
@click.option("--dry-run", is_flag=True, help="Print the config it would write; touch nothing.")
@click.option(
    "--home",
    type=click.Path(path_type=Path),
    default=None,
    help="With --dry-run: render every path under DIR instead of ~.",
)
@click.option(
    "--no-claude-plugin",
    is_flag=True,
    help="Leave ~/.claude/settings.json alone (by default the kb plugin is put on "
    "CLAUDE_CODE_PLUGIN_DIRS).",
)
def main(
    *,
    host: str | None,
    user: str | None,
    port: int | None,
    sslrootcert: Path | None,
    password_stdin: bool,
    dry_run: bool,
    home: Path | None,
    no_claude_plugin: bool,
) -> None:
    """``kb-setup`` entry point."""
    if home is not None and not dry_run:
        raise click.UsageError("--home is only valid together with --dry-run")
    home = home or Path.home()
    try:
        cfg, path, changed = configure(home, host=host, user=user, port=port, dry_run=dry_run)
    except (ConfigError, db.DbError) as exc:
        raise click.ClickException(str(exc)) from exc
    server = cfg.server
    if dry_run:
        click.echo(f"# {path}{' (would change)' if changed else ''}")
        click.echo(f"server:   {db.describe(server) if server.host else '-'}")
        click.echo(f"user:     {db.role_name(server.user) if server.user else '-'}")
        click.echo(f"password: {server.password_file}")
        click.echo(f"cert:     {server.sslrootcert} (sslmode {server.sslmode})")
        if not no_claude_plugin:
            click.echo(f"# claude plugin: {claude_line(home, dry_run=True)}")
        return
    if not server.host or not server.user:
        raise click.UsageError("first run: kb-setup --host HOST --user HANDLE")
    try:
        cert = install_cert(cfg, sslrootcert)
        ensure_password(cfg, password_stdin=password_stdin)
        with db.connect(cfg) as conn:
            notes = db.bootstrap_schema(conn)
            with db.transaction(conn, read_only=True) as tx:
                counter = db.counter_value(tx)
                total = tx.value("SELECT count(*) FROM records")
                team = [db.handle_of(d) for d in db.team_databases(tx)]
    except (psycopg.Error, db.DbError, OSError) as exc:
        message = db.first_line(exc) if isinstance(exc, psycopg.Error) else str(exc)
        raise click.ClickException(message) from exc
    lines = [
        f"config:   {path}{' (written)' if changed else ''}",
        f"server:   {db.describe(server)}",
        f"database: {db.database_name(server.user)} as {db.role_name(server.user)}",
        f"password: {server.password_file}",
        *([f"cert:     {cert}"] if cert else []),
        f"schema:   version {db.SCHEMA_VERSION}",
        f"records:  {total}   counter: {counter}",
        f"team:     {', '.join(team) or '-'}",
        *(f"note:     {n}" for n in notes),
    ]
    if (home / OLD_UNIT).exists():
        lines.append(
            "neo4j:    the old neo4j-kb.service is still installed; once kb migrate neo4j has "
            "copied it, see docs/migration.md to retire it"
        )
    click.echo("\n".join(lines))
    if not no_claude_plugin:
        click.echo(f"claude:   {claude_line(home, dry_run=False)}")
