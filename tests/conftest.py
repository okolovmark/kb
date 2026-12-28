"""One throwaway PostgreSQL per test run, from $KB_PG_BIN, on a unix socket in a temp dir.

The server is set up as the team server is: kb_team and kb_admin by admin.init_roles, then the
developer `mark` (the CLI's user) by admin.add_user, as kb admin add-user does. Reader tests add
`ivan`, who reads mark's database through kb_team.
"""

import contextlib
import itertools
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row

from kb import admin, db
from kb.cli import main
from kb.config import Server
from kb.runner import Call, Completed

START_TIMEOUT = 60
PORT = 5432  # names the socket only: the server listens on no TCP port
SUPERUSER = "postgres"
# kb add needs an area tag outside the personal scope; tests that are not about tags give an
# untagged add this built-in area, which every scope accepts
DEFAULT_AREA = "tooling"
# the project area the kb_env fixture's .kb/tags.toml defines for scope `proj`
PROJECT_AREA = "demo"
OWNER = "mark"
READER = "ivan"


def with_area(args: list[str]) -> list[str]:
    """*args* plus ``--tag DEFAULT_AREA`` when they are an add without --tag outside personal."""
    if "add" not in args[:2] or "--tag" in args:
        return args
    if any(a == "--scope" and b == "personal" for a, b in itertools.pairwise(args)):
        return args
    return [*args, "--tag", DEFAULT_AREA]


@dataclass
class PgServer:
    """The throwaway server: its socket directory, the developers made so far and their
    password files."""

    bin: Path
    data: Path
    socket_dir: Path
    home: Path
    admin_password: str
    passwords: dict[str, Path]

    def superuser(self, dbname: str = "postgres") -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(
            host=str(self.socket_dir),
            port=PORT,
            user=SUPERUSER,
            dbname=dbname,
            autocommit=True,
            row_factory=dict_row,
        )

    def connect_as(
        self, user: str, dbname: str, password: str | None
    ) -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(
            host=str(self.socket_dir),
            port=PORT,
            user=user,
            dbname=dbname,
            password=password,
            autocommit=True,
            row_factory=dict_row,
            options="-c TimeZone=UTC",
        )

    def admin(self) -> psycopg.Connection[dict[str, Any]]:
        return self.connect_as(db.ADMIN_ROLE, "postgres", self.admin_password)

    def developer(self, handle: str) -> Path:
        """*handle*'s password file, adding the developer on first use."""
        if handle not in self.passwords:
            with self.admin() as conn:
                made = admin.add_user(conn, handle, connect_as=self.connect_as)
            path = self.home / f"{handle}-auth"
            path.write_text(made.password + "\n")
            path.chmod(0o600)
            self.passwords[handle] = path
        return self.passwords[handle]

    def as_developer(self, handle: str, dbname: str | None = None) -> psycopg.Connection[Any]:
        password = self.developer(handle).read_text().strip()
        return self.connect_as(db.role_name(handle), dbname or db.database_name(handle), password)

    def server_toml(self, handle: str) -> str:
        """The ``[server]`` table of a developer's config."""
        return (
            f'[server]\nhost = "{self.socket_dir}"\nport = {PORT}\nuser = "{handle}"\n'
            f'password_file = "{self.developer(handle)}"\n'
        )

    def server(self, handle: str) -> Server:
        return Server(
            host=str(self.socket_dir),
            port=PORT,
            user=handle,
            password_file=self.developer(handle),
            sslmode="disable",
            sslrootcert=Path("/nonexistent"),
            connect_timeout=5,
        )


def pg_bin() -> Path:
    value = os.environ.get("KB_PG_BIN")
    if not value:
        pytest.exit("KB_PG_BIN is not set: run the tests inside nix develop", returncode=2)
    return Path(value)


@pytest.fixture(scope="session")
def pg_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[PgServer]:
    binaries = pg_bin()
    root = tmp_path_factory.mktemp("pg")
    data = root / "data"
    subprocess.run(
        [
            str(binaries / "initdb"),
            "-D",
            str(data),
            "-U",
            SUPERUSER,
            "--auth=trust",
            "--encoding=UTF8",
            "--locale-provider=builtin",
            "--builtin-locale=C.UTF-8",
            "--no-sync",
        ],
        check=True,
        capture_output=True,
    )
    # the superuser by trust; everyone else by password, as on the team server
    (data / "pg_hba.conf").write_text(f"local all {SUPERUSER} trust\nlocal all all scram-sha-256\n")
    log = root / "postgres.log"
    with log.open("wb") as fh:
        proc = subprocess.Popen(
            [
                str(binaries / "postgres"),
                "-D",
                str(data),
                "-k",
                str(root),
                "-p",
                str(PORT),
                "-c",
                "listen_addresses=",
                "-c",
                "fsync=off",
                "-c",
                "synchronous_commit=off",
                "-c",
                "full_page_writes=off",
            ],
            stdout=fh,
            stderr=subprocess.STDOUT,
        )
    server = PgServer(binaries, data, root, root, "admin-secret", {})
    try:
        _wait_for_start(proc, server, log)
        with server.superuser() as conn:
            admin.init_roles(conn, server.admin_password)
        with server.superuser("template1") as conn:
            admin.harden(conn)
        yield server
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        shutil.rmtree(root, ignore_errors=True)


