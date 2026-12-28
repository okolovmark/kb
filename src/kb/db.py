"""PostgreSQL access: connection, schema (row-level security, the search index), id counter.

One database per developer, ``kb_<handle>``, owned by the role ``kb_<handle>`` (docs/adr/0013).
The owner owns every table, so row-level security never applies to them; every other developer
reads through the group role ``kb_team``: SELECT only, and the policies below hide every private
record from it (the scope ``personal`` and the scopes the owner made private, docs/adr/0014) in
every table derived from a record. A direct task (docs/adr/0017) is private too, and its one
named reader, the developer its ``peer`` names, reads it and its events all the same.
"""

import datetime as dt
import hashlib
import json
import re
import ssl
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from kb.config import HANDLE_RE, Config, Server

COUNTER_NAME = "record"
# ids 1..264 were reserved for the migrated state.md items; the first next_id() returns 265
COUNTER_START = 264
SCHEMA_VERSION = 4
# the scope that is always private; a project scope is private when private_scopes names it
PERSONAL = "personal"
# the group every developer's role is in: read-only access to every other kb_* database
TEAM_ROLE = "kb_team"
# kb admin add-user / remove-user: CREATEDB and CREATEROLE, never BYPASSRLS, no data access
ADMIN_ROLE = "kb_admin"
# a developer's handle (config.HANDLE_RE) names their role and their database: kb_<handle>
PREFIX = "kb_"
# the fields the search indexes; brief is the task text the Odoo sync keeps (docs/adr/0009)
SEARCH_FIELDS = ("title", "summary", "body", "brief")
# Lucene's StandardTokenizer, approximately: a run of word characters, joined by a single dot,
# apostrophe (straight or typographic, U+2019) or colon between two of them; hyphens, slashes
# and plus signs split (docs/adr/0013). The trigger runs the same pattern in Postgres; a query
# is tokenized here.
TOKEN = re.compile(r"\w+(?:[.'’:]\w+)*")  # noqa: RUF001 - U+2019 is part of the pattern
# the tables derived from a record: row-level security hides the private records in each
DERIVED_TABLES = ("records", "events", "links", "postings", "field_lengths")
# the owner's alone, never granted to the team: which project scopes are private
OWNER_TABLES = ("meta", "counters", "private_scopes")
DATETIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?[+-]\d{2}:\d{2}")


class DbError(Exception):
    """A connection or setup problem the CLI prints as one line."""


def tokens(text: str | None) -> list[str]:
    """*text* lowered and cut into search terms, repeats kept."""
    return [t.lower() for t in TOKEN.findall(text or "")]


def check_handle(handle: str) -> str:
    """A handle is lower case letters, digits and ``_``, a letter first, at most 30 long."""
    if not HANDLE_RE.fullmatch(handle or ""):
        raise DbError(
            f"{handle!r} is not a handle: lower case letters, digits and _, a letter first, "
            "at most 30 characters"
        )
    return handle


def role_name(handle: str) -> str:
    return PREFIX + check_handle(handle)


def database_name(handle: str) -> str:
    return PREFIX + check_handle(handle)


def handle_of(database: str) -> str:
    """``kb_ivan`` -> ``ivan``."""
    return database.removeprefix(PREFIX)


# --- connection -------------------------------------------------------------------------


def read_password(path: Path) -> str | None:
    """The password in *path* (one line), None when the file is absent."""
    if not path.exists():
        return None
    password = path.read_text().strip()
    if not password:
        raise DbError(f"{path}: empty; expected one line, the password")
    return password


def conninfo(
    server: Server,
    *,
    user: str,
    dbname: str,
    password: str | None,
    application: str = "kb",
) -> dict[str, Any]:
    """libpq keywords for *server*; a host that is a directory is a unix socket, no TLS."""
    params: dict[str, Any] = {
        "host": str(server.host),
        "port": server.port,
        "user": user,
        "dbname": dbname,
        "connect_timeout": server.connect_timeout,
        "application_name": application,
        # timestamps come back in UTC whatever the server's default; kb converts for display
        "options": "-c TimeZone=UTC",
    }
    if password is not None:
        params["password"] = password
    if not str(server.host).startswith("/"):
        params["sslmode"] = server.sslmode
        if server.sslmode in ("verify-ca", "verify-full"):
            params["sslrootcert"] = str(server.sslrootcert)
    return params


