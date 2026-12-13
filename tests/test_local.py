"""Local mode: kb-setup --local gives kb its own PostgreSQL on this machine, and a kb moves
between the team server and a local one with kb backup / kb restore (docs/adr/0015).

The tests run initdb and PostgreSQL for real; systemctl is faked, and its `enable --now` starts
PostgreSQL the way the unit's `kb postgres` would.
"""

import json
import shutil
import signal
import stat
import subprocess
import tempfile
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from psycopg.rows import dict_row

from conftest import KbEnv, with_area
from kb import db, local, setup
from kb.cli import main
from kb.runner import Call, Completed, RecordingRunner, SubprocessRunner


def kb(*args: str, code: int = 0) -> Result:
    result = CliRunner().invoke(main, with_area(list(args)))
    assert result.exit_code == code, result.output
    return result


def kb_json(*args: str) -> dict:
    return json.loads(kb("--json", *args).stdout)


def kb_setup(*args: str, code: int = 0) -> Result:
    result = CliRunner().invoke(setup.main, [*args, "--no-claude-plugin"])
    assert result.exit_code == code, result.output
    return result


@dataclass
class Machine:
    """A home of its own, short enough for a socket path, with a fake systemctl that runs the
    local PostgreSQL as the unit would."""

    home: Path
    runner: RecordingRunner = field(default_factory=RecordingRunner)
    procs: list[subprocess.Popen[bytes]] = field(default_factory=list)

    @property
    def config(self) -> Path:
        return self.home / ".config" / "kb" / "config.toml"

    def systemctl(self) -> list[tuple[str, ...]]:
        return [c.argv for c in self.runner.calls if c.argv[0] == "systemctl"]

    def handle(self, call: Call) -> Completed:
        if call.argv[0] != "systemctl":
            return SubprocessRunner().run(
                call.argv, env=call.env or None, check=False, capture=True
            )
        if "restart" in call.argv and self.procs:
            proc = self.procs.pop()
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=30)
        if ("enable" in call.argv or "restart" in call.argv) and not self.procs:
            paths = local.paths(self.home)
            argv = local.serve_argv(paths, local.major(SubprocessRunner()))
            log = (self.home / "postgres.log").open("ab")
            self.procs.append(subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT))
        return subprocess.CompletedProcess(list(call.argv), 0, "", "")


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch) -> Iterator[Machine]:
    home = Path(tempfile.mkdtemp(prefix="kb", dir="/tmp"))
    # kb installed into the profile, as docs/install.md has it: the unit names this link
    (home / ".nix-profile" / "bin").mkdir(parents=True)
    (home / ".nix-profile" / "bin" / "kb").write_text("")
    box = Machine(home)
    box.runner.handler = box.handle
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KB_CONFIG", str(box.config))
    monkeypatch.setattr(setup, "RUNNER", box.runner)
    try:
        yield box
    finally:
        for proc in box.procs:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        shutil.rmtree(home, ignore_errors=True)


