"""Direct tasks (docs/adr/0017): `mark` (the CLI's user) sends a task to `ivan`, whose kb takes a
copy at its next kb sync team; only the two of them read either record, `wren`, a third
developer, reads nothing of them. Every row of the rule tables the ADR states is a test here.
"""

import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from click.testing import CliRunner, Result

from conftest import READER, reset, with_area
from kb.cli import main

THIRD = "wren"
OLD = "oldie"
TITLE = "Unpin [517] and archive [495]"
BODY = "Both pinned rules are stale since the kb move; kb show 517 has the context."


def kb(*args: str, code: int = 0) -> Result:
    result = CliRunner().invoke(main, with_area(list(args)))
    assert result.exit_code == code, result.output
    return result


def kb_json(*args: str, code: int = 0) -> Any:
    return json.loads(kb("--json", *args, code=code).stdout)


class Team:
    """Switch the CLI between mark, ivan and wren; each config has the scope proj."""

    def __init__(self, kb_env, monkeypatch: pytest.MonkeyPatch) -> None:
        self.env = kb_env
        self.monkeypatch = monkeypatch
        self.configs: dict[str, Path] = {"mark": kb_env.config_file}

    def config(self, handle: str, *, proj: bool = True) -> Path:
        path = self.env.home / f"{handle}.toml"
        scopes = f'[scopes]\nproj = "{self.env.proj}"\n' if proj else ""
        path.write_text(self.env.server.server_toml(handle) + scopes)
        return path

    def be(self, handle: str, *, proj: bool = True) -> None:
        if handle not in self.configs or not proj:
            self.configs[handle] = self.config(handle, proj=proj)
        self.monkeypatch.setenv("KB_CONFIG", str(self.configs[handle]))

    def conn(self, handle: str, dbname: str) -> psycopg.Connection[Any]:
        return self.env.server.as_developer(handle, dbname)

    def sql(self, handle: str, query: str, **params: Any) -> list[dict[str, Any]]:
        """*query* on *handle*'s own database, as its owner."""
        with self.conn(handle, f"kb_{handle}") as conn:
            cur = conn.execute(query, params or None)
            return cur.fetchall() if cur.description else []


@pytest.fixture
def team(kb_env, monkeypatch: pytest.MonkeyPatch) -> Team:
    """mark, ivan and wren, ivan's and wren's kb emptied; the CLI is mark."""
    for handle in (READER, THIRD):
        with kb_env.server.as_developer(handle) as conn:
            reset(conn)
    return Team(kb_env, monkeypatch)


def send(title: str = TITLE, *more: str) -> int:
    return kb_json("add", title, "--to", READER, "--body", BODY, "--scope", "proj", *more)["id"]


def copy_of(team: Team, sent_id: int) -> dict[str, Any]:
    rows = team.sql(
        READER, "SELECT * FROM records WHERE external_id = %(k)s ORDER BY id", k=f"mark:{sent_id}"
    )
    assert rows, f"no copy of mark:{sent_id} in ivan's kb"
    return rows[-1]


def synced(team: Team, handle: str) -> Result:
    team.be(handle)
    result = kb("sync", "team")
    team.be("mark")
    return result


# --- sending ----------------------------------------------------------------------------


def test_a_direct_task_is_private_on_my_standup_and_names_its_addressee(kb_env, team) -> None:
    out = kb("add", TITLE, "--to", READER, "--scope", "proj").stdout
    assert out.strip().endswith(f"{TITLE} (to {READER})")
    row = kb_env.sql("SELECT * FROM records WHERE title = %(t)s", t=TITLE)[0]
    assert (row["peer"], row["origin"], row["source"], row["private"]) == (
        READER,
        "sent",
        "manual",
        True,
    )
    assert (row["sched"], json.loads(row["escalation"])) == (
        "age",
        {"whisper": 0, "normal": 0, "loud": 10},
    )
    tasks = kb_json("today", "--scope", "proj")["tasks"]
    assert [(t["title"], t["name"], t["peer"]) for t in tasks] == [
        (TITLE, "normal", f"to {READER}")
    ]
    assert f"{TITLE} (to {READER})" in kb("today", "--scope", "proj").stdout
    assert f"direct task: to {READER}" in kb("show", str(row["id"])).stdout


