"""kb-server: the team server's PostgreSQL on a plain Linux box (docs/server.md).

The Nix units of server/ run these: ``init`` (as root, before PostgreSQL starts: the system
user, the data directory, TLS, postgresql.conf and pg_hba.conf, the nftables rules, the admin
password), ``roles`` (the server-wide roles, once PostgreSQL answers), ``backup`` (nightly dumps
of every kb_* database and of the roles) and ``check`` (every few minutes: PostgreSQL answers,
the disk has room, last night's backup exists, the certificate is not about to expire; a change
of what is wrong is posted to the alert URL). Every box-specific value is in
/etc/kb-server/server.toml, written by hand on the box: no host name or network is in this
repository.
"""

import contextlib
import dataclasses
import datetime as dt
import email.message
import ipaddress
import json
import os
import pwd
import secrets
import shutil
import smtplib
import socket
import subprocess
import sys
import time
import tomllib
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click
import psycopg

from kb import admin, db

CONFIG_PATH = Path("/etc/kb-server/server.toml")
HEADER = "# Rendered by kb-server init from {config}; edits here are overwritten.\n"
NFT_TABLE = "kb_server"
# the server's self-signed certificate: about ten years, renewed by hand (docs/server.md)
CERT_DAYS = 3650
ALERT_TIMEOUT = 10
SUBJECT_MAX = 120
DAY = 86400


class ServerError(Exception):
    """A setup step that cannot go ahead, said in one line."""


@dataclass(frozen=True)
class ServerConfig:
    """/etc/kb-server/server.toml."""

    # the names and addresses developers connect to: the certificate is made for them
    names: tuple[str, ...]
    # the networks that may reach PostgreSQL (the VPN's and the office's), CIDR
    networks: tuple[str, ...]
    port: int = 5432
    # a URL that takes a POST: ntfy (text), a Slack or Mattermost incoming webhook (slack)
    alert_url: str = ""
    alert_format: str = "text"
    # and/or mail, through an MTA on the box (one listening on 127.0.0.1:25 will do)
    alert_email: tuple[str, ...] = ()
    smtp_host: str = "127.0.0.1"
    smtp_port: int = 25
    # PostgreSQL's port in an nftables table of kb's own; false where the network does it alone
    # (an nft that cannot run in the box, a firewall in front of it)
    firewall: bool = True
    backup_dir: Path = Path("/var/backups/kb")
    backup_keep_days: int = 14
    backup_max_age_hours: int = 26
    data_dir: Path = Path("/var/lib/kb-postgresql/18")
    state_dir: Path = Path("/var/lib/kb-server")
    socket_dir: Path = Path("/run/kb-postgresql")
    # the operating-system user PostgreSQL runs as, and its database superuser (peer auth)
    superuser: str = "postgres"
    min_free_mb: int = 1024
    cert_warn_days: int = 21
    shared_buffers: str = "256MB"

    @property
    def tls_dir(self) -> Path:
        return self.state_dir / "tls"

    @property
    def conf_file(self) -> Path:
        return self.state_dir / "postgresql.conf"

    @property
    def hba_file(self) -> Path:
        return self.state_dir / "pg_hba.conf"

    @property
    def nft_file(self) -> Path:
        return self.state_dir / "kb.nft"

    @property
    def admin_password_file(self) -> Path:
        return self.state_dir / "admin-password"

    @property
    def check_dir(self) -> Path:
        """The one directory under state_dir the database user writes: kb-check's memory."""
        return self.state_dir / "check"

    @property
    def alert_state(self) -> Path:
        return self.check_dir / "alerts.json"


def _check_lists(data: dict[str, Any], path: Path) -> None:
    """names and networks non-empty lists, alert_email an address or a list; tuples after."""
    for key in ("names", "networks"):
        if not isinstance(data.get(key), list) or not data[key]:
            raise ServerError(f"{path}: {key} must be a non-empty list")
        data[key] = tuple(str(v) for v in data[key])
    if "alert_email" in data:
        mails = data["alert_email"]
        mails = [mails] if isinstance(mails, str) else mails
        if not isinstance(mails, list) or not all(isinstance(m, str) and "@" in m for m in mails):
            raise ServerError(f"{path}: alert_email is an address or a list of them")
        data["alert_email"] = tuple(mails)


