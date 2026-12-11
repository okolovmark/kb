"""kb status, kb query (SQL), kb backup / restore against the fixture server; version and help."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from conftest import with_area
from kb import db
from kb.cli import App, kb_version, main, version_text
from kb.runner import Call, RecordingRunner


def kb(*args: str, code: int = 0, obj: App | None = None):
    result = CliRunner().invoke(main, with_area(list(args)), obj=obj)
    assert result.exit_code == code, result.output
    return result


def rows(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines()]


# --- query ------------------------------------------------------------------------------


@pytest.mark.usefixtures("kb_env")
def test_query_reads_and_writes_sql_with_parameters() -> None:
    first = json.loads(kb("--json", "add", "Probe one", "--kind", "note", "--scope", "proj").stdout)
    kb("add", "Probe two", "--kind", "note", "--scope", "proj", "--tag", "demo")
    found = kb(
        "query",
        "SELECT id, title, tags, created_at FROM records WHERE title LIKE %(p)s ORDER BY id",
        "-p",
        "p=Probe%",
    )
    got = rows(found.stdout)
    assert [r["title"] for r in got] == ["Probe one", "Probe two"]
    assert got[0]["id"] == first["id"] and got[1]["tags"] == ["demo"]
    assert got[0]["created_at"].endswith("+00:00")  # ISO text, UTC
    assert found.stderr == ""
    # a write: the rows touched on stderr, nothing on stdout; the search index follows it
    written = kb(
        "query",
        "UPDATE records SET summary = 'zebra crossing' WHERE id = %(i)s",
        "-p",
        f"i={first['id']}",
    )
    assert (written.stdout, written.stderr) == ("", "rows: 1\n")
    hits = json.loads(kb("--json", "search", "zebra").stdout)["hits"]
    assert [h["id"] for h in hits] == [first["id"]]
    # JSON parameters, and the numbers and booleans of a row
    counted = rows(
        kb(
            "query", "SELECT count(*) AS n, %(flag)s::bool AS f FROM records", "-p", "flag=true"
        ).stdout
    )
    assert counted == [{"n": 2, "f": True}]


@pytest.mark.usefixtures("kb_env")
def test_query_names_the_replacement_for_cypher_and_reports_sql_errors() -> None:
    for cypher in (
        "MATCH (r:Record {external_id: $k}) RETURN r.id AS id",
        "match (r) return r",
        "RETURN 1",
        "CREATE (p:Probe)",
        "OPTIONAL MATCH (a)-[:RELATED]->(b) RETURN b",
    ):
        refused = kb("query", cypher, code=1)
        assert "kb query takes SQL now" in refused.output, cypher
        assert "kb show REF --field F --json" in refused.output
    # SQL that starts like Cypher's keywords is SQL: a CTE, a MERGE INTO
    from kb.cli import looks_like_cypher  # noqa: PLC0415

    assert not looks_like_cypher("WITH t AS (SELECT 1 AS n) SELECT n FROM t")
    assert not looks_like_cypher("WITH RECURSIVE r(n) AS (SELECT 1) SELECT * FROM r")
    assert not looks_like_cypher(
        "MERGE INTO records r USING x ON r.id = x.id WHEN MATCHED THEN DO NOTHING"
    )
    assert not looks_like_cypher("SELECT 'a -> b' AS arrow")
    counted = kb("query", "WITH t AS (SELECT count(*) AS n FROM records) SELECT n FROM t")
    assert json.loads(counted.stdout) == {"n": 0}
    broken = kb("query", "SELECT FROM WHERE", code=1)
    assert broken.output.startswith("Error: syntax error at or near")
    assert broken.output.count("\n") == 1


def test_parse_params() -> None:
    from kb.cli import parse_params  # noqa: PLC0415

    assert parse_params(("a=1", "b=x", "c=[1, 2]", 'd={"k": true}', "e=")) == {
        "a": 1,
        "b": "x",
        "c": [1, 2],
        "d": {"k": True},
        "e": "",
    }


# --- status -----------------------------------------------------------------------------


@pytest.mark.usefixtures("kb_env")
def test_status_ok_against_the_server() -> None:
    kb("add", "Counted", "--kind", "note", "--scope", "proj")
    result = kb("status")
    assert "(reachable)" in result.output
    assert "database:     kb_mark as kb_mark" in result.output
    assert "schema:       ok" in result.output
    info = json.loads(kb("--json", "status").stdout)
    assert info["reachable"] is True and info["schema_ok"] is True
    assert (info["counter"], info["records"]) == (db.COUNTER_START + 1, 1)
    assert "mark" in info["team"]
    assert info["postgres"].startswith("18")


def test_status_exits_1_when_the_schema_is_older(kb_env) -> None:
    kb_env.sql("UPDATE meta SET props = '{\"version\": 0}' WHERE name = 'schema'")
    try:
        result = kb("status", code=1)
        assert "schema:       missing or older than this kb, run kb-setup" in result.output
    finally:
        db.bootstrap_schema(kb_env.conn)
    kb("status")


def test_status_exits_1_when_the_server_is_unreachable(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "closed.toml"
    config.write_text(
        '[server]\nhost = "127.0.0.1"\nport = 1\nuser = "mark"\nsslmode = "disable"\n'
    )
    monkeypatch.setenv("KB_CONFIG", str(config))
    result = kb("status", code=1)
    assert "server:       127.0.0.1:1 (unreachable)" in result.output
    assert "schema:       error: kb server 127.0.0.1:1" in result.output


def test_status_without_a_server_says_to_run_kb_setup(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KB_CONFIG", str(tmp_path / "none.toml"))
    result = kb("status", code=1)
    assert "server:       not configured, run kb-setup" in result.output


@pytest.mark.usefixtures("kb_env")
def test_status_names_the_build_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_BUILD_REV", "d37ecb6-dirty")
    assert f"kb:           {kb_version()} (d37ecb6-dirty)" in kb("status").output
    info = json.loads(kb("--json", "status").stdout)
    assert (info["kb"], info["kb_rev"]) == (kb_version(), "d37ecb6-dirty")
    # the dev shell sets no rev: the version alone
    monkeypatch.delenv("KB_BUILD_REV")
    assert version_text() == kb_version()
    assert json.loads(kb("--json", "status").stdout)["kb_rev"] is None


def test_version_flag_prints_the_build_commit() -> None:
    # --version is fixed when the module loads, so it is read from a fresh process
    env = {**os.environ, "KB_BUILD_REV": "abc1234"}
    code = "from kb.cli import main; main(['--version'])"
    ran = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False
    )
    assert ran.stdout.strip() == f"kb, version {kb_version()} (abc1234)"


# --- backup / restore -------------------------------------------------------------------


def test_backup_and_restore_round_trip(kb_env, monkeypatch) -> None:
    backups = kb_env.home / "backups"
    kb_env.config_file.write_text(kb_env.config_file.read_text() + f'[backup]\ndir = "{backups}"\n')
    kept = json.loads(kb("--json", "add", "Kept", "--kind", "note", "--scope", "proj").stdout)
    kb("add", "Personal, kept too", "--kind", "note", "--scope", "personal")
    dump = Path(json.loads(kb("--json", "backup").stdout)["file"])
    assert dump.parent == backups and dump.name.startswith("kb_mark-")
    assert dump.read_bytes().startswith(b"PGDMP")
    assert oct(backups.stat().st_mode & 0o777) == "0o700"
    later = json.loads(
        kb("--json", "add", "Written later", "--kind", "note", "--scope", "proj").stdout
    )

    restored = kb("restore", str(dump))
    assert restored.stdout.splitlines() == [f"restored {dump}"]
    assert restored.stderr.count("pre-restore dump: ") == 1
    titles = [r["title"] for r in kb_env.sql("SELECT title FROM records ORDER BY id")]
    assert titles == ["Kept", "Personal, kept too"]
    assert kb_env.value("SELECT count(*) FROM postings WHERE record_id = %(i)s", i=kept["id"]) > 0
    assert kb("show", str(later["id"]), code=1).output.strip() == f"Error: no record {later['id']}"
    # the restore kept the database shared, personal records still hidden from the team
    with kb_env.server.as_developer("ivan", "kb_mark") as conn:
        seen = [r["title"] for r in conn.execute("SELECT title FROM records ORDER BY id")]
    assert seen == ["Kept"]
    # the safety dump holds what was there before the restore
    (safety,) = backups.glob("pre-restore-*.dump")
    kb("restore", str(safety))
    assert kb_env.value("SELECT count(*) FROM records") == 3


def test_restore_refuses_what_is_not_a_kb_backup(kb_env) -> None:
    neo4j_dump = kb_env.home / "kb-2026-09-01.dump"
    neo4j_dump.write_bytes(b"DZV1\x00neo4j")
    result = kb("restore", str(neo4j_dump), code=1)
    assert "is not a kb backup" in result.output
    assert "kb migrate neo4j" in result.output


@pytest.mark.usefixtures("kb_env")
def test_a_failing_pg_dump_becomes_one_error(tmp_path: Path) -> None:
    def failing(call: Call) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(call.argv), 3, "", "pg_dump: error: boom")

    runner = RecordingRunner(failing)
    result = kb("backup", code=1, obj=App(runner=runner, home=tmp_path))
    assert result.output.startswith("Error: ")
    assert "pg_dump --format=custom" in result.output and "exit code 3" in result.output
    assert "pg_dump: error: boom" in result.output
    # the password reaches pg_dump through its environment, never its command line
    (call,) = runner.calls
    assert call.env["PGUSER"] == "kb_mark" and call.env["PGDATABASE"] == "kb_mark"
    assert call.env["PGPASSWORD"] and call.env["PGPASSWORD"] not in " ".join(call.argv)


def test_help_of_every_command() -> None:
    runner = CliRunner()
    for args in (
        ["--help"],
        ["status", "--help"],
        ["config", "--help"],
        ["query", "--help"],
        ["backup", "--help"],
        ["restore", "--help"],
        ["admin", "--help"],
        ["admin", "add-user", "--help"],
        ["admin", "remove-user", "--help"],
        ["admin", "users", "--help"],
        ["migrate", "neo4j", "--help"],
    ):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, (args, result.output)
    assert runner.invoke(main, ["service", "--help"]).exit_code == 2  # no local service
