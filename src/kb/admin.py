"""The team server's roles: the server-wide ones (kb-server init), and one developer's role and
database (kb admin add-user / remove-user / passwd), docs/adr/0013.

kb_admin has CREATEDB and CREATEROLE and nothing else: no superuser, no BYPASSRLS, no
membership in kb_team (so it cannot read a kb database), and pg_signal_backend to end a removed
developer's sessions. Everything here runs with autocommit: CREATE DATABASE cannot run inside a
transaction.
"""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from kb import db

SCRAM_ITERATIONS = 4096
# no 0/o, 1/l/i: the password is read out or typed from a note handed over in person
PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # noqa: S105 - an alphabet
PASSWORD_GROUPS = 4
PASSWORD_GROUP = 5


class AdminError(Exception):
    """A refusal kb admin prints as one line."""


def new_password() -> str:
    """``xxxxx-xxxxx-xxxxx-xxxxx``: 20 characters of a 31-letter alphabet, about 99 bits."""
    return "-".join(
        "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(PASSWORD_GROUP))
        for _ in range(PASSWORD_GROUPS)
    )


def scram_verifier(password: str, *, salt: bytes | None = None) -> str:
    """The SCRAM-SHA-256 verifier Postgres stores for *password*, computed here so the password
    itself never reaches the server's statement log (as psql's \\password does)."""
    salt = salt or secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, SCRAM_ITERATIONS)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()

    def b64(raw: bytes) -> str:
        return base64.b64encode(raw).decode()

    return f"SCRAM-SHA-256${SCRAM_ITERATIONS}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def _exists(conn: psycopg.Connection[Any], query: str, name: str) -> bool:
    return conn.execute(query, {"n": name}).fetchone() is not None


def role_exists(conn: psycopg.Connection[Any], name: str) -> bool:
    return _exists(conn, "SELECT 1 FROM pg_roles WHERE rolname = %(n)s", name)


def database_exists(conn: psycopg.Connection[Any], name: str) -> bool:
    return _exists(conn, "SELECT 1 FROM pg_database WHERE datname = %(n)s", name)


def init_roles(conn: psycopg.Connection[Any], admin_password: str | None) -> list[str]:
    """Server-wide, run once by a superuser and safe to run again: the group kb_team and the
    role kb_admin. A new admin password is set only when given. Returns what it did."""
    done: list[str] = []
    team, admin = sql.Identifier(db.TEAM_ROLE), sql.Identifier(db.ADMIN_ROLE)
    if not role_exists(conn, db.TEAM_ROLE):
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(team))
        done.append(f"created role {db.TEAM_ROLE}")
    if not role_exists(conn, db.ADMIN_ROLE):
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN CREATEDB CREATEROLE NOBYPASSRLS").format(admin))
        done.append(f"created role {db.ADMIN_ROLE}")
    # re-asserted every run: a hand edit must not leave the admin able to read data
    conn.execute(
        sql.SQL(
            "ALTER ROLE {} LOGIN CREATEDB CREATEROLE NOSUPERUSER NOBYPASSRLS NOREPLICATION"
        ).format(admin)
    )
    # ADMIN on kb_team lets it put a new developer in the team; INHERIT and SET false keep the
    # team's read access away from it
    conn.execute(
        sql.SQL("GRANT {} TO {} WITH ADMIN TRUE, INHERIT FALSE, SET FALSE").format(team, admin)
    )
    conn.execute(sql.SQL("GRANT pg_signal_backend TO {}").format(admin))
    if admin_password is not None:
        conn.execute(
            sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                admin, sql.Literal(scram_verifier(admin_password))
            )
        )
        done.append(f"set the password of {db.ADMIN_ROLE}")
    return done


# PostgreSQL lets every role that may connect create a large object; in a kb database nobody
# needs one, and a reader must not be able to write anything there (docs/adr/0013). Revoked in
# template1, which every kb database is made from, and in the kb databases already there.
LARGE_OBJECT_MAKERS = (
    "lo_create(oid)",
    "lo_creat(integer)",
    "lo_import(text)",
    "lo_import(text, oid)",
    "lo_from_bytea(oid, bytea)",
)
KB_COLLATION = ("b", "C.UTF-8")  # the builtin provider's C.UTF-8: the tokenizer needs it


def harden(conn: psycopg.Connection[Any]) -> bool:
    """In the database of *conn* (a superuser's): no large object made by anyone but a superuser.
    True when anything was revoked."""
    changed = False
    for signature in LARGE_OBJECT_MAKERS:
        allowed = conn.execute(
            "SELECT has_function_privilege('public', %(f)s, 'EXECUTE') AS e",
            {"f": f"pg_catalog.{signature}"},
        ).fetchone()
        if (allowed["e"] if isinstance(allowed, dict) else allowed[0]) is True:
            conn.execute(
                sql.SQL("REVOKE EXECUTE ON FUNCTION pg_catalog.{} FROM PUBLIC").format(
                    sql.SQL(signature)
                )
            )
            changed = True
    return changed


def share(conn: psycopg.Connection[Any], database: str) -> bool:
    """A kb database's own access as kb-setup leaves it: CONNECT (and TEMP) for its owner and
    kb_team, nobody else; for a database restored by hand. True when anything changed."""
    row = conn.execute(
        "SELECT has_database_privilege('public', %(d)s, 'CONNECT') AS p, "
        "has_database_privilege(%(t)s, %(d)s, 'CONNECT') AS t",
        {"d": database, "t": db.TEAM_ROLE},
    ).fetchone()
    public, team = (row["p"], row["t"]) if isinstance(row, dict) else row
    if not public and team:
        return False
    conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(database)))
    conn.execute(
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
            sql.Identifier(database), sql.Identifier(db.TEAM_ROLE)
        )
    )
    return True


