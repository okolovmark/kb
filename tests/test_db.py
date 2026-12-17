"""The PostgreSQL layer: schema bootstrap, the id counter, the search index the trigger keeps,
the tokenizer in SQL and in Python, meta rows."""

import datetime as dt
import threading

import pytest

from kb import db

AT = dt.datetime(2026, 9, 14, 8, tzinfo=dt.UTC)


def insert(env, rid: int, **cols) -> None:
    values = {"id": rid, "kind": "note", "scope": "proj", "title": f"record {rid}"} | cols
    names = ", ".join(values)
    marks = ", ".join(f"%({k})s" for k in values)
    env.sql(
        f"INSERT INTO records ({names}, created_at, updated_at) VALUES ({marks}, %(at)s, %(at)s)",
        **values,
        at=AT,
    )


def test_bootstrap_is_idempotent_and_complete(kb_env):
    assert db.bootstrap_schema(kb_env.conn) == []
    assert db.bootstrap_schema(kb_env.conn) == []
    with db.transaction(kb_env.conn) as tx:
        assert db.schema_present(tx)
        assert db.counter_value(tx) == db.COUNTER_START
    tables = {r["tablename"] for r in kb_env.sql("SELECT tablename FROM pg_tables")}
    assert {*db.DERIVED_TABLES, *db.OWNER_TABLES} <= tables
    secured = {
        r["relname"] for r in kb_env.sql("SELECT relname FROM pg_class WHERE relrowsecurity")
    }
    assert set(db.DERIVED_TABLES) <= secured


class _Rollback(Exception):  # noqa: N818 - a way out, not an error
    """Raised to leave a transaction without committing it."""


def test_schema_absent_when_a_table_is_missing(kb_env):
    with pytest.raises(_Rollback), db.transaction(kb_env.conn) as tx:
        tx.exec("DROP TABLE field_lengths")
        assert not db.schema_present(tx)
        raise _Rollback
    with db.transaction(kb_env.conn) as tx:
        assert db.schema_present(tx)


def test_counter_serializes_concurrent_writers(kb_env):
    start = kb_env.value("SELECT value FROM counters")

    def allocate(out: list[int]) -> None:
        with kb_env.server.as_developer("mark") as conn:
            conn.autocommit = False
            for _ in range(20):
                with db.transaction(conn) as tx:
                    out.append(db.next_id(tx))

    results: list[list[int]] = [[] for _ in range(5)]
    threads = [threading.Thread(target=allocate, args=(r,)) for r in results]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ids = sorted(i for r in results for i in r)
    assert ids == list(range(start + 1, start + 101))


def test_a_rolled_back_transaction_gives_its_id_back(kb_env):
    start = kb_env.value("SELECT value FROM counters")
    with pytest.raises(RuntimeError), db.transaction(kb_env.conn) as tx:
        assert db.next_id(tx) == start + 1
        raise RuntimeError
    with db.transaction(kb_env.conn) as tx:
        assert db.next_id(tx) == start + 1


@pytest.mark.parametrize(
    "text",
    [
        "stock.picking _compute_state ODOO-1700 can't won’t a:b",  # noqa: RUF001
        "Hyphen-split, slash/split and plus+split; 3.14 v2.0",
        "Кириллица: Склад и ОСТАТКИ, ёлка",
        "__init__ x__y trailing. dots.. 'quoted' Mixed_Case_Word",
        "",
    ],
)
def test_the_sql_tokenizer_is_the_python_one(kb_env, text):
    rows = kb_env.sql("SELECT kb_tokens(%(t)s) AS t", t=text)
    assert [r["t"] for r in rows] == db.tokens(text)