def connect(
    cfg: Config,
    *,
    handle: str | None = None,
    dbname: str | None = None,
    autocommit: bool = False,
) -> psycopg.Connection[dict[str, Any]]:
    """A connection as this developer (``[server] user``) to their own database, or to the
    database of *handle*, or to *dbname*; a DbError naming the server when it cannot."""
    server = cfg.server
    if not server.host or not server.user:
        raise DbError("no kb server configured: run kb-setup --host HOST --user HANDLE")
    target = dbname or database_name(handle or server.user)
    params = conninfo(
        server,
        user=role_name(server.user),
        dbname=target,
        password=read_password(server.password_file),
    )
    try:
        return psycopg.connect(**params, autocommit=autocommit, row_factory=dict_row)
    except psycopg.OperationalError as exc:
        raise DbError(
            f"kb server {describe(server)}, database {target}: {first_line(exc)}"
        ) from exc


def describe(server: Server) -> str:
    """``host:port`` or the socket directory."""
    host = str(server.host)
    return host if host.startswith("/") else f"{host}:{server.port}"


def fingerprint(pem: str) -> str:
    """The SHA-256 of a PEM certificate, as openssl prints it (``AB:CD:...``): what the admin
    and the developer read out to each other to know the copy is the server's."""
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def first_line(exc: BaseException) -> str:
    """The first non-empty line of an error: libpq's are several, the first says what failed."""
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    return lines[0] if lines else type(exc).__name__