def test_a_direct_task_goes_to_another_developer_of_the_team(kb_env, team) -> None:
    def refused(to: str, *more: str, code: int = 1) -> str:
        return kb("add", "x", "--scope", "proj", "--to", to, *more, code=code).output

    assert "not to yourself" in refused("mark")
    assert "nobody is not on the team" in refused("nobody")
    assert "not a handle" in refused("Not-A-Handle")
    assert "--to sends a task, not a note" in refused(READER, "--kind", "note", code=2)
    for flag in (["--due", "2026-09-20"], ["--escalation", '{"loud": 1}'], ["--once"]):
        assert f"--to and {flag[0]} are exclusive" in refused(READER, *flag, code=2)
    assert "no --source" in refused(READER, "--source", "odoo", code=2)
    assert kb_env.value("SELECT count(*) FROM records") == 0


# --- the addressee's copy ---------------------------------------------------------------


def test_the_addressee_takes_a_loud_copy_once(kb_env, team) -> None:
    sent_id = send()
    out = synced(team, READER).stdout.splitlines()
    assert out[0] == (
        "team: 1 from teammates open, 1 new, 0 updated, 0 withdrawn; sent: 0 open, 0 done, "
        "0 declined"
    )
    assert out[1] == f"  new {TITLE}: from mark"
    copy = copy_of(team, sent_id)
    assert (copy["peer"], copy["origin"], copy["source"], copy["private"], copy["scope"]) == (
        "mark",
        "team-sync",
        "team",
        True,
        "proj",
    )
    assert (copy["title"], copy["body"], json.loads(copy["escalation"]), copy["days"]) == (
        TITLE,
        BODY,
        {"whisper": 0, "normal": 0, "loud": 0},
        "any",
    )
    team.be(READER)
    tasks = kb_json("today", "--scope", "proj")["tasks"]
    assert [(t["id"], t["name"], t["peer"]) for t in tasks] == [(copy["id"], "loud", "from mark")]
    inbox = kb_json("inbox", "--scope", "proj")["inbox"]
    assert inbox == [
        {
            "id": copy["id"],
            "from": "mark",
            "key": f"mark:{sent_id}",
            "scope": "proj",
            "title": TITLE,
            "summary": None,
            "created": "2026-09-14",
        }
    ]
    assert f"[{copy['id']}] from mark: {TITLE}  · 2026-09-14" in kb("inbox").stdout
    again = kb("sync", "team").stdout.splitlines()
    assert again == [
        "team: 1 from teammates open, 0 new, 0 updated, 0 withdrawn; sent: 0 open, 0 done, "
        "0 declined"
    ]
    assert len(team.sql(READER, "SELECT id FROM records WHERE origin = 'team-sync'")) == 1


def test_a_copy_lands_in_the_senders_scope_or_in_global(kb_env, team) -> None:
    in_proj = send("From the project")
    in_personal = kb_json("add", "From my personal scope", "--to", READER, "--scope", "personal")[
        "id"
    ]
    team.be(READER)
    kb("sync", "team")
    team.be("mark")
    assert (copy_of(team, in_proj)["scope"], copy_of(team, in_personal)["scope"]) == (
        "proj",
        "global",
    )
    team.sql(READER, "TRUNCATE records CASCADE")
    team.be(READER, proj=False)  # an addressee without the scope proj
    kb("sync", "team")
    team.be("mark")
    assert copy_of(team, in_proj)["scope"] == "global"


# --- who reads what ---------------------------------------------------------------------


