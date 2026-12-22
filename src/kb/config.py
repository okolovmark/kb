"""Config file: ~/.config/kb/config.toml (env KB_CONFIG), defaults, validation, rendering."""

import dataclasses
import json
import os
import re
import tomllib
import typing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

DEFAULT_TOML = """\
[general]
timezone = "Asia/Manila"

[server]                                 # the team's PostgreSQL; kb-setup fills it in
host = ""                                # its name or address; a directory is a unix socket
port = 5432
user = ""                                # your handle: you are role kb_<user> in database kb_<user>
password_file = "~/.config/kb/pg-auth"   # one line, 0600; kb-setup writes it
sslmode = "verify-full"                  # TLS, the server's name checked against its certificate
sslrootcert = "~/.config/kb/server.crt"  # a copy of the server's certificate, from the admin
connect_timeout = 5                      # seconds; past them the session goes without memory
local = false                            # true: kb runs its own PostgreSQL here (kb-setup --local)

[scopes]                                 # name = absolute path; cwd inside -> that scope
# my-project = "~/projects/my-project"
# shop = ["~/projects/shop-16", "~/projects/shop-20"]   # several directories; the first is primary

[sources.odoo.default]                   # one table per Odoo: [sources.odoo.<name>]
enabled = false
url = ""                                 # https://odoo.example.com
database = ""
username = ""                            # the RPC login (may be a service account)
assignee_login = ""                      # whose tasks to pull; empty = the RPC user
password_file = "~/.config/kb/odoo-auth" # one line, 0600; one file per source
project_id = 0                           # 0 = every project
scope = ""                               # kb scope the synced tasks get, one source per scope
timeout = 10                             # seconds per RPC call

[sources.git.default]                    # one table per repo: [sources.git.<name>]
enabled = false
path = ""                                # the checkout; empty = the primary [scopes] path of scope
scope = ""                               # kb scope the records get, one source per scope
prefix = ""                              # docs/adr keyed <prefix>-ADR-<n>: KB-ADR-11; empty = none
glossary = "CONTEXT.md"                  # one term record per **Term**:; empty = none

[adr]
stale_hours = 24                         # a copy of synced decision records older is unavailable

[adr.prefixes]                           # scope = "PREFIX": kb add --kind adr issues PREFIX-ADR-<n>
# my-project = "MYP"

[calendar]
country = "PH"
extra_days_off = []                      # "YYYY-MM-DD"

[escalation.hard]      # calendar days before the deadline
whisper = 14
normal = 7
loud = 2
[escalation.age]       # working days since the anchor
whisper = 5
normal = 10
loud = 15
[escalation.window]
skips_to_backlog = 2

[index]
budget_lines = 200                       # kb index prints at most this many lines

[backup]
dir = "~/kb-backups"
"""


# the name the flat [sources.odoo] table of the configs before named sources loads as
LEGACY_SOURCE = "default"
# a decision record key prefix: upper case letters and digits, a letter first (KIO, NXA, KB)
PREFIX_RE = re.compile(r"[A-Z][A-Z0-9]*")


class ConfigError(Exception):
    """Invalid config file content."""


@dataclass(frozen=True)
class General:
    """``[general]``."""

    timezone: str


@dataclass(frozen=True)
class Server:
    """``[server]``: where the team's PostgreSQL is, who you are on it, and how TLS is checked."""

    host: str
    port: int
    user: str
    password_file: Path
    sslmode: str
    sslrootcert: Path
    connect_timeout: int
    # local mode: this machine's own PostgreSQL for one person, no team (kb-setup --local)
    local: bool = False


@dataclass(frozen=True)
class OdooSource:
    """``[sources.odoo.<name>]``: connection, project filter, target scope."""

    enabled: bool
    url: str
    database: str
    username: str
    assignee_login: str
    password_file: Path
    project_id: int
    scope: str
    timeout: int


