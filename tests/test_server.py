"""kb-server on a temp directory: init renders what a box gets, a PostgreSQL started on it takes
TLS connections from the configured networks only, the roles, the nightly backup, the health
check and its alerts. The box's units are in server/; here everything runs as the test's user."""

import datetime as dt
import email
import getpass
import json
import os
import socket
import socketserver
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psycopg
import pytest
from click.testing import CliRunner

from kb import admin, db, server


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class Webhook:
    url: str
    received: list[tuple[str, bytes]]


@pytest.fixture
def webhook() -> Iterator[Webhook]:
    received: list[tuple[str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            received.append((self.headers["Content-Type"], self.rfile.read(length)))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield Webhook(f"http://127.0.0.1:{httpd.server_address[1]}/kb", received)
    httpd.shutdown()


def write_config(root: Path, port: int, alert_url: str, networks: list[str]) -> Path:
    path = root / "server.toml"
    path.write_text(
        f'names = ["localhost", "127.0.0.1"]\nnetworks = {json.dumps(networks)}\nport = {port}\n'
        f'alert_url = "{alert_url}"\nbackup_dir = "{root / "backups"}"\n'
        f'data_dir = "{root / "pg" / "18"}"\nstate_dir = "{root / "state"}"\n'
        f'socket_dir = "{root / "sock"}"\nsuperuser = "{getpass.getuser()}"\nmin_free_mb = 1\n'
    )
    return path


@dataclass
class Box:
    config: Path
    cfg: server.ServerConfig
    proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        log = self.cfg.state_dir / "postgres.log"
        self.proc = subprocess.Popen(
            [server.pg_bin("postgres"), "-c", f"config_file={self.cfg.conf_file}"],
            stdout=log.open("ab"),
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            ready = subprocess.run(
                [
                    server.pg_bin("pg_isready"),
                    "-q",
                    "-h",
                    str(self.cfg.socket_dir),
                    "-p",
                    str(self.cfg.port),
                ],
                check=False,
            )
            if ready.returncode == 0:
                return
            assert self.proc.poll() is None, log.read_text()[-3000:]
            time.sleep(0.1)
        pytest.fail("postgres did not start:\n" + log.read_text()[-3000:])

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait(timeout=30)
            self.proc = None

    def reload(self) -> None:
        assert self.proc is not None
        self.proc.send_signal(1)  # SIGHUP: pg_hba.conf read again
        time.sleep(0.5)

    def tls(
        self, user: str, password: str, host: str = "localhost", **extra: str
    ) -> psycopg.Connection:
        params = {
            "host": host,
            "port": self.cfg.port,
            "user": user,
            "dbname": "postgres",
            "password": password,
            "sslmode": "verify-full",
            "sslrootcert": str(self.cfg.tls_dir / "server.crt"),
            "connect_timeout": 5,
            "autocommit": True,
        } | extra
        return psycopg.connect(**params)


@pytest.fixture
def box(tmp_path: Path, webhook: Webhook) -> Iterator[Box]:
    config = write_config(tmp_path, free_port(), webhook.url, ["127.0.0.1/32"])
    cfg = server.load_config(config)
    done = server.init(cfg, config)
    assert any(line.startswith("initialised ") for line in done)
    assert any(line.startswith("made the server certificate for ") for line in done)
    made = Box(config, cfg)
    made.start()
    yield made
    made.stop()


def test_init_is_idempotent_and_renders_the_box(box: Box) -> None:
    cfg = box.cfg
    assert server.init(cfg, box.config) == []
    hba = cfg.hba_file.read_text()
    assert f"local     all  {cfg.superuser}" in hba and "peer" in hba
    lines = [line for line in hba.splitlines() if not line.startswith("#")]
    assert lines[2:4] == [
        "hostnossl all  all        0.0.0.0/0            reject",
        "hostnossl all  all        ::/0                 reject",
    ]
    # TLS from the configured networks, and nothing else: no line, no connection
    assert lines[4:] == ["hostssl   all  all        127.0.0.1/32         scram-sha-256"]
    assert "\nhost     all  all        127.0.0.1" not in hba  # no plain-text network line
    conf = cfg.conf_file.read_text()
    assert "ssl = on" in conf and "password_encryption = 'scram-sha-256'" in conf
    assert f"port = {cfg.port}" in conf
    assert oct((cfg.tls_dir / "server.key").stat().st_mode & 0o777) == "0o600"
    assert sorted(p.name for p in cfg.tls_dir.iterdir()) == ["server.crt", "server.key"]
    assert server.cert_names(cfg.tls_dir / "server.crt") == "DNS:localhost,IP:127.0.0.1"
    # self-signed, about ten years: the certificate is its own trust anchor
    assert not server.expires_within(cfg.tls_dir / "server.crt", 9 * 365)
    assert len(db.read_password(cfg.admin_password_file)) == 23
    # a new name: a new certificate, and a line saying every client needs the copy
    old = (cfg.tls_dir / "server.crt").read_bytes()
    renamed = server.ServerConfig(**{**cfg.__dict__, "names": ("localhost", "kb.example.invalid")})
    (line,) = server.init(renamed, box.config)
    assert line.startswith("made the server certificate for DNS:localhost,DNS:kb.example.invalid")
    assert "every client needs this copy" in line
    assert (cfg.tls_dir / "server.crt").read_bytes() != old
    # renewing by hand: the same names, a new pair
    again = CliRunner().invoke(server.main, ["--config", str(box.config), "renew-cert"])
    assert again.exit_code == 0 and "made the server certificate for" in again.output


def test_tls_only_from_the_configured_networks(box: Box) -> None:
    cfg = box.cfg
    assert server.roles(cfg)[0] == "created role kb_team"
    password = db.read_password(cfg.admin_password_file)
    with box.tls(db.ADMIN_ROLE, password) as conn:
        assert conn.execute(
            "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
        ).fetchone() == (True,)
    with box.tls(db.ADMIN_ROLE, password, host="127.0.0.1"):
        pass  # the address is in the certificate too
    with pytest.raises(psycopg.OperationalError, match=r"no encryption|reject"):
        box.tls(db.ADMIN_ROLE, password, sslmode="disable")
    with pytest.raises(psycopg.OperationalError, match="password authentication failed"):
        box.tls(db.ADMIN_ROLE, "wrong")
    # a network that is not the client's: refused, TLS or not
    other = server.ServerConfig(**{**cfg.__dict__, "networks": ("10.99.0.0/24",)})
    cfg.hba_file.write_text(server.render_hba(other, box.config))
    box.reload()
    with pytest.raises(psycopg.OperationalError, match=r"rejects connection|no pg_hba\.conf entry"):
        box.tls(db.ADMIN_ROLE, password)
    server.init(cfg, box.config)
    box.reload()
    assert server.roles(cfg) == []  # in place; the password is not set again


def test_a_developer_over_tls_end_to_end(box: Box) -> None:
    """add-user over TLS, as kb admin does from the admin's machine; the developer then connects
    with verify-full and owns their database."""
    cfg = box.cfg
    server.roles(cfg)
    password = db.read_password(cfg.admin_password_file)

    def connect_as(user: str, dbname: str, pw: str) -> psycopg.Connection:
        return box.tls(user, pw, dbname=dbname)

    with box.tls(db.ADMIN_ROLE, password) as conn:
        made = admin.add_user(conn, "zoe", connect_as=connect_as)
    with box.tls("kb_zoe", made.password, dbname="kb_zoe") as conn:
        conn.execute(
            "INSERT INTO records (id, kind, scope, title, created_at, updated_at) "
            "VALUES (1, 'note', 'proj', 'over TLS', now(), now())"
        )
        assert conn.execute("SELECT count(*) FROM postings").fetchone() == (2,)


def test_roles_puts_a_restored_database_s_access_back(box: Box) -> None:
    """A kb database restored by hand (createdb, pg_restore) starts with PostgreSQL's defaults:
    CONNECT for everyone, large objects for everyone; kb-server roles takes both back."""
    cfg = box.cfg
    server.roles(cfg)
    with server.superuser_connection(cfg) as conn:
        conn.execute("CREATE DATABASE kb_restored TEMPLATE template0")
    done = server.roles(cfg)
    assert "kb_restored: CONNECT for kb_team only" in done
    assert "large objects: none but a superuser's in kb_restored" in done
    with server.superuser_connection(cfg) as conn:
        row = conn.execute(
            "SELECT has_database_privilege('public', 'kb_restored', 'CONNECT') AS p, "
            "has_database_privilege('kb_team', 'kb_restored', 'CONNECT') AS t"
        ).fetchone()
    assert row == {"p": False, "t": True}
    assert server.roles(cfg) == []


def test_the_certificate_copy_goes_from_add_user_to_kb_setup(
    box: Box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decided flow: the admin, connected over TLS against their copy of the server's
    certificate, adds a developer; the password and the copy go over in person; kb-setup takes
    both and connects with verify-full. Nothing is fetched from the server on the way."""
    from kb.cli import main as kb_main  # noqa: PLC0415
    from kb.setup import main as setup_main  # noqa: PLC0415

    cfg = box.cfg
    server.roles(cfg)
    admin_home = tmp_path / "admin"
    (admin_home / ".config" / "kb").mkdir(parents=True)
    admin_copy = admin_home / ".config" / "kb" / "server.crt"
    admin_copy.write_bytes((cfg.tls_dir / "server.crt").read_bytes())
    admin_auth = admin_home / ".config" / "kb" / "admin-auth"
    admin_auth.write_text(db.read_password(cfg.admin_password_file) + "\n")
    admin_config = admin_home / "config.toml"
    admin_config.write_text(
        f'[server]\nhost = "localhost"\nport = {cfg.port}\nsslrootcert = "{admin_copy}"\n'
    )
    monkeypatch.setenv("KB_CONFIG", str(admin_config))
    handed = tmp_path / "for-zed.crt"
    added = CliRunner().invoke(
        kb_main,
        ["--json", "admin", "--password-file", str(admin_auth), "add-user", "zed",
         "--cert-out", str(handed)],
    )  # fmt: skip
    assert added.exit_code == 0, added.output
    made = json.loads(added.stdout)
    assert handed.read_text() == admin_copy.read_text() == made["certificate"]
    assert made["certificate_sha256"] == db.fingerprint(made["certificate"])
    shown = CliRunner().invoke(kb_main, ["admin", "--password-file", str(admin_auth), "users"])
    assert "kb_zed" in shown.output
    # zed's machine: nothing but the handle, the password and the copy
    zed_home = tmp_path / "zed"
    zed_home.mkdir()
    monkeypatch.setenv("HOME", str(zed_home))
    monkeypatch.setenv("KB_CONFIG", str(zed_home / ".config" / "kb" / "config.toml"))
    ran = CliRunner().invoke(
        setup_main,
        ["--host", "localhost", "--user", "zed", "--port", str(cfg.port), "--sslrootcert",
         str(handed), "--password-stdin", "--no-claude-plugin"],
        input=made["password"] + "\n",
    )  # fmt: skip
    assert ran.exit_code == 0, ran.output
    assert f"sha256 {made['certificate_sha256']}" in ran.output
    assert "database: kb_zed as kb_zed" in ran.output
    status = CliRunner().invoke(kb_main, ["--json", "status"])
    assert json.loads(status.stdout)["reachable"] is True
    # a copy of another certificate is refused at once, by verify-full
    other = tmp_path / "other"
    other_cfg = server.ServerConfig(**{**cfg.__dict__, "state_dir": other})
    server.make_dir(other_cfg, other, 0o750, group_read=True)
    server.ensure_tls(other_cfg)
    (zed_home / ".config" / "kb" / "server.crt").write_bytes(
        (other / "tls" / "server.crt").read_bytes()
    )
    refused = CliRunner().invoke(kb_main, ["status"])
    assert refused.exit_code == 1 and "certificate verify failed" in refused.output


def test_the_nightly_backup_holds_every_kb_and_the_roles(box: Box) -> None:
    cfg = box.cfg
    server.roles(cfg)
    with server.superuser_connection(cfg) as conn:
        made = admin.add_user(
            conn,
            "yan",
            connect_as=lambda u, d, p: psycopg.connect(
                host=str(cfg.socket_dir),
                port=cfg.port,
                user=u,
                dbname=d,
                password=p,
                autocommit=True,
            ),
        )
    assert made.database == "kb_yan"
    old = cfg.backup_dir / "2026-01-01"
    old.mkdir()
    keep = cfg.backup_dir / "notes"  # not a dated directory: never touched
    keep.mkdir()
    target, removed = server.backup(cfg, dt.date(2026, 12, 11))
    assert target == cfg.backup_dir / "2026-12-11"
    assert sorted(p.name for p in target.iterdir()) == ["globals.sql", "kb_yan.dump"]
    assert (target / "kb_yan.dump").read_bytes().startswith(b"PGDMP")
    globals_sql = (target / "globals.sql").read_text()
    assert "CREATE ROLE kb_yan" in globals_sql and "SCRAM-SHA-256$" in globals_sql
    assert removed == ["2026-01-01"] and keep.exists()
    again, _ = server.backup(cfg, dt.date(2026, 12, 11))  # the same night twice: replaced
    assert again == target and not list(cfg.backup_dir.glob(".*partial"))


def test_check_alerts_once_per_change(box: Box, webhook: Webhook) -> None:
    cfg = box.cfg
    server.backup(cfg, dt.date.today())
    assert server.problems(cfg) == []
    assert server.check(cfg, "kb.example.invalid") == ([], None)
    assert webhook.received == []
    box.stop()
    found, message = server.check(cfg, "kb.example.invalid")
    assert found == ["PostgreSQL does not answer"]
    assert message == "kb server kb.example.invalid: PostgreSQL does not answer"
    assert webhook.received == [("text/plain; charset=utf-8", message.encode())]
    assert server.check(cfg, "kb.example.invalid") == (found, None)  # said once
    box.start()
    assert (
        server.check(cfg, "kb.example.invalid")[1] == "kb server kb.example.invalid: all well again"
    )
    assert len(webhook.received) == 2


def test_check_names_an_old_backup_and_a_full_disk(box: Box) -> None:
    cfg = box.cfg
    assert server.problems(cfg, now=time.time() + 2 * 86400) == ["no backup yet"]
    target, _ = server.backup(cfg, dt.date.today())
    os.utime(target, (time.time() - 30 * 3600,) * 2)
    assert server.problems(cfg) == ["the last backup is 30 h old"]
    full = server.ServerConfig(**{**cfg.__dict__, "min_free_mb": 10**12})
    assert server.problems(full)[0].endswith(f"(limit {10**12} MB)")


def test_alert_formats_and_the_cli(box: Box, webhook: Webhook) -> None:
    slack = server.ServerConfig(**{**box.cfg.__dict__, "alert_format": "slack"})
    assert server.send_alert(slack, "hello")
    assert webhook.received[-1] == ("application/json", json.dumps({"text": "hello"}).encode())
    result = CliRunner().invoke(
        server.main, ["--config", str(box.config), "alert", "unit x failed"]
    )
    assert result.exit_code == 0, result.output
    assert webhook.received[-1][1] == b"kb server localhost: unit x failed"
    nowhere = server.ServerConfig(**{**box.cfg.__dict__, "alert_url": ""})
    assert server.send_alert(nowhere, "lost") is False
    # a new server with no backup yet is not wrong at once: nothing to say, exit 0
    checked = CliRunner().invoke(server.main, ["--config", str(box.config), "check"])
    assert (checked.exit_code, checked.output) == (0, "")


class SmtpSink(socketserver.StreamRequestHandler):
    """Just enough SMTP for smtplib: every message lands in the server's ``received``."""

    def handle(self) -> None:
        def say(line: str) -> None:
            self.wfile.write(f"{line}\r\n".encode())

        say("220 sink")
        while line := self.rfile.readline().decode().rstrip("\r\n"):
            verb = line.split(" ", 1)[0].upper()
            if verb == "DATA":
                say("354 go on")
                body = []
                while (part := self.rfile.readline().decode()) not in (".\r\n", ""):
                    body.append(part)
                self.server.received.append("".join(body))  # type: ignore[attr-defined]
                say("250 queued")
            elif verb == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")


def test_an_alert_by_mail_through_the_box_s_mta(box: Box, webhook: Webhook) -> None:
    sink = socketserver.ThreadingTCPServer(("127.0.0.1", 0), SmtpSink)
    sink.received = []  # type: ignore[attr-defined]
    threading.Thread(target=sink.serve_forever, daemon=True).start()
    try:
        mailing = server.ServerConfig(
            **{
                **box.cfg.__dict__,
                "alert_url": "",
                "alert_email": ("ops@example.invalid", "admin@example.invalid"),
                "smtp_port": sink.server_address[1],
            }
        )
        assert server.send_alert(
            mailing, "kb server kb.example.invalid: PostgreSQL does not answer"
        )
        (raw,) = sink.received  # type: ignore[attr-defined]
        message = email.message_from_string(raw)
        assert message["Subject"] == "kb server kb.example.invalid: PostgreSQL does not answer"
        assert message["To"] == "ops@example.invalid, admin@example.invalid"
        assert message.get_payload().strip().endswith("PostgreSQL does not answer")
        # a webhook and the mail: either taking it is enough, and the webhook still gets it
        both = server.ServerConfig(**{**mailing.__dict__, "alert_url": webhook.url})
        assert server.send_alert(both, "twice")
        assert webhook.received[-1][1] == b"twice" and len(sink.received) == 2  # type: ignore[attr-defined]
    finally:
        sink.shutdown()
    unreachable = server.ServerConfig(**{**mailing.__dict__, "smtp_port": free_port()})
    assert server.send_alert(unreachable, "lost") is False


def test_init_writes_through_no_link(box: Box, tmp_path: Path) -> None:
    """A link planted where kb-server writes as root is refused, not followed."""
    target = tmp_path / "elsewhere"
    target.write_text("untouched")
    box.cfg.hba_file.unlink()
    box.cfg.hba_file.symlink_to(target)
    with pytest.raises(server.ServerError, match="is a symbolic link"):
        server.init(box.cfg, box.config)
    assert target.read_text() == "untouched"


def test_the_firewall_rules(tmp_path: Path) -> None:
    config = write_config(tmp_path, 5432, "", ["10.8.0.0/24", "192.168.1.0/24", "fd00::/64"])
    text = server.render_nft(server.load_config(config))
    assert text.startswith(
        "table inet kb_server\ndelete table inet kb_server\ntable inet kb_server {"
    )
    assert '        iif "lo" tcp dport 5432 accept' in text
    assert "        ip saddr { 10.8.0.0/24, 192.168.1.0/24 } tcp dport 5432 accept" in text
    assert "        ip6 saddr { fd00::/64 } tcp dport 5432 accept" in text
    assert text.rstrip().endswith("tcp dport 5432 drop\n    }\n}")
    path = tmp_path / "server.toml"
    path.write_text(path.read_text() + 'firewall = false\nalert_email = "ops@example.invalid"\n')
    cfg = server.load_config(path)
    assert cfg.firewall is False and cfg.alert_email == ("ops@example.invalid",)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('names = []\nnetworks = ["10.0.0.0/8"]\n', "names must be a non-empty list"),
        ('names = ["a"]\n', "networks must be a non-empty list"),
        ('names = ["a"]\nnetworks = ["10.0.0.300/8"]\n', "is not a network"),
        ('names = ["a"]\nnetworks = ["10.0.0.0/8"]\nport_x = 1\n', "unknown key 'port_x'"),
        ('names = ["a"]\nnetworks = ["10.0.0.0/8"]\nalert_format = "xml"\n', "alert_format"),
        ('names = ["a"]\nnetworks = ["10.0.0.0/8"]\nstate_dir = "rel"\n', "absolute path"),
        ('names = ["a"]\nnetworks = ["10.0.0.0/8"]\nalert_email = ["x"]\n', "alert_email is an"),
    ],
)
def test_a_bad_config_is_one_line(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "server.toml"
    path.write_text(content)
    with pytest.raises(server.ServerError, match=message):
        server.load_config(path)
    missing = CliRunner().invoke(server.main, ["--config", str(tmp_path / "none.toml"), "init"])
    assert missing.exit_code == 1 and "write it first" in missing.output