def test_only_the_two_of_them_read_a_direct_task(kb_env, team) -> None:
    shared = kb_json("add", "The zebra conventions", "--kind", "note", "--scope", "proj")["id"]
    sent_id = send()
    kb("link", str(sent_id), "RELATED", str(shared))
    synced(team, READER)
    copy_id = copy_of(team, sent_id)["id"]

    def counts(reader: str, owner: str, record_id: int) -> dict[str, int]:
        with team.conn(reader, f"kb_{owner}") as conn:

            def one(query: str) -> int:
                return conn.execute(query, {"i": record_id}).fetchone()["n"]

            return {
                "records": one("SELECT count(*) AS n FROM records WHERE id = %(i)s"),
                "events": one("SELECT count(*) AS n FROM events WHERE record_id = %(i)s"),
                "links": one("SELECT count(*) AS n FROM links WHERE a = %(i)s OR b = %(i)s"),
                "postings": one("SELECT count(*) AS n FROM postings WHERE record_id = %(i)s"),
                "field_lengths": one(
                    "SELECT count(*) AS n FROM field_lengths WHERE record_id = %(i)s"
                ),
            }

    nothing = {"records": 0, "events": 0, "links": 0, "postings": 0, "field_lengths": 0}
    # the third developer reads nothing of either record
    assert counts(THIRD, "mark", sent_id) == nothing
    assert counts(THIRD, "ivan", copy_id) == nothing
    # each party reads the other's record, its events and its links, but no search row
    ivan_reads = counts(READER, "mark", sent_id)
    assert ivan_reads["records"] == 1 and ivan_reads["events"] >= 2 and ivan_reads["links"] == 1
    assert (ivan_reads["postings"], ivan_reads["field_lengths"]) == (0, 0)
    mark_reads = counts("mark", "ivan", copy_id)
    assert mark_reads["records"] == 1 and mark_reads["events"] >= 1
    assert (mark_reads["postings"], mark_reads["field_lengths"]) == (0, 0)
    # through the CLI: ivan shows mark's record by id, finds it by no search
    team.be(READER)
    assert f"[mark:{sent_id}] {TITLE}" in kb("show", f"mark:{sent_id}").stdout
    assert kb_json("search", "Unpin", "--user", "mark")["hits"] == []
    team.be(THIRD)
    assert f"no record {sent_id}" in kb("show", f"mark:{sent_id}", code=1).output
    assert f"no record {copy_id}" in kb("show", f"ivan:{copy_id}", code=1).output


def test_a_peer_written_by_raw_sql_hides_the_record_and_its_search_rows(kb_env, team) -> None:
    """The flag and the index follow the peer on any write, kb's or a raw one: a shared note
    given a peer by hand leaves the team's search, and comes back to it without one."""
    note = kb_json("add", "Zebra stock levels", "--kind", "note", "--scope", "proj")["id"]

    def third_sees() -> tuple[int, int]:
        with team.conn(THIRD, "kb_mark") as conn:
            rows = conn.execute("SELECT count(*) AS n FROM records WHERE id = %(i)s", {"i": note})
            hits = conn.execute(
                "SELECT count(*) AS n FROM postings WHERE record_id = %(i)s", {"i": note}
            )
            return rows.fetchone()["n"], hits.fetchone()["n"]

    assert third_sees()[0] == 1 and third_sees()[1] > 0
    kb_env.sql("UPDATE records SET peer = 'ivan' WHERE id = %(i)s", i=note)
    assert third_sees() == (0, 0)
    assert kb_env.value("SELECT private FROM records WHERE id = %(i)s", i=note) is True
    kb_env.sql("UPDATE records SET peer = NULL WHERE id = %(i)s", i=note)
    assert third_sees()[0] == 1 and third_sees()[1] > 0


# --- the sender's record as the addressee acts (table 1) ---------------------------------


def test_an_undelivered_task_stays_open_and_kb_sent_says_why(kb_env, team) -> None:
    sent_id = send()
    entries = kb_json("sent")["sent"]
    assert [(e["id"], e["to"], e["open"], e["state"]) for e in entries] == [
        (
            sent_id,
            READER,
            True,
            "not delivered yet: ivan has not synced since (last kb session: none yet)",
        )
    ]
    synced(team, READER)
    copy_id = copy_of(team, sent_id)["id"]
    assert kb_json("sent")["sent"][0]["state"] == (
        f"with ivan since 2026-09-14 as [ivan:{copy_id}]"
    )
    assert f"[{sent_id}] to ivan: {TITLE}  · with ivan since" in kb("sent").stdout


def test_a_snoozed_or_edited_copy_leaves_my_record_as_it_is(kb_env, team) -> None:
    sent_id = send()
    synced(team, READER)
    copy_id = copy_of(team, sent_id)["id"]
    team.be(READER)
    kb("snooze", str(copy_id), "2026-09-16")
    kb("edit", str(copy_id), "--title", "Unpin the two stale rules")
    team.be("mark")
    before = kb_env.sql("SELECT * FROM records WHERE id = %(i)s", i=sent_id)[0]
    events = kb_env.value("SELECT count(*) FROM events WHERE record_id = %(i)s", i=sent_id)
    assert kb("sync", "team").stdout.splitlines()[1:] == []
    assert kb_env.sql("SELECT * FROM records WHERE id = %(i)s", i=sent_id)[0] == before
    assert kb_env.value("SELECT count(*) FROM events WHERE record_id = %(i)s", i=sent_id) == events