def load_config(path: Path) -> ServerConfig:
    """The server's config, checked: names, networks, the alert format, the paths absolute."""
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError as exc:
        raise ServerError(f"no {path}: write it first (docs/server.md)") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ServerError(f"{path}: {exc}") from exc
    fields = {f.name: f for f in dataclasses.fields(ServerConfig)}
    unknown = sorted(set(data) - set(fields))
    if unknown:
        raise ServerError(f"{path}: unknown key {unknown[0]!r}")
    _check_lists(data, path)
    for network in data["networks"]:
        try:
            ipaddress.ip_network(network)
        except ValueError as exc:
            raise ServerError(f"{path}: networks: {network!r} is not a network ({exc})") from exc
    for name, field in fields.items():
        if field.type in (Path, "Path") and name in data:
            data[name] = Path(data[name])
            if not data[name].is_absolute():
                raise ServerError(f"{path}: {name} must be an absolute path")
    cfg = ServerConfig(**data)
    if cfg.alert_format not in ("text", "slack"):
        raise ServerError(f"{path}: alert_format is text or slack, not {cfg.alert_format!r}")
    return cfg


def pg_bin(name: str) -> str:
    directory = os.environ.get("KB_PG_BIN")
    return str(Path(directory) / name) if directory else name


def tool(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        raise ServerError(f"{name} is not on PATH")
    return found


def is_root() -> bool:
    return os.geteuid() == 0


def run(
    argv: Sequence[str], *, user: str | None = None, **kwargs: Any
) -> subprocess.CompletedProcess[str]:
    """*argv* as the database user when we are root (runuser, from /: root's home is not theirs
    to enter), else as ourselves."""
    if user is not None and is_root():
        argv = [tool("runuser"), "-u", user, "--", *argv]
        kwargs.setdefault("cwd", "/")
    return subprocess.run(list(argv), check=True, capture_output=True, text=True, **kwargs)


# --- rendering --------------------------------------------------------------------------


def render_conf(cfg: ServerConfig, source: Path) -> str:
    """postgresql.conf: every setting kb's server needs, the data directory's own file unused."""
    settings = {
        "data_directory": cfg.data_dir,
        "hba_file": cfg.hba_file,
        "ident_file": cfg.data_dir / "pg_ident.conf",
        "listen_addresses": "*",
        "port": cfg.port,
        "unix_socket_directories": cfg.socket_dir,
        "max_connections": 50,
        "shared_buffers": cfg.shared_buffers,
        "password_encryption": "scram-sha-256",
        "ssl": True,
        "ssl_cert_file": cfg.tls_dir / "server.crt",
        "ssl_key_file": cfg.tls_dir / "server.key",
        "ssl_min_protocol_version": "TLSv1.2",
        "log_destination": "stderr",
        "logging_collector": False,
        "log_connections": True,
        "log_line_prefix": "%m [%p] %q%u@%d ",
        "log_min_duration_statement": 1000,
        "timezone": "UTC",
        "log_timezone": "UTC",
        "datestyle": "iso, ymd",
        "lc_messages": "C.UTF-8",
        "default_text_search_config": "pg_catalog.simple",
    }

    def value(v: Any) -> str:
        if isinstance(v, bool):
            return "on" if v else "off"
        if isinstance(v, int):
            return str(v)
        return "'" + str(v).replace("'", "''") + "'"

    lines = [f"{key} = {value(v)}" for key, v in settings.items()]
    return HEADER.format(config=source) + "\n".join(lines) + "\n"


def render_hba(cfg: ServerConfig, source: Path) -> str:
    """pg_hba.conf: the superuser by peer on the socket (the admin's work on the box), everyone
    else by password; over the network a connection without TLS refused, from anywhere, and TLS
    with a password from the configured networks only. A connection no line matches is refused
    by PostgreSQL itself."""
    rows = [
        ("local", "all", cfg.superuser, "", "peer"),
        ("local", "all", "all", "", "scram-sha-256"),
        ("hostnossl", "all", "all", "0.0.0.0/0", "reject"),
        ("hostnossl", "all", "all", "::/0", "reject"),
        *(("hostssl", "all", "all", net, "scram-sha-256") for net in cfg.networks),
    ]
    body = "\n".join(f"{t:<9} {d:<4} {u:<10} {a:<20} {m}".rstrip() for t, d, u, a, m in rows)
    return HEADER.format(config=source) + body + "\n"


def render_nft(cfg: ServerConfig) -> str:
    """An nftables table of its own: PostgreSQL's port from the configured networks and from the
    box itself, dropped from anywhere else. The first two lines make a reload replace it."""
    v4 = [n for n in cfg.networks if isinstance(ipaddress.ip_network(n), ipaddress.IPv4Network)]
    v6 = [n for n in cfg.networks if isinstance(ipaddress.ip_network(n), ipaddress.IPv6Network)]
    rules = [f'        iif "lo" tcp dport {cfg.port} accept']
    if v4:
        rules.append(f"        ip saddr {{ {', '.join(v4)} }} tcp dport {cfg.port} accept")
    if v6:
        rules.append(f"        ip6 saddr {{ {', '.join(v6)} }} tcp dport {cfg.port} accept")
    rules.append(f"        tcp dport {cfg.port} drop")
    return (
        f"table inet {NFT_TABLE}\ndelete table inet {NFT_TABLE}\n"
        f"table inet {NFT_TABLE} {{\n    chain input {{\n"
        "        type filter hook input priority filter; policy accept;\n"
        + "\n".join(rules)
        + "\n    }\n}\n"
    )


# --- TLS --------------------------------------------------------------------------------


def san(names: Sequence[str]) -> str:
    """``DNS:kb.example,IP:10.0.0.5``."""
    parts = []
    for name in names:
        try:
            ipaddress.ip_address(name)
            parts.append(f"IP:{name}")
        except ValueError:
            parts.append(f"DNS:{name}")
    return ",".join(parts)


def cert_names(cert: Path) -> str | None:
    """The subjectAltName of *cert* as openssl prints it, normalized to ``DNS:a,IP:b``."""
    if not cert.exists():
        return None
    out = run(
        [tool("openssl"), "x509", "-in", str(cert), "-noout", "-ext", "subjectAltName"]
    ).stdout
    values = [p.strip() for line in out.splitlines()[1:] for p in line.split(",") if p.strip()]
    return ",".join(v.replace("IP Address:", "IP:") for v in values)


def expires_within(cert: Path, days: int) -> bool:
    result = subprocess.run(
        [tool("openssl"), "x509", "-in", str(cert), "-noout", "-checkend", str(days * DAY)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode != 0


def make_cert(cfg: ServerConfig) -> str:
    """A new key and a self-signed certificate for *names*, CERT_DAYS long. The certificate is
    its own trust anchor: a client's sslrootcert is a copy of it (docs/server.md)."""
    tls = cfg.tls_dir
    crt, key = tls / "server.crt", tls / "server.key"
    wanted = san(cfg.names)
    new_key, new_crt = tls / ".server.key.new", tls / ".server.crt.new"
    for stale in (new_key, new_crt):
        stale.unlink(missing_ok=True)
    run([
        tool("openssl"), "req", "-x509", "-new", "-nodes", "-newkey", "ec",
        "-pkeyopt", "ec_paramgen_curve:prime256v1",
        "-keyout", str(new_key), "-out", str(new_crt), "-days", str(CERT_DAYS),
        "-subj", f"/CN={cfg.names[0]}", "-set_serial", str(secrets.randbits(63)),
        "-addext", f"subjectAltName={wanted}",
        "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
        "-addext", "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
        "-addext", "extendedKeyUsage=serverAuth",
    ])  # fmt: skip
    # the pair replaces the old one only once both files are whole
    new_key.replace(key)
    new_crt.replace(crt)
    return wanted


def ensure_tls(cfg: ServerConfig, *, renew: bool = False) -> list[str]:
    """The server's key and self-signed certificate: made when absent, when *names* changed, or
    on *renew*; never on their own when the end nears (a new certificate is a new copy for every
    client: kb-check warns instead). The key is root's and readable by the database user's
    group (0640, which PostgreSQL takes from a root-owned key; 0600 when not root's)."""
    done: list[str] = []
    tls = cfg.tls_dir
    make_dir(cfg, tls, 0o750, group_read=True)
    crt, key = tls / "server.crt", tls / "server.key"
    if renew or not key.exists() or cert_names(crt) != san(cfg.names):
        wanted = make_cert(cfg)
        done.append(
            f"made the server certificate for {wanted}, {CERT_DAYS} days: every client needs "
            f"this copy of {crt} (kb-setup --sslrootcert)"
        )
    settle(cfg, key, 0o640 if is_root() else 0o600, group_read=True)
    settle(cfg, crt, 0o644, group_read=False)
    return done


# --- init -------------------------------------------------------------------------------


def ensure_user(cfg: ServerConfig) -> list[str]:
    """The operating-system user PostgreSQL runs as; made when absent (root only)."""
    try:
        pwd.getpwnam(cfg.superuser)
    except KeyError:
        if not is_root():
            raise ServerError(f"no user {cfg.superuser}; kb-server init makes it as root") from None
        run([
            tool("useradd"), "--system", "--user-group", "--home-dir", str(cfg.data_dir.parent),
            "--shell", "/usr/sbin/nologin", "--comment", "kb PostgreSQL", cfg.superuser,
        ])  # fmt: skip
        return [f"made the system user {cfg.superuser}"]
    return []


# What root writes lives in root's directories (state_dir, its tls/), the database user's group
# reading what PostgreSQL needs. The directories the database user owns (the data directory's
# parent, backup_dir, state_dir/check) root makes and hands over once, one path at a time, never
# following a link and never descending: what is inside them is the database user's business.


def _ids(cfg: ServerConfig) -> tuple[int, int]:
    entry = pwd.getpwnam(cfg.superuser)
    return entry.pw_uid, entry.pw_gid


def settle(cfg: ServerConfig, path: Path, mode: int, *, group_read: bool) -> None:
    """*path* (a file root made) to *mode*: root's, its group the database user's when
    *group_read*. Not root: the mode alone."""
    if path.is_symlink():
        raise ServerError(f"{path} is a symbolic link; kb-server writes no file through one")
    if is_root():
        os.chown(path, 0, _ids(cfg)[1] if group_read else 0, follow_symlinks=False)
    path.chmod(mode)


def make_dir(cfg: ServerConfig, path: Path, mode: int, *, group_read: bool) -> bool:
    """A directory of root's (see settle); True when it was made now."""
    made = not path.exists()
    path.mkdir(parents=True, mode=mode, exist_ok=True)
    settle(cfg, path, mode, group_read=group_read)
    return made


def hand_over(cfg: ServerConfig, path: Path) -> bool:
    """A directory of the database user's, 0700: made when absent, its owner set when root.
    The path itself only, never a link. True when it was made now."""
    made = not path.exists()
    if path.is_symlink():
        raise ServerError(f"{path} is a symbolic link; kb-server hands over no link")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if is_root():
        os.chown(path, *_ids(cfg), follow_symlinks=False)
    path.chmod(0o700)
    return made


def write_if_changed(
    cfg: ServerConfig, path: Path, text: str, mode: int = 0o600, *, group_read: bool = False
) -> bool:
    """*text* into *path* (in a directory of root's) unless it holds it already; never through
    a link. True when written."""
    if path.is_symlink():
        raise ServerError(f"{path} is a symbolic link; kb-server writes no file through one")
    if path.exists() and path.read_text() == text:
        settle(cfg, path, mode, group_read=group_read)
        return False
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    settle(cfg, path, mode, group_read=group_read)
    return True


def init(cfg: ServerConfig, source: Path) -> list[str]:
    """Everything PostgreSQL needs before it starts; idempotent. Returns what it did."""
    done = ensure_user(cfg)
    if make_dir(cfg, cfg.state_dir, 0o750, group_read=True):
        done.append(f"made {cfg.state_dir}")
    for directory in (cfg.data_dir.parent, cfg.backup_dir, cfg.socket_dir, cfg.check_dir):
        if hand_over(cfg, directory):
            done.append(f"made {directory}")
    if not (cfg.data_dir / "PG_VERSION").exists():
        # initdb makes the data directory itself, as the database user, inside its parent
        run(
            [
                pg_bin("initdb"), "-D", str(cfg.data_dir), "-U", cfg.superuser,
                "--auth-local=peer", "--auth-host=scram-sha-256", "--encoding=UTF8",
                "--locale-provider=builtin", "--builtin-locale=C.UTF-8", "--data-checksums",
            ],
            user=cfg.superuser,
        )  # fmt: skip
        done.append(f"initialised {cfg.data_dir}")
    done += ensure_tls(cfg)
    readable = {"mode": 0o640, "group_read": True}
    if write_if_changed(cfg, cfg.conf_file, render_conf(cfg, source), **readable):
        done.append(f"wrote {cfg.conf_file}")
    if write_if_changed(cfg, cfg.hba_file, render_hba(cfg, source), **readable):
        done.append(f"wrote {cfg.hba_file}")
    if write_if_changed(cfg, cfg.nft_file, render_nft(cfg)):
        done.append(f"wrote {cfg.nft_file}")
    if not cfg.admin_password_file.exists():
        write_if_changed(cfg, cfg.admin_password_file, admin.new_password() + "\n", **readable)
        done.append(f"made the {db.ADMIN_ROLE} password in {cfg.admin_password_file}")
    return done


def firewall(cfg: ServerConfig, *, on: bool) -> str:
    """Load kb's nftables table (on), or take it away (off, or firewall = false)."""
    nft = tool("nft")
    if on and cfg.firewall:
        run([nft, "-f", str(cfg.nft_file)])
        return f"loaded {cfg.nft_file}"
    gone = subprocess.run(
        [nft, "delete", "table", "inet", NFT_TABLE], capture_output=True, text=True, check=False
    )
    if gone.returncode == 0:
        return f"removed the table inet {NFT_TABLE}"
    return "no firewall of kb's" + ("" if cfg.firewall else " (firewall = false)")


def superuser_connection(cfg: ServerConfig, dbname: str = "postgres") -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=str(cfg.socket_dir),
        port=cfg.port,
        user=cfg.superuser,
        dbname=dbname,
        autocommit=True,
        row_factory=psycopg.rows.dict_row,
    )


def roles(cfg: ServerConfig) -> list[str]:
    """kb_team and kb_admin, the admin's password from the state directory; and no large object
    in template1 or a kb database but a superuser's. Idempotent."""
    password = db.read_password(cfg.admin_password_file)
    with superuser_connection(cfg) as conn:
        found = conn.execute(
            "SELECT rolpassword IS NOT NULL AS set FROM pg_authid WHERE rolname = %(r)s",
            {"r": db.ADMIN_ROLE},
        ).fetchone()
        unset = found is None or not found["set"]
        done = admin.init_roles(conn, password if unset else None)
    with superuser_connection(cfg) as conn:
        for name in kb_databases(cfg):
            if admin.share(conn, name):
                done.append(f"{name}: CONNECT for {db.TEAM_ROLE} only")
    for name in ["template1", *kb_databases(cfg)]:
        with superuser_connection(cfg, name) as conn:
            if admin.harden(conn):
                done.append(f"large objects: none but a superuser's in {name}")
    return done


# --- backup -----------------------------------------------------------------------------


def kb_databases(cfg: ServerConfig) -> list[str]:
    with superuser_connection(cfg) as conn:
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE 'kb\\_%' ORDER BY datname"
        ).fetchall()
    return [r["datname"] for r in rows]


def backup(cfg: ServerConfig, today: dt.date) -> tuple[Path, list[str]]:
    """``<backup_dir>/<date>/``: every kb_* database (pg_dump, custom format) and the roles
    with their password verifiers (pg_dumpall --globals-only); written beside, then moved in
    whole. Dated directories past backup_keep_days are removed. Returns (dir, removed)."""
    target = cfg.backup_dir / today.isoformat()
    partial = cfg.backup_dir / f".{today.isoformat()}.partial"
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True, mode=0o700)
    common = ["-h", str(cfg.socket_dir), "-p", str(cfg.port), "-U", cfg.superuser]
    run([pg_bin("pg_dumpall"), *common, "--globals-only", "-f", str(partial / "globals.sql")])
    for name in kb_databases(cfg):
        run(
            [
                pg_bin("pg_dump"),
                *common,
                "--format=custom",
                "-f",
                str(partial / f"{name}.dump"),
                name,
            ]
        )
    shutil.rmtree(target, ignore_errors=True)
    partial.rename(target)
    removed = []
    cutoff = today - dt.timedelta(days=cfg.backup_keep_days)
    for old in sorted(cfg.backup_dir.iterdir()):
        with contextlib.suppress(ValueError):
            if old.is_dir() and dt.date.fromisoformat(old.name) < cutoff:
                shutil.rmtree(old)
                removed.append(old.name)
    return target, removed