def template(admin: psycopg.Connection[Any]) -> str:
    """template1 when it has the collation a kb database needs (kb-server init makes it so, and
    harden() has run in it), else template0."""
    row = admin.execute(
        "SELECT datlocprovider AS p, datlocale AS l FROM pg_database WHERE datname = 'template1'"
    ).fetchone()
    found = (row["p"], row["l"]) if isinstance(row, dict) else tuple(row or ())
    return "template1" if found == KB_COLLATION else "template0"


@dataclass(frozen=True)
class NewUser:
    """What add-user made, and the password to hand over (shown once, stored nowhere)."""

    handle: str
    role: str
    database: str
    password: str
    notes: list[str]


def add_user(
    admin: psycopg.Connection[Any],
    handle: str,
    *,
    connect_as: Any,
    password: str | None = None,
) -> NewUser:
    """The developer's login role (in kb_team), their database (owned by them, the builtin
    C.UTF-8 collation the search's tokenizer needs), and its schema, made by connecting as them.

    *connect_as(user, dbname, password)* opens a connection to the same server.
    """
    role, database = db.role_name(handle), db.database_name(handle)
    if role_exists(admin, role):
        raise AdminError(
            f"role {role} exists already; kb admin remove-user first, or pick a handle"
        )
    if database_exists(admin, database):
        raise AdminError(f"database {database} exists already: kept from a removed developer")
    password = password or new_password()
    ident = sql.Identifier(role)
    admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE {}").format(
            ident, sql.Literal(scram_verifier(password)), sql.Identifier(db.TEAM_ROLE)
        )
    )
    # CREATE DATABASE ... OWNER needs the creator able to SET ROLE to the owner: for this
    # statement only, and given back right after
    admin.execute(sql.SQL("GRANT {} TO CURRENT_USER WITH INHERIT FALSE, SET TRUE").format(ident))
    source = template(admin)
    try:
        admin.execute(
            sql.SQL(
                "CREATE DATABASE {} OWNER {} TEMPLATE {} ENCODING 'UTF8' "
                "LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'"
            ).format(sql.Identifier(database), ident, sql.Identifier(source))
        )
    finally:
        admin.execute(sql.SQL("REVOKE {} FROM CURRENT_USER").format(ident))
    with connect_as(role, database, password) as conn:
        notes = db.bootstrap_schema(conn)
    if source == "template0":
        notes.append(
            "made from template0: large objects are not restricted until kb-server roles runs"
        )
    return NewUser(handle, role, database, password, notes)


def remove_user(admin: psycopg.Connection[Any], handle: str) -> list[str]:
    """The developer can no longer log in, and their open sessions end; their database stays,
    readable by the team and written by nobody. Returns what it did."""
    role = db.role_name(handle)
    if not role_exists(admin, role):
        raise AdminError(f"no role {role}")
    ident = sql.Identifier(role)
    admin.execute(sql.SQL("ALTER ROLE {} NOLOGIN PASSWORD NULL").format(ident))
    return [
        f"{role} can no longer log in",
        end_sessions(admin, role),
        f"database {db.database_name(handle)} stays, readable by {db.TEAM_ROLE}",
    ]


def end_sessions(admin: psycopg.Connection[Any], role: str) -> str:
    """Every open session of *role* ended, never the one asking; says how many."""
    ended = admin.execute(
        "SELECT count(pg_terminate_backend(pid)) AS n FROM pg_stat_activity "
        "WHERE usename = %(r)s AND pid <> pg_backend_pid()",
        {"r": role},
    ).fetchone()
    count = ended["n"] if isinstance(ended, dict) else ended[0]
    return f"ended {count} open session{'s' if count != 1 else ''}"


def set_password(admin: psycopg.Connection[Any], handle: str) -> tuple[str, list[str]]:
    """A new generated password for a developer who can log in, and their open sessions ended
    (they were opened with the old one). Returns the password, shown once, and what it did."""
    role = db.role_name(handle)
    if role in (db.ADMIN_ROLE, db.TEAM_ROLE):
        # the admin's own password is the box's superuser's to set (kb-server init), and
        # kb_team is a group nobody logs in as
        raise AdminError(f"{role} is not a developer: kb admin users lists the developers")
    row = admin.execute(
        "SELECT rolcanlogin FROM pg_roles WHERE rolname = %(r)s", {"r": role}
    ).fetchone()
    if row is None:
        raise AdminError(f"no role {role}: kb admin users lists the developers")
    if not (row["rolcanlogin"] if isinstance(row, dict) else row[0]):
        raise AdminError(f"{role} cannot log in (removed): a password would not let it in")
    password = new_password()
    admin.execute(
        sql.SQL("ALTER ROLE {} PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(scram_verifier(password))
        )
    )
    return password, [f"new password for {role}", end_sessions(admin, role)]


def change_own_password(conn: psycopg.Connection[Any], password: str) -> None:
    """The connected role's own password replaced: PostgreSQL lets a role change its own."""
    conn.execute(
        sql.SQL("ALTER ROLE CURRENT_USER PASSWORD {}").format(sql.Literal(scram_verifier(password)))
    )


def users(admin: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    """Every kb_* role but the admin, with whether it can log in and its database exists."""
    cur = admin.cursor(row_factory=dict_row)
    return cur.execute(
        "SELECT r.rolname AS role, r.rolcanlogin AS login, d.datname IS NOT NULL AS database "
        "FROM pg_roles r LEFT JOIN pg_database d ON d.datname = r.rolname "
        "WHERE r.rolname LIKE 'kb\\_%%' AND r.rolname NOT IN (%(admin)s, %(team)s) "
        "ORDER BY r.rolname",
        {"admin": db.ADMIN_ROLE, "team": db.TEAM_ROLE},
    ).fetchall()