def test_a_done_copy_closes_my_record_with_its_comment(kb_env, team) -> None:
    sent_id = send()
    synced(team, READER)
    copy_id = copy_of(team, sent_id)["id"]
    team.be(READER)
    kb("done", str(copy_id), "unpinned 517, archived 495")
    team.be("mark")
    assert kb_json("sent")["sent"][0]["state"] == "done by ivan: kb sync team closes it here"
    out = kb("sync", "team").stdout.splitlines()
    assert out[0].endswith("sent: 0 open, 1 done, 0 declined")
    assert out[1] == f"  [{sent_id}] ivan:{copy_id}: done by ivan: unpinned 517, archived 495"
    row = kb_env.sql("SELECT * FROM records WHERE id = %(i)s", i=sent_id)[0]
    assert row["done_at"] is not None and row["archived_at"] is None
    note = kb_env.value(
        "SELECT note FROM events WHERE record_id = %(i)s AND kind = 'done'", i=sent_id
    )
    assert note == "done by ivan: unpinned 517, archived 495"
    assert kb_json("sent")["sent"] == []
    entries = kb_json("sent", "--all")["sent"]
    assert [(e["open"], e["state"]) for e in entries] == [
        (False, "done by ivan: unpinned 517, archived 495")
    ]
    assert kb("sync", "team").stdout == ""  # nothing open on either side, nothing changed


def test_a_declined_copy_makes_my_record_loud_with_the_reason_once(kb_env, team) -> None:
    sent_id = send()
    synced(team, READER)
    copy_id = copy_of(team, sent_id)["id"]
    team.be(READER)
    kb("archive", str(copy_id), "--reason", "the rule still holds, see ADR 0016")
    team.be("mark")
    assert kb_json("sent")["sent"][0]["state"] == (
        "declined by ivan: the rule still holds, see ADR 0016"
    )
    out = kb("sync", "team").stdout.splitlines()
    assert out[0].endswith("sent: 1 open, 0 done, 1 declined")
    assert out[1] == (
        f"  [{sent_id}] ivan:{copy_id}: declined by ivan: the rule still holds, see ADR 0016"
    )
    row = kb_env.sql("SELECT * FROM records WHERE id = %(i)s", i=sent_id)[0]
    assert row["done_at"] is None and row["archived_at"] is None
    assert row["body"] == (
        f"{BODY}\n\n**2026-09-14:** declined by ivan: the rule still holds, see ADR 0016"
    )
    assert json.loads(row["escalation"]) == {"whisper": 0, "normal": 0, "loud": 0}
    assert [t["name"] for t in kb_json("today", "--scope", "proj")["tasks"]] == ["loud"]
    kb("sync", "team")
    assert kb_env.value("SELECT body FROM records WHERE id = %(i)s", i=sent_id) == row["body"]
    # the sender closes it; the declined copy is left as it is
    kb("done", str(sent_id), "agreed, the rule stays")
    synced(team, READER)
    copy = copy_of(team, sent_id)
    assert copy["id"] == copy_id and copy["done_at"] is None
    assert team.sql(
        READER, "SELECT note FROM events WHERE record_id = %(i)s AND kind = 'archived'", i=copy_id
    ) == [{"note": "the rule still holds, see ADR 0016"}]


def test_a_copy_deleted_by_raw_sql_comes_back_at_the_next_sync(kb_env, team) -> None:
    sent_id = send()
    synced(team, READER)
    first = copy_of(team, sent_id)["id"]
    team.sql(READER, "DELETE FROM records WHERE id = %(i)s", i=first)
    synced(team, READER)
    again = copy_of(team, sent_id)
    assert again["id"] != first and again["done_at"] is None and again["archived_at"] is None


# --- the addressee's copy as the sender acts (table 2) ------------------------------------


def test_my_edits_reach_an_open_copy_except_the_fields_its_addressee_edited(kb_env, team) -> None:
    sent_id = send("Unpin [517]", "--summary", "two stale pinned rules")
    synced(team, READER)
    copy_id = copy_of(team, sent_id)["id"]
    team.be(READER)
    kb("edit", str(copy_id), "--summary", "mine: check with Petra first")
    team.be("mark")
    kb("edit", str(sent_id), "--title", "Unpin [517] and [520]", "--summary", "three rules")
    kb("append", str(sent_id), "and [520] too")
    out = synced(team, READER).stdout.splitlines()
    assert out[1] == f"  [{copy_id}] mark:{sent_id}: mark edited it"
    copy = copy_of(team, sent_id)
    assert (copy["title"], copy["summary"]) == (
        "Unpin [517] and [520]",
        "mine: check with Petra first",
    )
    assert copy["body"] == f"{BODY}\n\n**2026-09-14:** and [520] too"