# --- check and alert --------------------------------------------------------------------


def problems(cfg: ServerConfig, now: float | None = None) -> list[str]:
    """What is wrong with the server now, one line each; empty when all is well."""
    now = time.time() if now is None else now
    found = []
    ready = subprocess.run(
        [pg_bin("pg_isready"), "-q", "-h", str(cfg.socket_dir), "-p", str(cfg.port)],
        check=False,
    )
    if ready.returncode != 0:
        found.append("PostgreSQL does not answer")
    free = shutil.disk_usage(cfg.data_dir).free // (1024 * 1024)
    if free < cfg.min_free_mb:
        found.append(f"{free} MB free on the data disk (limit {cfg.min_free_mb} MB)")
    dated = (
        [p for p in cfg.backup_dir.glob("????-??-??") if p.is_dir()]
        if cfg.backup_dir.is_dir()
        else []
    )
    newest = max((p.stat().st_mtime for p in dated), default=None)
    born = (
        (cfg.data_dir / "PG_VERSION").stat().st_mtime
        if (cfg.data_dir / "PG_VERSION").exists()
        else now
    )
    limit = cfg.backup_max_age_hours * 3600
    last = newest if newest is not None else born
    if now - last > limit:
        found.append(
            "no backup yet"
            if newest is None
            else f"the last backup is {int((now - newest) // 3600)} h old"
        )
    crt = cfg.tls_dir / "server.crt"
    if crt.exists() and expires_within(crt, cfg.cert_warn_days):
        found.append(
            f"the server certificate ends within {cfg.cert_warn_days} days: kb-server "
            "renew-cert, then every client takes the new copy (docs/server.md)"
        )
    return found


