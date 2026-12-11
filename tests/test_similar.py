"""Search: BM25 per field over the words, the summary included; the duplicate check of add."""

import json
import math
from typing import Any

import pytest
from click.testing import CliRunner, Result

from conftest import with_area
from kb import db, similar
from kb.cli import EXIT_SIMILAR, main


def kb(*args: str, code: int = 0) -> Result:
    result = CliRunner().invoke(main, with_area(list(args)))
    assert result.exit_code == code, result.output
    return result


def kb_json(*args: str, code: int = 0) -> Any:
    return json.loads(kb("--json", *args, code=code).stdout)


def add(title: str, *args: str) -> int:
    return kb_json("add", title, "--scope", "proj", *args)["id"]


def count_records(kb_env) -> int:
    return kb_env.value("SELECT count(*) FROM records")


# --- search -----------------------------------------------------------------------------


def bm25_reference(docs: dict[int, dict[str, str]], query: str) -> list[tuple[int, float]]:
    """BM25 per field, summed, in plain Python: the model the SQL is checked against
    (docs/adr/0013), the statistics over every record given."""
    fields = ("title", "summary", "body", "brief")
    toks = {i: {f: db.tokens(d.get(f)) for f in fields} for i, d in docs.items()}
    score: dict[int, float] = {}
    for f in fields:
        with_field = {i: t[f] for i, t in toks.items() if t[f]}
        if not with_field:
            continue
        n = len(with_field)
        avgdl = sum(len(t) for t in with_field.values()) / n
        for term in db.tokens(query):
            holders = {i: t.count(term) for i, t in with_field.items() if term in t}
            idf = math.log(1 + (n - len(holders) + 0.5) / (len(holders) + 0.5))
            for i, tf in holders.items():
                norm = 1.2 * (1 - 0.75 + 0.75 * len(with_field[i]) / avgdl)
                score[i] = score.get(i, 0.0) + idf * tf / (tf + norm)
    return sorted(score.items(), key=lambda x: (-x[1], x[0]))


@pytest.mark.usefixtures("kb_env")
def test_search_ranks_as_bm25_per_field_summed() -> None:
    docs = {
        add("Stock picking states", "--kind", "note", "--body", "picking moves to done"): {
            "title": "Stock picking states",
            "body": "picking moves to done",
        },
        add("Picking", "--kind", "howto", "--summary", "validate a picking"): {
            "title": "Picking",
            "summary": "validate a picking",
        },
        add("Invoice states", "--kind", "note", "--body", "an invoice moves to posted"): {
            "title": "Invoice states",
            "body": "an invoice moves to posted",
        },
        add("Unrelated", "--kind", "note", "--body", "nothing about it at all"): {
            "title": "Unrelated",
            "body": "nothing about it at all",
        },
    }
    for query in ("picking states", "picking picking", "moves done invoice", "states"):
        hits = kb_json("search", query)["hits"]
        expected = bm25_reference(docs, query)
        assert [h["id"] for h in hits] == [i for i, _ in expected], query
        assert [h["score"] for h in hits] == pytest.approx([s for _, s in expected]), query


@pytest.mark.usefixtures("kb_env")
def test_search_matches_words_and_has_no_syntax() -> None:
    first = add("Alpha widget")
    second = add("Beta gadget", "--kind", "note", "--body", "stock.picking and a-b split")
    assert {h["id"] for h in kb_json("search", "alpha beta")["hits"]} == {first, second}
    # a dot between two word characters joins them; a hyphen splits, as Lucene tokenizes
    assert [h["id"] for h in kb_json("search", "stock.picking")["hits"]] == [second]
    assert kb_json("search", "picking")["hits"] == []
    assert [h["id"] for h in kb_json("search", "split b")["hits"]] == [second]
    # what Lucene parsed as syntax is words now: no error, no retry
    result = kb("search", "/srv disk")
    assert result.stderr == ""
    assert kb_json("search", 'unbalanced "quote') == {"hits": []}
    assert kb_json("search", "!!! ...") == {"hits": []}


# --- similarity -------------------------------------------------------------------------