@pytest.mark.parametrize("close", ["archive", "done"])
def test_closing_my_record_withdraws_an_open_copy(kb_env, team, close: str) -> None:
    sent_id = send()
    synced(team, READER)
    copy_id = copy_of(team, sent_id)["id"]
    if close == "archive":
        kb("archive", str(sent_id), "--reason", "not needed after all")
    else:
        kb("done", str(sent_id), "did it myself")
    out = synced(team, READER).stdout.splitlines()
    assert out[0] == (
        "team: 0 from teammates open, 0 new, 0 updated, 1 withdrawn; sent: 0 open, 0 done, "
        "0 declined"
    )
    assert out[1] == f"  [{copy_id}] mark:{sent_id}: withdrawn by mark"
    copy = copy_of(team, sent_id)
    assert copy["archived_at"] is not None and copy["done_at"] is None
    team.be(READER)
    assert kb_json("inbox")["inbox"] == []


def test_a_closed_copy_is_never_touched_again(kb_env, team) -> None:
    done_id = send("Done one")
    declined_id = send("Declined one")
    synced(team, READER)
    done_copy, declined_copy = copy_of(team, done_id), copy_of(team, declined_id)
    team.be(READER)
    kb("done", str(done_copy["id"]), "done")
    kb("archive", str(declined_copy["id"]), "--reason", "no")
    team.be("mark")
    done_copy, declined_copy = copy_of(team, done_id), copy_of(team, declined_id)
    # mark edits and then withdraws both before his own sync reads their copies
    kb("edit", str(done_id), "--title", "Done one, edited")
    kb("edit", str(declined_id), "--title", "Declined one, edited")
    synced(team, READER)
    kb("archive", str(done_id), "--reason", "x")
    kb("archive", str(declined_id), "--reason", "x")
    synced(team, READER)
    assert copy_of(team, done_id) == done_copy
    assert copy_of(team, declined_id) == declined_copy
    assert team.sql(
        READER,
        "SELECT count(*) AS n FROM events WHERE record_id = ANY(%(i)s) AND kind = 'synced'",
        i=[done_copy["id"], declined_copy["id"]],
    ) == [{"n": 0}]


def test_a_task_sent_and_withdrawn_before_the_addressee_synced_never_arrives(kb_env, team) -> None:
    sent_id = send()
    kb("archive", str(sent_id), "--reason", "sent too early")
    assert synced(team, READER).stdout == ""
    assert team.sql(READER, "SELECT id FROM records WHERE origin = 'team-sync'") == []


# --- the sync itself ----------------------------------------------------------------------


def test_the_sync_says_nothing_when_there_is_nothing(kb_env, team) -> None:
    assert kb("sync", "team").stdout == ""
    data = kb_json("sync", "team")
    assert (data["open"], data["sent_open"], data["created"], data["changes"]) == (0, 0, [], [])
    assert data["read"] >= 2  # ivan and wren at least


@pytest.fixture
def oldie(kb_env) -> Iterator[None]:
    """A developer whose kb predates direct tasks: their records have no peer column."""
    kb_env.server.developer(OLD)
    with kb_env.server.superuser(f"kb_{OLD}") as conn:
        conn.execute("ALTER TABLE records DROP COLUMN peer CASCADE")
    try:
        yield
    finally:
        with kb_env.server.superuser() as conn:
            conn.execute(f"DROP DATABASE kb_{OLD} WITH (FORCE)")
            conn.execute(f"DROP ROLE kb_{OLD}")
        del kb_env.server.passwords[OLD]


def test_a_kb_that_predates_direct_tasks_is_named_in_kb_sent_and_skipped(
    kb_env, team, oldie
) -> None:
    sent_id = kb_json("add", "For the old kb", "--to", OLD, "--scope", "proj")["id"]
    data = kb_json("sync", "team")
    assert data["unreadable"] == [] and data["sent_open"] == 1
    assert kb_json("sent")["sent"][0]["state"] == (
        "not delivered: their kb predates direct tasks (an upgrade of kb and kb-setup bring them)"
    )
    assert kb_env.value("SELECT done_at FROM records WHERE id = %(i)s", i=sent_id) is None