@dataclass(frozen=True)
class GitSource:
    """``[sources.git.<name>]``: a checkout whose default branch holds what one scope reads from
    it: the decision records of ``docs/adr`` under a key prefix, when it has one, and the domain
    glossary, a file of the repo (``CONTEXT.md``), when it names one."""

    enabled: bool
    path: Path
    scope: str
    prefix: str  # "": no decision records read
    glossary: str  # the glossary's path in the repository; "": no glossary read


@dataclass(frozen=True)
class Sources:
    """``[sources]``: the Odoo and the git sources by name, in file order."""

    odoo: dict[str, OdooSource]
    git: dict[str, GitSource]

    def enabled_odoo(self) -> dict[str, OdooSource]:
        """The enabled Odoo sources by name."""
        return {name: source for name, source in self.odoo.items() if source.enabled}

    def enabled_git(self) -> dict[str, GitSource]:
        """The enabled git sources by name."""
        return {name: source for name, source in self.git.items() if source.enabled}


@dataclass(frozen=True)
class Adr:
    """``[adr]``: the age past which a synced copy of decision records is unavailable, and the
    key prefix of each scope whose decision records are written in kb."""

    stale_hours: int
    prefixes: dict[str, str]


@dataclass(frozen=True)
class Calendar:
    """``[calendar]``: country code and extra days off."""

    country: str
    extra_days_off: tuple[str, ...]


@dataclass(frozen=True)
class Thresholds:
    """Escalation thresholds in days: whisper, normal, loud."""

    whisper: int
    normal: int
    loud: int


@dataclass(frozen=True)
class Window:
    """``[escalation.window]``."""

    skips_to_backlog: int


@dataclass(frozen=True)
class Escalation:
    """``[escalation]``."""

    hard: Thresholds
    age: Thresholds
    window: Window


@dataclass(frozen=True)
class Index:
    """``[index]``."""

    budget_lines: int


@dataclass(frozen=True)
class Backup:
    """``[backup]``."""

    dir: Path


@dataclass(frozen=True)
class Config:
    """The validated config: every table present, defaults filling what the file omits."""

    general: General
    server: Server
    # a project scope's directories, the primary first; a scope with one, as most have, is
    # written as a string in the file, with several as an array
    scopes: dict[str, tuple[Path, ...]]
    sources: Sources
    calendar: Calendar
    escalation: Escalation
    index: Index
    backup: Backup
    adr: Adr


def config_path(home: Path) -> Path:
    """``$KB_CONFIG`` when set, else ``<home>/.config/kb/config.toml``."""
    override = os.environ.get("KB_CONFIG")
    return Path(override) if override else home / ".config" / "kb" / "config.toml"


def render_default() -> str:
    """The default config file text, byte for byte."""
    return DEFAULT_TOML


def expand(value: str, home: Path) -> Path:
    """Expand a leading ``~`` against *home*, not against $HOME (kb-setup --home)."""
    if value == "~":
        return home
    if value.startswith("~/"):
        return home / value[2:]
    return Path(value)


def load(path: Path | None = None, home: Path | None = None) -> Config:
    """Defaults merged with the user file; a missing file yields the defaults.

    ``[sources.odoo]`` is the exception: the user's sources replace the default's disabled
    ``default`` placeholder, and each one takes the keys it leaves out from it.
    """
    home = home or Path.home()
    path = path or config_path(home)
    data = tomllib.loads(DEFAULT_TOML)
    template = data["sources"]["odoo"][LEGACY_SOURCE]
    git_template = data["sources"]["git"][LEGACY_SOURCE]
    if path.exists():
        try:
            user = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: {exc}") from exc
        data = _merge(data, user)
        mine = user.get("sources")
        for kind in ("odoo", "git"):
            if isinstance(mine, dict) and kind in mine:
                data["sources"][kind] = mine[kind]
    data["scopes"] = _scope_dirs(data.get("scopes"))
    legacy = False
    sources = data.get("sources")
    if isinstance(sources, dict) and "odoo" in sources:
        sources["odoo"], legacy = _odoo_sources(sources["odoo"], template, home)
    if isinstance(sources, dict) and isinstance(sources.get("git"), dict):
        sources["git"] = _git_sources(sources["git"], git_template, home)
    cfg = _build(Config, data, home, "")
    _check_odoo_scopes(cfg, legacy=legacy)
    _check_decision_records(cfg)
    _check_server(cfg.server)
    return cfg


