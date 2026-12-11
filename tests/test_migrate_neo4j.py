"""kb migrate neo4j: the copy of a Neo4j store (here its JSON export), checked per kind and
link type, safe to run again; the export itself."""

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from conftest import with_area
from kb import migrate_neo4j
from kb.cli import main

AT = "2026-09-01T08:00:00+08:00"


def kb(*args: str, code: int = 0) -> Result:
    result = CliRunner().invoke(main, with_area(list(args)))
    assert result.exit_code == code, result.output
    return result


def record(rid: int, kind: str, scope: str = "proj", **props: Any) -> dict[str, Any]:
    base = {
        "id": rid,
        "kind": kind,
        "scope": scope,
        "title": f"{kind} {rid}",
        "body": "",
        "slug": None if kind == "task" else f"{kind}_{rid}",
        "created_at": AT,
        "updated_at": AT,
        "pinned": kind == "feedback",
        "tags": ["tooling"],
        "source": "manual",
    }
    if kind == "task":
        base.update(sched="age", anchor="2026-09-01", days="work", skips=1, backlog=False)
    return base | props


def store() -> dict[str, Any]:
    """A small Neo4j store as kb migrate neo4j exports it."""
    recs = [
        record(1, "task", title="Ship the report", body="the zebra report"),
        record(2, "note", summary="one line", body="zebra notes"),
        record(3, "feedback", scope="global", pin_level="critical"),
        record(4, "note", scope="personal", body="a private thought"),
        record(
            5,
            "session",
            slug="2026-09-01-1",
            source="startup",
            session_id="abc",
            opened_at=AT,
            closed_at=AT,
            no_summary=True,
        ),
        record(
            300,
            "adr",
            external_id="PRJ-ADR-1",
            state="accepted",
            accepted_on="2026-09-01",
            task_keys=["SHOP-1"],
            legacy_prop="old",
        ),
    ]
    events = [
        {"record_id": 1, "kind": "created", "at": AT, "seq": 0},
        {
            "record_id": 1,
            "kind": "skip",
            "at": AT,
            "seq": 1,
            "window": "2026-08-30",
            "payload": '{"window": "2026-08-30"}',
        },
        # a second skip of one window, as a merge in Neo4j could leave: the same skip
        {"record_id": 1, "kind": "skip", "at": AT, "seq": 2, "window": "2026-08-30"},
        {"record_id": 2, "kind": "created", "at": AT, "seq": 0, "note": "from a file"},
        {
            "record_id": 2,
            "kind": "edited",
            "at": "2026-09-02T08:00:00+08:00",
            "seq": 1,
            "payload": '{"fields": ["body"]}',
            "session": "abc",
        },
        {"record_id": 3, "kind": "created", "at": AT, "seq": 0},
        {"record_id": 4, "kind": "created", "at": AT, "seq": 0},
        {"record_id": 5, "kind": "created", "at": AT, "seq": 0},
        {"record_id": 300, "kind": "created", "at": AT, "seq": 0},
    ]
    links = [
        {"a": 2, "type": "RELATED", "b": 4, "created_at": AT, "origin": None},
        {"a": 1, "type": "OPENED_IN", "b": 5, "created_at": AT, "origin": None},
        {"a": 5, "type": "TOUCHED", "b": 2, "created_at": AT, "origin": None},
        {"a": 300, "type": "RELATED", "b": 2, "created_at": None, "origin": "git:x"},
        {"a": 2, "type": "ON", "b": 1, "created_at": None, "origin": None},  # not kb's
    ]
    meta = [
        {"name": "odoo_sync:work", "at": "2026-09-01T00:00:00+00:00", "ok": True, "count": 3},
        {"name": "adr_number:PRJ", "value": 1},
    ]
    return {
        "version": migrate_neo4j.EXPORT_VERSION,
        "records": recs,
        "events": events,
        "links": links,
        "meta": meta,
        "counter": 310,
    }


@pytest.fixture
def export(kb_env) -> Path:
    path = kb_env.home / "neo4j-export.json"
    migrate_neo4j.write_export(store(), path)
    return path


