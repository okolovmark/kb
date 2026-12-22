"""Decision records (kind adr): kb sync git, kb mode (kb add --kind adr), and consolidation."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from conftest import present
from kb import db, sync_git
from kb.cli import main
from kb.consolidate import CONDENSE_BYTES

GIT_ID = ["-c", "user.name=kb tests", "-c", "user.email=tests@example.invalid"]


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


def commit(repo: Path, files: dict[str, str | None], message: str) -> None:
    """Write (None: delete) the files and commit them."""
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def decisions(kb_env) -> dict[str, dict[str, Any]]:
    rows = kb_env.sql(
        "SELECT r.*, (SELECT array_agg(e.kind ORDER BY e.at, e.id) FROM events e "
        "WHERE e.record_id = r.id) AS kinds, (SELECT array_agg(e.note ORDER BY e.at, e.id) "
        "FILTER (WHERE e.note IS NOT NULL) FROM events e WHERE e.record_id = r.id) AS notes "
        "FROM records r WHERE r.kind = 'adr'"
    )
    return {r["external_id"]: present(r) for r in rows}


def edges(kb_env, rel: str) -> set[tuple[str, str, str | None]]:
    rows = kb_env.sql(
        "SELECT a.external_id AS a, b.external_id AS b, l.origin FROM links l "
        "JOIN records a ON a.id = l.a JOIN records b ON b.id = l.b "
        "WHERE l.type = %(rel)s AND a.kind = 'adr' AND b.kind = 'adr'",
        rel=rel,
    )
    return {(r["a"], r["b"], r["origin"]) for r in rows}


FIRST = """---
state: accepted
date: 2026-09-01
areas: [demo]
tasks:
  - SHOP-1
---
# 0001 Records live in the graph

The first decision.
"""
SECOND = """---
state: superseded   # by 0003
date: "2026-09-02"
---
# 0002 The old way

Old.
"""
THIRD = """---
state: accepted
supersedes: [2]
amends:
  - 0001-records-live-in-the-graph.md
modules: [demo, sale]
---

# 0003 The new way