def send_alert(cfg: ServerConfig, text: str) -> bool:
    """*text* to the alert URL and the alert addresses; True when one of them took it. What
    could not be sent is a line on stderr, the journal's."""
    if not cfg.alert_url and not cfg.alert_email:
        click.echo(f"kb-server: no alert_url or alert_email, not sent: {text}", err=True)
        return False
    posted = bool(cfg.alert_url) and post_alert(cfg, text)
    mailed = bool(cfg.alert_email) and mail_alert(cfg, text)
    return posted or mailed


def mail_alert(cfg: ServerConfig, text: str) -> bool:
    """*text* by mail through the MTA at smtp_host:smtp_port; the subject is the line itself."""
    message = email.message.EmailMessage()
    message["Subject"] = text if len(text) <= SUBJECT_MAX else text[: SUBJECT_MAX - 1] + "…"
    message["From"] = f"kb-server@{socket.getfqdn()}"
    message["To"] = ", ".join(cfg.alert_email)
    message.set_content(text + "\n")
    try:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=ALERT_TIMEOUT) as smtp:
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        click.echo(f"kb-server: alert not mailed ({exc}): {text}", err=True)
        return False
    return True


def post_alert(cfg: ServerConfig, text: str) -> bool:
    """POST *text* to the alert URL; False (and a line on stderr) when it could not."""
    if cfg.alert_format == "slack":
        body, kind = json.dumps({"text": text}).encode(), "application/json"
    else:
        body, kind = text.encode(), "text/plain; charset=utf-8"
    request = urllib.request.Request(  # noqa: S310 - a URL the admin configured
        cfg.alert_url, data=body, headers={"Content-Type": kind}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=ALERT_TIMEOUT):  # noqa: S310
            return True
    except OSError as exc:
        click.echo(f"kb-server: alert not sent ({exc}): {text}", err=True)
        return False


