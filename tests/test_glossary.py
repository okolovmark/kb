"""Glossary terms (kind term): the parser, kb sync git reading CONTEXT.md, and what kb's other
commands do with a term."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from conftest import present
from kb import glossary
from kb.cli import main

GIT_ID = ["-c", "user.name=kb tests", "-c", "user.email=tests@example.invalid"]
AREAS = '[areas]\ndemo = "the demo module"\nshop_sale = "selling"\ncrm = "leads"\n'

GLOSSARY = """\
# Shop Domain Language

The words the shop uses, and the ones it avoids.

## Selling

**Quotation**:
A priced offer to a customer, made in shop_sale.
_Model_: `shop.quote` (see SHOP-12)
_Avoid_: offer
_Areas_: crm, nowhere

**SO remainder** (agreed 2026-11-03, built in SHOP-14):
What is left of a sales order once part of it shipped.
Decided in SHOP-ADR-03.

### Stock

**Pick**:
Moving goods off the shelf.
**Pack**: on the heading's own line, not read
"""
PACK_WARNING = "line 21 is no term heading: **Pack**: on the heading's own line, not…"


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
    """Write (None: delete) the files, commit and push them, and fetch them into the checkout
    of scope proj (the repo's clone)."""
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    git(repo, "push", "-q", "origin", "main")


def terms(kb_env) -> dict[str, dict[str, Any]]:
    rows = kb_env.sql(
        "SELECT r.*, (SELECT array_agg(e.kind ORDER BY e.at, e.id) FROM events e "
        "WHERE e.record_id = r.id) AS kinds, (SELECT array_agg(e.note ORDER BY e.at, e.id) "
        "FROM events e WHERE e.record_id = r.id) AS notes FROM records r WHERE r.kind = 'term'"
    )
    return {r["title"]: present(r) for r in rows}


def links(kb_env) -> set[tuple[str, str, str | None]]:
    rows = kb_env.sql(
        "SELECT a.title AS a, b.external_id AS b, l.origin FROM links l "
        "JOIN records a ON a.id = l.a JOIN records b ON b.id = l.b "
        "WHERE l.type = 'RELATED' AND a.kind = 'term'"
    )
    return {(r["a"], r["b"], r["origin"]) for r in rows}


@pytest.fixture
def repo(kb_env) -> Path:
    """The checkout of scope proj, a clone of a bare origin whose main holds GLOSSARY as
    CONTEXT.md; a git source reading only the glossary; the areas demo, shop_sale and crm."""
    origin = kb_env.home / "origin.git"
    seed = kb_env.home / "seed"
    git(kb_env.home, "init", "-q", "--bare", "-b", "main", str(origin))
    git(kb_env.home, "init", "-q", "-b", "main", str(seed))
    git(seed, "remote", "add", "origin", str(origin))
    commit(seed, {"CONTEXT.md": GLOSSARY, "README.md": "# Shop\n"}, "glossary")
    git(kb_env.home, "clone", "-q", str(origin), str(kb_env.home / "clone"))
    (kb_env.home / "clone" / ".git").rename(kb_env.proj / ".git")
    (kb_env.proj / ".kb" / "tags.toml").write_text(AREAS)
    kb_env.config_file.write_text(
        kb_env.config_file.read_text() + '[sources.git.repo]\nenabled = true\nscope = "proj"\n'
    )
    return seed


def fetch(kb_env) -> None:
    git(kb_env.proj, "fetch", "-q")


def with_keys(kb_env) -> None:
    """A task keyed SHOP-12 and decision records SHOP-ADR-1..3, kept in kb."""
    kb_env.config_file.write_text(
        kb_env.config_file.read_text() + '[adr.prefixes]\nproj = "SHOP"\n'
    )
    kb("add", "Fix the quote totals", "--source", "odoo", "--external-id", "SHOP-12",
       "--scope", "proj", "--tag", "shop_sale")  # fmt: skip
    for title in ("Orders split on delivery", "Remainders stay open", "Prices round up"):
        kb("add", title, "--kind", "adr", "--scope", "proj", "--tag", "demo")


# --- the parser -------------------------------------------------------------------------


def test_parse_reads_headings_annotations_and_sections() -> None:
    read = glossary.parse(GLOSSARY)
    assert [(t.name, t.line, t.annotation, t.section) for t in read.terms] == [
        ("Quotation", 7, None, "Selling"),
        ("SO remainder", 13, "agreed 2026-11-03, built in SHOP-14", "Selling"),
        ("Pick", 19, None, "Stock"),
    ]
    quotation, remainder, pick = read.terms
    # the intro and the headings are no term's
    assert "The words the shop uses" not in "".join(t.body for t in read.terms)
    assert quotation.body == (
        "A priced offer to a customer, made in shop_sale.\n_Model_: `shop.quote` (see SHOP-12)\n"
        "_Avoid_: offer\n_Areas_: crm, nowhere\nSection: Selling"
    )
    assert remainder.body.splitlines()[0] == "(agreed 2026-11-03, built in SHOP-14)"
    assert remainder.body.splitlines()[-1] == "Section: Selling"
    # a bold line that is no heading stays in the block it sits in, with a warning
    assert (
        pick.block == "Moving goods off the shelf.\n**Pack**: on the heading's own line, not read"
    )
    assert read.warnings == [PACK_WARNING]


def test_parse_a_term_without_a_section_and_code_fences() -> None:
    text = (
        "# Title\n**Lead**:\nA contact who may buy.\n```\n# not a heading\n**Not**:\n```\n"
        "**Sold** ():\n\n**No colon**\n# Next\nafter the heading\n**Two words  here**:   \n"
    )
    read = glossary.parse(text)
    assert [(t.name, t.annotation, t.section) for t in read.terms] == [
        ("Lead", None, None),
        ("Sold", None, None),
        ("Two words here", None, None),
    ]
    assert read.terms[0].block == "A contact who may buy.\n```\n# not a heading\n**Not**:\n```"
    assert read.terms[1].body == "**No colon**"  # the block ends at the heading
    assert read.terms[2].body == ""
    assert read.warnings == ["line 10 is no term heading: **No colon**"]


def test_areas_keys_and_names_in_the_text() -> None:
    quotation = glossary.parse(GLOSSARY).terms[0]
    assert glossary.named_areas("_Areas_: Shop_Sale `crm`,, demo\n_areas_: crm x") == [
        "shop_sale",
        "crm",
        "demo",
        "x",
    ]
    # whole words only: shop_sale is not sale, shop-sale not sale either
    assert glossary.mentioned("in shop_sale and shop-sale, then crm.", ["sale", "crm"]) == ["crm"]
    assert glossary.mentioned(quotation.text, ["crm", "shop_sale", "shop", "demo"]) == [
        "shop_sale",
        "shop",
        "crm",
    ]
    assert glossary.keys("SHOP-ADR-03, SHOP-12, SHOP-ADR-3 and SHOP-12; UTF-8; X-ADR-") == [
        "SHOP-ADR-3",
        "SHOP-12",
        "UTF-8",
    ]


# --- kb sync git ------------------------------------------------------------------------


def test_the_glossary_becomes_one_read_only_record_per_term(kb_env, repo: Path) -> None:
    with_keys(kb_env)
    result = kb("sync", "git", "--scope", "proj")
    assert result.output.splitlines() == [
        f"git: 3 terms, 3 new, 0 updated, 0 archived, warnings: {PACK_WARNING}; "
        "Quotation: area nowhere is not in the vocabulary"
    ]
    found = terms(kb_env)
    assert sorted(found) == ["Pick", "Quotation", "SO remainder"]
    quotation = found["Quotation"]
    assert (quotation["kind"], quotation["source"], quotation["scope"]) == ("term", "git", "proj")
    assert quotation["external_id"] == "proj:term:Quotation"
    assert quotation["slug"] == "proj_term_quotation"
    assert quotation["origin"] == "glossary-sync"
    # named on _Areas_ first, then the area words of the text; nowhere is unknown
    assert quotation["tags"] == quotation["synced_tags"] == ["crm", "shop_sale"]
    assert found["Pick"]["tags"] == []
    assert found["SO remainder"]["body"].startswith("(agreed 2026-11-03, built in SHOP-14)\n")
    # the keys kb holds, in the scope's view; SHOP-14 is no record: skipped
    assert links(kb_env) == {
        ("Quotation", "SHOP-12", "glossary-sync"),
        ("SO remainder", "SHOP-ADR-3", "glossary-sync"),
    }
    # a second sync writes nothing
    again = kb("sync", "git", "--scope", "proj")
    assert again.output.startswith("git: 3 terms, 0 new, 0 updated, 0 archived, warnings:")
    assert terms(kb_env) == found

    shown = kb_json("show", "proj:term:Quotation", "--scope", "proj")
    assert shown["id"] == quotation["id"]
    hits = kb("search", "priced offer", "--kind", "term", "--scope", "proj").output.splitlines()
    assert hits[0].startswith(f"[{quotation['id']}] term proj_term_quotation Quotation")
    assert kb("search", "priced offer", "--kind", "note", "--scope", "proj").output == ""
    context = kb_json("context", "SHOP-12", "--scope", "proj")["knowledge"]
    assert [(k["kind"], k["title"]) for k in context] == [("term", "Quotation")]


def test_index_today_and_consolidate_leave_terms_out(kb_env, repo: Path) -> None:
    kb("sync", "git", "--scope", "proj")
    kb("add", "A note on quotes", "--kind", "note", "--scope", "proj", "--tag", "crm")
    index = kb("index", "--scope", "proj").output
    assert "A note on quotes" in index
    assert "proj_term_" not in index and "Quotation" not in index
    today = kb_json("today", "--scope", "proj")
    assert today["tasks"] == []
    nxt = kb("next", "--all", "--scope", "proj").output
    assert "Quotation" not in nxt
    proposals = kb_json("consolidate", "--scope", "proj")["proposals"]
    assert all(r["kind"] != "term" for p in proposals for r in p["records"])


def test_a_term_is_a_read_only_copy(kb_env, repo: Path) -> None:
    kb("sync", "git", "--scope", "proj")
    hint = (
        "is a read-only copy: change it in its repository's glossary (CONTEXT.md), "
        "the next kb sync git brings it here"
    )
    for args in (
        ("edit", "proj_term_quotation", "--title", "Quote"),
        ("edit", "proj_term_quotation", "--body", "mine"),
        ("done", "proj_term_quotation"),
        ("snooze", "proj_term_quotation"),
        ("skip", "proj_term_quotation"),
    ):
        refused = kb(*args, "--scope", "proj", code=1)
        assert f"Quotation {hint}" in refused.output
    appended = kb("append", "proj_term_quotation", "more", "--scope", "proj", code=1)
    assert "is a read-only copy: append to it in its repository's glossary" in appended.output
    archived = kb("archive", "proj_term_quotation", "--reason", "x", "--scope", "proj", code=1)
    assert "is a read-only copy" in archived.output
    # tags and the summary stay kb's, and a tag added by hand survives the next sync
    kb("edit", "proj_term_quotation", "--tag", "demo", "--summary", "an offer", "--scope", "proj")
    kb("sync", "git", "--scope", "proj")
    quotation = terms(kb_env)["Quotation"]
    assert quotation["tags"] == ["crm", "shop_sale", "demo"]
    assert quotation["summary"] == "an offer"
    # a term comes from the glossary only
    refused = kb("add", "Lead", "--kind", "term", "--scope", "proj", code=2)
    assert "'term' is not one of" in refused.output


def test_the_file_is_the_truth(kb_env, repo: Path) -> None:
    """Edited, renamed, deleted and returning terms; links rebuilt from the text."""
    with_keys(kb_env)
    kb("sync", "git", "--scope", "proj")
    before = terms(kb_env)
    changed = (
        GLOSSARY.replace("(see SHOP-12)", "(see SHOP-ADR-1)")
        .replace("_Areas_: crm, nowhere", "_Areas_: demo")
        .replace("**Pick**:", "**Picking**:")
    )
    without = changed.replace(
        "**SO remainder** (agreed 2026-11-03, built in SHOP-14):\n"
        "What is left of a sales order once part of it shipped.\nDecided in SHOP-ADR-03.\n\n",
        "",
    )
    commit(repo, {"CONTEXT.md": without}, "rename, drop, relink")
    # nothing new until a fetch: origin/main as last fetched
    assert kb("sync", "git", "--scope", "proj").output.startswith("git: 3 terms, 0 new, 0 up")
    fetch(kb_env)
    dry = kb("sync", "git", "--scope", "proj", "--dry-run").output.splitlines()
    body = glossary.parse(without).terms[0].body
    adr_1, task = (
        kb_json("show", key, "--scope", "proj")["id"] for key in ("SHOP-ADR-1", "SHOP-12")
    )
    assert dry == [
        "dry run: nothing written",
        "git: 2 terms, 1 new, 1 updated, 2 archived, warnings: line 17 is no term heading: "
        + PACK_WARNING.split(": ", 1)[1],
        "new Picking",
        f"[{before['Quotation']['id']}] Quotation: body changed ({len(body)} chars); "
        f"tags +demo -crm; +RELATED -> [{adr_1}]; -RELATED -> [{task}]",
        f"[{before['SO remainder']['id']}] SO remainder: gone from origin/main",
        f"[{before['Pick']['id']}] Pick: gone from origin/main",
    ]
    assert terms(kb_env) == before
    kb("sync", "git", "--scope", "proj")
    after = terms(kb_env)
    assert sorted(after) == ["Pick", "Picking", "Quotation", "SO remainder"]
    assert after["Pick"]["archived_at"] is not None
    assert after["Pick"]["notes"][-1] == "gone from origin/main"
    assert after["SO remainder"]["archived_at"] is not None
    assert after["Picking"].get("archived_at") is None
    assert after["Quotation"]["tags"] == ["shop_sale", "demo"]
    assert links(kb_env) == {
        ("Quotation", "SHOP-ADR-1", "glossary-sync"),
        ("SO remainder", "SHOP-ADR-3", "glossary-sync"),  # an archived term keeps its edges
    }
    # a term that comes back is the same record, out of the archive
    commit(repo, {"CONTEXT.md": changed}, "SO remainder is back")
    fetch(kb_env)
    back = kb("sync", "git", "--scope", "proj", "--dry-run").output.splitlines()
    remainder = before["SO remainder"]["id"]
    assert back[1].startswith("git: 3 terms, 0 new, 1 updated, 0 archived")
    assert back[2] == f"[{remainder}] SO remainder: back from the archive"
    kb("sync", "git", "--scope", "proj")
    assert terms(kb_env)["SO remainder"].get("archived_at") is None
    assert terms(kb_env)["SO remainder"]["id"] == remainder


def test_a_name_twice_is_skipped_and_kept(kb_env, repo: Path) -> None:
    kb("sync", "git", "--scope", "proj")
    before = terms(kb_env)["Quotation"]
    commit(repo, {"CONTEXT.md": GLOSSARY + "\n**Quotation**:\nAgain.\n"}, "twice")
    fetch(kb_env)
    result = kb("sync", "git", "--scope", "proj").output
    assert result.startswith("git: 3 terms, 0 new, 0 updated, 0 archived, skipped: Quotation (tw")
    assert terms(kb_env)["Quotation"] == before


def test_no_glossary_file_archives_the_terms(kb_env, repo: Path) -> None:
    kb("sync", "git", "--scope", "proj")
    commit(repo, {"CONTEXT.md": None}, "no glossary")
    fetch(kb_env)
    result = kb_json("sync", "git", "--scope", "proj")
    assert result["terms"]["missing"] == "no CONTEXT.md at origin/main"
    assert (result["terms"]["count"], len(result["terms"]["archived"])) == (0, 3)
    assert "count" not in result  # no prefix: no decision records read
    text = kb("sync", "git", "--scope", "proj").output.strip()
    assert text == "git: 0 terms, 0 new, 0 updated, 0 archived, no CONTEXT.md at origin/main"


def test_decision_records_and_terms_in_one_sync(kb_env, repo: Path) -> None:
    """With a prefix the source reads docs/adr too, first, so a term links to a decision record
    the same sync brings; another glossary file is read where the config names it."""
    adr = "---\nstate: accepted\n---\n# 0001 Remainders stay open\n\nThey do.\n"
    glossary_text = (
        "## Selling\n**SO remainder**:\nSee PRJ-ADR-1, in shop_sale; the crm pipeline.\n"
    )
    commit(
        repo,
        {"docs/adr/0001-remainders.md": adr, "docs/glossary.md": glossary_text},
        "adr and glossary",
    )
    fetch(kb_env)
    kb_env.config_file.write_text(
        kb_env.config_file.read_text().replace(
            'scope = "proj"\n', 'scope = "proj"\nprefix = "PRJ"\nglossary = "docs/glossary.md"\n'
        )
    )
    lines = kb("sync", "git", "--scope", "proj").output.splitlines()
    assert lines == [
        "git: 1 decision records, 1 new, 0 updated, 0 archived",
        "git: 1 terms, 1 new, 0 updated, 0 archived",
    ]
    assert links(kb_env) == {("SO remainder", "PRJ-ADR-1", "glossary-sync")}
    # shop_sale is module-like and named; crm is a plain word, prose until an _Areas_ line names it
    assert terms(kb_env)["SO remainder"]["tags"] == ["shop_sale"]
    data = kb_json("sync", "git", "--scope", "proj", "--dry-run")
    assert (data["count"], data["terms"]["count"], data["dry_run"]) == (1, 1, True)
    # the decision records' own edges are another origin's, untouched by the glossary's
    assert data["terms"]["changes"] == []
