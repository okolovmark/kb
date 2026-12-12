"""The team server: every developer reads the others' kb and writes only their own, and nobody
but the owner sees a private record (personal, or of a scope made private) or anything derived
from one (docs/adr/0013, 0014).

`mark` is the CLI's user (kb_env); `ivan` reads mark's database through kb_team.
"""

import json
from pathlib import Path
from typing import Any

import psycopg
import pytest
from click.testing import CliRunner, Result

from conftest import READER, with_area
from kb import admin, db
from kb.cli import main

WRITES = {
    "records": "INSERT INTO records (id, kind, scope, title, created_at, updated_at) "
    "VALUES (999, 'note', 'proj', 'x', now(), now())",
    "events": "INSERT INTO events (record_id, kind, at) VALUES ({rid}, 'edited', now())",
    "links": "INSERT INTO links (a, type, b) VALUES ({rid}, 'RELATED', {other})",
    "postings": "INSERT INTO postings (term, field, record_id, tf, dl, private) "
    "VALUES ('x', 'title', {rid}, 1, 1, false)",
    "field_lengths": "INSERT INTO field_lengths (record_id, field, dl, private) "
    "VALUES ({rid}, 'x', 1, false)",
    "meta": "INSERT INTO meta (name) VALUES ('x')",
    "counters": "UPDATE counters SET value = value + 1",
    "private_scopes": "DELETE FROM private_scopes",
}


def kb(*args: str, code: int = 0) -> Result:
    result = CliRunner().invoke(main, with_area(list(args)))
    assert result.exit_code == code, result.output
    return result


def kb_json(*args: str, code: int = 0) -> Any:
    return json.loads(kb("--json", *args, code=code).stdout)


@pytest.fixture
def mark_kb(kb_env) -> dict[str, int]:
    """mark's kb: a project, a global and a personal record, a personal one linked to the
    project one both ways, events on all of them, a session that touched the personal one."""
    ids = {
        "proj": kb_json(
            "add",
            "Quarterly zebra report",
            "--kind",
            "note",
            "--scope",
            "proj",
            "--summary",
            "the zebra numbers",
        )["id"],
        "global": kb_json(
            "add",
            "Zebra conventions",
            "--kind",
            "reference",
            "--scope",
            "global",
            "--body",
            "how a zebra report is written",
        )["id"],
        "personal": kb_json(
            "add",
            "Xylophone lessons and the zebra",
            "--kind",
            "note",
            "--scope",
            "personal",
            "--body",
            "xylophone xylophone zebra",
        )["id"],
    }
    kb("link", str(ids["personal"]), "RELATED", str(ids["proj"]))
    kb("link", str(ids["global"]), "RELATED", str(ids["personal"]))
    kb("link", str(ids["proj"]), "RELATED", str(ids["global"]))
    kb("append", str(ids["personal"]), "a personal line")
    kb("append", str(ids["proj"]), "a project line")
    kb("session", "open", "--id", "s1", "--scope", "personal", "--source", "startup")
    kb("append", str(ids["personal"]), "touched in a personal session")
    return ids


def reader(kb_env, dbname: str = "kb_mark") -> psycopg.Connection[Any]:
    return kb_env.server.as_developer(READER, dbname)


def personal_ids(kb_env) -> list[int]:
    return [r["id"] for r in kb_env.sql("SELECT id FROM records WHERE scope = 'personal'")]