def test_the_trigger_indexes_a_record_and_follows_edits(kb_env):
    insert(kb_env, 1, title="Stock picking", summary=None, body="picking picking pack")

    def postings():
        return {
            (r["field"], r["term"]): r["tf"]
            for r in kb_env.sql("SELECT field, term, tf FROM postings WHERE record_id = 1")
        }

    def lengths():
        return {
            r["field"]: r["dl"]
            for r in kb_env.sql("SELECT field, dl FROM field_lengths WHERE record_id = 1")
        }

    assert postings() == {
        ("title", "stock"): 1,
        ("title", "picking"): 1,
        ("body", "picking"): 2,
        ("body", "pack"): 1,
    }
    assert lengths() == {"title": 2, "body": 3}
    kb_env.sql("UPDATE records SET summary = 'one line', body = '' WHERE id = 1")
    assert postings() == {
        ("title", "stock"): 1,
        ("title", "picking"): 1,
        ("summary", "one"): 1,
        ("summary", "line"): 1,
    }
    assert lengths() == {"title": 2, "summary": 2}
    kb_env.sql("UPDATE records SET brief = 'the brief', pinned = true WHERE id = 1")
    assert lengths() == {"title": 2, "summary": 2, "brief": 2}
    kb_env.sql("DELETE FROM records WHERE id = 1")
    assert postings() == {}
    assert lengths() == {}


def test_raw_sql_writes_are_indexed_too(kb_env):
    insert(kb_env, 7, title="Written by hand")
    kb_env.sql("UPDATE records SET id = 8 WHERE id = 7")
    assert kb_env.value("SELECT count(*) FROM postings WHERE record_id = 8") == 3
    assert kb_env.value("SELECT count(*) FROM postings WHERE record_id = 7") == 0


def test_meta_round_trip(kb_env):
    with db.transaction(kb_env.conn) as tx:
        db.set_meta(tx, "odoo_sync:x", at=AT, ok=True, error=None, count=3)
        db.set_meta(tx, "odoo_sync:x", error="boom", count=None)
        assert db.get_meta(tx, "odoo_sync:x") == {
            "name": "odoo_sync:x",
            "at": AT,
            "ok": True,
            "error": "boom",
        }
        assert db.get_meta(tx, "nothing") is None


@pytest.mark.parametrize("handle", ["mark", "ivan_2", "a"])
def test_handles(handle):
    assert db.role_name(handle) == f"kb_{handle}"


@pytest.mark.parametrize("handle", ["", "Mark", "2mark", "mark-x", "a" * 31, "kb mark"])
def test_bad_handles(handle):
    with pytest.raises(db.DbError, match="not a handle"):
        db.check_handle(handle)


# version 1's index trigger, as it was before private scopes (docs/adr/0013)
V1_INDEX = """CREATE OR REPLACE FUNCTION kb_index_record() RETURNS trigger LANGUAGE plpgsql AS $f$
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
        INSERT INTO field_lengths (record_id, field, dl, personal)
        SELECT NEW.id, field, dl, NEW.scope = 'personal' FROM lengths
    )
    INSERT INTO postings (term, field, record_id, tf, dl, personal)
    SELECT t.term, t.field, NEW.id, count(*), l.dl, NEW.scope = 'personal'
    FROM terms t JOIN lengths l USING (field) GROUP BY t.field, t.term, l.dl;
    RETURN NULL;
END
$f$"""


def downgrade_to_v1(env) -> None:
    """The database as version 1 left it: no private column, flag or table, the index's
    column called personal, the policies on the scope, no update task columns, no peer,
    version 1 in meta."""
    env.sql("ALTER TABLE records DROP COLUMN git_commit, DROP COLUMN pull_only")
    for table in db.DERIVED_TABLES:
        env.sql(f"DROP POLICY IF EXISTS team_read ON {table}")
    env.sql("DROP TRIGGER records_private ON records")
    env.sql("DROP TRIGGER records_index_update ON records")  # it names the column
    env.sql("DROP FUNCTION kb_record_private()")
    env.sql("DROP TRIGGER records_private_peer ON records")
    env.sql("DROP FUNCTION kb_record_private_peer()")
    env.sql("ALTER TABLE records DROP COLUMN peer")
    env.sql("DROP TABLE private_scopes")
    env.sql("ALTER TABLE records DROP COLUMN private")  # takes records_view with it
    env.sql(
        "CREATE INDEX records_view ON records (id) "
        "INCLUDE (scope, kind, archived_at, done_at, source)"
    )
    env.sql("ALTER TABLE postings RENAME COLUMN private TO personal")
    env.sql("ALTER TABLE field_lengths RENAME COLUMN private TO personal")
    env.sql(V1_INDEX)
    env.sql(
        """CREATE OR REPLACE TRIGGER records_index_update
        AFTER UPDATE OF id, scope, title, summary, body, brief ON records FOR EACH ROW
        WHEN (OLD.id IS DISTINCT FROM NEW.id OR OLD.scope IS DISTINCT FROM NEW.scope
              OR OLD.title IS DISTINCT FROM NEW.title OR OLD.summary IS DISTINCT FROM NEW.summary
              OR OLD.body IS DISTINCT FROM NEW.body OR OLD.brief IS DISTINCT FROM NEW.brief)
        EXECUTE FUNCTION kb_index_record()"""
    )
    for table, condition in {
        "records": "scope <> 'personal'",
        "postings": "NOT personal",
        "field_lengths": "NOT personal",
    }.items():
        env.sql(f"CREATE POLICY team_read ON {table} FOR SELECT TO kb_team USING ({condition})")
    env.sql("UPDATE meta SET props = '{\"version\": 1}' WHERE name = 'schema'")