# libpq's TLS modes; verify-full is the default, the server's name checked against its
# certificate, and disable is for a unix socket (a host that is a directory)
SSLMODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
MAX_PORT = 65535
HANDLE_RE = re.compile(r"[a-z][a-z0-9_]{0,29}")


def _check_server(server: Server) -> None:
    """``[server] user`` is empty (not set up yet) or a handle; sslmode is libpq's; the port is
    a port."""
    if server.user and not HANDLE_RE.fullmatch(server.user):
        raise ConfigError(
            f"server.user: {server.user!r} is not a handle: lower case letters, digits and _, "
            "a letter first, at most 30 characters"
        )
    if server.sslmode not in SSLMODES:
        raise ConfigError(f"server.sslmode: {server.sslmode!r} is not one of {', '.join(SSLMODES)}")
    if not 0 < server.port <= MAX_PORT:
        raise ConfigError(f"server.port: {server.port} is not a port")
    if server.connect_timeout < 1:
        raise ConfigError(
            f"server.connect_timeout: {server.connect_timeout} is not a number of seconds"
        )
    if server.local and not str(server.host).startswith("/"):
        raise ConfigError(
            f"server.local: kb's own PostgreSQL is reached through its socket directory, and "
            f"server.host is {server.host!r}; kb-setup --local writes both"
        )


def _git_sources(raw: dict[str, Any], template: dict[str, Any], home: Path) -> dict[str, Any]:
    """``[sources.git.<name>]`` as ``{name: GitSource}``, each source taking the keys it leaves
    out from the default one."""
    flat = [key for key, value in raw.items() if not isinstance(value, dict)]
    if flat:
        raise ConfigError(
            f"sources.git: the key {flat[0]!r} belongs in a [sources.git.<name>] table"
        )
    return {
        name: _build(GitSource, _merge(template, table), home, f"sources.git.{name}.")
        for name, table in raw.items()
    }


def _scope_dirs(raw: Any) -> Any:
    """``[scopes]`` with every value an array: a string is one directory (every config before
    a scope could hold several), an array of strings several, the primary first."""
    if not isinstance(raw, dict):
        return raw  # _build names the type error
    dirs: dict[str, Any] = {}
    for name, value in raw.items():
        if isinstance(value, str):
            dirs[name] = [value]
        elif isinstance(value, list) and value:
            dirs[name] = value  # _coerce checks each one is a path string
        elif isinstance(value, list):
            raise ConfigError(f"scopes.{name}: an empty array names no directory")
        else:
            raise ConfigError(
                f"scopes.{name}: expected path string or array of path strings, "
                f"got {type(value).__name__}"
            )
    return dirs


def primary_dir(cfg: Config, scope: str) -> Path | None:
    """The primary directory of a project scope, the first of its ``[scopes]`` entry: the one
    read where a scope needs one path (its git checkout, its ``.kb/tags.toml``); None for a
    scope with no entry (global, personal)."""
    dirs = cfg.scopes.get(scope)
    return dirs[0] if dirs else None


def git_path(cfg: Config, source: GitSource) -> Path | None:
    """The checkout a git source reads: its ``path``, else the primary ``[scopes]`` directory of
    its scope; None when it has neither (a source bound to global or personal names its path)."""
    if source.path != Path():  # path = "" loads as Path("")
        return source.path
    return primary_dir(cfg, source.scope)