def test_a_reader_sees_no_row_derived_from_a_personal_record_in_any_table(kb_env, mark_kb) -> None:
    hidden = personal_ids(kb_env)
    assert mark_kb["personal"] in hidden and len(hidden) == 2  # the note and the session
    # the owner sees everything derived from them
    owner = {
        "events": kb_env.value(
            "SELECT count(*) FROM events WHERE record_id = ANY(%(i)s)", i=hidden
        ),
        "links": kb_env.value(
            "SELECT count(*) FROM links WHERE a = ANY(%(i)s) OR b = ANY(%(i)s)", i=hidden
        ),
        "postings": kb_env.value(
            "SELECT count(*) FROM postings WHERE record_id = ANY(%(i)s)", i=hidden
        ),
        "field_lengths": kb_env.value(
            "SELECT count(*) FROM field_lengths WHERE record_id = ANY(%(i)s)", i=hidden
        ),
    }
    assert all(owner.values()), owner
    with reader(kb_env) as conn:

        def count(query: str) -> int:
            return conn.execute(query, {"i": hidden}).fetchone()["count"]

        assert count("SELECT count(*) FROM records WHERE id = ANY(%(i)s)") == 0
        assert count("SELECT count(*) FROM records WHERE scope = 'personal'") == 0
        assert count("SELECT count(*) FROM events WHERE record_id = ANY(%(i)s)") == 0
        assert count("SELECT count(*) FROM links WHERE a = ANY(%(i)s) OR b = ANY(%(i)s)") == 0
        assert count("SELECT count(*) FROM postings WHERE record_id = ANY(%(i)s)") == 0
        assert count("SELECT count(*) FROM field_lengths WHERE record_id = ANY(%(i)s)") == 0
        # not even a word: the term only the personal record holds has no posting
        assert count("SELECT count(*) FROM postings WHERE term = 'xylophone'") == 0
        # and what is not personal is all there
        assert count("SELECT count(*) FROM records") == kb_env.value(
            "SELECT count(*) FROM records WHERE scope <> 'personal'"
        )
        assert count("SELECT count(*) FROM links") == 1  # proj RELATED global
        # the tables that are no record's are not the team's at all
        for table in db.OWNER_TABLES:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(f"SELECT * FROM {table}")


@pytest.mark.parametrize("hidden", ["personal", "secret"])
def test_a_record_moved_into_or_out_of_a_private_scope_is_hidden_or_shown_whole(
    kb_env, mark_kb, hidden: str
) -> None:
    """The search index follows a record's scope: a record moved into personal or into a
    private project scope (even by raw SQL) leaves the team's postings with every word, one
    moved back comes back."""
    kb_env.sql("INSERT INTO private_scopes (scope) VALUES ('secret')")
    proj = mark_kb["proj"]

    def seen() -> tuple[int, int, int]:
        with reader(kb_env) as conn:
            return tuple(
                conn.execute(q, {"i": proj}).fetchone()["n"]
                for q in (
                    "SELECT count(*) AS n FROM records WHERE id = %(i)s",
                    "SELECT count(*) AS n FROM postings WHERE record_id = %(i)s",
                    "SELECT count(*) AS n FROM field_lengths WHERE record_id = %(i)s",
                )
            )

    before = seen()
    assert before[0] == 1 and before[1] > 0 and before[2] > 0
    kb_env.sql("UPDATE records SET scope = %(s)s WHERE id = %(i)s", s=hidden, i=proj)
    assert seen() == (0, 0, 0)
    kb_env.sql("UPDATE records SET scope = 'proj' WHERE id = %(i)s", i=proj)
    assert seen() == before


def test_a_reader_s_search_never_finds_or_counts_a_personal_record(
    kb_env, mark_kb, monkeypatch
) -> None:
    """The personal record matches neither by its own words nor by a shared one, and the term
    statistics the ranking uses are counted without it: ivan's scores are the scores of a kb
    that never held it."""
    owner_hits = kb_json("search", "zebra xylophone", "--scope", "personal")["hits"]
    assert mark_kb["personal"] in [h["id"] for h in owner_hits]
    as_owner = {
        h["id"]: h["score"] for h in kb_json("search", "zebra report", "--scope", "proj")["hits"]
    }
    ivan_config = kb_env.home / "ivan.toml"
    ivan_config.write_text(
        kb_env.server.server_toml(READER) + f'[scopes]\nproj = "{kb_env.proj}"\n'
    )
    monkeypatch.setenv("KB_CONFIG", str(ivan_config))
    assert kb_json("search", "xylophone", "--user", "mark")["hits"] == []
    hits = kb_json("search", "zebra report", "--user", "mark", "--scope", "proj")["hits"]
    as_reader = {h["id"]: h["score"] for h in hits}
    assert set(as_reader) == set(as_owner)
    # the same records, scored on statistics without the personal one: the owner's view counts
    # it (a record of the store, as Lucene did), the reader's does not
    assert as_reader != pytest.approx(as_owner)
    # the owner's statistics once the personal record is gone are the reader's
    kb_env.sql("DELETE FROM records WHERE scope = 'personal'")
    monkeypatch.setenv("KB_CONFIG", str(kb_env.config_file))
    again = kb_json("search", "zebra report", "--scope", "proj")["hits"]
    assert {h["id"]: h["score"] for h in again} == pytest.approx(as_reader)


