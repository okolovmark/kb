"""Passwords on the team server: kb passwd changes your own, kb admin passwd resets a
developer's; both are generated, and neither lands in your own output by accident."""

import json
import re
import stat
from pathlib import Path

import psycopg
import pytest
from click.testing import CliRunner, Result

from conftest import KbEnv
from kb import admin, db
from kb.cli import main

PASSWORD = re.compile(r"\b[a-z2-9]{5}(?:-[a-z2-9]{5}){3}\b")


def kb(*args: str, code: int = 0) -> Result:
    result = CliRunner().invoke(main, list(args))
    assert result.exit_code == code, result.output
    return result


def admin_auth(env: KbEnv) -> str:
    path = env.home / "admin-auth"
    path.write_text(env.server.admin_password + "\n")
    return str(path)


def as_developer(env: KbEnv, handle: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the CLI at *handle*'s kb; returns their password file."""
    config = env.home / f"{handle}.toml"
    config.write_text(env.server.server_toml(handle))
    monkeypatch.setenv("KB_CONFIG", str(config))
    return env.server.developer(handle)


def logs_in(env: KbEnv, handle: str, password: str) -> bool:
    try:
        with env.server.connect_as(db.role_name(handle), db.database_name(handle), password):
            return True
    except psycopg.OperationalError:
        return False


def test_passwd_changes_your_own_and_never_prints_it(kb_env: KbEnv, monkeypatch) -> None:
    auth = as_developer(kb_env, "pia", monkeypatch)
    old = auth.read_text().strip()
    result = kb("passwd")
    new = auth.read_text().strip()
    assert new != old and PASSWORD.fullmatch(new)
    assert new not in result.output and PASSWORD.search(result.output) is None
    assert f"new password for kb_pia, written to {auth} (0600), not printed" in result.output
    assert "your other machines still have the old one" in result.output
    assert stat.S_IMODE(auth.stat().st_mode) == 0o600
    assert not auth.with_name(auth.name + ".new").exists()
    assert logs_in(kb_env, "pia", new) and not logs_in(kb_env, "pia", old)
    # kb works on with the file it wrote
    assert "(reachable)" in kb("status").output


def test_passwd_that_cannot_reach_the_server_keeps_both_files(kb_env: KbEnv, monkeypatch) -> None:
    """Nothing is known about the server: the old file stays and so does the staged one, and the
    next kb passwd that reaches the server settles it."""
    auth = as_developer(kb_env, "pia", monkeypatch)
    staged = auth.with_name(auth.name + ".new")
    before = auth.read_text()
    config = kb_env.home / "pia.toml"
    reachable = config.read_text()
    config.write_text(reachable.replace(f"port = {5432}", "port = 1"))
    result = kb("passwd", code=1)
    assert f"neither {auth} nor {staged} (from a kb passwd that did not finish)" in result.output
    assert auth.read_text() == before and staged.exists()
    config.write_text(reachable)
    settled = kb("passwd")
    assert "new password for kb_pia" in settled.output  # the staged one never reached the server
    assert not staged.exists() and logs_in(kb_env, "pia", auth.read_text().strip())


def test_passwd_adopts_a_password_the_server_took_before_the_answer_was_lost(
    kb_env: KbEnv, monkeypatch
) -> None:
    auth = as_developer(kb_env, "pia", monkeypatch)
    staged = auth.with_name(auth.name + ".new")
    real = admin.change_own_password

    def cut_off(conn, password: str) -> None:
        real(conn, password)
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(admin, "change_own_password", cut_off)
    result = kb("passwd")
    assert "new password for kb_pia, written to" in result.output
    new = auth.read_text().strip()
    assert not staged.exists() and logs_in(kb_env, "pia", new)
    # the process died between the server and the rename: the next run moves it in
    monkeypatch.setattr(admin, "change_own_password", real)
    with kb_env.server.superuser() as conn:
        conn.execute(
            f"ALTER ROLE kb_pia PASSWORD '{admin.scram_verifier('abcde-fghjk-mnpqr-stuvw')}'"
        )
    staged.write_text("abcde-fghjk-mnpqr-stuvw\n")
    adopted = kb("passwd")
    assert "an earlier kb passwd stopped after the server took its password" in adopted.output
    assert auth.read_text() == "abcde-fghjk-mnpqr-stuvw\n" and not staged.exists()
    assert PASSWORD.search(adopted.output) is None


def test_admin_passwd_resets_ends_the_sessions_and_prints_it_once(
    kb_env: KbEnv, monkeypatch
) -> None:
    old = kb_env.server.developer("quinn").read_text().strip()
    session = kb_env.server.as_developer("quinn")
    result = kb("admin", "--password-file", admin_auth(kb_env), "passwd", "quinn")
    (new,) = PASSWORD.findall(result.output)
    assert "new password for kb_quinn" in result.output
    assert "ended 1 open session" in result.output
    assert "Hand it over in person" in result.output
    with pytest.raises(psycopg.OperationalError):
        session.execute("SELECT 1")
    assert logs_in(kb_env, "quinn", new) and not logs_in(kb_env, "quinn", old)
    kb_env.server.developer("quinn").write_text(new + "\n")  # for any later test


def test_admin_passwd_out_writes_the_file_and_prints_nothing_of_it(kb_env: KbEnv) -> None:
    kb_env.server.developer("rosa")
    out = kb_env.home / "rosa.txt"
    result = kb(
        "--json",
        "admin",
        "--password-file",
        admin_auth(kb_env),
        "passwd",
        "rosa",
        "--out",
        str(out),
    )
    data = json.loads(result.stdout)
    assert data["password"] is None and data["file"] == str(out)
    assert PASSWORD.search(result.output) is None
    new = out.read_text().strip()
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert logs_in(kb_env, "rosa", new)
    kb_env.server.developer("rosa").write_text(new + "\n")
    nowhere = kb(
        "admin", "--password-file", admin_auth(kb_env), "passwd", "rosa",
        "--out", str(kb_env.home / "missing" / "x.txt"), code=2,
    )  # fmt: skip
    assert "--out: no directory" in nowhere.output
    assert logs_in(kb_env, "rosa", new)  # refused before anything changed
    taken = kb(
        "admin", "--password-file", admin_auth(kb_env), "passwd", "rosa", "--out", str(out), code=2
    )
    assert f"--out: {out} exists; name a new file" in taken.output
    link = kb_env.home / "rosa-link.txt"
    link.symlink_to(kb_env.home / "elsewhere.txt")
    linked = kb(
        "admin", "--password-file", admin_auth(kb_env), "passwd", "rosa", "--out", str(link), code=2
    )
    assert "--out:" in linked.output and not (kb_env.home / "elsewhere.txt").exists()
    assert logs_in(kb_env, "rosa", new)
    unknown = kb_env.home / "nobody.txt"
    kb(
        "admin", "--password-file", admin_auth(kb_env), "passwd", "nobody", "--out", str(unknown),
        code=1,
    )  # fmt: skip
    assert not unknown.exists()  # the file opened up front goes again when the reset fails


def test_admin_passwd_refuses_an_unknown_a_removed_and_your_own(kb_env: KbEnv) -> None:
    auth = admin_auth(kb_env)
    for group in ("admin", "team"):
        refused = kb("admin", "--password-file", auth, "passwd", group, code=1)
        assert f"kb_{group} is not a developer" in refused.output
    with kb_env.server.admin() as conn:  # the admin still logs in
        conn.execute("SELECT 1")
    unknown = kb("admin", "--password-file", auth, "passwd", "nobody", code=1)
    assert "no role kb_nobody: kb admin users lists the developers" in unknown.output
    kb_env.server.developer("sven")
    with kb_env.server.admin() as conn:
        admin.remove_user(conn, "sven")
    removed = kb("admin", "--password-file", auth, "passwd", "sven", code=1)
    assert "kb_sven cannot log in (removed)" in removed.output
    own = kb("admin", "--password-file", auth, "passwd", "mark", code=1)
    assert "that is you: kb passwd changes your own password" in own.output


def test_local_mode_has_no_password_and_no_team(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f'[server]\nhost = "{tmp_path}"\nuser = "mark"\nlocal = true\n')
    monkeypatch.setenv("KB_CONFIG", str(config))
    assert "local mode has no password" in kb("passwd", code=1).output
    assert "local mode has no team server to administer" in kb("admin", "users", code=1).output
    assert "local mode has no team server" in kb("search", "x", "--team", code=1).output
    assert "not ivan's" in kb("show", "ivan:300", code=1).output
    assert "not ivan's" in kb("search", "x", "--user", "ivan", code=1).output


def test_local_mode_needs_a_socket_directory(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "config.toml"
    config.write_text('[server]\nhost = "kb.example.invalid"\nuser = "mark"\nlocal = true\n')
    monkeypatch.setenv("KB_CONFIG", str(config))
    assert "server.local: kb's own PostgreSQL is reached through its socket" in (
        kb("status", code=1).output
    )