def test_bootstrap_upgrades_a_version_1_database_in_place(kb_env):
    """kb-setup on a version-1 database: every record kept, personal ones private, the index's
    flag renamed and still right, the team's policies on the flag, an update task's columns
    (version 3), a direct task's peer and the policies that name it (version 4), the current
    version in meta."""
    insert(kb_env, 1, title="Shared stock note")
    insert(kb_env, 2, scope="personal", title="Personal stock note")
    downgrade_to_v1(kb_env)
    with db.transaction(kb_env.conn) as tx:
        assert db.stored_version(tx) == 1
        assert not db.schema_present(tx)
    insert_v1 = "SELECT count(*) FROM postings WHERE personal AND record_id = 2"
    assert kb_env.value(insert_v1) > 0
    assert db.bootstrap_schema(kb_env.conn) == []
    with db.transaction(kb_env.conn) as tx:
        assert db.stored_version(tx) == db.SCHEMA_VERSION
        assert db.schema_present(tx)
    flags = {r["id"]: r["private"] for r in kb_env.sql("SELECT id, private FROM records")}
    assert flags == {1: False, 2: True}
    added = kb_env.sql(
        "SELECT column_name AS c FROM information_schema.columns WHERE table_name = 'records' "
        "AND column_name IN ('git_commit', 'pull_only', 'peer') ORDER BY 1"
    )
    assert [r["c"] for r in added] == ["git_commit", "peer", "pull_only"]
    by_record = {
        r["record_id"]: r["flags"]
        for r in kb_env.sql(
            "SELECT record_id, array_agg(DISTINCT private) AS flags FROM postings "
            "GROUP BY record_id"
        )
    }
    assert by_record == {1: [False], 2: [True]}
    quals = {
        r["tablename"]: r["qual"]
        for r in kb_env.sql(
            "SELECT tablename, qual FROM pg_policies WHERE policyname = 'team_read'"
        )
    }
    assert set(quals) == set(db.DERIVED_TABLES)
    assert all("private" in q and "personal" not in q for q in quals.values()), quals
    assert all("peer" in quals[t] for t in ("records", "events", "links")), quals
    assert all("peer" not in quals[t] for t in ("postings", "field_lengths")), quals
    view = kb_env.value("SELECT indexdef FROM pg_indexes WHERE indexname = 'records_view'")
    assert "private" in view
    # and it now hides a project scope too
    with db.transaction(kb_env.conn) as tx:
        assert db.set_private(tx, "proj", True) == (True, 1)
    assert kb_env.value("SELECT count(*) FROM postings WHERE NOT private") == 0


def test_bootstrap_refuses_a_database_newer_than_this_kb(kb_env):
    """An older kb's kb-setup would write its triggers and policies over the newer ones."""
    kb_env.sql(
        "UPDATE meta SET props = jsonb_set(props, '{version}', %(v)s::jsonb) WHERE name = 'schema'",
        v=str(db.SCHEMA_VERSION + 1),
    )
    try:
        with pytest.raises(db.DbError, match="newer than this kb's"):
            db.bootstrap_schema(kb_env.conn)
    finally:
        kb_env.sql(
            "UPDATE meta SET props = jsonb_set(props, '{version}', %(v)s::jsonb) "
            "WHERE name = 'schema'",
            v=str(db.SCHEMA_VERSION),
        )
