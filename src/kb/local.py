"""Local mode: kb with its own PostgreSQL on this machine, for one person and no team
(kb-setup --local, docs/adr/0015).

The cluster lives under ``~/.local/share/kb/postgres``: the data directory is named after the
PostgreSQL major version (``18``), and the directory above it, 0700, is also the socket
directory. PostgreSQL listens on no TCP port. Only this machine's user gets in, by peer
authentication over the socket, mapped to the superuser ``postgres`` and to the developer's
role ``kb_<handle>``; there is no password and no TLS. A systemd user unit runs it through
``kb postgres``, so an upgraded kb starts its own PostgreSQL binary and never a store path
that garbage collection removed.
"""

import os
import pwd
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql

from kb import db
from kb.backup import pg_tool
from kb.runner import Runner

UNIT = "kb-local-postgresql.service"
UNIT_DIR = Path(".config/systemd/user")
ROOT = Path(".local/share/kb/postgres")
PROFILE_KB = Path(".nix-profile/bin/kb")
SUPERUSER = "postgres"
PORT = 5432  # names the socket file only: listen_addresses is empty
IDENT_MAP = "kb"
# a unix socket's path must fit in sun_path (108 bytes on Linux, the terminating NUL included)
MAX_SOCKET_PATH = 107
READY_TIMEOUT = 30
# what kb postgres exits with when the cluster is missing or another major's: the unit does not
# restart on it (EX_CONFIG)
EXIT_NO_CLUSTER = 78
STORE = Path("/nix/store")
VERSION_RE = re.compile(r"\(PostgreSQL\) (\d+)")
SETTINGS = ("listen_addresses=", "unix_socket_permissions=0700")


class LocalError(Exception):
    """A local-mode step that cannot go ahead, said in one line."""


@dataclass(frozen=True)
class Paths:
    """Where the local cluster lives: the socket directory, and a data directory per major."""

    root: Path

    def data(self, major: str) -> Path:
        return self.root / major

    @property
    def socket(self) -> Path:
        return self.root / f".s.PGSQL.{PORT}"

    def majors(self) -> list[str]:
        """The majors that have a data directory here, oldest first."""
        if not self.root.is_dir():
            return []
        return sorted(
            (p.name for p in self.root.iterdir() if (p / "PG_VERSION").is_file()),
            key=lambda m: (len(m), m),
        )


def paths(home: Path) -> Paths:
    return Paths(home / ROOT)


def os_user() -> str:
    """The login name of the user running kb: who peer authentication lets in."""
    return pwd.getpwuid(os.getuid()).pw_name


def major(runner: Runner) -> str:
    """The major version of the PostgreSQL this kb runs (``KB_PG_BIN``)."""
    ran = runner.run((pg_tool("postgres"), "--version"), capture=True)
    found = VERSION_RE.search(ran.stdout or "")
    if found is None:
        raise LocalError(f"cannot read the PostgreSQL version from {ran.stdout.strip()!r}")
    return found.group(1)


def hba_text() -> str:
    return (
        "# kb-setup --local: this machine's user alone, over the unix socket (pg_ident.conf)\n"
        f"local all all peer map={IDENT_MAP}\n"
    )


def ident_text(user: str, handle: str) -> str:
    return (
        "# kb-setup --local: the login user may be the superuser and the developer's role\n"
        f"{IDENT_MAP} {user} {SUPERUSER}\n"
        f"{IDENT_MAP} {user} {db.role_name(handle)}\n"
    )


def check_socket_path(p: Paths) -> None:
    if len(str(p.socket).encode()) > MAX_SOCKET_PATH:
        raise LocalError(
            f"{p.socket} is longer than a unix socket path may be ({MAX_SOCKET_PATH} bytes)"
        )


def _write_if_changed(path: Path, text: str) -> bool:
    if path.exists() and path.read_text() == text:
        return False
    path.write_text(text)
    return True


def init_cluster(runner: Runner, p: Paths, version: str, handle: str) -> tuple[list[str], bool]:
    """The data directory for *version* made when missing, and its authentication written.

    Returns what it did, and whether the authentication files changed on a cluster that was
    already there (PostgreSQL then needs a reload)."""
    check_socket_path(p)
    p.root.mkdir(parents=True, exist_ok=True)
    p.root.chmod(0o700)
    data = p.data(version)
    done: list[str] = []
    existed = (data / "PG_VERSION").is_file()
    if not existed:
        older = [m for m in p.majors() if m != version]
        if older:
            raise LocalError(
                f"{p.data(older[-1])} is PostgreSQL {older[-1]} and this kb runs {version}: "
                f"take a kb backup with the kb that ran it, move the directory out of {p.root}, "
                "run kb-setup --local again and kb restore the backup (docs/install.md)"
            )
        runner.run(
            (
                pg_tool("initdb"),
                "-D",
                str(data),
                "-U",
                SUPERUSER,
                "--auth-local=peer",
                "--auth-host=reject",
                "--encoding=UTF8",
                "--locale-provider=builtin",
                "--builtin-locale=C.UTF-8",
            ),
            capture=True,
        )
        done.append(f"made {data} (PostgreSQL {version})")
    hba = _write_if_changed(data / "pg_hba.conf", hba_text())
    ident = _write_if_changed(data / "pg_ident.conf", ident_text(os_user(), handle))
    return done, existed and (hba or ident)


