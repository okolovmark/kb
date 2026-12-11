"""kb-setup: the [server] table of the config, the password and the copy of the server's
certificate, the schema on the server, the Claude Code plugin."""

import json
import stat
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from kb import db
from kb.config import load
from kb.setup import (
    claude_plugin_dir,
    main,
    register_claude_plugin,
    set_server_keys,
)


def setup(*args: str, code: int = 0, stdin: str | None = None):
    result = CliRunner().invoke(main, list(args), input=stdin)
    assert result.exit_code == code, result.output
    return result


def test_set_server_keys_keeps_every_other_line() -> None:
    text = (
        '# mine\n[general]\ntimezone = "UTC"\n\n[server]   # the team\nport = 5433\n\n'
        '[backup]\ndir = "/b"\n'
    )
    new = set_server_keys(text, {"host": "kb.example.invalid", "user": "mark", "port": 5432})
    assert new.startswith('# mine\n[general]\ntimezone = "UTC"\n\n[server]   # the team\n')
    data = tomllib.loads(new)
    assert data["server"] == {"host": "kb.example.invalid", "user": "mark", "port": 5432}
    assert data["backup"] == {"dir": "/b"} and new.endswith('[backup]\ndir = "/b"\n')
    assert set_server_keys(new, {"host": "kb.example.invalid"}) == new
    # no [server] table yet: one is appended
    added = set_server_keys('[general]\ntimezone = "UTC"\n', {"host": "h", "user": "u"})
    assert tomllib.loads(added)["server"] == {"host": "h", "user": "u"}
    assert tomllib.loads(set_server_keys("", {"user": "u"})) == {"server": {"user": "u"}}


def test_dry_run_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_CONFIG", str(tmp_path / ".config" / "kb" / "config.toml"))
    out = setup(
        "--dry-run",
        "--home",
        str(tmp_path),
        "--host",
        "kb.example.invalid",
        "--user",
        "mark",
        "--no-claude-plugin",
    ).output
    assert "(would change)" in out
    assert "server:   kb.example.invalid:5432" in out
    assert "user:     kb_mark" in out
    assert not (tmp_path / ".config").exists()


def test_home_requires_dry_run(tmp_path: Path) -> None:
    result = setup("--home", str(tmp_path), code=2)
    assert "--home is only valid together with --dry-run" in result.output


def test_a_first_run_needs_host_and_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("HOME", str(tmp_path))
    result = setup("--no-claude-plugin", code=2)
    assert "first run: kb-setup --host HOST --user HANDLE" in result.output
    assert "not a handle" in setup("--host", "h", "--user", "Mark", code=1).output


def test_a_tcp_server_needs_the_ca_certificate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KB_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("HOME", str(tmp_path))
    result = setup("--host", "kb.example.invalid", "--user", "mark", "--no-claude-plugin", code=1)
    assert "server.crt: the copy of the server's certificate the admin hands over" in result.output
    assert "--sslrootcert FILE" in result.output
    junk = tmp_path / "junk.crt"
    junk.write_text("not a certificate")
    refused = setup("--sslrootcert", str(junk), "--no-claude-plugin", code=1)
    assert "is not a PEM certificate" in refused.output