@pytest.mark.parametrize("table", sorted(WRITES))
def test_a_reader_cannot_write_anything(kb_env, mark_kb, table: str) -> None:
    statement = WRITES[table].format(rid=mark_kb["proj"], other=mark_kb["global"])
    with reader(kb_env) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(statement)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE records SET title = 'mine now'",
        "DELETE FROM records",
        "DELETE FROM events",
        "DELETE FROM links",
        "TRUNCATE records CASCADE",
        "ALTER TABLE records DISABLE ROW LEVEL SECURITY",
        "DROP POLICY team_read ON records",
        "CREATE TABLE public.mine (x int)",
        "CREATE TEMP TABLE mine (x int)",
        "CREATE SCHEMA mine",
        "SELECT lo_create(0)",
        "SELECT lo_from_bytea(0, 'x')",
        "SELECT lo_import('/etc/hostname')",
    ],
)
def test_a_reader_cannot_change_or_widen_anything(kb_env, mark_kb, statement: str) -> None:
    with reader(kb_env) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(statement)
    assert kb_env.value("SELECT count(*) FROM records") == 4


def test_a_reader_s_grant_widens_nothing(kb_env, mark_kb) -> None:
    """A GRANT by someone without the grant option is a warning in Postgres, not an error: what
    matters is that nobody outside the team gains anything."""
    with reader(kb_env) as conn:
        conn.execute("GRANT SELECT ON records TO PUBLIC")
        conn.execute("GRANT ALL ON DATABASE kb_mark TO PUBLIC")
    with kb_env.server.superuser("kb_mark") as conn:
        found = conn.execute(
            "SELECT has_table_privilege('kb_admin', 'records', 'SELECT') AS t, "
            "has_database_privilege('kb_admin', 'kb_mark', 'CONNECT') AS d"
        ).fetchone()
    assert found == {"t": False, "d": False}


def test_the_cli_reads_another_kb_and_refuses_to_write_it(kb_env, mark_kb, monkeypatch) -> None:
    ivan_config = kb_env.home / "ivan.toml"
    ivan_config.write_text(
        kb_env.server.server_toml(READER) + f'[scopes]\nproj = "{kb_env.proj}"\n'
    )
    monkeypatch.setenv("KB_CONFIG", str(ivan_config))
    proj, personal = mark_kb["proj"], mark_kb["personal"]
    shown = kb("show", f"mark:{proj}").output
    assert shown.startswith(f"[mark:{proj}] Quarterly zebra report")
    assert "RELATED -> [mark:" in shown  # the global record, in mark's ids
    assert "hidden" not in shown  # a link to a personal record is no link at all to ivan
    assert kb_json("show", str(proj), "--user", "mark")["user"] == "mark"
    assert kb("show", f"mark:{personal}", code=1).output.strip() == f"Error: no record {personal}"
    assert kb("show", f"mark:{proj}", "--field", "summary").output == "the zebra numbers\n"
    assert kb_json("show", f"mark:{proj}", "--field", "id", "--field", "title") == {
        "user": "mark",
        "id": proj,
        "title": "Quarterly zebra report",
    }
    assert [lk["id"] for lk in kb_json("links", f"mark:{proj}")["links"]] == [mark_kb["global"]]
    assert [n["id"] for n in kb_json("graph", f"mark:{proj}", "--depth", "3")["nodes"]] == [
        mark_kb["global"]
    ]
    events = kb_json("log", f"mark:{proj}")["events"]
    assert [e["kind"] for e in events] == ["edited", "linked", "created"]
    rows = kb("query", "--user", "mark", "SELECT count(*) AS n FROM records").stdout
    assert json.loads(rows) == {"n": 2}
    # writes: refused by kb, and by the database for raw SQL
    refused = kb("append", f"mark:{proj}", "mine now", code=1).output
    assert f"no record mark:{proj} in your kb: mark's records are read with kb show" in refused
    own = kb_json("add", "Ivan's own note", "--kind", "note", "--scope", "proj")["id"]
    linked = kb("link", str(own), "RELATED", f"mark:{proj}", code=1).output
    assert "written or linked to by nobody but them" in linked
    raw = kb("query", "--user", "mark", "UPDATE records SET title = 'x'", code=1).output
    assert raw.startswith("Error: read-only: ")
    assert kb("show", f"mark:{proj}", "--user", "olga", code=2).output.count("one kb per command")
    # a glossary key's scope in front is not a handle
    assert (
        kb("show", "proj:term:Nothing", code=1).output.strip()
        == "Error: no record proj:term:Nothing"
    )