def kb_command(home: Path) -> tuple[str, str | None]:
    """The kb the unit runs: the profile's link, which an upgrade keeps; else kb on PATH. With a
    warning when that is a store path, which a garbage collection removes."""
    link = home / PROFILE_KB
    if link.exists():
        return str(link), None
    found = shutil.which("kb")
    if found is None:
        raise LocalError(
            "kb is not on PATH, and the unit needs a kb to run: install it into your profile "
            "(docs/install.md)"
        )
    if Path(found).resolve().is_relative_to(STORE) or Path(found).is_relative_to(STORE):
        return found, (
            f"the unit runs {found}, which a garbage collection removes: install kb into your "
            "profile (nix profile install github:okolovmark/kb) and run kb-setup --local again"
        )
    return found, None


def unit_text(kb: str) -> str:
    return f"""[Unit]
Description=kb's own PostgreSQL (kb-setup --local)
Documentation=https://github.com/okolovmark/kb/blob/main/docs/install.md

[Service]
Type=simple
ExecStart={kb} postgres
# kb postgres execs PostgreSQL: SIGINT is its fast shutdown, sent to it alone first
KillMode=mixed
KillSignal=SIGINT
Restart=on-failure
RestartSec=5
# no cluster, or another major's: restarting would not help
RestartPreventExitStatus={EXIT_NO_CLUSTER}

[Install]
WantedBy=default.target
"""


def install_unit(home: Path, kb: str) -> tuple[Path, bool]:
    """The user unit written; returns its path and whether it changed."""
    path = home / UNIT_DIR / UNIT
    path.parent.mkdir(parents=True, exist_ok=True)
    return path, _write_if_changed(path, unit_text(kb))


def start(runner: Runner, *, restart: bool, unit_changed: bool) -> None:
    """The unit enabled and running; restarted when the authentication or the unit changed
    under a PostgreSQL that may be running already."""
    systemctl = ("systemctl", "--user")
    if unit_changed:
        runner.run((*systemctl, "daemon-reload"), capture=True)
    runner.run((*systemctl, "enable", "--now", UNIT), capture=True)
    if restart:
        runner.run((*systemctl, "restart", UNIT), capture=True)


def serve_argv(p: Paths, version: str) -> list[str]:
    """What runs PostgreSQL in the foreground on the local cluster."""
    argv = [pg_tool("postgres"), "-D", str(p.data(version)), "-k", str(p.root)]
    for setting in SETTINGS:
        argv += ["-c", setting]
    return argv


def serve_check(p: Paths, version: str) -> None:
    """Refuse to start a cluster that is not there or is another major's."""
    if (p.data(version) / "PG_VERSION").is_file():
        return
    found = p.majors()
    if found:
        raise LocalError(
            f"{p.data(found[-1])} is PostgreSQL {found[-1]} and this kb runs {version}: take a "
            f"kb backup with the kb that ran it, move the directory out of {p.root}, then "
            "kb-setup --local and kb restore (docs/install.md)"
        )
    raise LocalError(f"no local PostgreSQL in {p.root}: run kb-setup --local")


def superuser(p: Paths, dbname: str = "postgres") -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=str(p.root), port=PORT, user=SUPERUSER, dbname=dbname, autocommit=True
    )


def wait_ready(p: Paths, timeout: float = READY_TIMEOUT) -> None:
    """Until PostgreSQL answers on the socket; a LocalError naming the unit when it does not."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with superuser(p):
                return
        except psycopg.OperationalError as exc:
            if time.monotonic() > deadline:
                raise LocalError(
                    f"PostgreSQL did not answer on {p.root} within {timeout:.0f}s "
                    f"({db.first_line(exc)}); see journalctl --user -u {UNIT}"
                ) from exc
            time.sleep(0.2)


def provision(p: Paths, handle: str) -> list[str]:
    """The developer's role and database, made by the superuser when missing; the schema is
    kb-setup's to put in place, as the role."""
    role, database = db.role_name(handle), db.database_name(handle)
    done: list[str] = []
    with superuser(p) as conn:
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone() is None:
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
            done.append(f"made role {role}")
        if (
            conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,)).fetchone()
            is None
        ):
            conn.execute(
                sql.SQL(
                    "CREATE DATABASE {} OWNER {} TEMPLATE template0 ENCODING 'UTF8' "
                    "LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'"
                ).format(sql.Identifier(database), sql.Identifier(role))
            )
            done.append(f"made database {database}")
    return done