def test_the_store_is_copied_and_checked(kb_env, export: Path) -> None:
    result = kb("migrate", "neo4j", "--from-export", str(export))
    lines = result.output.splitlines()
    assert lines[0] == (
        "records:  6 in Neo4j (adr 1, feedback 1, note 2, session 1, task 1); 6 copied, "
        "0 already here"
    )
    assert lines[1] == "links:    4 (OPENED_IN 1, RELATED 2, TOUCHED 1); 4 copied"
    assert lines[2] == "events:   9; 8 copied with their records"
    assert "skipped:  relationships outside kb's vocabulary: ON 1" in lines
    assert "dropped:  record properties this kb does not know: legacy_prop (1)" in lines
    assert "counter:  310" in lines
    # what kb reads back is what Neo4j held
    task = json.loads(kb("--json", "show", "1").stdout)
    assert (task["title"], task["sched"], task["anchor"], task["skips"]) == (
        "Ship the report",
        "age",
        "2026-09-01",
        1,
    )
    assert task["created_at"] == "2026-09-01T00:00:00+00:00"
    assert [e["kind"] for e in task["events"]] == ["skip", "created"]
    critical = json.loads(kb("--json", "show", "3").stdout)
    assert (critical["pinned"], critical["pin_level"]) == (True, "critical")
    adr = json.loads(kb("--json", "show", "PRJ-ADR-1", "--scope", "proj").stdout)
    assert (adr["state"], adr["accepted_on"], adr["task_keys"]) == (
        "accepted",
        "2026-09-01",
        ["SHOP-1"],
    )
    session = json.loads(kb("--json", "show", "2026-09-01-1").stdout)
    assert session["session_id"] == "abc" and session["no_summary"] is True
    # searchable at once: the trigger indexed every copied record
    hits = json.loads(kb("--json", "search", "zebra", "--scope", "proj").stdout)["hits"]
    assert {h["id"] for h in hits} == {1, 2}
    # the next id is past the store's counter
    assert (
        json.loads(kb("--json", "add", "After", "--kind", "note", "--scope", "proj").stdout)["id"]
        == 311
    )
    assert kb_env.value("SELECT props->>'count' FROM meta WHERE name = 'odoo_sync:work'") == "3"


def test_a_second_run_copies_nothing_and_keeps_what_was_written_since(kb_env, export: Path) -> None:
    kb("migrate", "neo4j", "--from-export", str(export))
    kb("append", "2", "written after the move")
    new = json.loads(kb("--json", "add", "New here", "--kind", "note", "--scope", "proj").stdout)
    again = kb("migrate", "neo4j", "--from-export", str(export)).output.splitlines()
    assert again[0].endswith("0 copied, 6 already here")
    assert again[1].endswith("0 copied") and again[2].endswith("0 copied with their records")
    assert "written after the move" in json.loads(kb("--json", "show", "2").stdout)["body"]
    assert kb("show", str(new["id"])).output.startswith(f"[{new['id']}] New here")
    assert kb_env.value("SELECT count(*) FROM events WHERE record_id = 1") == 2


def test_a_record_made_here_under_a_store_id_stops_the_copy(kb_env, export: Path) -> None:
    """The new database numbers from 265 too: a session opened before the copy is not the
    store's record 5 or 300, and the copy says so instead of taking one for the other."""
    store = migrate_neo4j.read_export(export)
    store["records"].append(record(265, "note", title="the store's 265"))
    store["events"].append({"record_id": 265, "kind": "created", "at": AT, "seq": 0})
    migrate_neo4j.write_export(store, export)
    made_here = json.loads(
        kb("--json", "add", "Made here first", "--kind", "note", "--scope", "proj").stdout
    )
    assert made_here["id"] == 265
    refused = kb("migrate", "neo4j", "--from-export", str(export), code=1).output
    assert "1 records of this database are not the store's but carry its ids: [265]" in refused
    assert kb_env.value("SELECT count(*) FROM records") == 1
    kb_env.sql("DELETE FROM records WHERE id = 265")
    kb("migrate", "neo4j", "--from-export", str(export))
    assert json.loads(kb("--json", "show", "265").stdout)["title"] == "the store's 265"