def _check_decision_records(cfg: Config) -> None:
    """``[adr] stale_hours`` is one hour or more; every enabled git source has a scope (global,
    personal or a ``[scopes]`` name) of its own, a checkout, and something to read: a prefix
    (docs/adr), a glossary or both; every ``[adr.prefixes]`` entry names such a scope; and no
    prefix is given twice, since a prefix is a key space."""
    if cfg.adr.stale_hours < 1:
        raise ConfigError(f"adr.stale_hours: {cfg.adr.stale_hours} is not a number of hours")
    known = ("global", "personal", *cfg.scopes)
    owner: dict[str, str] = {}

    def claim(prefix: str, key: str) -> None:
        if not PREFIX_RE.fullmatch(prefix):
            raise ConfigError(
                f"{key}: {prefix!r} is not a key prefix: upper case letters and digits, "
                "a letter first"
            )
        if prefix in owner:
            raise ConfigError(f"{key}: the prefix {prefix!r} is already {owner[prefix]}'s")
        owner[prefix] = key

    bound: dict[str, str] = {}
    for name, source in cfg.sources.enabled_git().items():
        key = f"sources.git.{name}"
        if source.scope not in known:
            raise ConfigError(
                f"{key}.scope: {source.scope!r} is not global, personal or a [scopes] name "
                f"({', '.join(cfg.scopes) or 'none configured'})"
            )
        if source.scope in bound:
            raise ConfigError(
                f"{key}.scope: {source.scope!r} is already the scope of sources.git."
                f"{bound[source.scope]}; one enabled source per scope"
            )
        bound[source.scope] = name
        if git_path(cfg, source) is None:
            raise ConfigError(f"{key}.path is not set and {source.scope} has no [scopes] path")
        if not source.prefix and not source.glossary:
            raise ConfigError(
                f"{key} reads nothing: a prefix reads docs/adr, a glossary its glossary file"
            )
        if source.prefix:
            claim(source.prefix, f"{key}.prefix")
        if source.glossary and not glossary_ok(source.glossary):
            raise ConfigError(
                f"{key}.glossary: {source.glossary!r} is not a file of the repository: a "
                "relative path inside it"
            )
    for scope, prefix in cfg.adr.prefixes.items():
        key = f"adr.prefixes.{scope}"
        if scope not in known:
            raise ConfigError(
                f"{key}: {scope!r} is not global, personal or a [scopes] name "
                f"({', '.join(cfg.scopes) or 'none configured'})"
            )
        claim(prefix, key)


def glossary_ok(path: str) -> bool:
    """A glossary path names a file inside the repository: relative, no ``..``."""
    pure = PurePosixPath(path)
    return not pure.is_absolute() and ".." not in pure.parts and pure.name not in ("", ".")


def _odoo_sources(raw: Any, template: dict[str, Any], home: Path) -> tuple[Any, bool]:
    """``[sources.odoo]`` as ``{name: OdooSource}``, and whether it was the legacy flat table.

    Named tables (``[sources.odoo.<name>]``) are one source each; a flat table, the one source
    of the configs before named sources, loads as the source ``default``. Keys of one source
    beside named tables are an error: which source would they belong to?
    """
    if not isinstance(raw, dict):
        return raw, False  # _build names the type error
    flat = [key for key, value in raw.items() if not isinstance(value, dict)]
    named = [key for key, value in raw.items() if isinstance(value, dict)]
    if flat and named:
        raise ConfigError(
            f"sources.odoo: the key {flat[0]!r} sits beside the named source {named[0]!r}; "
            "move it into a [sources.odoo.<name>] table"
        )
    if flat:
        return {
            LEGACY_SOURCE: _build(OdooSource, _merge(template, raw), home, "sources.odoo.")
        }, True
    return {
        name: _build(OdooSource, _merge(template, table), home, f"sources.odoo.{name}.")
        for name, table in raw.items()
    }, False


def _source_key(name: str, *, legacy: bool = False) -> str:
    """The config key of a source, as the user wrote it: ``sources.odoo[.<name>]``."""
    return "sources.odoo" if legacy else f"sources.odoo.{name}"


def _check_odoo_scopes(cfg: Config, *, legacy: bool) -> None:
    """Every enabled source has ``global`` or a ``[scopes]`` name as its scope, its own one.

    A disabled source is not checked: a stale scope in it must not break every other command.
    """
    bound: dict[str, str] = {}
    for name, source in cfg.sources.enabled_odoo().items():
        key = _source_key(name, legacy=legacy)
        if not source.scope:
            raise ConfigError(f"{key}.scope is not set: global or a [scopes] name")
        if source.scope not in ("global", *cfg.scopes):
            raise ConfigError(
                f"{key}.scope: {source.scope!r} is not global or a [scopes] name "
                f"({', '.join(cfg.scopes) or 'none configured'})"
            )
        if source.scope in bound:
            raise ConfigError(
                f"{key}.scope: {source.scope!r} is already the scope of "
                f"{_source_key(bound[source.scope])}; one enabled source per scope"
            )
        bound[source.scope] = name