New.
"""


@pytest.fixture
def repo(kb_env) -> Path:
    """The project checkout of scope `proj`, cloned from a bare origin whose main holds three
    decision records, a README, one file without front matter and two files of one number."""
    origin = kb_env.home / "origin.git"
    seed = kb_env.home / "seed"
    git(kb_env.home, "init", "-q", "--bare", "-b", "main", str(origin))
    git(kb_env.home, "init", "-q", "-b", "main", str(seed))
    commit(
        seed,
        {
            "docs/adr/0001-records-live-in-the-graph.md": FIRST,
            "docs/adr/0002-the-old-way.md": SECOND,
            "docs/adr/0003-the-new-way.md": THIRD,
            "docs/adr/0004-no-front-matter.md": "# 0004 No front matter\n\nStatus: accepted\n",
            "docs/adr/0009-one.md": "---\nstate: accepted\n---\n# 0009 One\n",
            "docs/adr/0009-two.md": "---\nstate: accepted\n---\n# 0009 Two\n",
            "docs/adr/README.md": "# Decision records\n",
        },
        "decisions",
    )
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "-q", "origin", "main")
    # a branch on origin, not merged: never read
    git(seed, "switch", "-q", "-c", "feature")
    commit(seed, {"docs/adr/0005-on-a-branch.md": "---\nstate: accepted\n---\n# 5\n"}, "branch")
    git(seed, "push", "-q", "origin", "feature")
    git(seed, "switch", "-q", "main")
    # the kb_env project path becomes a clone of origin (it holds .kb/tags.toml: keep it)
    checkout = kb_env.proj
    git(kb_env.home, "clone", "-q", str(origin), str(kb_env.home / "clone"))
    (kb_env.home / "clone" / ".git").rename(checkout / ".git")
    git(checkout, "checkout", "-q", "main", "--", "docs")
    text = kb_env.config_file.read_text()
    kb_env.config_file.write_text(
        text + '[sources.git.repo]\nenabled = true\nscope = "proj"\nprefix = "PRJ"\n'
    )
    return seed


def test_front_matter_comes_from_the_default_branch_only(kb_env, repo: Path) -> None:
    """docs/adr is read at origin/main as last fetched: not the working tree,
    not a local commit, not another branch, and nothing new on origin until a fetch."""
    checkout = kb_env.proj
    # the working tree: an edit and a new file nobody committed
    adr_dir = checkout / "docs" / "adr"
    (adr_dir / "0001-records-live-in-the-graph.md").write_text(FIRST.replace("first", "edited"))
    (adr_dir / "0006-untracked.md").write_text("---\nstate: accepted\n---\n# 6\n")
    # a local commit not pushed
    commit(checkout, {"docs/adr/0007-local.md": "---\nstate: accepted\n---\n# 7\n"}, "local")
    # origin moves on after the last fetch
    commit(repo, {"docs/adr/0008-after-fetch.md": "---\nstate: accepted\n---\n# 8\n"}, "late")
    git(repo, "push", "-q", "origin", "main")

    result = kb("sync", "git", "--scope", "proj")
    assert result.output.splitlines() == [
        "git: 5 decision records, 3 new, 0 updated, 0 archived, skipped: "
        "0004-no-front-matter.md (no state in the front matter); "
        "0009-one.md, 0009-two.md (the number 9 twice)"
    ]
    found = decisions(kb_env)
    assert sorted(found) == ["PRJ-ADR-1", "PRJ-ADR-2", "PRJ-ADR-3"]
    first = found["PRJ-ADR-1"]
    assert (first["kind"], first["source"], first["scope"]) == ("adr", "git", "proj")
    assert first["title"] == "PRJ-ADR-1 Records live in the graph"
    assert first["body"] == "The first decision."  # origin/main's, not the working tree's
    assert first["state"] == "accepted" and str(first["accepted_on"]) == "2026-09-01"
    assert first["tags"] == ["demo"] and first["task_keys"] == ["SHOP-1"]
    old = found["PRJ-ADR-2"]
    assert old["state"] == "superseded" and old["archived_at"] is not None
    assert old["notes"] == ["superseded in origin/main"]
    third = found["PRJ-ADR-3"]
    assert third["tags"] == ["demo"] and third["body"] == "New."
    assert edges(kb_env, "SUPERSEDES") == {("PRJ-ADR-3", "PRJ-ADR-2", "git-sync")}
    assert edges(kb_env, "RELATED") == {("PRJ-ADR-3", "PRJ-ADR-1", "git-sync")}

    # a second sync writes nothing
    again = kb("sync", "git", "--scope", "proj")
    assert again.output.startswith("git: 5 decision records, 0 new, 0 updated, 0 archived")
    assert decisions(kb_env) == found

    # after a fetch the new file arrives, and a file gone from main is archived
    git(checkout, "fetch", "-q")
    commit(repo, {"docs/adr/0002-the-old-way.md": None}, "drop 0002")
    git(repo, "push", "-q", "origin", "main")
    git(checkout, "fetch", "-q")
    fetched = kb("sync", "git", "--scope", "proj", "--dry-run")
    lines = fetched.output.splitlines()
    assert lines[:2] == [
        "dry run: nothing written",
        "git: 5 decision records, 1 new, 0 updated, 0 archived, skipped: "
        "0004-no-front-matter.md (no state in the front matter); "
        "0009-one.md, 0009-two.md (the number 9 twice)",
    ]
    # 0002 is gone, archived already as superseded; a title of a bare number takes the slug
    assert lines[2:] == ["new PRJ-ADR-8 after fetch: state accepted"]
    kb("sync", "git", "--scope", "proj")
    assert "PRJ-ADR-8" in decisions(kb_env)


def test_a_scope_s_git_source_reads_its_primary_directory(kb_env, repo: Path, monkeypatch) -> None:
    """From another directory of the scope a plain sync takes the scope's source, which reads
    the primary directory's checkout; --primary on the other one moves the source there."""
    second = kb_env.home / "proj-next"
    second.mkdir()
    kb("scope", "add", "proj", str(second))
    monkeypatch.chdir(second)
    result = kb("sync", "git")
    assert result.output.startswith("git: 5 decision records, 3 new, 0 updated, 0 archived")
    assert sorted(decisions(kb_env)) == ["PRJ-ADR-1", "PRJ-ADR-2", "PRJ-ADR-3"]
    kb("scope", "add", "proj", str(second), "--primary")
    moved = kb("sync", "git")  # the new primary is no clone: the source fails alone, exit 0
    assert moved.output.startswith(f"kb sync git: {second}: origin/HEAD is not set")