def test_a_personal_record_never_merges_into_a_shared_one(kb_env, mark_kb) -> None:
    """A merge moves events (old bodies among them) and links: personal into shared would hand
    the team the personal history, so kb refuses it, and kb consolidate never proposes it."""
    refused = kb("merge", str(mark_kb["personal"]), str(mark_kb["global"]), code=1).output
    assert "a private record and a shared one do not merge" in refused
    assert kb("merge", str(mark_kb["global"]), str(mark_kb["personal"]), code=1).exit_code == 1
    assert (
        kb_env.value(
            "SELECT count(*) FROM events WHERE record_id = %(g)s AND payload LIKE '%%private%%'",
            g=mark_kb["global"],
        )
        == 0
    )
    twin = kb_json(
        "add",
        "Xylophone lessons and the zebra again",
        "--kind",
        "note",
        "--scope",
        "global",
        "--body",
        "xylophone xylophone zebra",
        "--distinct",
    )["id"]
    proposals = kb_json("consolidate")["proposals"]
    merged = [{r["id"] for r in p["records"]} for p in proposals if p["action"] == "merge"]
    assert not any({mark_kb["personal"], twin} <= group for group in merged)


def test_a_record_of_a_private_scope_never_merges_into_a_shared_one(kb_env, mark_kb) -> None:
    """The rule is the personal one's, for every private record: kb merge refuses, kb
    consolidate proposes no such merge, and two private records still merge."""
    kb_json("scope", "private", "proj")
    refused = kb("merge", str(mark_kb["proj"]), str(mark_kb["global"]), code=1).output
    assert "a private record and a shared one do not merge" in refused
    twin = kb_json(
        "add",
        "Quarterly zebra report",
        "--kind",
        "note",
        "--scope",
        "global",
        "--summary",
        "the zebra numbers",
        "--distinct",
    )["id"]
    proposals = kb_json("consolidate")["proposals"]
    merged = [{r["id"] for r in p["records"]} for p in proposals if p["action"] == "merge"]
    assert not any({mark_kb["proj"], twin} <= group for group in merged)
    kept = kb_json("merge", str(mark_kb["personal"]), str(mark_kb["proj"]))["keep"]
    assert kept["id"] == mark_kb["proj"]


def scope_rows(kb_env, ids: list[int]) -> dict[str, int]:
    """What ivan reads of the records *ids*: their rows, events, links, postings, lengths, and
    the postings of the word only the project record holds."""
    queries = {
        "records": "SELECT count(*) AS n FROM records WHERE id = ANY(%(i)s)",
        "events": "SELECT count(*) AS n FROM events WHERE record_id = ANY(%(i)s)",
        "links": "SELECT count(*) AS n FROM links WHERE a = ANY(%(i)s) OR b = ANY(%(i)s)",
        "postings": "SELECT count(*) AS n FROM postings WHERE record_id = ANY(%(i)s)",
        "field_lengths": "SELECT count(*) AS n FROM field_lengths WHERE record_id = ANY(%(i)s)",
        "its own word": "SELECT count(*) AS n FROM postings WHERE term = 'quarterly'",
    }
    with reader(kb_env) as conn:
        return {name: conn.execute(q, {"i": ids}).fetchone()["n"] for name, q in queries.items()}