def test_cosine_weighs_rare_words_and_ignores_common_ones() -> None:
    corpus = similar.Corpus(
        [
            "the cron has no savepoint",
            "the widget is broken",
            "the report is slow",
            "the export fails",
        ]
    )
    same = similar.words("cron savepoint")
    assert corpus.cosine(same, same) == pytest.approx(1.0)
    assert corpus.cosine(same, similar.words("the widget")) == 0.0
    assert corpus.cosine(similar.words("the cron"), similar.words("the report")) < 0.1
    assert corpus.cosine(set(), same) == 0.0
    assert similar.words("KIO-1001 re-net Cron_job") == {"kio", "1001", "re", "net", "cron", "job"}


# --- the duplicate check of add ---------------------------------------------------------


def test_add_refuses_a_similar_open_task(kb_env) -> None:
    old = add("The re-net cron has no savepoint per master")
    add("Write the release notes")
    before = count_records(kb_env)
    refused = kb("add", "Re-net cron: no savepoint per master", "--scope", "proj", code=5)
    assert refused.stdout == ""
    assert refused.stderr.splitlines() == [
        f"similar: [{old}] task The re-net cron has no savepoint per master",
        f"hint: kb append {old} TEXT, or re-run with --distinct",
    ]
    assert count_records(kb_env) == before  # nothing written, not even an event
    data = kb_json("add", "Re-net cron: no savepoint per master", "--scope", "proj", code=5)
    assert [(s["id"], s["kind"], s["scope"]) for s in data["similar"]] == [(old, "task", "proj")]
    assert 0.4 <= data["similar"][0]["similarity"] <= 1
    assert EXIT_SIMILAR == 5


@pytest.mark.usefixtures("kb_env")
def test_distinct_creates_it_and_the_created_event_names_the_similar() -> None:
    old = add("Ship the widget to the warehouse")
    new = add("Ship the widget to the warehouse", "--distinct")
    created = kb_json("log", str(new))["events"][-1]
    assert created["kind"] == "created"
    assert created["payload"] == {"distinct": True, "similar": [old]}
    lone = add("Something nobody wrote before", "--distinct")
    assert kb_json("log", str(lone))["events"][-1]["payload"] == {"distinct": True, "similar": []}
    plain = add("Unrelated chore")
    assert kb_json("log", str(plain))["events"][-1]["payload"] is None


@pytest.mark.usefixtures("kb_env")
def test_only_open_records_of_the_same_family_count() -> None:
    done = add("Rotate the backup keys")
    kb("done", str(done))
    archived = add("Clean the build cache", "--kind", "note")
    kb("archive", str(archived), "--reason", "gone")
    add("Rotate the backup keys")  # the done task no longer counts
    add("Clean the build cache", "--kind", "note")  # nor the archived note
    # a note on the same subject as a task is its context, not its duplicate
    add("Renew the TLS certificate")
    add("Renew the TLS certificate", "--kind", "howto")
    kb("add", "Renew the TLS certificate", "--kind", "reference", "--scope", "proj", code=5)


@pytest.mark.usefixtures("kb_env")
def test_the_check_looks_at_the_callers_view() -> None:
    kb("add", "Book the dentist appointment", "--scope", "personal")
    add("Book the dentist appointment")  # personal is outside the proj view
    kb("add", "Tidy the shared glossary", "--scope", "global")
    refused = kb("add", "Tidy the shared glossary", "--scope", "proj", code=5)
    assert "similar: [" in refused.stderr


@pytest.mark.usefixtures("kb_env")
def test_at_most_three_similar_records_are_listed() -> None:
    ids = [add("Fix the invoice report totals", "--distinct") for _ in range(5)]
    refused = kb("add", "Fix the invoice report totals", "--scope", "proj", code=5)
    lines = refused.stderr.splitlines()
    assert [line for line in lines if line.startswith("similar:")] == [
        f"similar: [{i}] task Fix the invoice report totals" for i in ids[:3]
    ]
    assert lines[-1] == f"hint: kb append {ids[0]} TEXT, or re-run with --distinct"