def test_a_git_record_follows_main_and_is_a_read_only_copy(kb_env, repo: Path) -> None:
    kb("sync", "git", "--scope", "proj")
    commit(
        repo,
        {"docs/adr/0003-the-new-way.md": THIRD.replace("state: accepted", "state: retired")},
        "retire 0003",
    )
    git(repo, "push", "-q", "origin", "main")
    git(kb_env.proj, "fetch", "-q")
    kb("sync", "git", "--scope", "proj")
    third = decisions(kb_env)["PRJ-ADR-3"]
    assert third["state"] == "retired" and third["archived_at"] is not None
    assert third["notes"][-1] == "retired in origin/main"
    refused = kb("edit", "PRJ-ADR-1", "--title", "mine", "--scope", "proj", code=1)
    assert "is a read-only copy: change it in its repository's docs/adr" in refused.output
    kb("edit", "PRJ-ADR-1", "--summary", "kb's own line", "--scope", "proj")


def test_a_git_record_that_comes_back_is_unarchived_as_a_change(kb_env, repo: Path) -> None:
    """A file gone from main archives its record; the file back unarchives the same record with
    a synced event and an updated count, never a silent write."""
    kb("sync", "git", "--scope", "proj")
    first = decisions(kb_env)["PRJ-ADR-1"]
    commit(repo, {"docs/adr/0001-records-live-in-the-graph.md": None}, "drop 0001")
    git(repo, "push", "-q", "origin", "main")
    git(kb_env.proj, "fetch", "-q")
    gone = kb("sync", "git", "--scope", "proj").output
    assert ", 1 archived" in gone
    assert decisions(kb_env)["PRJ-ADR-1"]["archived_at"] is not None
    commit(repo, {"docs/adr/0001-records-live-in-the-graph.md": FIRST}, "0001 back")
    git(repo, "push", "-q", "origin", "main")
    git(kb_env.proj, "fetch", "-q")
    back = kb("sync", "git", "--scope", "proj", "--dry-run").output.splitlines()
    assert back[1].startswith("git: 5 decision records, 0 new, 1 updated, 0 archived")
    assert back[2:] == [f"[{first['id']}] PRJ-ADR-1: back from the archive"]
    kb("sync", "git", "--scope", "proj")
    after = decisions(kb_env)["PRJ-ADR-1"]
    assert after["id"] == first["id"] and after.get("archived_at") is None


def test_a_checkout_without_origin_head_fails_alone_and_exits_0(kb_env) -> None:
    git(kb_env.proj, "init", "-q", "-b", "main")
    kb_env.config_file.write_text(
        kb_env.config_file.read_text()
        + '[sources.git.repo]\nenabled = true\nscope = "proj"\nprefix = "PRJ"\n'
    )
    result = kb("sync", "git", "--scope", "proj")
    assert result.stdout == ""
    assert "origin/HEAD is not set" in result.stderr
    assert "git remote set-head origin --auto" in result.stderr
    # outside every scope, a plain sync has no source to run: silent
    assert kb("sync", "git").output == ""


def git_status(kb_env, source: str = "repo") -> dict[str, Any] | None:
    with db.transaction(kb_env.conn) as tx:
        return db.get_meta(tx, f"git_sync:{source}")


