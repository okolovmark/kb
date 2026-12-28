"""Update notes (.kb/updates): the parser, kb sync git turning each note into a loud task and
closing it on the pulled commit, kb sync git --fetch, and kb updates, the developer's own and the
team's."""

import json
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from conftest import READER, at_once, present
from kb import glossary, sync_git, updates
from kb.cli import main
from kb.sync_git import FrontMatterError, NoteFile

GIT_ID = ["-c", "user.name=kb tests", "-c", "user.email=tests@example.invalid"]
NOTE = "2026-09-14-postgres-18.md"
KEY = "proj:update:2026-09-14-postgres-18"
PG18 = """---
title: Move the dev database to PostgreSQL 18
summary: the dev shell now starts PostgreSQL 18
---

After the pull, run `nix develop` once: the shell builds the new server.
Then restore the latest dump into it.
"""
BODY = (
    "After the pull, run `nix develop` once: the shell builds the new server.\n"
    "Then restore the latest dump into it."
)
STEPS = """---
title: Re-run the project setup
pull_only: false
---
Run the setup script after the pull; it registers the new hook.
"""


def kb(*args: str, code: int = 0) -> Result:
    result = CliRunner().invoke(main, list(args))
    assert result.exit_code == code, result.output
    return result


def kb_json(*args: str) -> Any:
    return json.loads(kb("--json", *args).stdout)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return done.stdout


def commit(repo: Path, files: dict[str, str | None], message: str) -> str:
    """Write (None: delete) the files of .kb/updates, commit and push them; the commit."""
    for name, text in files.items():
        path = repo / ".kb" / "updates" / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    git(repo, "push", "-q", "origin", "main")
    return git(repo, "rev-parse", "HEAD").strip()


def fetch(kb_env) -> None:
    """origin/main of the checkout moves; HEAD stays where it was."""
    git(kb_env.proj, "fetch", "-q")


def pull(kb_env) -> None:
    """HEAD of the checkout takes origin/main."""
    git(kb_env.proj, "pull", "-q", "--ff-only")


def tasks(kb_env) -> dict[str, dict[str, Any]]:
    rows = kb_env.sql(
        "SELECT r.*, (SELECT array_agg(e.kind ORDER BY e.at, e.id) FROM events e "
        "WHERE e.record_id = r.id) AS kinds, (SELECT array_agg(e.note ORDER BY e.at, e.id) "
        "FILTER (WHERE e.note IS NOT NULL) FROM events e WHERE e.record_id = r.id) AS notes "
        "FROM records r WHERE r.kind = 'task' AND r.origin = 'update-sync'"
    )
    return {r["external_id"]: present(r) for r in rows}


def update_lines(result: Result) -> list[str]:
    return [line for line in result.stdout.splitlines() if "update notes" in line]


