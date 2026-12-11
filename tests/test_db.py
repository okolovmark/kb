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
    assert {*db.DERIVED_TABLES, "meta", "counters"} <= tables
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