def test_a_private_scope_is_hidden_from_the_team_in_every_table_until_shared(
    kb_env, mark_kb
) -> None:
    """kb scope private hides a project scope as personal is hidden: its records, their events,
    every link with an end in it, every posting and length; the owner keeps all of it, and kb
    scope share brings every row back."""
    ids = [r["id"] for r in kb_env.sql("SELECT id FROM records WHERE scope = 'proj'")]
    before = scope_rows(kb_env, ids)
    assert all(before.values()), before
    assert kb_json("scope", "private", "proj") == {
        "action": "private",
        "name": "proj",
        "records": len(ids),
    }
    assert scope_rows(kb_env, ids) == dict.fromkeys(before, 0)
    assert kb_json("show", str(mark_kb["proj"]))["private"] is True
    assert kb_json("search", "quarterly", "--scope", "proj")["hits"][0]["id"] == mark_kb["proj"]
    assert kb("scope", "private", "proj").output == "scope proj is already private\n"
    shown = kb_json("scope", "share", "proj")
    assert shown == {"action": "shared", "name": "proj", "records": len(ids)}
    assert scope_rows(kb_env, ids) == before
    assert kb("scope", "share", "proj").output == "scope proj is not private\n"


def test_the_team_learns_no_private_scope_s_name(kb_env, mark_kb) -> None:
    """Which scopes are private is the owner's table, granted to nobody; no policy, function or
    statistic the team can read names one."""
    kb_json("scope", "private", "proj")
    kb_env.sql("ANALYZE records")
    assert kb_env.value("SELECT count(*) FROM pg_stats WHERE tablename = 'records'") > 0
    with reader(kb_env) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM private_scopes")
        quals = [
            r["qual"]
            for r in conn.execute("SELECT qual FROM pg_policies WHERE policyname = 'team_read'")
        ]
        assert len(quals) == len(db.DERIVED_TABLES)
        assert not any("proj" in q for q in quals)
        source = conn.execute(
            "SELECT string_agg(prosrc, ' ') AS s FROM pg_proc WHERE proname LIKE 'kb\\_%'"
        ).fetchone()["s"]
        assert "private_scopes" in source and "proj" not in source
        # PostgreSQL hides a table's statistics from a role its row-level security applies to
        stats = "SELECT count(*) AS n FROM pg_stats WHERE tablename = 'records'"
        assert conn.execute(stats).fetchone()["n"] == 0
        scopes = conn.execute("SELECT DISTINCT scope FROM records ORDER BY scope").fetchall()
        assert [r["scope"] for r in scopes] == ["global"]


def test_a_record_s_private_flag_follows_its_scope_and_nothing_else(kb_env, mark_kb) -> None:
    """The flag is the database's: a raw write of it is written again from the scope, a raw
    change of private_scopes rewrites it at once, and a record added to a private scope is
    private from its insert, its words never indexed for the team."""
    proj = mark_kb["proj"]

    def flag(rid: int) -> bool:
        return kb_env.value("SELECT private FROM records WHERE id = %(i)s", i=rid)

    kb_env.sql("UPDATE records SET private = true WHERE id = %(i)s", i=proj)
    assert flag(proj) is False
    kb_env.sql("INSERT INTO private_scopes (scope) VALUES ('proj')")
    assert flag(proj) is True
    assert scope_rows(kb_env, [proj])["postings"] == 0
    kb_env.sql("DELETE FROM private_scopes")
    assert flag(proj) is False
    assert scope_rows(kb_env, [proj])["postings"] > 0
    kb_json("scope", "private", "proj")
    kb_env.sql("UPDATE records SET private = false WHERE id = %(i)s", i=proj)
    assert flag(proj) is True
    new = kb_json("add", "Another quarterly line", "--kind", "note", "--scope", "proj")["id"]
    assert flag(new) is True
    with reader(kb_env) as conn:
        found = conn.execute(
            "SELECT count(*) AS n FROM postings WHERE record_id = %(i)s", {"i": new}
        ).fetchone()
    assert found["n"] == 0
    assert kb_env.value("SELECT count(*) FROM postings WHERE record_id = %(i)s", i=new) > 0


def test_scope_private_refuses_global_personal_and_a_scope_nobody_knows(kb_env) -> None:
    for name in ("global", "personal"):
        assert "cannot change" in kb("scope", "private", name, code=2).output
        assert "cannot change" in kb("scope", "share", name, code=2).output
    unknown = kb("scope", "private", "nowhere", code=2).output
    assert "scope 'nowhere' is not in [scopes] and holds no record" in unknown
    # a scope of records this machine has no [scopes] line for is still the owner's to hide
    kb_env.sql(
        "INSERT INTO records (id, kind, scope, title, created_at, updated_at) "
        "VALUES (900, 'note', 'elsewhere', 'from another machine', now(), now())"
    )
    assert kb_json("scope", "private", "elsewhere")["records"] == 1