def test_setup_local_makes_its_own_postgres_and_kb_works_on_it(machine: Machine) -> None:
    first = kb_setup("--local", "--user", "mark").output
    root = machine.home / ".local" / "share" / "kb" / "postgres"
    unit = machine.home / ".config" / "systemd" / "user" / local.UNIT
    assert f"mode:     local, made {root / '18'} (PostgreSQL 18)" in first
    assert f"mode:     local, wrote {unit}" in first
    assert "mode:     local, made role kb_mark" in first
    assert "mode:     local, made database kb_mark" in first
    assert "team:     - (local mode: no team)" in first
    assert "note:" not in first
    server = tomllib.loads(machine.config.read_text())["server"]
    assert (server["host"], server["port"], server["user"], server["local"]) == (
        str(root),
        5432,
        "mark",
        True,
    )
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    (start,) = [line for line in unit.read_text().splitlines() if line.startswith("ExecStart=")]
    assert start == f"ExecStart={machine.home}/.nix-profile/bin/kb postgres"
    assert "warning" not in first
    ident = (root / "18" / "pg_ident.conf").read_text()
    assert f"kb {local.os_user()} kb_mark" in ident
    assert (root / "18" / "pg_hba.conf").read_text().splitlines()[1] == "local all all peer map=kb"
    assert machine.systemctl() == [
        ("systemctl", "--user", "daemon-reload"),
        ("systemctl", "--user", "enable", "--now", local.UNIT),
    ]
    # kb on it: no password file, no TLS
    assert not (machine.home / ".config" / "kb" / "pg-auth").exists()
    added = kb_json("add", "A thought of my own", "--kind", "note", "--scope", "personal")
    assert kb_json("show", str(added["id"]))["title"] == "A thought of my own"
    status = kb("status").output
    assert "(reachable)" in status and "team:         - (local mode: no team)" in status
    # again: nothing to make, the unit as it was, the record still there
    again = kb_setup("--local").output
    assert "mode:     local, kb-local-postgresql.service running" in again
    assert "made" not in again and "wrote" not in again
    assert machine.systemctl()[2:] == [("systemctl", "--user", "enable", "--now", local.UNIT)]
    assert "records:  1" in again
    # another handle: let in instead, PostgreSQL restarted to read it, a database of its own
    other = kb_setup("--local", "--user", "olga").output
    assert f"mode:     local, restarted {local.UNIT}: olga is the one let in now" in other
    assert "mode:     local, made role kb_olga" in other and "records:  0" in other
    assert machine.systemctl()[3:] == [
        ("systemctl", "--user", "enable", "--now", local.UNIT),
        ("systemctl", "--user", "restart", local.UNIT),
    ]
    assert f"kb {local.os_user()} kb_olga" in (root / "18" / "pg_ident.conf").read_text()


def test_the_unit_stops_postgres_fast_and_gives_up_on_a_missing_cluster() -> None:
    text = local.unit_text("/home/u/.nix-profile/bin/kb")
    lines = text.splitlines()
    assert "ExecStart=/home/u/.nix-profile/bin/kb postgres" in lines
    assert {"KillMode=mixed", "KillSignal=SIGINT", "RestartPreventExitStatus=78"} <= set(lines)
    assert "ExecReload" not in text


