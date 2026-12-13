"""kb backup / restore: pg_dump and pg_restore of your own database, through the Runner seam.

A backup is a custom-format dump of ``kb_<you>``, taken while kb keeps running. A restore takes a
safety dump first, then replaces the database's tables with the dump's in one transaction: a
load that fails leaves the database as it was. The team server's nightly dumps of every kb_*
database are another thing (kb-server backup).
"""

import contextlib
import datetime as dt
import os
from collections.abc import Callable
from pathlib import Path

from kb import db
from kb.config import Config
from kb.runner import Completed, Runner

PRIVATE_DIR = 0o700
# a custom-format dump starts with these bytes; a Neo4j dump does not
PGDMP_MAGIC = b"PGDMP"


class BackupError(Exception):
    """A dump or a restore that cannot go ahead, said in one line."""


def pg_tool(name: str) -> str:
    """``$KB_PG_BIN/<name>`` (the flake's wrapper sets it), else *name* on PATH."""
    directory = os.environ.get("KB_PG_BIN")
    return str(Path(directory) / name) if directory else name


def private_mkdir(path: Path) -> None:
    """mkdir -p; a newly created leaf gets 0700 (personal notes are in the dumps)."""
    if path.is_dir():
        return
    path.mkdir(parents=True, exist_ok=True)
    # FUSE/exFAT mounts (a synced Drive folder) refuse chmod; the directory still works
    with contextlib.suppress(OSError):
        path.chmod(PRIVATE_DIR)


def backup_target(backup_dir: Path, name: str, today: dt.date) -> Path:
    """``<dir>/<name>-<date>.dump``, or ``-2``, ``-3``, ... when that name is taken."""
    base = f"{name}-{today.isoformat()}"
    target = backup_dir / f"{base}.dump"
    n = 2
    while target.exists():
        target = backup_dir / f"{base}-{n}.dump"
        n += 1
    return target


def libpq_env(cfg: Config) -> dict[str, str]:
    """The connection as libpq environment variables, the password among them: pg_dump and
    pg_restore get it this way, never on their command line."""
    server = cfg.server
    params = db.conninfo(
        server,
        user=db.role_name(server.user),
        dbname=db.database_name(server.user),
        password=db.read_password(server.password_file),
    )
    names = {
        "host": "PGHOST",
        "port": "PGPORT",
        "user": "PGUSER",
        "dbname": "PGDATABASE",
        "password": "PGPASSWORD",
        "sslmode": "PGSSLMODE",
        "sslrootcert": "PGSSLROOTCERT",
        "connect_timeout": "PGCONNECT_TIMEOUT",
    }
    return {env: str(params[key]) for key, env in names.items() if key in params}


def dump(runner: Runner, cfg: Config, target: Path) -> Completed:
    """``pg_dump --format=custom`` of your database into *target*."""
    return runner.run(
        (pg_tool("pg_dump"), "--format=custom", "--no-owner", f"--file={target}"),
        env=libpq_env(cfg),
        capture=True,
    )


def backup(runner: Runner, cfg: Config, today: dt.date) -> Path:
    """A dump of your database in ``[backup].dir``; kb keeps running."""
    private_mkdir(cfg.backup.dir)
    target = backup_target(cfg.backup.dir, db.database_name(cfg.server.user), today)
    try:
        dump(runner, cfg, target)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def check_dump(path: Path) -> None:
    """A pg_dump custom-format file, or a BackupError naming what it is instead."""
    if not path.is_file():
        raise FileNotFoundError(path)
    with path.open("rb") as fh:
        head = fh.read(len(PGDMP_MAGIC))
    if head != PGDMP_MAGIC:
        raise BackupError(
            f"{path} is not a kb backup (a pg_dump custom-format file); a Neo4j dump from before "
            "the move is read by kb migrate neo4j, not restored"
        )


def restore(
    runner: Runner,
    cfg: Config,
    dump_file: Path,
    *,
    today: dt.date,
    report: Callable[[str], None] = lambda _: None,
    before_load: Callable[[], None] = lambda: None,
) -> Path:
    """A safety dump, then *dump_file* in place of your database's tables, in one transaction.

    *before_load* runs between the two: the caller drops what the load cannot replace (the
    team's policies, which the dump's tables are dropped from under). Returns the safety dump
    (``<backup.dir>/pre-restore-<date>[-n].dump``).
    """
    check_dump(dump_file)
    private_mkdir(cfg.backup.dir)
    safety = backup_target(cfg.backup.dir, "pre-restore", today)
    dump(runner, cfg, safety)
    report(f"pre-restore dump: {safety}")
    before_load()
    runner.run(
        (
            pg_tool("pg_restore"),
            "--clean",
            "--if-exists",
            "--single-transaction",
            "--exit-on-error",
            "--no-owner",
            # the privileges are the server's and kb-setup's to give, not the dump's: a dump
            # carries the revokes a superuser made in the database, which an owner cannot replay
            "--no-privileges",
            # the policies name kb_team, which a local PostgreSQL has not got; the bootstrap
            # after the load puts them back where there is a team (docs/adr/0015). It also skips
            # ENABLE ROW LEVEL SECURITY: until the bootstrap, --no-privileges alone keeps the
            # team out of the new tables, so the two flags go together
            "--no-policies",
            f"--dbname={db.database_name(cfg.server.user)}",
            str(dump_file),
        ),
        env=libpq_env(cfg),
        capture=True,
    )
    return safety