def remember(cfg: ServerConfig, found: list[str]) -> None:
    """What was wrong at the last alert, in the database user's check_dir; never through a
    link."""
    fd = os.open(cfg.alert_state, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps({"problems": found}))


def check(cfg: ServerConfig, host: str) -> tuple[list[str], str | None]:
    """The problems now, and the alert sent for them: only when they differ from the last
    check's (a new problem, or all well again), so a lasting one is said once."""
    now = problems(cfg)
    before = []
    if cfg.alert_state.exists():
        with contextlib.suppress(ValueError, OSError):
            before = json.loads(cfg.alert_state.read_text()).get("problems", [])
    message = None
    if now != before:
        message = (
            f"kb server {host}: " + "; ".join(now) if now else f"kb server {host}: all well again"
        )
        if send_alert(cfg, message):
            remember(cfg, now)
    return now, message


# --- command line -----------------------------------------------------------------------


@click.group(help="The team server's PostgreSQL: setup, roles, backups, health (docs/server.md).")
@click.option(
    "--config",
    "config_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=CONFIG_PATH,
    show_default=True,
)
@click.pass_context
def main(ctx: click.Context, config_path: Path) -> None:
    ctx.obj = config_path


def _config(ctx: click.Context) -> ServerConfig:
    try:
        return load_config(ctx.obj)
    except ServerError as exc:
        raise click.ClickException(str(exc)) from exc