def test_a_link_removed_since_the_copy_stays_removed(kb_env, export: Path) -> None:
    kb("migrate", "neo4j", "--from-export", str(export))
    kb("unlink", "2", "RELATED", "4")
    again = kb("migrate", "neo4j", "--from-export", str(export)).output.splitlines()
    assert again[1].endswith("0 copied")
    assert kb_env.value("SELECT count(*) FROM links WHERE a = 2 AND b = 4") == 0


def test_a_slug_taken_here_stops_the_copy_before_anything_is_written(kb_env, export: Path) -> None:
    kb("add", "Taken", "--kind", "note", "--scope", "proj", "--slug", "note_2")
    refused = kb("migrate", "neo4j", "--from-export", str(export), code=1).output
    assert "[2] has the slug 'note_2', which [265] here carries already" in refused
    assert kb_env.value("SELECT count(*) FROM records") == 1


def test_a_dry_run_rolls_back(kb_env, export: Path) -> None:
    result = kb("migrate", "neo4j", "--from-export", str(export), "--dry-run")
    assert result.output.splitlines()[-1] == "dry run: rolled back, nothing written"
    assert kb_env.value("SELECT count(*) FROM records") == 0


def test_the_check_fails_when_the_database_does_not_hold_the_store(kb_env, monkeypatch) -> None:
    """A record here under a store id with another kind: the copy keeps it, so the check
    names the difference and nothing is committed."""
    kb_env.sql(
        "INSERT INTO records (id, kind, scope, title, created_at, updated_at) "
        "VALUES (2, 'howto', 'proj', 'not the note', now(), now())"
    )
    path = kb_env.home / "export.json"
    migrate_neo4j.write_export(store(), path)
    refused = kb("migrate", "neo4j", "--from-export", str(path), code=1).output
    assert "1 records of this database are not the store's but carry its ids: [2]" in refused
    assert kb_env.value("SELECT count(*) FROM records") == 1


def test_an_export_is_private_and_versioned(tmp_path: Path) -> None:
    path = tmp_path / "x.json"
    migrate_neo4j.write_export(
        {"version": 1, "records": [{"at": dt.datetime(2026, 9, 1, tzinfo=dt.UTC)}]}, path
    )
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert migrate_neo4j.read_export(path)["records"][0]["at"] == "2026-09-01T00:00:00+00:00"
    path.write_text('{"version": 9}')
    with pytest.raises(migrate_neo4j.MigrationError, match="not a kb export of version 1"):
        migrate_neo4j.read_export(path)
    path.write_text("{")
    with pytest.raises(migrate_neo4j.MigrationError, match="not a kb export"):
        migrate_neo4j.read_export(path)
    target = migrate_neo4j.export_target(tmp_path, dt.date(2026, 12, 11))
    assert target.name == "neo4j-export-2026-12-11.json"
    target.write_text("{}")
    assert migrate_neo4j.export_target(tmp_path, dt.date(2026, 12, 11)).name == (
        "neo4j-export-2026-12-11-2.json"
    )


def test_neo4j_unreachable_is_one_error(kb_env) -> None:
    result = kb("migrate", "neo4j", "--bolt-port", "1", code=1)
    assert result.output.startswith("Error: Neo4j on bolt://127.0.0.1:1: ")
    assert kb_env.value("SELECT count(*) FROM records") == 0


def test_the_old_auth_file(tmp_path: Path) -> None:
    assert migrate_neo4j.read_auth(tmp_path / "absent") is None
    auth = tmp_path / "neo4j-auth"
    auth.write_text("neo4j:secret\n")
    assert migrate_neo4j.read_auth(auth) == ("neo4j", "secret")
    auth.write_text("nonsense\n")
    with pytest.raises(migrate_neo4j.MigrationError, match="expected one line"):
        migrate_neo4j.read_auth(auth)