def test_a_unit_naming_a_store_path_is_warned_about(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(local.shutil, "which", lambda _name: "/nix/store/abc-kb-1.0.0/bin/kb")
    kb_path, warning = local.kb_command(tmp_path)
    assert kb_path == "/nix/store/abc-kb-1.0.0/bin/kb"
    assert warning is not None and "which a garbage collection removes" in warning
    link = tmp_path / ".nix-profile" / "bin" / "kb"
    link.parent.mkdir(parents=True)
    link.write_text("")
    assert local.kb_command(tmp_path) == (str(link), None)


def test_setup_local_takes_the_login_name_and_no_team_flags(machine: Machine) -> None:
    for flag in (("--host", "kb.example.invalid"), ("--port", "5433"), ("--password-stdin",)):
        refused = kb_setup("--local", *flag, code=2).output
        assert f"--local takes no {flag[0]}" in refused
    dry = kb_setup("--local", "--dry-run").output
    if db.HANDLE_RE.fullmatch(local.os_user()):
        assert f"user:     kb_{local.os_user()}" in dry
    assert f"mode:     local ({local.UNIT}, no password, no TLS)" in dry
    assert not machine.config.exists()


def test_a_cluster_of_another_major_is_named_with_the_way_out(tmp_path: Path) -> None:
    paths = local.Paths(tmp_path)
    with pytest.raises(local.LocalError, match=r"no local PostgreSQL in .*: run kb-setup --local"):
        local.serve_check(paths, "18")
    (tmp_path / "17").mkdir()
    (tmp_path / "17" / "PG_VERSION").write_text("17\n")
    with pytest.raises(local.LocalError, match="is PostgreSQL 17 and this kb runs 18: take a kb"):
        local.serve_check(paths, "18")
    with pytest.raises(local.LocalError, match="is PostgreSQL 17 and this kb runs 18"):
        local.init_cluster(RecordingRunner(), paths, "18", "mark")


def test_a_socket_path_too_long_is_refused(tmp_path: Path) -> None:
    with pytest.raises(local.LocalError, match="longer than a unix socket path may be"):
        local.check_socket_path(local.Paths(tmp_path / ("x" * 120)))


def test_kb_postgres_runs_the_cluster_of_this_kb(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ran: list[list[str]] = []
    monkeypatch.setattr("kb.cli.os.execvp", lambda _file, argv: ran.append(argv))
    assert "run kb-setup --local" in kb("postgres", code=local.EXIT_NO_CLUSTER).output
    data = tmp_path / ".local" / "share" / "kb" / "postgres" / "18"
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text("18\n")
    kb("postgres")
    (argv,) = ran
    assert argv[0].endswith("/postgres")
    assert argv[1:] == [
        "-D", str(data), "-k", str(data.parent),
        "-c", "listen_addresses=", "-c", "unix_socket_permissions=0700",
    ]  # fmt: skip


def counts(conn) -> dict[str, int]:
    return {
        table: conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]
        for table in ("records", "events", "links", "postings")
    }


def test_a_kb_moves_from_the_team_to_local_and_back(
    kb_env: KbEnv, machine: Machine, monkeypatch
) -> None:
    """kb backup on the team server, kb restore into a local kb, and the same the other way into
    a new developer's empty database; the team's policies stay where there is a team."""
    team_config = kb_env.config_file
    team_config.write_text(team_config.read_text() + f'[backup]\ndir = "{kb_env.home / "b"}"\n')
    monkeypatch.setenv("KB_CONFIG", str(team_config))
    note = kb_json("add", "A project note", "--kind", "note", "--scope", "proj", "--tag", "demo")
    mine = kb_json("add", "Mine alone", "--kind", "note", "--scope", "personal")
    task = kb_json("add", "Ship it", "--scope", "proj", "--tag", "demo")
    kb("link", str(task["id"]), "RELATED", str(note["id"]))
    before = counts(kb_env.conn)
    dump = Path(kb_json("backup")["file"])

    monkeypatch.setenv("KB_CONFIG", str(machine.config))
    kb_setup("--local", "--user", "mark")
    kb("restore", str(dump))
    with local.superuser(local.paths(machine.home), "kb_mark") as conn:
        conn.row_factory = dict_row
        assert counts(conn) == before
        assert conn.execute("SELECT count(*) AS n FROM pg_policies").fetchone()["n"] == 0
    assert kb_json("show", str(mine["id"]))["title"] == "Mine alone"
    hits = kb_json("search", "project note")["hits"]
    assert [h["id"] for h in hits] == [note["id"]]
    assert "schema:       ok" in kb("status").output
    back = Path(kb_json("backup")["file"])

    kb_env.server.developer("tess")
    tess_config = kb_env.home / "tess.toml"
    tess_config.write_text(
        kb_env.server.server_toml("tess") + f'[backup]\ndir = "{kb_env.home / "tb"}"\n'
    )
    monkeypatch.setenv("KB_CONFIG", str(tess_config))
    kb("restore", str(back))
    with kb_env.server.as_developer("tess") as conn:
        assert counts(conn) == before
        policies = conn.execute("SELECT count(*) AS n FROM pg_policies").fetchone()["n"]
    assert policies == len(db.POLICIES)
    with kb_env.server.as_developer("ivan", "kb_tess") as conn:
        seen = [r["title"] for r in conn.execute("SELECT title FROM records ORDER BY id")]
    assert seen == ["A project note", "Ship it"]


def test_a_restore_that_fails_before_the_load_reports_its_own_error(kb_env: KbEnv) -> None:
    from kb.cli import App  # noqa: PLC0415

    dump = kb_env.home / "ok.dump"
    dump.write_bytes(b"PGDMP")

    def failing(call: Call) -> Completed:
        return subprocess.CompletedProcess(list(call.argv), 3, "", "pg_dump: error: boom")

    result = CliRunner().invoke(
        main, ["restore", str(dump)], obj=App(runner=RecordingRunner(failing), home=kb_env.home)
    )
    assert result.exit_code == 1
    assert "pg_dump --format=custom" in result.output and "exit code 3" in result.output
    assert "read access is not back" not in result.output
    assert kb_env.value("SELECT count(*) FROM pg_policies") == len(db.POLICIES)


def test_a_failed_restore_puts_the_team_s_policies_back(kb_env: KbEnv) -> None:
    broken = kb_env.home / "broken.dump"
    broken.write_bytes(b"PGDMP but nothing a restore can read")
    kb_env.config_file.write_text(
        kb_env.config_file.read_text() + f'[backup]\ndir = "{kb_env.home / "b"}"\n'
    )
    assert kb("restore", str(broken), code=1).output.startswith("pre-restore dump: ")
    assert kb_env.value("SELECT count(*) FROM pg_policies") == len(db.POLICIES)