def _guard(fn: Any) -> Any:
    try:
        return fn()
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or exc.stdout or "").strip().splitlines()[-5:]
        raise click.ClickException(
            f"{' '.join(map(str, exc.cmd))} failed ({exc.returncode})"
            + "".join(f"\n{t}" for t in tail)
        ) from exc
    except (ServerError, psycopg.Error, db.DbError, OSError) as exc:
        raise click.ClickException(db.first_line(exc)) from exc


@main.command("init", help="System user, data directory, TLS, config files; safe to re-run.")
@click.pass_context
def init_cmd(ctx: click.Context) -> None:
    cfg = _config(ctx)
    done = _guard(lambda: init(cfg, ctx.obj))
    click.echo("\n".join(done) or "nothing to do")


@main.command(
    "firewall",
    help="Load kb's nftables table for PostgreSQL's port (nothing with firewall = false); "
    "--off takes it away.",
)
@click.option("--off", is_flag=True, help="Take the table away.")
@click.pass_context
def firewall_cmd(ctx: click.Context, off: bool) -> None:
    cfg = _config(ctx)
    click.echo(_guard(lambda: firewall(cfg, on=not off)))


@main.command(
    "renew-cert",
    help="A new key and self-signed certificate for names; PostgreSQL reloads it, and every "
    "client needs the new copy (docs/server.md).",
)
@click.pass_context
def renew_cert_cmd(ctx: click.Context) -> None:
    cfg = _config(ctx)
    click.echo("\n".join(_guard(lambda: ensure_tls(cfg, renew=True))))