def test_scope_add_private_and_scope_list(kb_env, tmp_path: Path) -> None:
    side = tmp_path / "side"
    side.mkdir()
    added = kb_json("scope", "add", "side", str(side), "--private")
    assert (added["action"], added["private"]) == ("added", True)
    assert kb_env.value("SELECT scope FROM private_scopes") == "side"
    rows = {r["name"]: r["private"] for r in kb_json("scope", "list")["scopes"]}
    assert rows == {"proj": False, "side": True}
    lines = kb("scope", "list").output.splitlines()
    assert [line.endswith("(private)") for line in lines] == [False, True]
    # re-running is safe, and the scope stays private
    assert kb_json("scope", "add", "side", str(side), "--private")["action"] == "exists"
    assert kb_env.value("SELECT count(*) FROM private_scopes") == 1


def test_team_search_merges_every_kb_by_reciprocal_rank(kb_env, mark_kb, monkeypatch) -> None:
    ivan_config = kb_env.home / "ivan.toml"
    ivan_config.write_text(
        kb_env.server.server_toml(READER) + f'[scopes]\nproj = "{kb_env.proj}"\n'
    )
    monkeypatch.setenv("KB_CONFIG", str(ivan_config))
    with reader(kb_env, "kb_ivan") as conn:
        conn.execute("TRUNCATE records CASCADE")
    mine = kb_json("add", "Zebra crossing notes of ivan", "--kind", "note", "--scope", "proj")["id"]
    hits = kb_json("search", "zebra", "--team", "--scope", "proj")["hits"]
    refs = [h["ref"] for h in hits]
    # every kb's first hit before any kb's second; yours first among equals
    assert refs[0] == str(mine)
    assert refs[1] == f"mark:{mark_kb['proj']}" or refs[1].startswith("mark:")
    assert {h["user"] for h in hits} == {"ivan", "mark"}
    assert f"mark:{mark_kb['personal']}" not in refs
    text = kb("search", "zebra", "--team", "--scope", "proj").output.splitlines()
    assert text[0].startswith(f"[{mine}] note ") and text[1].startswith("[mark:")
    assert kb("search", "zebra", "--team", "--user", "mark", code=2).output.count("pick one")


def test_the_admin_reads_no_kb_and_bypasses_nothing(kb_env, mark_kb) -> None:
    with kb_env.server.admin() as conn:
        found = conn.execute(
            "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole FROM pg_roles "
            "WHERE rolname = 'kb_admin'"
        ).fetchone()
        assert found == {
            "rolsuper": False,
            "rolbypassrls": False,
            "rolcreatedb": True,
            "rolcreaterole": True,
        }
        assert conn.execute(
            "SELECT has_database_privilege('kb_mark', 'CONNECT') AS c"
        ).fetchone() == {"c": False}
    with pytest.raises(psycopg.OperationalError, match="permission denied for database"):
        kb_env.server.connect_as(db.ADMIN_ROLE, "kb_mark", kb_env.server.admin_password)


def test_add_user_and_remove_user(kb_env, monkeypatch) -> None:
    """add-user: a login role in the team and its own database, shared; remove-user: no login,
    the database stays, read by the team, written by nobody."""
    admin_auth = kb_env.home / "admin-auth"
    admin_auth.write_text(kb_env.server.admin_password + "\n")
    added = kb_json("admin", "--password-file", str(admin_auth), "add-user", "petr")
    assert (added["role"], added["database"]) == ("kb_petr", "kb_petr")
    assert len(added["password"]) == 23 and added["notes"] == []
    again = kb("admin", "--password-file", str(admin_auth), "add-user", "petr", code=1)
    assert "role kb_petr exists already" in again.output
    with kb_env.server.connect_as("kb_petr", "kb_petr", added["password"]) as conn:
        conn.execute(
            "INSERT INTO records (id, kind, scope, title, created_at, updated_at) "
            "VALUES (300, 'note', 'proj', 'petr''s note', now(), now())"
        )
        provider = conn.execute(
            "SELECT datlocprovider AS p FROM pg_database WHERE datname = 'kb_petr'"
        ).fetchone()
        assert provider["p"] == "b"  # builtin C.UTF-8: the tokenizer's Unicode classes
    users = kb_json("admin", "--password-file", str(admin_auth), "users")["users"]
    assert {"role": "kb_petr", "login": True, "database": True} in users
    # mark reads petr's database at once
    assert kb_json("show", "petr:300")["title"] == "petr's note"
    removed = kb("admin", "--password-file", str(admin_auth), "remove-user", "petr").output
    assert "kb_petr can no longer log in" in removed
    with pytest.raises(psycopg.OperationalError):
        kb_env.server.connect_as("kb_petr", "kb_petr", added["password"])
    assert kb_json("show", "petr:300")["title"] == "petr's note"  # the team still reads it
    users = kb_json("admin", "--password-file", str(admin_auth), "users")["users"]
    assert {"role": "kb_petr", "login": False, "database": True} in users
    refused = kb("admin", "--password-file", str(admin_auth), "remove-user", "mark", code=1)
    assert "that is you" in refused.output