def test_setup_connects_writes_the_password_and_bootstraps(
    pg_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A developer the admin added: kb-setup takes the password once (0600), writes [server],
    puts the schema in place and says what it found; a second run asks for nothing."""
    with pg_server.admin() as conn:
        from kb import admin  # noqa: PLC0415

        made = admin.add_user(conn, "olga", connect_as=pg_server.connect_as)
    home = tmp_path
    config = home / ".config" / "kb" / "config.toml"
    monkeypatch.setenv("KB_CONFIG", str(config))
    monkeypatch.setenv("HOME", str(home))
    socket = str(pg_server.socket_dir)
    first = setup(
        "--host",
        socket,
        "--user",
        "olga",
        "--password-stdin",
        "--no-claude-plugin",
        stdin=made.password + "\n",
    )
    assert f"config:   {config} (written)" in first.output
    assert "database: kb_olga as kb_olga" in first.output
    assert f"records:  0   counter: {db.COUNTER_START}" in first.output
    assert "olga" in first.output.split("team:")[1]
    auth = home / ".config" / "kb" / "pg-auth"
    assert auth.read_text() == made.password + "\n"
    assert stat.S_IMODE(auth.stat().st_mode) == 0o600
    cfg = load(path=config, home=home)
    assert (cfg.server.host, cfg.server.user) == (socket, "olga")
    again = setup("--no-claude-plugin")
    assert "(written)" not in again.output
    # the old Neo4j unit, when it is still installed, is named with the way out
    unit = home / ".config" / "systemd" / "user" / "neo4j-kb.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\n")
    assert "the old neo4j-kb.service is still installed" in setup("--no-claude-plugin").output


def test_a_wrong_password_is_one_error(pg_server, tmp_path: Path, monkeypatch) -> None:
    pg_server.developer("ivan")
    monkeypatch.setenv("KB_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("HOME", str(tmp_path))
    result = setup(
        "--host",
        str(pg_server.socket_dir),
        "--user",
        "ivan",
        "--password-stdin",
        "--no-claude-plugin",
        stdin="wrong\n",
        code=1,
    )
    assert 'password authentication failed for user "kb_ivan"' in result.output
    assert result.output.count("\n") == 1


PROFILE_PLUGIN = "~/.nix-profile/share/kb/claude-plugin"


def _plugin(folder: Path) -> Path:
    (folder / ".claude-plugin").mkdir(parents=True)
    (folder / ".claude-plugin" / "plugin.json").write_text("{}")
    return folder


def test_claude_plugin_dir_prefers_the_profile_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KB_PLUGIN_DIR", raising=False)
    assert claude_plugin_dir(tmp_path) is None
    own = _plugin(tmp_path / "store" / "share" / "kb" / "claude-plugin")
    monkeypatch.setenv("KB_PLUGIN_DIR", str(own))
    assert claude_plugin_dir(tmp_path) == str(own)
    _plugin(tmp_path / ".nix-profile" / "share" / "kb" / "claude-plugin")
    assert claude_plugin_dir(tmp_path) == PROFILE_PLUGIN


def test_register_claude_plugin_keeps_other_keys_and_folders_and_replaces_an_old_kb(
    tmp_path: Path,
) -> None:
    (tmp_path / ".claude").mkdir()
    settings = tmp_path / ".claude" / "settings.json"
    old_kb = "/nix/store/abc-kb-0.1.0/share/kb/claude-plugin"
    settings.write_text(
        json.dumps(
            {"model": "opus", "env": {"FOO": "1", "CLAUDE_CODE_PLUGIN_DIRS": f"/x/mine:{old_kb}"}}
        )
    )
    assert register_claude_plugin(tmp_path, PROFILE_PLUGIN).startswith("added")
    data = json.loads(settings.read_text())
    assert data["model"] == "opus"
    assert data["env"]["FOO"] == "1"
    assert data["env"]["CLAUDE_CODE_PLUGIN_DIRS"] == f"/x/mine:{PROFILE_PLUGIN}"

    written = settings.read_text()
    assert register_claude_plugin(tmp_path, PROFILE_PLUGIN).startswith("registered")
    assert settings.read_text() == written


def test_register_claude_plugin_creates_settings_and_dry_run_writes_nothing(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    settings = tmp_path / ".claude" / "settings.json"
    assert register_claude_plugin(tmp_path, PROFILE_PLUGIN, dry_run=True).startswith("would add")
    assert not settings.exists()
    assert register_claude_plugin(tmp_path, PROFILE_PLUGIN).startswith("added")
    assert json.loads(settings.read_text()) == {"env": {"CLAUDE_CODE_PLUGIN_DIRS": PROFILE_PLUGIN}}


def test_register_claude_plugin_leaves_a_missing_claude_or_a_broken_file_alone(
    tmp_path: Path,
) -> None:
    assert register_claude_plugin(tmp_path, PROFILE_PLUGIN).startswith("skipped: no ~/.claude")
    (tmp_path / ".claude").mkdir()
    settings = tmp_path / ".claude" / "settings.json"
    for broken in ("{ not json", "[1, 2]", '{"env": "x"}'):
        settings.write_text(broken)
        assert register_claude_plugin(tmp_path, PROFILE_PLUGIN).startswith("skipped:")
        assert settings.read_text() == broken