@pytest.fixture
def repo(kb_env) -> Path:
    """The checkout of scope proj, a clone of a bare origin whose main holds a README and a
    glossary; a git source reading it. The returned seed is where teammates commit."""
    origin = kb_env.home / "origin.git"
    seed = kb_env.home / "seed"
    git(kb_env.home, "init", "-q", "--bare", "-b", "main", str(origin))
    git(kb_env.home, "init", "-q", "-b", "main", str(seed))
    git(seed, "remote", "add", "origin", str(origin))
    (seed / "README.md").write_text("# Project\n")
    (seed / "CONTEXT.md").write_text("# Words\n\n**Pick**:\nMoving goods.\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "start")
    git(seed, "push", "-q", "origin", "main")
    git(kb_env.home, "clone", "-q", str(origin), str(kb_env.home / "clone"))
    (kb_env.home / "clone" / ".git").rename(kb_env.proj / ".git")
    git(kb_env.proj, "checkout", "-q", "--", "README.md", "CONTEXT.md")
    kb_env.config_file.write_text(
        kb_env.config_file.read_text() + '[sources.git.repo]\nenabled = true\nscope = "proj"\n'
    )
    return seed


# --- the file ---------------------------------------------------------------------------


def note(text: str, name: str = NOTE, commit_sha: str | None = "c0ffee") -> NoteFile:
    return NoteFile(name, text, commit_sha)


def test_parse_reads_a_note_and_refuses_what_it_cannot_read() -> None:
    read = updates.parse(note(PG18))
    assert read == updates.Note(
        stem="2026-09-14-postgres-18",
        title="Move the dev database to PostgreSQL 18",
        summary="the dev shell now starts PostgreSQL 18",
        pull_only=True,
        body=BODY,
        commit="c0ffee",
    )
    steps = updates.parse(note(STEPS))
    assert (steps.pull_only, steps.summary) == (False, None)
    assert (
        updates.parse(note("---\ntitle: 'Quoted: one line'\npull_only: No\n---\n")).pull_only
        is False
    )
    for text, why in (
        ("# just Markdown\n", "no front matter"),
        ("---\nsummary: s\n---\nbody\n", "no title in the front matter"),
        ("---\ntitle:\n---\n", "no title in the front matter"),
        ("---\ntitle: [a, b]\n---\n", "title: one line of text, not a list"),
        ("---\ntitle: t\npull_only: maybe\n---\n", "pull_only: true or false, not 'maybe'"),
        ("---\ntitle: t\npull_only:\n---\n", "pull_only: true or false, not []"),
        ("---\ntitle: t\npullonly: false\n---\n", "unknown front matter key 'pullonly'"),
        ("---\ntitle: t\n", "the front matter has no closing ---"),
    ):
        with pytest.raises(FrontMatterError, match=why.replace("[", r"\[").replace("]", r"\]")):
            updates.parse(note(text))
    # the file names a note may have
    assert sync_git.NOTE_FILE.match("2026-12-15-postgres-18.md")
    for name in ("README.md", "2026-12-15.md", "2026-12-15-Postgres.md", "26-12-15-pg.md"):
        assert not sync_git.NOTE_FILE.match(name), name


# --- kb sync git ------------------------------------------------------------------------


def test_a_note_becomes_a_loud_task_from_its_first_day(kb_env, repo: Path, monkeypatch) -> None:
    added = commit(repo, {NOTE: PG18, "README.md": "# not a note\n"}, "pg 18")
    fetch(kb_env)
    result = kb("sync", "git", "--scope", "proj")
    assert update_lines(result) == ["git: 1 update notes, 1 new, 0 updated, 0 closed, 0 archived"]
    task = tasks(kb_env)[KEY]
    assert (task["kind"], task["source"], task["scope"], task["origin"]) == (
        "task",
        "git",
        "proj",
        "update-sync",
    )
    assert task["title"] == "Move the dev database to PostgreSQL 18"
    assert task["summary"] == "the dev shell now starts PostgreSQL 18"
    assert task["body"] == BODY
    assert task["tags"] == ["tooling", "config"]
    assert (task["git_commit"], task["pull_only"]) == (added, True)
    assert (task["sched"], str(task["anchor"]), task["days"]) == ("age", "2026-09-14", "any")
    assert json.loads(task["escalation"]) == {"loud": 0, "normal": 0, "whisper": 0}
    assert task["kinds"] == ["created"]
    # loud on the day it arrives, a Monday, and on a Saturday too: no day lowers it
    for day in ("2026-09-14", "2026-10-07", "2026-09-19"):
        monkeypatch.setenv("KB_TODAY", day)
        standup = kb_json("today", "--scope", "proj")["tasks"]
        assert [(t["id"], t["level"], t["name"]) for t in standup] == [(task["id"], 3, "loud")]
    why = kb("why", KEY, "--scope", "proj").output
    assert "task override (loud, normal, whisper)" in why
    assert "day fit: days=any on a Saturday, non-working day: fits" in why
    monkeypatch.setenv("KB_TODAY", "2026-09-14")
    # the next sync writes nothing
    again = kb("sync", "git", "--scope", "proj")
    assert update_lines(again) == ["git: 1 update notes, 0 new, 0 updated, 0 closed, 0 archived"]
    assert tasks(kb_env) == {KEY: task}


def test_a_repository_without_notes_says_nothing_of_them(kb_env, repo: Path) -> None:
    result = kb("sync", "git", "--scope", "proj")
    assert result.stdout == "git: 1 terms, 1 new, 0 updated, 0 archived\n"
    data = kb_json("sync", "git", "--scope", "proj")
    assert data["updates"] == {
        "count": 0,
        "created": [],
        "updated": [],
        "closed": [],
        "archived": [],
        "skipped": [],
        "changes": [],
    }


def test_the_task_closes_once_head_holds_the_commit(kb_env, repo: Path) -> None:
    added = commit(repo, {NOTE: PG18}, "pg 18")
    fetch(kb_env)
    kb("sync", "git", "--scope", "proj")
    # origin/main has the note, HEAD does not: still open, however often it syncs
    kb("sync", "git", "--scope", "proj")
    assert tasks(kb_env)[KEY].get("done_at") is None
    pull(kb_env)
    dry = kb("sync", "git", "--scope", "proj", "--dry-run").stdout.splitlines()
    rid = tasks(kb_env)[KEY]["id"]
    assert dry[0] == "dry run: nothing written"
    assert dry[-2:] == [
        "git: 1 update notes, 0 new, 0 updated, 1 closed, 0 archived",
        f"[{rid}] {KEY}: pulled: HEAD holds {added[:12]}",
    ]
    assert tasks(kb_env)[KEY].get("done_at") is None
    result = kb("sync", "git", "--scope", "proj")
    assert update_lines(result) == ["git: 1 update notes, 0 new, 0 updated, 1 closed, 0 archived"]
    task = tasks(kb_env)[KEY]
    assert task["done_at"] is not None
    assert task["kinds"] == ["created", "done"]
    assert task["notes"] == [f"pulled: HEAD holds {added[:12]}"]
    payload = kb_env.value(
        "SELECT payload FROM events WHERE record_id = %(id)s AND kind = 'done'", id=rid
    )
    assert json.loads(payload) == {"commit": added}
    assert kb_json("updates", "--scope", "proj")["updates"] == []


def test_a_note_already_pulled_is_made_and_closed_in_one_sync(kb_env, repo: Path) -> None:
    added = commit(repo, {NOTE: PG18}, "pg 18")
    pull(kb_env)
    dry = kb("sync", "git", "--scope", "proj", "--dry-run").stdout.splitlines()
    assert dry[-2:] == [
        "git: 1 update notes, 1 new, 0 updated, 1 closed, 0 archived",
        "new Move the dev database to PostgreSQL 18: pull only; "
        f"commit {added[:12]}; closed, pulled: HEAD holds {added[:12]}",
    ]
    kb("sync", "git", "--scope", "proj")
    assert tasks(kb_env)[KEY]["kinds"] == ["created", "done"]


def test_steps_after_the_pull_keep_the_task_open_until_done(kb_env, repo: Path) -> None:
    commit(repo, {"2026-09-14-setup.md": STEPS}, "setup")
    pull(kb_env)
    result = kb_json("sync", "git", "--scope", "proj")["updates"]
    assert (len(result["created"]), result["closed"]) == (1, [])
    key = "proj:update:2026-09-14-setup"
    assert tasks(kb_env)[key]["pull_only"] is False
    kb("sync", "git", "--scope", "proj")
    assert tasks(kb_env)[key].get("done_at") is None
    shown = kb_json("updates", "--scope", "proj")["updates"]
    assert [(u["key"], u["pull_only"]) for u in shown] == [(key, False)]
    kb("done", key, "ran the setup", "--scope", "proj")
    assert tasks(kb_env)[key]["done_at"] is not None


def test_a_note_is_a_task_once(kb_env, repo: Path) -> None:
    """Done, or archived by hand or because its note left the branch: never opened again, and
    its note's edits never reach it."""
    commit(repo, {NOTE: PG18, "2026-09-14-setup.md": STEPS}, "two notes")
    fetch(kb_env)
    kb("sync", "git", "--scope", "proj")
    kb("done", KEY, "--scope", "proj")
    kb("archive", "proj:update:2026-09-14-setup", "--reason", "not mine", "--scope", "proj")
    before = tasks(kb_env)
    commit(
        repo,
        {
            NOTE: PG18.replace("PostgreSQL 18", "PostgreSQL 18.1"),
            "2026-09-14-setup.md": STEPS.replace("setup script", "setup script twice"),
        },
        "edits",
    )
    fetch(kb_env)
    result = kb("sync", "git", "--scope", "proj")
    assert update_lines(result) == ["git: 2 update notes, 0 new, 0 updated, 0 closed, 0 archived"]
    assert tasks(kb_env) == before
    # gone from the branch and back: still the one archived record
    commit(repo, {"2026-09-14-setup.md": None}, "gone")
    fetch(kb_env)
    kb("sync", "git", "--scope", "proj")
    commit(repo, {"2026-09-14-setup.md": STEPS}, "back")
    fetch(kb_env)
    kb("sync", "git", "--scope", "proj")
    assert tasks(kb_env) == before


def test_an_edited_note_updates_its_open_task(kb_env, repo: Path) -> None:
    commit(repo, {NOTE: PG18}, "pg 18")
    fetch(kb_env)
    kb("sync", "git", "--scope", "proj")
    rid = tasks(kb_env)[KEY]["id"]
    edited = (
        PG18.replace("Move the dev database", "Move every dev database")
        .replace("summary: the dev shell now starts PostgreSQL 18\n", "pull_only: false\n")
        .replace("Then restore", "Then restore and check")
    )
    commit(repo, {NOTE: edited}, "edited")
    fetch(kb_env)
    dry = kb("sync", "git", "--scope", "proj", "--dry-run").stdout.splitlines()
    body = BODY.replace("Then restore", "Then restore and check")
    assert dry[-2:] == [
        "git: 1 update notes, 0 new, 1 updated, 0 closed, 0 archived",
        f"[{rid}] {KEY}: title follows origin/main; summary follows origin/main; "
        f"body changed ({len(body)} chars); pull only -> steps after the pull",
    ]
    kb("sync", "git", "--scope", "proj")
    task = tasks(kb_env)[KEY]
    assert (task["title"], task.get("summary"), task["body"], task["pull_only"]) == (
        "Move every dev database to PostgreSQL 18",
        None,
        body,
        False,
    )
    assert task["kinds"] == ["created", "synced"]
    # a field the developer wrote stays theirs; the others still follow the note
    kb("append", KEY, "restored on Tuesday", "--scope", "proj")
    mine = tasks(kb_env)[KEY]["body"]
    commit(repo, {NOTE: edited.replace("Move every", "Move all").replace("check", "verify")}, "2")
    fetch(kb_env)
    kb("sync", "git", "--scope", "proj")
    task = tasks(kb_env)[KEY]
    assert (task["title"], task["body"]) == ("Move all dev database to PostgreSQL 18", mine)


def test_a_note_gone_from_the_branch_archives_its_open_task(kb_env, repo: Path) -> None:
    commit(repo, {NOTE: PG18}, "pg 18")
    fetch(kb_env)
    kb("sync", "git", "--scope", "proj")
    commit(repo, {NOTE: None}, "withdrawn")
    fetch(kb_env)
    result = kb("sync", "git", "--scope", "proj")
    assert update_lines(result) == ["git: 0 update notes, 0 new, 0 updated, 0 closed, 1 archived"]
    task = tasks(kb_env)[KEY]
    assert task["archived_at"] is not None and task.get("done_at") is None
    assert task["notes"] == ["gone from origin/main"]
    assert kb_json("updates", "--scope", "proj")["updates"] == []


def test_a_note_kb_cannot_read_is_skipped_and_its_task_kept(kb_env, repo: Path) -> None:
    commit(repo, {NOTE: PG18}, "pg 18")
    fetch(kb_env)
    kb("sync", "git", "--scope", "proj")
    before = tasks(kb_env)
    broken = {NOTE: PG18.replace("title:", "name:"), "2026-09-15-x.md": "no front matter\n"}
    commit(repo, broken, "broken")
    fetch(kb_env)
    result = kb("sync", "git", "--scope", "proj")
    assert update_lines(result) == [
        "git: 2 update notes, 0 new, 0 updated, 0 closed, 0 archived, skipped: "
        "2026-09-14-postgres-18.md (unknown front matter key 'name'); "
        "2026-09-15-x.md (no front matter)"
    ]
    assert tasks(kb_env) == before  # neither archived nor changed
    # the commit it recorded still closes it once HEAD holds it
    pull(kb_env)
    kb("sync", "git", "--scope", "proj")
    assert tasks(kb_env)[KEY]["kinds"] == ["created", "done"]


# --- kb sync git --fetch ----------------------------------------------------------------


def test_fetch_brings_origin_first_and_a_failed_fetch_is_one_line(kb_env, repo: Path) -> None:
    added = commit(repo, {NOTE: PG18}, "pg 18")
    # without --fetch the sync reads origin/main as the checkout last fetched it
    plain = kb("sync", "git", "--scope", "proj")
    assert update_lines(plain) == []
    fetched = kb("sync", "git", "--scope", "proj", "--fetch")
    assert fetched.stderr == ""
    assert update_lines(fetched) == ["git: 1 update notes, 1 new, 0 updated, 0 closed, 0 archived"]
    assert git(kb_env.proj, "rev-parse", "origin/main").strip() == added
    assert git(kb_env.proj, "rev-parse", "HEAD").strip() != added  # a fetch, not a pull
    assert kb_json("sync", "git", "--scope", "proj", "--fetch")["fetch"] == {
        "ok": True,
        "error": None,
    }
    # origin out of reach: one line on stderr, and the sync goes on with what is there
    git(kb_env.proj, "remote", "set-url", "origin", str(kb_env.home / "gone.git"))
    failed = kb("sync", "git", "--scope", "proj", "--fetch")
    assert failed.stderr.startswith(
        "kb sync git: fetch failed, reading what the checkout has: git fetch origin main: "
    )
    assert len(failed.stderr.splitlines()) == 1
    assert update_lines(failed) == ["git: 1 update notes, 0 new, 0 updated, 0 closed, 0 archived"]
    data = kb_json("sync", "git", "--scope", "proj", "--fetch")
    assert data["fetch"]["ok"] is False
    assert data["fetch"]["error"].startswith("git fetch origin main: ")
    assert data["updates"]["count"] == 1


# --- kb updates -------------------------------------------------------------------------


def test_kb_updates_lists_my_open_updates(kb_env, repo: Path) -> None:
    assert kb("updates", "--scope", "proj").stdout.splitlines() == [
        "kb updates 2026-09-14 (proj)",
        "no open updates",
    ]
    added = commit(repo, {NOTE: PG18, "2026-09-14-setup.md": STEPS}, "two notes")
    fetch(kb_env)
    kb("sync", "git", "--scope", "proj")
    found = tasks(kb_env)
    pg, setup = found[KEY], found["proj:update:2026-09-14-setup"]
    data = kb_json("updates", "--scope", "proj")
    assert data == {
        "date": "2026-09-14",
        "scope": "proj",
        "updates": [
            {
                "id": pg["id"],
                "key": KEY,
                "scope": "proj",
                "title": "Move the dev database to PostgreSQL 18",
                "summary": "the dev shell now starts PostgreSQL 18",
                "created": "2026-09-14",
                "pull_only": True,
                "commit": added,
            },
            {
                "id": setup["id"],
                "key": "proj:update:2026-09-14-setup",
                "scope": "proj",
                "title": "Re-run the project setup",
                "summary": None,
                "created": "2026-09-14",
                "pull_only": False,
                "commit": added,
            },
        ],
    }
    assert kb("updates", "--scope", "proj").stdout.splitlines() == [
        "kb updates 2026-09-14 (proj)",
        f"[{pg['id']}] Move the dev database to PostgreSQL 18  · 2026-09-14, pull only",
        f"[{setup['id']}] Re-run the project setup  · 2026-09-14, steps after the pull",
    ]
    # from the project's directory, as a session hook calls it; another scope has none
    assert len(kb_json("updates")["updates"]) == 2  # outside every scope: every scope
    assert kb_json("updates", "--scope", "global")["updates"] == []


def test_kb_updates_never_fails_a_hook(kb_env, repo: Path) -> None:
    kb_env.config_file.write_text(
        kb_env.config_file.read_text().replace('user = "mark"', 'user = "nobody"')
    )
    text = kb("updates", "--scope", "proj")
    assert text.stdout == "" and text.stderr.startswith("kb updates: ")
    data = kb_json("updates", "--scope", "proj")
    assert data["updates"] == [] and data["error"]


@pytest.fixture
def stale(kb_env) -> Iterator[None]:
    """A kb database the team may connect to whose schema predates update notes."""
    with kb_env.server.superuser() as conn:
        conn.execute("CREATE DATABASE kb_stale")
    with kb_env.server.superuser("kb_stale") as conn:
        conn.execute(
            "CREATE TABLE records (id integer, kind text, scope text, title text, summary text, "
            "external_id text, origin text, created_at timestamptz, done_at timestamptz, "
            "archived_at timestamptz)"
        )
        conn.execute("GRANT SELECT ON records TO kb_team")
    try:
        yield
    finally:
        with kb_env.server.superuser() as conn:
            conn.execute("DROP DATABASE kb_stale WITH (FORCE)")


def test_kb_updates_team_shows_who_has_not_updated(kb_env, repo: Path, stale, monkeypatch) -> None:
    """ivan synced before the pull and has his update open; mark pulled and is up to date; the
    kb of the handle stale predates update notes and cannot be read, which is no 'up to date'."""
    with kb_env.server.as_developer(READER) as conn:
        conn.execute("TRUNCATE records CASCADE")
    ivan_config = kb_env.home / "ivan.toml"
    ivan_config.write_text(
        kb_env.server.server_toml(READER)
        + f'[scopes]\nproj = "{kb_env.proj}"\n[sources.git.repo]\nenabled = true\nscope = "proj"\n'
    )
    commit(repo, {NOTE: PG18}, "pg 18")
    fetch(kb_env)
    monkeypatch.setenv("KB_CONFIG", str(ivan_config))
    kb("sync", "git", "--scope", "proj")
    ivan_id = kb_json("updates", "--scope", "proj")["updates"][0]["id"]
    monkeypatch.setenv("KB_CONFIG", str(kb_env.config_file))
    pull(kb_env)
    kb("sync", "git", "--scope", "proj")
    assert kb_json("updates", "--scope", "proj")["updates"] == []

    data = kb_json("updates", "--team", "--scope", "proj")
    assert (data["date"], data["scope"]) == ("2026-09-14", "proj")
    blocks = {b["user"]: b for b in data["team"]}
    assert {"ivan", "mark", "stale"} <= set(blocks)
    assert [b["user"] for b in data["team"]] == sorted(blocks)
    assert blocks["mark"] == {"user": "mark", "readable": True, "updates": []}
    assert blocks["ivan"]["readable"] is True
    assert [
        (u["ref"], u["key"], u["created"], u["pull_only"]) for u in blocks["ivan"]["updates"]
    ] == [(f"ivan:{ivan_id}", KEY, "2026-09-14", True)]
    assert blocks["stale"] == {
        "user": "stale",
        "readable": False,
        "error": "their kb predates update notes (an upgrade of kb and kb-setup bring them)",
    }
    lines = kb("updates", "--team", "--scope", "proj").stdout.splitlines()
    assert lines[0] == "kb updates 2026-09-14 (proj), the team"
    assert "mark: up to date" in lines
    at = lines.index("ivan: 1 open")
    assert lines[at + 1] == (
        f"  [ivan:{ivan_id}] Move the dev database to PostgreSQL 18  · 2026-09-14, pull only"
    )
    assert any(line.startswith("stale: unreadable: their kb predates") for line in lines)
    # a database the team may connect to but holds no kb at all is unreadable too
    with kb_env.server.superuser("kb_stale") as conn:
        conn.execute("DROP TABLE records")
    stale_block = {b["user"]: b for b in kb_json("updates", "--team", "--scope", "proj")["team"]}
    assert stale_block["stale"]["readable"] is False
    assert 'relation "records" does not exist' in stale_block["stale"]["error"]


def test_kb_updates_team_needs_a_team(kb_env, repo: Path) -> None:
    proj = kb_env.proj
    kb_env.config_file.write_text(
        f'[server]\nhost = "{kb_env.home}"\nuser = "mark"\nlocal = true\n'
        f'[scopes]\nproj = "{proj}"\n'
    )
    refused = kb("updates", "--team", code=1)
    assert "local mode has no team server: kb updates without --team" in refused.output


# --- two sessions at once ---------------------------------------------------------------


def git_records(kb_env) -> list[str]:
    rows = kb_env.sql("SELECT external_id FROM records WHERE source = 'git' ORDER BY external_id")
    return [r["external_id"] for r in rows]


def test_two_syncs_at_once_make_one_term(kb_env, repo: Path, monkeypatch, capsys) -> None:
    """And neither fails: without the lock the second makes the same slug and writes nothing."""
    at_once(monkeypatch, glossary, "synced", "sync", "git", "--scope", "proj")
    assert capsys.readouterr().err == ""
    assert git_records(kb_env) == ["proj:term:Pick"]


def test_two_syncs_at_once_make_one_task(kb_env, repo: Path, monkeypatch) -> None:
    kb("sync", "git", "--scope", "proj")  # the term is there: neither sync waits on making it
    commit(repo, {NOTE: PG18}, "a note")
    fetch(kb_env)
    at_once(monkeypatch, updates, "synced", "sync", "git", "--scope", "proj")
    assert git_records(kb_env) == ["proj:term:Pick", KEY]


def test_a_sync_that_waited_reads_the_branch_as_it_is_now(kb_env, pg_server, repo: Path) -> None:
    """Not as it was before the wait: without the note the other session's fetch brought, the
    task that session made of it would be archived, and a note is a task once."""
    kb("sync", "git", "--scope", "proj")
    done = threading.Event()

    def sync() -> None:
        kb("sync", "git", "--scope", "proj")
        done.set()

    with pg_server.as_developer("mark") as holder:
        holder.execute("SELECT pg_advisory_lock(hashtext('kb_sync_git'))")
        worker = threading.Thread(target=sync)
        worker.start()
        assert not done.wait(1.0), "the sync ran while another held the lock"
        commit(repo, {NOTE: PG18}, "a note")
        fetch(kb_env)
        holder.execute("SELECT pg_advisory_unlock(hashtext('kb_sync_git'))")
        worker.join(30)
    assert done.is_set()
    assert tasks(kb_env)[KEY]["kinds"] == ["created"]