@pytest.fixture
def unreadable(kb_env) -> Iterator[None]:
    """A kb database the team may connect to with no kb tables in it."""
    with kb_env.server.superuser() as conn:
        conn.execute("CREATE DATABASE kb_broken")
    try:
        yield
    finally:
        with kb_env.server.superuser() as conn:
            conn.execute("DROP DATABASE kb_broken WITH (FORCE)")


def test_a_kb_that_cannot_be_read_is_named_and_the_rest_still_syncs(
    kb_env, team, unreadable
) -> None:
    sent_id = send()
    out = synced(team, READER).stdout.splitlines()
    assert "1 new" in out[0] and "; unreadable: broken: " in out[0]
    assert copy_of(team, sent_id)["done_at"] is None


def test_kb_sync_team_never_fails_a_hook(kb_env, team, monkeypatch) -> None:
    config = kb_env.home / "dead.toml"
    config.write_text(
        '[server]\nhost = "/nonexistent-socket-dir"\nport = 5432\nuser = "mark"\n'
        f'password_file = "{kb_env.server.developer("mark")}"\n'
    )
    monkeypatch.setenv("KB_CONFIG", str(config))
    text = kb("sync", "team")
    assert text.stdout == "" and text.stderr.startswith("kb sync team: ")
    assert "error" in kb_json("sync", "team")
    text = kb("inbox")
    assert text.stdout == "" and text.stderr.startswith("kb inbox: ")
    assert kb_json("inbox")["inbox"] == []


# --- what the review of the first version found ------------------------------------------


def test_a_direct_task_merges_only_with_one_of_the_same_peer(kb_env, team) -> None:
    to_ivan, also_ivan = send("For ivan, one"), send("For ivan, two")
    to_wren = kb_json("add", "For wren", "--to", THIRD, "--scope", "proj")["id"]
    personal = kb_json("add", "My own note", "--kind", "note", "--scope", "personal")["id"]
    for dup, keep in ((to_ivan, to_wren), (to_ivan, personal), (personal, to_ivan)):
        assert "read by different developers" in kb("merge", str(dup), str(keep), code=1).output
    kb("merge", str(also_ivan), str(to_ivan))
    assert kb_env.value("SELECT archived_at FROM records WHERE id = %(i)s", i=also_ivan)


def test_two_syncs_at_once_make_one_copy(kb_env, team) -> None:
    sent_id = send()
    team.be(READER)
    done = threading.Event()

    def sync() -> None:
        kb("sync", "team")
        done.set()

    with team.conn(READER, "kb_ivan") as holder:
        holder.execute("SELECT pg_advisory_lock(hashtext('kb_sync_team'))")
        worker = threading.Thread(target=sync)
        worker.start()
        assert not done.wait(1.0), "the sync ran while another held the lock"
        holder.execute("SELECT pg_advisory_unlock(hashtext('kb_sync_team'))")
        worker.join(30)
    assert done.is_set()
    kb("sync", "team")
    team.be("mark")
    rows = team.sql(READER, "SELECT id FROM records WHERE external_id = %(k)s", k=f"mark:{sent_id}")
    assert len(rows) == 1


def test_a_direct_task_cannot_be_promoted_to_a_ticket(kb_env, team) -> None:
    sent_id = send()
    assert "is a direct task (to ivan)" in kb("promote", str(sent_id), "SHOP-1", code=1).output
    synced(team, READER)
    copy_id = copy_of(team, sent_id)["id"]
    team.be(READER)
    assert "is a direct task (from mark)" in kb("promote", str(copy_id), "SHOP-1", code=1).output


def test_a_direct_task_stays_private_when_its_scope_is_shared_again(kb_env, team) -> None:
    sent_id = send()
    shared = kb_json("add", "A project note", "--kind", "note", "--scope", "proj")["id"]
    kb("scope", "private", "proj")
    kb("scope", "share", "proj")
    flags = {
        r["id"]: r["private"] for r in kb_env.sql("SELECT id, private FROM records ORDER BY id")
    }
    assert (flags[sent_id], flags[shared]) == (True, False)
    with team.conn(THIRD, "kb_mark") as conn:
        seen = conn.execute("SELECT id FROM records WHERE id = %(i)s", {"i": sent_id}).fetchall()
    assert seen == []