def _wait_for_start(proc: subprocess.Popen[bytes], server: PgServer, log: Path) -> None:
    deadline = time.monotonic() + START_TIMEOUT
    while True:
        if proc.poll() is not None:
            pytest.fail(f"postgres exited with {proc.returncode}:\n{_tail(log)}")
        try:
            with server.superuser():
                return
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                proc.kill()
                pytest.fail(f"postgres did not start within {START_TIMEOUT}s:\n{_tail(log)}")
            time.sleep(0.1)


def _tail(log: Path) -> str:
    return log.read_text(errors="replace")[-4000:]


@pytest.fixture(scope="session")
def owner_conn(pg_server: PgServer) -> Iterator[psycopg.Connection[Any]]:
    """The CLI user's own connection to their database (autocommit), as the table owner."""
    with pg_server.as_developer(OWNER) as conn:
        yield conn


@pytest.fixture
def cli_env(pg_server: PgServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the CLI at the fixture server as `mark`: a config with only the [server] table."""
    config_file = tmp_path / "config.toml"
    config_file.write_text(pg_server.server_toml(OWNER))
    monkeypatch.setenv("KB_CONFIG", str(config_file))
    return config_file


SystemctlFaker = Callable[[str], Callable[[Call], Completed]]


@pytest.fixture
def fake_systemctl() -> SystemctlFaker:
    """``fake_systemctl(state)`` -> RecordingRunner handler: rc 0, ``is-active`` prints state."""

    def factory(state: str) -> Callable[[Call], Completed]:
        def handler(call: Call) -> Completed:
            out = state + "\n" if "is-active" in call.argv else ""
            return subprocess.CompletedProcess(list(call.argv), 0, out, "")

        return handler

    return factory


@dataclass(frozen=True)
class KbEnv:
    """A per-test CLI environment: its config file, the project path for scope `proj`, and the
    owner's connection to the database the CLI writes."""

    config_file: Path
    proj: Path
    home: Path
    conn: psycopg.Connection[Any]
    server: PgServer

    def sql(self, query: str, **params: Any) -> list[dict[str, Any]]:
        """Run *query* as the owner; the rows as dicts (none for a statement)."""
        cur = self.conn.execute(query, params or None)
        return cur.fetchall() if cur.description else []

    def value(self, query: str, **params: Any) -> Any:
        rows = self.sql(query, **params)
        return next(iter(rows[0].values())) if rows else None


def at_once(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, *args: str) -> None:
    """The CLI run twice at once with *args*, both let past *module*'s read *name* before either
    writes; where a lock keeps the second out, the first goes on alone after a second."""
    both = threading.Barrier(2)
    read = getattr(module, name)

    def held(*a: Any, **kw: Any) -> Any:
        found = read(*a, **kw)
        with contextlib.suppress(threading.BrokenBarrierError):
            both.wait(1)
        return found

    monkeypatch.setattr(module, name, held)
    ended: list[bool] = []

    def run() -> None:  # not CliRunner: it swaps sys.stdout, which the threads share
        main.main(list(args), standalone_mode=False)
        ended.append(True)

    workers = [threading.Thread(target=run) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
    assert ended == [True, True]


def present(row: dict[str, Any]) -> dict[str, Any]:
    """*row* without its NULL columns: a record as the tests read it, a field never written
    absent rather than None."""
    return {k: v for k, v in row.items() if v is not None}


def reset(conn: psycopg.Connection[Any]) -> None:
    """Every record, event, link, meta row and private scope gone, the counter back at its
    start."""
    conn.execute(
        "TRUNCATE records, events, links, postings, field_lengths, meta, private_scopes CASCADE"
    )
    conn.execute(
        "UPDATE counters SET value = %(v)s WHERE name = %(n)s",
        {"v": db.COUNTER_START, "n": db.COUNTER_NAME},
    )
    db.bootstrap_schema(conn)


@pytest.fixture
def kb_env(
    pg_server: PgServer,
    owner_conn: psycopg.Connection[Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> KbEnv:
    """Schema in place, no records, counter at 264, a config with scope `proj` (its
    .kb/tags.toml defines the area `demo`), today 2026-09-14."""
    reset(owner_conn)
    proj = tmp_path / "proj"
    (proj / ".kb").mkdir(parents=True)
    (proj / ".kb" / "tags.toml").write_text(f'[areas]\n{PROJECT_AREA} = "the demo module"\n')
    config_file = tmp_path / "config.toml"
    config_file.write_text(pg_server.server_toml(OWNER) + f'[scopes]\nproj = "{proj}"\n')
    monkeypatch.setenv("KB_CONFIG", str(config_file))
    monkeypatch.setenv("KB_TODAY", "2026-09-14")  # a plain Monday
    monkeypatch.delenv("KB_SESSION", raising=False)
    # The suite normally runs from an agent's own shell, which carries this one.
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.chdir(tmp_path)  # outside every scope path
    return KbEnv(config_file, proj, tmp_path, owner_conn, pg_server)