@main.command("roles", help="kb_team and kb_admin, once PostgreSQL answers; safe to re-run.")
@click.pass_context
def roles_cmd(ctx: click.Context) -> None:
    cfg = _config(ctx)
    done = _guard(lambda: roles(cfg))
    click.echo("\n".join(done) or "roles in place")


@main.command("backup", help="Dump every kb_* database and the roles into backup_dir/<date>.")
@click.pass_context
def backup_cmd(ctx: click.Context) -> None:
    cfg = _config(ctx)
    target, removed = _guard(lambda: backup(cfg, dt.date.today()))
    click.echo(f"{target}" + (f"; removed {', '.join(removed)}" if removed else ""))


@main.command(
    "check", help="Health; posts to alert_url when what is wrong changes. Exit 1 when wrong."
)
@click.pass_context
def check_cmd(ctx: click.Context) -> None:
    cfg = _config(ctx)
    now, message = _guard(lambda: check(cfg, cfg.names[0]))
    if message:
        click.echo(message)
    sys.exit(1 if now else 0)


@main.command("alert", help="Send TEXT to alert_url and alert_email (a systemd OnFailure hook).")
@click.argument("text")
@click.pass_context
def alert_cmd(ctx: click.Context, text: str) -> None:
    cfg = _config(ctx)
    if not send_alert(cfg, f"kb server {cfg.names[0]}: {text}"):
        sys.exit(1)