def test_a_peer_reads_no_link_to_a_record_of_mine_it_may_not_read(kb_env, team) -> None:
    sent_id = send()
    personal = kb_json("add", "Why I care", "--kind", "note", "--scope", "personal")["id"]
    kb("link", str(sent_id), "RELATED", str(personal))
    with team.conn(READER, "kb_mark") as conn:
        links = conn.execute("SELECT a, b FROM links WHERE a = %(i)s", {"i": sent_id}).fetchall()
        record = conn.execute("SELECT id FROM records WHERE id = %(i)s", {"i": personal}).fetchall()
    assert (links, record) == ([], [])


def test_no_task_goes_to_a_developer_who_can_no_longer_log_in(kb_env, team) -> None:
    with kb_env.server.superuser() as conn:
        conn.execute(f"ALTER ROLE kb_{THIRD} NOLOGIN")
    try:
        out = kb("add", "x", "--scope", "proj", "--to", THIRD, code=1).output
        assert f"{THIRD} can no longer log in" in out
    finally:
        with kb_env.server.superuser() as conn:
            conn.execute(f"ALTER ROLE kb_{THIRD} LOGIN")


def test_the_same_text_to_two_developers_is_two_tasks(kb_env, team) -> None:
    send()
    kb("add", TITLE, "--to", THIRD, "--body", BODY, "--scope", "proj")
    assert kb_env.value("SELECT count(*) FROM records WHERE title = %(t)s", t=TITLE) == 2
    # the same text to the same developer again is a duplicate, as any task is
    assert kb("add", TITLE, "--to", READER, "--scope", "proj", code=5).exit_code == 5


def test_a_task_sent_from_personal_is_on_my_standup_on_a_working_day(kb_env, team) -> None:
    sent_id = kb_json("add", "From my own scope", "--to", READER, "--scope", "personal")["id"]
    assert kb_env.value("SELECT days FROM records WHERE id = %(i)s", i=sent_id) == "any"
    tasks = kb_json("today", "--scope", "personal")["tasks"]
    assert [(t["id"], t["name"]) for t in tasks] == [(sent_id, "normal")]


def test_a_superseded_copy_reads_as_declined_with_what_replaced_it(kb_env, team) -> None:
    sent_id = send()
    synced(team, READER)
    copy_id = copy_of(team, sent_id)["id"]
    team.be(READER)
    mine = kb_json("add", "Unpin all the stale rules", "--scope", "proj")["id"]
    kb("supersede", str(copy_id), str(mine))
    team.be("mark")
    out = kb("sync", "team").stdout.splitlines()
    assert out[1] == f"  [{sent_id}] ivan:{copy_id}: declined by ivan: superseded by [{mine}]"


def test_a_senders_record_ivan_can_no_longer_read_leaves_his_copy_open(kb_env, team) -> None:
    sent_id = send()
    synced(team, READER)
    kb_env.sql("DELETE FROM records WHERE id = %(i)s", i=sent_id)
    assert synced(team, READER).stdout.splitlines()[1:] == []
    copy = copy_of(team, sent_id)
    assert copy["archived_at"] is None and copy["done_at"] is None


def test_an_older_kb_setup_leaves_a_direct_task_private(kb_env, team) -> None:
    """What an older kb's kb-setup writes again (its records_private and function, its flag
    rule) and then runs (every record's flag from the scope): a direct task stays private, and
    out of the team's search."""
    sent_id = send()
    kb_env.sql(
        """CREATE OR REPLACE FUNCTION kb_record_private() RETURNS trigger LANGUAGE plpgsql AS $f$
        BEGIN
            NEW.private := NEW.scope = 'personal'
                OR EXISTS (SELECT 1 FROM private_scopes p WHERE p.scope = NEW.scope);
            RETURN NEW;
        END
        $f$"""
    )
    kb_env.sql(
        "CREATE OR REPLACE TRIGGER records_private BEFORE INSERT OR UPDATE OF scope, private "
        "ON records FOR EACH ROW EXECUTE FUNCTION kb_record_private()"
    )
    kb_env.sql(
        "UPDATE records SET scope = scope WHERE private IS DISTINCT FROM (scope = 'personal' "
        "OR EXISTS (SELECT 1 FROM private_scopes p WHERE p.scope = records.scope))"
    )
    assert kb_env.value("SELECT private FROM records WHERE id = %(i)s", i=sent_id) is True
    assert kb_env.value("SELECT bool_and(private) FROM postings WHERE record_id = %(i)s", i=sent_id)