def test_a_git_sync_keeps_its_status_and_kb_adr_check_reads_it(kb_env, repo: Path) -> None:
    """A git source with a prefix: never synced is unavailable; a sync keeps at, ok,
    ok_at and decisions; a failure later keeps ok_at, a warning while the copy is young."""
    checked = kb("adr", "check", "--scope", "proj", code=1)
    assert checked.output == (
        "decision records unavailable: the git source repo has never synced, so kb holds none "
        "of its decision records. Fix: kb sync git\n"
    )
    kb("sync", "git", "--scope", "proj")
    state = git_status(kb_env)
    assert state["ok"] is True and state["ok_at"] == state["at"] and "error" not in state
    assert state["decisions"] == 5  # every numbered file, the skipped ones included
    live = kb_json("adr", "check", "--scope", "proj")["count"]
    assert (
        kb("adr", "check", "--scope", "proj").output
        == f"decision records available: {live} of proj\n"
    )
    # records synced by a kb that kept no git status: a copy of unknown age, read on
    kb_env.sql("DELETE FROM meta WHERE name = 'git_sync:repo'")
    assert kb("adr", "check", "--scope", "proj").output == (
        "decision records may be out of date: the git source repo has no sync status yet, so "
        "the age of the copy kb holds is unknown. Fix: kb sync git\n"
    )
    kb("sync", "git", "--scope", "proj")
    state = git_status(kb_env)
    # the checkout loses origin/HEAD: the sync fails, the copy stays
    git(kb_env.proj, "remote", "set-head", "origin", "--delete")
    kb("sync", "git", "--scope", "proj")
    failed = git_status(kb_env)
    assert failed["ok"] is False and failed["ok_at"] == state["ok_at"]
    assert "origin/HEAD is not set" in failed["error"]
    line = kb("adr", "check", "--scope", "proj").output
    assert line.startswith("decision records may be out of date: the last sync of the git source")
    assert kb("search", "graph", "--kind", "adr", "--scope", "proj").stderr == f"kb search: {line}"


def test_kb_mode_holds_the_truth_so_a_zero_is_no_warning(kb_env) -> None:
    """A scope with a kb prefix keeps its records in kb itself: none yet is none."""
    with_prefix(kb_env)
    assert kb("adr", "check", "--scope", "proj").output == "decision records available: 0 of proj\n"
    assert kb("search", "anything", "--kind", "adr", "--scope", "proj").stderr == ""


@pytest.mark.parametrize(
    ("text", "meta", "rest"),
    [
        ("# no front matter\n", {}, "# no front matter\n"),
        (
            "---\nstate: accepted # a comment\nareas: [a, 'b c']\ntasks:\n  - K-1\n- K-2\n---\nX",
            {"state": "accepted", "areas": ["a", "b c"], "tasks": ["K-1", "K-2"]},
            "X",
        ),
        (
            '---\ndate: "2026-12-10"\nsupersedes: []\n---\n',
            {"date": "2026-12-10", "supersedes": []},
            "",
        ),
    ],
)
def test_front_matter_reads_a_flat_mapping(text: str, meta: dict[str, Any], rest: str) -> None:
    assert sync_git.front_matter(text) == (meta, rest)


@pytest.mark.parametrize(
    "text",
    ["---\nstate: accepted\n", "---\n  nested: 1\n---\n", "---\nareas: [a, b\n---\n"],
)
def test_front_matter_refuses_what_it_cannot_read(text: str) -> None:
    with pytest.raises(sync_git.FrontMatterError):
        sync_git.front_matter(text)


# --- kb mode ----------------------------------------------------------------------------


def with_prefix(kb_env, prefix: str = "PRJ") -> None:
    kb_env.config_file.write_text(
        kb_env.config_file.read_text() + f'[adr.prefixes]\nproj = "{prefix}"\n'
    )