class Tx:
    """One transaction's queries: ``%(name)s`` parameters, rows as dicts."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self.conn = conn
        self.cur = conn.cursor(row_factory=dict_row)

    def all(self, query: str | sql.Composable, params: dict[str, Any] | None = None) -> list[Any]:
        self.cur.execute(query, params)  # type: ignore[arg-type]
        return self.cur.fetchall() if self.cur.description else []

    def one(self, query: str | sql.Composable, params: dict[str, Any] | None = None) -> Any:
        self.cur.execute(query, params)  # type: ignore[arg-type]
        return self.cur.fetchone() if self.cur.description else None

    def value(self, query: str | sql.Composable, params: dict[str, Any] | None = None) -> Any:
        row = self.one(query, params)
        return None if row is None else next(iter(row.values()))

    def exec(self, query: str | sql.Composable, params: dict[str, Any] | None = None) -> int:
        """Run a statement; the rows it touched."""
        self.cur.execute(query, params)  # type: ignore[arg-type]
        return self.cur.rowcount


@contextmanager
def transaction(conn: psycopg.Connection[Any], *, read_only: bool = False) -> Iterator[Tx]:
    """One transaction on *conn*, read-only on request (another developer's database)."""
    with conn.transaction():
        tx = Tx(conn)
        if read_only:
            tx.exec("SET TRANSACTION READ ONLY")
        yield tx


def lock_sync(tx: Tx, kind: str) -> None:
    """One sync of *kind* at a time per kb: wait until another's transaction has ended. A sync
    reads what kb holds and creates what is missing, so two at once each made the same record.
    It goes first in the transaction, before anything the sync compares with is read."""
    tx.exec("SELECT pg_advisory_xact_lock(hashtext(%(n)s))", {"n": f"kb_sync_{kind}"})


# --- schema -----------------------------------------------------------------------------

TABLES = (
    """CREATE TABLE IF NOT EXISTS records (
        id integer PRIMARY KEY,
        kind text NOT NULL CHECK (kind IN ('task', 'note', 'howto', 'feedback', 'reference',
            'decision', 'adr', 'term', 'session')),
        scope text NOT NULL CHECK (scope <> ''),
        title text NOT NULL,
        body text NOT NULL DEFAULT '',
        summary text,
        slug text UNIQUE,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL,
        pinned boolean NOT NULL DEFAULT false,
        pin_level text,
        tags text[] NOT NULL DEFAULT '{}',
        source text NOT NULL DEFAULT 'manual',
        external_id text,
        journal_ref text,
        archived_at timestamptz,
        done_at timestamptz,
        sched text,
        due date,
        window_rrule text,
        anchor date,
        days text,
        repeat text,
        snoozed_until date,
        skips integer NOT NULL DEFAULT 0,
        backlog boolean NOT NULL DEFAULT false,
        escalation text,
        stage text,
        synced_at timestamptz,
        origin text,
        brief text,
        estimate double precision,
        open_questions integer,
        odoo_tags text[] NOT NULL DEFAULT '{}',
        state text,
        accepted_on date,
        task_keys text[] NOT NULL DEFAULT '{}',
        synced_tags text[] NOT NULL DEFAULT '{}',
        odoo_id text,
        odoo_write_date text,
        session_id text UNIQUE,
        opened_at timestamptz,
        closed_at timestamptz,
        reason text,
        no_summary boolean NOT NULL DEFAULT false,
        title_hint text,
        -- an update task (docs/adr/0016): the commit that added its note to the default
        -- branch, and whether pulling that commit is the whole update
        git_commit text,
        pull_only boolean,
        -- hidden from the team: written by the trigger records_private from the scope and the
        -- peer, never by hand (docs/adr/0014, 0017)
        private boolean NOT NULL DEFAULT false,
        -- a direct task (docs/adr/0017): the other developer's handle, the addressee on the
        -- sender's record, the sender on the addressee's copy; the one reader of a private row
        peer text
    )""",
    "CREATE INDEX IF NOT EXISTS records_kind ON records (kind)",
    "CREATE INDEX IF NOT EXISTS records_scope ON records (scope)",
    "CREATE INDEX IF NOT EXISTS records_external_id ON records (external_id)",
    # what the search filters its candidates on, the team's policy column among them, read from
    # the index alone (docs/adr/0013)
    """CREATE INDEX IF NOT EXISTS records_view ON records (id)
        INCLUDE (scope, kind, archived_at, done_at, source, private, peer)""",
    """CREATE TABLE IF NOT EXISTS events (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        record_id integer NOT NULL REFERENCES records (id) ON DELETE CASCADE ON UPDATE CASCADE,
        kind text NOT NULL,
        at timestamptz NOT NULL,
        note text,
        payload text,
        session text,
        skip_window text
    )""",
    "CREATE INDEX IF NOT EXISTS events_record ON events (record_id, at DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS events_kind ON events (kind)",
    # one skip per (task, window end): two sessions settling the same window count it once
    """CREATE UNIQUE INDEX IF NOT EXISTS events_skip_window ON events (record_id, skip_window)
        WHERE kind = 'skip'""",
    """CREATE TABLE IF NOT EXISTS links (
        a integer NOT NULL REFERENCES records (id) ON DELETE CASCADE ON UPDATE CASCADE,
        type text NOT NULL CHECK (type IN ('RELATED', 'SUPERSEDES', 'BLOCKS', 'OPENED_IN',
            'TOUCHED', 'PART_OF')),
        b integer NOT NULL REFERENCES records (id) ON DELETE CASCADE ON UPDATE CASCADE,
        created_at timestamptz,
        origin text,
        PRIMARY KEY (a, type, b),
        CHECK (a <> b)
    )""",
    "CREATE INDEX IF NOT EXISTS links_b ON links (b, type)",
    # the search index, kept by the trigger below: one row per (term, field, record) with the
    # term's count and the field's length in terms, and one per (record, field) with the length
    # alone (the per-field record count and average length come from it). `private` copies the
    # record's for the team's policy: a column test per row, where a look-up of the record per
    # posting made a reader's search a hundred times slower.
    """CREATE TABLE IF NOT EXISTS postings (
        term text NOT NULL,
        field text NOT NULL,
        record_id integer NOT NULL REFERENCES records (id) ON DELETE CASCADE ON UPDATE CASCADE,
        tf integer NOT NULL,
        dl integer NOT NULL,
        private boolean NOT NULL,
        -- the search reads tf, dl and the policy's column from the index alone
        PRIMARY KEY (term, field, record_id) INCLUDE (tf, dl, private)
    )""",
    "CREATE INDEX IF NOT EXISTS postings_record ON postings (record_id)",
    """CREATE TABLE IF NOT EXISTS field_lengths (
        record_id integer NOT NULL REFERENCES records (id) ON DELETE CASCADE ON UPDATE CASCADE,
        field text NOT NULL,
        dl integer NOT NULL,
        private boolean NOT NULL,
        PRIMARY KEY (record_id, field)
    )""",
    "CREATE TABLE IF NOT EXISTS meta (name text PRIMARY KEY, props jsonb NOT NULL DEFAULT '{}')",
    "CREATE TABLE IF NOT EXISTS counters (name text PRIMARY KEY, value integer NOT NULL)",
    # the project scopes the owner hides from the team (kb scope private); `personal` is private
    # without a row. The team has no grant on it: it learns neither the names nor how many.
    """CREATE TABLE IF NOT EXISTS private_scopes (
        scope text PRIMARY KEY CHECK (scope NOT IN ('', 'global', 'personal')),
        since timestamptz NOT NULL DEFAULT now()
    )""",
)

# A version-1 database to version 2, run before TABLES (whose records_view then comes back with
# the policy's column): the private column, the index's `personal` renamed. records_private
# writes the column afterwards (rederive_private). Version 3: an update task's commit and
# pull_only (docs/adr/0016). Version 4: a direct task's peer (docs/adr/0017). Each step is safe
# to run twice.
RENAME_PERSONAL = """DO $u$ BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public'
               AND table_name = '{table}' AND column_name = 'personal') THEN
        ALTER TABLE {table} RENAME COLUMN personal TO private;
    END IF;
END $u$"""
UPGRADES: dict[int, tuple[str, ...]] = {
    2: (
        "ALTER TABLE records ADD COLUMN IF NOT EXISTS private boolean NOT NULL DEFAULT false",
        RENAME_PERSONAL.format(table="postings"),
        RENAME_PERSONAL.format(table="field_lengths"),
        "DROP INDEX IF EXISTS records_view",
    ),
    3: (
        "ALTER TABLE records ADD COLUMN IF NOT EXISTS git_commit text",
        "ALTER TABLE records ADD COLUMN IF NOT EXISTS pull_only boolean",
    ),
    4: (
        "ALTER TABLE records ADD COLUMN IF NOT EXISTS peer text",
        # TABLES makes it again with the peer, which the team's policy reads
        "DROP INDEX IF EXISTS records_view",
    ),
}

# The tokenizer, the same pattern as TOKEN. The database's collation is the builtin C.UTF-8
# (kb admin add-user), so lower() and \w follow Unicode, as Python's do.
FUNCTIONS = (
    r"""CREATE OR REPLACE FUNCTION kb_tokens(txt text) RETURNS SETOF text
    LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
        SELECT m[1] FROM regexp_matches(lower(coalesce(txt, '')), $re$\w+(?:[.'’:]\w+)*$re$, 'g')
            AS m
    $f$""",  # noqa: RUF001 - U+2019 is part of the pattern
    # a record's private flag follows its scope on every write, a raw one included, and cannot
    # be set by hand: an UPDATE of private alone writes it again from the scope
    """CREATE OR REPLACE FUNCTION kb_record_private() RETURNS trigger LANGUAGE plpgsql AS $f$
    BEGIN
        NEW.private := NEW.scope = 'personal'
            OR EXISTS (SELECT 1 FROM private_scopes p WHERE p.scope = NEW.scope);
        RETURN NEW;
    END
    $f$""",
    """CREATE OR REPLACE TRIGGER records_private BEFORE INSERT OR UPDATE OF scope, private
        ON records FOR EACH ROW EXECUTE FUNCTION kb_record_private()""",
    # and a direct task is private whatever its scope (docs/adr/0017). A trigger of its own, which
    # fires after records_private (triggers fire by name) and writes the whole flag: a kb older
    # than direct tasks, whose kb-setup writes records_private and its function again, never
    # touches it, so the flag of a direct task survives that kb-setup.
    """CREATE OR REPLACE FUNCTION kb_record_private_peer() RETURNS trigger LANGUAGE plpgsql AS $f$
    BEGIN
        NEW.private := NEW.peer IS NOT NULL OR NEW.scope = 'personal'
            OR EXISTS (SELECT 1 FROM private_scopes p WHERE p.scope = NEW.scope);
        RETURN NEW;
    END
    $f$""",
    """CREATE OR REPLACE TRIGGER records_private_peer
        BEFORE INSERT OR UPDATE OF scope, private, peer ON records
        FOR EACH ROW EXECUTE FUNCTION kb_record_private_peer()""",
    # and a change of private_scopes, a raw one included, writes the flag of that scope's
    # records in the same statement (`SET scope = scope` names the column records_private and
    # the index watch; the value stays)
    """CREATE OR REPLACE FUNCTION kb_private_scopes_changed() RETURNS trigger
    LANGUAGE plpgsql AS $f$
    BEGIN
        IF TG_OP <> 'INSERT' THEN
            UPDATE records SET scope = scope WHERE scope = OLD.scope;
        END IF;
        IF TG_OP <> 'DELETE' THEN
            UPDATE records SET scope = scope WHERE scope = NEW.scope;
        END IF;
        RETURN NULL;
    END
    $f$""",
    """CREATE OR REPLACE TRIGGER private_scopes_changed
        AFTER INSERT OR DELETE OR UPDATE OF scope ON private_scopes
        FOR EACH ROW EXECUTE FUNCTION kb_private_scopes_changed()""",
    """CREATE OR REPLACE FUNCTION kb_index_record() RETURNS trigger LANGUAGE plpgsql AS $f$
    BEGIN
        DELETE FROM postings WHERE record_id = NEW.id;
        DELETE FROM field_lengths WHERE record_id = NEW.id;
        WITH terms AS (
            SELECT f.field, t.term
            FROM (VALUES ('title', NEW.title), ('summary', NEW.summary), ('body', NEW.body),
                         ('brief', NEW.brief)) AS f (field, txt),
                 LATERAL kb_tokens(f.txt) AS t (term)
        ), lengths AS (
            SELECT field, count(*) AS dl FROM terms GROUP BY field
        ), stored AS (
            INSERT INTO field_lengths (record_id, field, dl, private)
            SELECT NEW.id, field, dl, NEW.private FROM lengths
        )
        INSERT INTO postings (term, field, record_id, tf, dl, private)
        SELECT t.term, t.field, NEW.id, count(*), l.dl, NEW.private
        FROM terms t JOIN lengths l USING (field) GROUP BY t.field, t.term, l.dl;
        RETURN NULL;
    END
    $f$""",
    """CREATE OR REPLACE TRIGGER records_index_insert AFTER INSERT ON records
        FOR EACH ROW EXECUTE FUNCTION kb_index_record()""",
    # `scope` stays in the column list: a column trigger never sees what a BEFORE trigger wrote
    # (records_private's flag), only the columns the UPDATE names; WHEN sees the final row
    """CREATE OR REPLACE TRIGGER records_index_update
        AFTER UPDATE OF id, scope, private, peer, title, summary, body, brief ON records
        FOR EACH ROW
        WHEN (OLD.id IS DISTINCT FROM NEW.id OR OLD.private IS DISTINCT FROM NEW.private
              OR OLD.title IS DISTINCT FROM NEW.title OR OLD.summary IS DISTINCT FROM NEW.summary
              OR OLD.body IS DISTINCT FROM NEW.body OR OLD.brief IS DISTINCT FROM NEW.brief)
        EXECUTE FUNCTION kb_index_record()""",
)

# what kb_team reads: a row whose record is private is never one of them (docs/adr/0013, 0014),
# unless the record is a direct task whose peer is the reader (docs/adr/0017): its role is
# kb_<peer>. An event or a link looks its records up (they are read a record at a time); the
# search index carries the record's flag, kept by the trigger that writes it, and never shows a
# private record, a direct task included: the peer reads it by id, never finds it by search.
# ('kb_' is PREFIX, a developer's role kb_<handle>)
VISIBLE = (
    "EXISTS (SELECT 1 FROM records r WHERE r.id = {col} "
    "AND (NOT r.private OR 'kb_' || r.peer = current_user))"
)
POLICIES = {
    "records": "NOT private OR 'kb_' || peer = current_user",
    "events": VISIBLE.format(col="events.record_id"),
    "links": f"{VISIBLE.format(col='links.a')} AND {VISIBLE.format(col='links.b')}",
    "postings": "NOT private",
    "field_lengths": "NOT private",
}
POLICY_NAME = "team_read"
# a record whose flag is not what its scope and peer say: none after any write, so a bootstrap
# and a change of private_scopes write exactly the records of the scopes that changed
STALE = """private IS DISTINCT FROM (scope = 'personal' OR peer IS NOT NULL
    OR EXISTS (SELECT 1 FROM private_scopes p WHERE p.scope = records.scope))"""


def role_exists(tx: Tx, name: str) -> bool:
    return tx.value("SELECT 1 FROM pg_roles WHERE rolname = %(n)s", {"n": name}) is not None


def bootstrap_schema(conn: psycopg.Connection[Any]) -> list[str]:
    """Idempotent, run by the database's owner: tables, the search trigger, row-level security,
    the team's read access, the counter. Returns what it could not do (no kb_team role: the
    database is not shared)."""
    notes: list[str] = []
    with transaction(conn) as tx:
        # one bootstrap at a time: two kb-setup runs must not race on CREATE ... IF NOT EXISTS
        tx.exec("SELECT pg_advisory_xact_lock(hashtext('kb_bootstrap'))")
        stored = stored_version(tx)
        if stored is not None and stored > SCHEMA_VERSION:
            # an older kb would write its triggers and policies over the newer ones
            raise DbError(
                f"this database is at schema {stored}, newer than this kb's {SCHEMA_VERSION}: "
                "upgrade kb first (nix profile upgrade kb), then run kb-setup"
            )
        if stored is not None:
            for version in range(stored + 1, SCHEMA_VERSION + 1):
                for statement in UPGRADES.get(version, ()):
                    tx.exec(statement)
        for statement in (*TABLES, *FUNCTIONS):
            tx.exec(statement)
        rederive_private(tx)
        for table in DERIVED_TABLES:
            tx.exec(
                sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(sql.Identifier(table))
            )
        database = tx.value("SELECT current_database()")
        tx.exec(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(database)))
        if role_exists(tx, TEAM_ROLE):
            team = sql.Identifier(TEAM_ROLE)
            tx.exec(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(database), team)
            )
            tx.exec(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(team))
            for table, condition in POLICIES.items():
                name = sql.Identifier(table)
                tx.exec(sql.SQL("GRANT SELECT ON {} TO {}").format(name, team))
                tx.exec(
                    sql.SQL("DROP POLICY IF EXISTS {} ON {}").format(
                        sql.Identifier(POLICY_NAME), name
                    )
                )
                tx.exec(
                    sql.SQL("CREATE POLICY {} ON {} FOR SELECT TO {} USING ({})").format(
                        sql.Identifier(POLICY_NAME), name, team, sql.SQL(condition)
                    )
                )
        else:
            notes.append(f"no role {TEAM_ROLE}: this database is not shared with a team")
        tx.exec(
            "INSERT INTO counters (name, value) VALUES (%(n)s, %(v)s) ON CONFLICT DO NOTHING",
            {"n": COUNTER_NAME, "v": COUNTER_START},
        )
        set_meta(tx, "schema", version=SCHEMA_VERSION)
    return notes