def test_add_user_refuses_a_bad_handle_and_a_kept_database(kb_env) -> None:
    admin_auth = kb_env.home / "admin-auth"
    admin_auth.write_text(kb_env.server.admin_password + "\n")
    nothing = kb(
        "admin", "--password-file", str(admin_auth), "add-user", "vera",
        "--cert-out", str(kb_env.home / "vera.crt"), code=2,
    ).output  # fmt: skip
    assert "no copy of the server's certificate here to hand over" in nothing
    with kb_env.server.superuser() as conn:
        assert not admin.role_exists(conn, "kb_vera")  # refused before anything was made
    assert (
        "not a handle"
        in kb("admin", "--password-file", str(admin_auth), "add-user", "Bad-1", code=1).output
    )
    missing = kb("admin", "--password-file", str(kb_env.home / "none"), "users", code=1).output
    assert "kb_admin's password" in missing


def test_the_admin_s_first_user_needs_no_config(kb_env, monkeypatch) -> None:
    """The admin adds themselves before kb-setup ever ran: --host names the server."""
    admin_auth = kb_env.home / "admin-auth"
    admin_auth.write_text(kb_env.server.admin_password + "\n")
    monkeypatch.setenv("KB_CONFIG", str(kb_env.home / "empty.toml"))
    refused = kb("admin", "--password-file", str(admin_auth), "users", code=1).output
    assert "kb admin --host HOST, or kb-setup" in refused
    socket = str(kb_env.server.socket_dir)
    added = kb_json(
        "admin", "--password-file", str(admin_auth), "--host", socket, "add-user", "una"
    )
    assert added["database"] == "kb_una"


def test_a_scram_verifier_is_what_postgres_accepts(kb_env) -> None:
    verifier = admin.scram_verifier("pencil", salt=b"0123456789abcdef")
    assert verifier.startswith("SCRAM-SHA-256$4096:MDEyMzQ1Njc4OWFiY2RlZg==$")
    with kb_env.server.superuser() as conn:
        conn.execute("DROP ROLE IF EXISTS scram_probe")
        conn.execute(f"CREATE ROLE scram_probe LOGIN PASSWORD '{verifier}'")
        conn.execute("GRANT CONNECT ON DATABASE postgres TO scram_probe")
    with kb_env.server.connect_as("scram_probe", "postgres", "pencil") as conn:
        assert conn.execute("SELECT current_user AS u").fetchone() == {"u": "scram_probe"}
    with kb_env.server.superuser() as conn:
        conn.execute("REVOKE CONNECT ON DATABASE postgres FROM scram_probe")
        conn.execute("DROP ROLE scram_probe")


def test_new_passwords_are_readable_and_distinct() -> None:
    made = {admin.new_password() for _ in range(50)}
    assert len(made) == 50
    for password in made:
        groups = password.split("-")
        assert [len(g) for g in groups] == [5, 5, 5, 5]
        assert set("".join(groups)) <= set(admin.PASSWORD_ALPHABET)


def test_a_password_file_is_one_line(tmp_path: Path) -> None:
    assert db.read_password(tmp_path / "absent") is None
    empty = tmp_path / "empty"
    empty.write_text("\n")
    with pytest.raises(db.DbError, match="empty"):
        db.read_password(empty)