def test_kb_mode_issues_keys_and_takes_draft_and_state(kb_env) -> None:
    """kb add --kind adr issues <prefix>-ADR-<next number of the scope>;
    accepted by default, --draft a draft; kb edit --state moves it."""
    with_prefix(kb_env)
    first = kb_json("add", "Graph first", "--kind", "adr", "--scope", "proj", "--tag", "demo")
    assert first["title"] == "PRJ-ADR-1 Graph first"
    assert (first["external_id"], first["slug"]) == ("PRJ-ADR-1", "prj_adr_1_graph_first")
    assert (first["source"], first["state"], first["accepted_on"]) == (
        "manual",
        "accepted",
        "2026-09-14",
    )
    draft = kb("add", "Maybe later", "--kind", "adr", "--draft", "--scope", "proj", "--tag", "demo")
    assert draft.output.strip().endswith("PRJ-ADR-2 Maybe later (draft)  (prj_adr_2_maybe_later)")
    rec = kb_json("show", "PRJ-ADR-2", "--scope", "proj")
    assert (rec["state"], rec["accepted_on"]) == ("draft", None)

    accepted = kb_json("edit", "PRJ-ADR-2", "--state", "accepted", "--scope", "proj")
    assert (accepted["state"], accepted["accepted_on"]) == ("accepted", "2026-09-14")
    retired = kb_json("edit", "PRJ-ADR-2", "--state", "retired", "--scope", "proj")
    assert retired["state"] == "retired" and retired["archived_at"] is not None
    back = kb_json("edit", "PRJ-ADR-2", "--state", "draft", "--scope", "proj")
    assert back["state"] == "draft" and back["archived_at"] is None
    log = kb_json("log", "PRJ-ADR-2", "--scope", "proj")["events"][0]
    assert log["payload"]["fields"] == ["archived_at", "state"]

    # superseded needs its replacement: kb supersede draws it
    refused = kb("edit", "PRJ-ADR-1", "--state", "superseded", "--scope", "proj", code=1)
    assert "kb supersede" in refused.output
    third = kb_json("add", "Graph second", "--kind", "adr", "--scope", "proj", "--tag", "demo")
    assert third["external_id"] == "PRJ-ADR-3"
    kb("supersede", "PRJ-ADR-1", "PRJ-ADR-3", "--scope", "proj")
    old = kb_json("show", "PRJ-ADR-1", "--scope", "proj")
    assert old["state"] == "superseded" and old["archived_at"] is not None

    # the key stays at the head of an edited title
    renamed = kb_json("edit", "PRJ-ADR-3", "--title", "Graph, second take", "--scope", "proj")
    assert renamed["title"] == "PRJ-ADR-3 Graph, second take"
    # a number is never issued twice, a record removed by hand included
    kb_env.sql("DELETE FROM records WHERE external_id = 'PRJ-ADR-3'")
    fourth = kb_json("add", "Another one", "--kind", "adr", "--scope", "proj", "--tag", "demo")
    assert fourth["external_id"] == "PRJ-ADR-4"
    found = kb("search", "graph another", "--kind", "adr", "--scope", "proj").output
    assert "PRJ-ADR-4 Another one" in found and "PRJ-ADR-1" not in found


def test_kb_mode_refuses_a_scope_without_a_prefix(kb_env) -> None:
    """no prefix for the scope, no record: the error names the setting."""
    refused = kb(
        "add", "Some decision", "--kind", "adr", "--scope", "proj", "--tag", "demo", code=1
    )
    assert "scope proj has no key prefix for decision records" in refused.output
    assert f'{kb_env.config_file}: [adr.prefixes] proj = "PREFIX"' in refused.output
    assert decisions(kb_env) == {}
    usage = kb(
        "add", "A note", "--kind", "note", "--draft", "--scope", "proj", "--tag", "demo", code=2
    )
    assert "--draft applies to --kind adr" in usage.output
    with_prefix(kb_env)
    keyed = kb("add", "X", "--kind", "adr", "--external-id", "PRJ-ADR-9", "--scope", "proj", code=2)
    assert "kb issues its key" in keyed.output
    note = kb_json("add", "A note", "--kind", "note", "--scope", "proj", "--tag", "demo")
    stateful = kb("edit", str(note["id"]), "--state", "accepted", "--scope", "proj", code=1)
    assert "--state is a decision record's" in stateful.output


def test_consolidation_never_proposes_a_decision_record(kb_env) -> None:
    """kb consolidate merges, condenses and archives notes; never an adr, however
    alike or long."""
    with_prefix(kb_env)
    big = "\n\n".join(
        f"**2026-09-{d:02d}:** " + "a reason worth keeping " * 30 for d in range(1, 20)
    )
    assert len(big.encode()) > CONDENSE_BYTES
    # the same title twice for each kind: the two notes are merged, the two adrs are not
    for title in ("Payment terms are shared across companies",) * 2:
        for kind in ("adr", "note"):
            kb(
                "add",
                title,
                "--kind",
                kind,
                "--scope",
                "proj",
                "--tag",
                "demo",
                "--distinct",
                "--body",
                big,
            )
    # a live record superseding a live decision record proposes no archive of it either
    note = kb_json(
        "add",
        "Payment terms, the note",
        "--kind",
        "note",
        "--scope",
        "proj",
        "--tag",
        "demo",
        "--distinct",
    )
    kb("link", str(note["id"]), "SUPERSEDES", "PRJ-ADR-1")
    proposals = kb_json("consolidate", "--scope", "proj")["proposals"]
    assert {p["action"] for p in proposals} == {"merge", "condense"}  # the notes: it works
    kinds = {r["kind"] for p in proposals for r in p["records"]}
    assert kinds == {"note"}