def dump_toml(cfg: Config) -> str:
    """Config as TOML text: one table per section, no comments."""
    lines: list[str] = []
    _emit(to_plain(cfg), "", lines)
    return "\n".join(lines).strip() + "\n"


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _build[T](cls: type[T], data: dict[str, Any], home: Path, prefix: str) -> T:
    hints = typing.get_type_hints(cls)
    names = [f.name for f in dataclasses.fields(cls)]  # type: ignore[arg-type]
    unknown = sorted(set(data) - set(names))
    if unknown:
        raise ConfigError(f"unknown key: {prefix}{unknown[0]}")
    missing = [name for name in names if name not in data]
    if missing:
        raise ConfigError(f"missing key: {prefix}{missing[0]}")
    kwargs = {name: _coerce(hints[name], data[name], home, f"{prefix}{name}") for name in names}
    return cls(**kwargs)


def _coerce(hint: Any, value: Any, home: Path, key: str) -> Any:
    if dataclasses.is_dataclass(hint):
        if isinstance(value, hint):  # built ahead, as the Odoo sources are
            return value
        if not isinstance(value, dict):
            raise _type_error(key, "table", value)
        return _build(hint, value, home, f"{key}.")
    origin = typing.get_origin(hint)
    if origin is dict:
        if not isinstance(value, dict):
            raise _type_error(key, "table", value)
        item_hint = typing.get_args(hint)[1]
        return {k: _coerce(item_hint, v, home, f"{key}.{k}") for k, v in value.items()}
    if origin is tuple:
        if not isinstance(value, list):
            raise _type_error(key, "array", value)
        item_hint = typing.get_args(hint)[0]
        return tuple(_coerce(item_hint, v, home, f"{key}[{i}]") for i, v in enumerate(value))
    return _scalar(hint, value, home, key)


_SCALAR_TYPES: dict[Any, type] = {int: int, str: str, bool: bool, Path: str}


def _scalar(hint: Any, value: Any, home: Path, key: str) -> Any:
    expected = _SCALAR_TYPES[hint]
    # bool is an int subclass: `true` must not pass for an int field and vice versa
    if isinstance(value, bool) is not (hint is bool) or not isinstance(value, expected):
        raise _type_error(key, expected.__name__ if hint is not Path else "path string", value)
    return expand(value, home) if hint is Path else value


def _type_error(key: str, expected: str, value: Any) -> ConfigError:
    return ConfigError(f"{key}: expected {expected}, got {type(value).__name__}")


def to_plain(obj: Any) -> Any:
    """Config as nested dicts/lists/str (Paths as strings), for TOML and JSON output. A scope
    with one directory is a string, as the file has it; with several, an array."""
    if isinstance(obj, Config):
        plain = {f.name: to_plain(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
        plain["scopes"] = {
            name: dirs[0] if len(dirs) == 1 else dirs for name, dirs in plain["scopes"].items()
        }
        return plain
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_plain(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {k: to_plain(v) for k, v in obj.items()}
    if isinstance(obj, tuple):
        return [to_plain(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    return obj


def _emit(table: dict[str, Any], prefix: str, lines: list[str]) -> None:
    scalars = {k: v for k, v in table.items() if not isinstance(v, dict)}
    subtables = {k: v for k, v in table.items() if isinstance(v, dict)}
    if prefix and (scalars or not subtables):
        lines.append(f"[{prefix}]")
    lines.extend(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in scalars.items())
    for k, v in subtables.items():
        lines.append("")
        _emit(v, f"{prefix}.{_toml_key(k)}" if prefix else _toml_key(k), lines)


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_]+", key) else json.dumps(key)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)