def drop_team_policies(conn: psycopg.Connection[Any]) -> None:
    """The team's read policies dropped, as the owner, before a restore replaces the tables they
    depend on. Until bootstrap_schema puts them back the team reads nothing: the old tables keep
    row-level security with no policy, and the restored ones come without the team's grant
    (docs/adr/0015)."""
    with transaction(conn) as tx:
        for table in POLICIES:
            tx.exec(
                sql.SQL("DROP POLICY IF EXISTS {} ON {}").format(
                    sql.Identifier(POLICY_NAME), sql.Identifier(table)
                )
            )


def stored_version(tx: Tx) -> int | None:
    """The schema version the database holds; None for a database without kb's tables."""
    if tx.value("SELECT to_regclass('public.meta')") is None:
        return None
    version = (get_meta(tx, "schema") or {}).get("version")
    return int(version) if version is not None else None


def schema_present(tx: Tx) -> bool:
    """True when every table exists and the schema is the version this kb writes."""
    found = {
        row["tablename"]
        for row in tx.all("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    }
    if not {*DERIVED_TABLES, *OWNER_TABLES} <= found:
        return False
    return (get_meta(tx, "schema") or {}).get("version") == SCHEMA_VERSION


# --- private scopes ---------------------------------------------------------------------


def rederive_private(tx: Tx, scope: str | None = None) -> int:
    """Write the private flag of every record (of *scope*, when named) whose flag is not what
    its scope and peer say; records_private computes it and the index follows. The records
    written."""
    # `SET scope = scope` names the column both triggers watch; the value stays
    return tx.exec(
        sql.SQL(
            "UPDATE records SET scope = scope "
            "WHERE (%(s)s::text IS NULL OR scope = %(s)s) AND {stale}"
        ).format(stale=sql.SQL(STALE)),
        {"s": scope},
    )


def private_scopes(tx: Tx) -> dict[str, dt.datetime]:
    """The project scopes made private, each with when; ``personal`` is private without a row."""
    return {
        row["scope"]: row["since"]
        for row in tx.all("SELECT scope, since FROM private_scopes ORDER BY scope")
    }


def set_private(tx: Tx, scope: str, private: bool) -> tuple[bool, int]:
    """Make the project scope *scope* private, or shared again: whether that changed anything,
    and how many of its records were hidden from the team or shown to it."""
    if scope in ("", "global", PERSONAL):
        raise DbError(
            f"scope {scope!r} cannot change: personal is always private, global always shared"
        )
    if private:
        changed = tx.exec(
            "INSERT INTO private_scopes (scope) VALUES (%(s)s) ON CONFLICT DO NOTHING",
            {"s": scope},
        )
    else:
        changed = tx.exec("DELETE FROM private_scopes WHERE scope = %(s)s", {"s": scope})
    if not changed:
        # nothing to change; a flag that disagrees with the scope all the same is set right
        return False, rederive_private(tx, scope)
    # private_scopes_changed has written the flag of every record of the scope; a direct task
    # stays private either way (docs/adr/0017)
    return True, tx.value(
        "SELECT count(*) FROM records WHERE scope = %(s)s AND peer IS NULL", {"s": scope}
    )


def next_id(tx: Tx) -> int:
    """The next record id; the counter row's lock serializes concurrent writers, and a rolled
    back transaction gives its id back."""
    value = tx.value(
        "UPDATE counters SET value = value + 1 WHERE name = %(n)s RETURNING value",
        {"n": COUNTER_NAME},
    )
    if value is None:
        raise DbError("the record counter is missing; run kb-setup")
    return int(value)


def counter_value(tx: Tx) -> int | None:
    """The counter's current value; None when it does not exist."""
    return tx.value("SELECT value FROM counters WHERE name = %(n)s", {"n": COUNTER_NAME})


# --- meta -------------------------------------------------------------------------------


def _encode(value: Any) -> Any:
    if isinstance(value, dt.datetime | dt.date):
        return value.isoformat()
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, str) and DATETIME_RE.fullmatch(value):
        return dt.datetime.fromisoformat(value)
    return value


def get_meta(tx: Tx, name: str) -> dict[str, Any] | None:
    """The properties of the meta row *name* (datetimes back as datetimes), None when absent."""
    row = tx.one("SELECT props FROM meta WHERE name = %(n)s", {"n": name})
    if row is None:
        return None
    return {"name": name, **{k: _decode(v) for k, v in row["props"].items()}}


def set_meta(tx: Tx, name: str, **props: Any) -> None:
    """Merge *props* into the meta row *name*; a None removes the key."""
    data = json.dumps({k: _encode(v) for k, v in props.items()}, default=str)
    tx.exec(
        "INSERT INTO meta (name, props) VALUES (%(n)s, jsonb_strip_nulls(%(p)s::jsonb)) "
        "ON CONFLICT (name) DO UPDATE SET props = jsonb_strip_nulls(meta.props || %(p)s::jsonb)",
        {"n": name, "p": data},
    )


def lock_meta(tx: Tx, name: str) -> None:
    """Create the meta row *name* when absent and lock it until the transaction ends."""
    tx.exec("INSERT INTO meta (name) VALUES (%(n)s) ON CONFLICT DO NOTHING", {"n": name})
    tx.exec("SELECT 1 FROM meta WHERE name = %(n)s FOR UPDATE", {"n": name})


def team_databases(tx: Tx) -> list[str]:
    """Every kb_* database this role may connect to, by name."""
    return [
        row["datname"]
        for row in tx.all(
            "SELECT datname FROM pg_database WHERE datname LIKE 'kb\\_%' AND datallowconn "
            "AND has_database_privilege(datname, 'CONNECT') ORDER BY datname"
        )
    ]


def identifiers(names: Sequence[str]) -> sql.Composable:
    """``a, b, c`` as quoted SQL identifiers."""
    return sql.SQL(", ").join(sql.Identifier(n) for n in names)
