"""Glossary terms (kind ``term``): a project's domain glossary, a Markdown file of its repository
(``CONTEXT.md`` at the root by default), read per term into read-only records of its scope.

The file is the truth and changes in the same pull requests as the code, so ``kb sync git`` reads
it where it reads decision records, at ``origin/<default branch>`` as last fetched. A term is a
line ``**Name**:`` or ``**Name** (annotation):`` alone; its block runs to the next term or the
next Markdown heading, and the nearest ``##`` (or deeper) heading above it is its section
(docs/adr/0012-the-glossary-stays-in-git-and-kb-reads-it-per-term.md).
"""

import datetime as dt
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from neo4j import ManagedTransaction

from kb import adr, records, tags
from kb.changes import Change

# the mark on the term records and on the links they name; not the decision records' git-sync,
# so the reconciliation of one never touches the other's edges
ORIGIN = "glossary-sync"
# a term speaks for its RELATED edges to the records it names
LINK_OWNERS = {"RELATED": "a"}
TERM_HEADING = re.compile(r"^\*\*([^*\n]+)\*\*(?: \(([^)\n]*)\))?:[ \t]*$")
HEADING = re.compile(r"^(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
AREAS_LINE = re.compile(r"^\s*_Areas_:(.*)$", re.IGNORECASE)
# SHOP-ADR-3: a decision record's key; SHOP-12: a task's, once the decision keys are taken out
ADR_KEY = re.compile(r"\b[A-Z][A-Z0-9]*-ADR-\d+\b")
TASK_KEY = re.compile(r"\b[A-Z][A-Z0-9]*-\d+\b")
EXCERPT = 40


@dataclass(frozen=True)
class Term:
    """One term as the file gives it."""

    name: str  # the bold text, its whitespace collapsed: the term's identity in its scope
    line: int  # its heading's line number, from 1
    annotation: str | None  # the parenthesised text after the name
    section: str | None  # the nearest ## (or deeper) heading above it
    block: str  # the lines after the heading, to the next term or heading, blank edges trimmed

    @property
    def body(self) -> str:
        """The record's body: ``(<annotation>)``, the block, ``Section: <section>``."""
        parts = [f"({self.annotation})"] if self.annotation else []
        if self.block:
            parts.append(self.block)
        if self.section:
            parts.append(f"Section: {self.section}")
        return "\n".join(parts)

    @property
    def text(self) -> str:
        """Where area names and keys are looked for: the name, the annotation and the block."""
        return "\n".join(t for t in (self.name, self.annotation, self.block) if t)


@dataclass
class Glossary:
    """A glossary file read: its terms in file order, a name possibly twice, and what it could
    not read."""

    terms: list[Term] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Result(adr.Result):
    """What one sync did to the terms of one glossary; ``count`` is the names it holds."""

    warnings: list[str] = field(default_factory=list)
    missing: str | None = None  # "no CONTEXT.md at origin/main": the file is not at the branch

    def line(self, prefix: str) -> str:
        """``<prefix>: n terms, n new, n updated, n archived[, skipped: …][, warnings: …]``."""
        text = (
            f"{prefix}: {self.count} terms, {len(self.created)} new, "
            f"{len(self.updated)} updated, {len(self.archived)} archived"
        )
        if self.skipped:
            text += f", skipped: {'; '.join(self.skipped)}"
        if self.warnings:
            text += f", warnings: {'; '.join(self.warnings)}"
        if self.missing:
            text += f", {self.missing}"
        return text

    def to_json(self) -> dict[str, Any]:
        return {**super().to_json(), "warnings": self.warnings, "missing": self.missing}


# --- the file ---------------------------------------------------------------------------


def _excerpt(line: str) -> str:
    line = line.strip()
    return line if len(line) <= EXCERPT else line[:EXCERPT].rstrip() + "…"


def parse(text: str) -> Glossary:
    """The terms of a glossary file, and a warning for each line that starts with ``**`` but is
    no term heading (a definition on the heading's line, no colon): that term is not read, the
    line stays in the block it sits in. Lines before the first term are the file's intro;
    nothing inside a fenced code block is a heading."""
    out = Glossary()
    section: str | None = None
    head: tuple[str, int, str | None, str | None] | None = None
    lines: list[str] = []
    fence: str | None = None

    def close() -> None:
        if head is not None:
            block = "\n".join(lines).strip("\n")
            out.terms.append(Term(*head, block=block))
        lines.clear()

    for number, line in enumerate(text.splitlines(), 1):
        if fence is not None:
            if line.lstrip().startswith(fence):
                fence = None
            lines.append(line)
            continue
        opened = FENCE.match(line)
        if opened:
            fence = opened[1][0] * 3
            lines.append(line)
            continue
        heading = HEADING.match(line)
        if heading:
            close()
            head = None
            title = re.sub(r"[ \t]+#+$", "", heading[2] or "").strip()
            # a level-1 heading is the file's title, a deeper one a section
            section = (title or None) if len(heading[1]) > 1 else None
            continue
        found = TERM_HEADING.match(line)
        name = " ".join(found[1].split()) if found else ""
        if found and name:
            close()
            annotation = " ".join((found[2] or "").split()) or None
            head = (name, number, annotation, section)
            continue
        if line.startswith("**"):
            out.warnings.append(f"line {number} is no term heading: {_excerpt(line)}")
        lines.append(line)
    close()
    return out


def named_areas(block: str) -> list[str]:
    """The names on the ``_Areas_:`` lines of a block, comma or space separated, lowered, each
    once."""
    names: list[str] = []
    for line in block.splitlines():
        found = AREAS_LINE.match(line)
        if found:
            names += [n.strip("`'\"").lower() for n in re.split(r"[,\s]+", found[1])]
    return list(dict.fromkeys(n for n in names if n))


def mentioned(text: str, names: Iterable[str]) -> list[str]:
    """The *names* that appear in *text* as a whole word (``_`` and ``-`` belong to a word), in
    the order they first appear."""
    hits = []
    for name in names:
        found = re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text)
        if found:
            hits.append((found.start(), name))
    return [name for _, name in sorted(hits)]


def areas_of(term: Term, vocab: tags.Vocabulary) -> tuple[list[str], list[str]]:
    """The area tags of a term, and the names on its ``_Areas_`` line outside the vocabulary:
    every area named there, and every module-like area (a name with ``_``, as a module's
    technical name has) appearing as a whole word in the term. A plain word area (pipeline,
    deploy, home) is prose as often as it is the area, so only the ``_Areas_`` line gives it."""
    named = named_areas(term.block)
    known = [n for n in named if n in vocab.areas]
    unknown = [n for n in named if n not in vocab.areas]
    modules = [a for a in vocab.areas if "_" in a]
    return list(dict.fromkeys(known + mentioned(term.text, modules))), unknown


def keys(text: str) -> list[str]:
    """The decision record keys (``SHOP-ADR-3``, the number without leading zeros) and then the
    task keys (``SHOP-12``) *text* names, each once."""
    found = []
    for key in ADR_KEY.findall(text):
        parsed = records.ADR_KEY.match(key)
        if parsed:
            found.append(records.adr_key(parsed[1], int(parsed[2])))
    found += TASK_KEY.findall(ADR_KEY.sub(" ", text))
    return list(dict.fromkeys(found))


def term_id(scope: str, name: str) -> str:
    """``<scope>:term:<name>``, a term's ``external_id``: a task's or a decision record's key
    has no colon, and the scope keeps two projects' terms of one name apart."""
    return f"{scope}:term:{name}"


# --- the sync ---------------------------------------------------------------------------


def synced(tx: ManagedTransaction, scope: str) -> list[records.Record]:
    """The term records the git sync holds in one scope, archived ones included."""
    rows = tx.run(
        "MATCH (r:Record:Term {source: 'git', scope: $scope}) RETURN r ORDER BY r.id", scope=scope
    )
    return [records.Record.from_node(row["r"]) for row in rows]


def upsert(
    tx: ManagedTransaction,
    glossary: Glossary,
    *,
    scope: str,
    view: list[str],
    vocab: tags.Vocabulary,
    where: str,
    at: dt.datetime,
    session: str | None,
) -> Result:
    """Create, refresh and archive the term records of one scope from its glossary.

    The file is the truth: a matched record follows it in its body and the area tags the sync
    gave (``synced_tags``; a tag added by hand stays). A term gone from the file, renamed
    included, is archived (``gone from <where>``); one that comes back is unarchived. A name the
    file holds twice is skipped and named, its record kept as it is. Each term is RELATED to
    the records whose key it names, in the scopes of *view*; those edges are its own, drawn
    and removed on every sync. An unchanged record is not written at all.
    """
    groups: dict[str, list[Term]] = {}
    for term in glossary.terms:
        groups.setdefault(term.name, []).append(term)
    result = Result(count=len(groups), warnings=list(glossary.warnings))
    origin = adr.Origin(source="git", match="external_id", origin=ORIGIN, where=where)
    by_ident = {rec.external_id: rec for rec in synced(tx, scope)}
    keep: set[str] = set()
    rows: list[tuple[Term, list[str]]] = []
    for name, group in groups.items():
        if len(group) > 1:
            keep.add(term_id(scope, name))
            times = "twice" if len(group) == 2 else f"{len(group)} times"  # noqa: PLR2004
            result.skipped.append(f"{name} ({times})")
            continue
        areas, unknown = areas_of(group[0], vocab)
        result.warnings += [f"{name}: area {a} is not in the vocabulary" for a in unknown]
        rows.append((group[0], areas))
    by_name: dict[str, records.Record] = {}
    plans: dict[int, tuple[records.Record, dict[str, Any]]] = {}
    created: dict[int, Change] = {}
    for term, areas in rows:
        title = records.check_title(term.name[: records.TITLE_MAX])
        current = by_ident.pop(term_id(scope, term.name), None)
        if current is None:
            rec = records.create(
                tx,
                kind="term",
                scope=scope,
                title=title,
                at=at,
                body=term.body,
                slug=f"{scope} term {term.name}",
                tags=areas,
                source="git",
                external_id=term_id(scope, term.name),
                session=session,
                synced_at=at,
                origin=ORIGIN,
                extra={"synced_tags": areas},
            )
            result.created.append(rec.id)
            what = ["tags " + " ".join(f"+{t}" for t in areas)] if areas else []
            created[rec.id] = Change(rec.id, term.name, rec.title, "new", what)
            by_name[term.name] = rec
            continue
        by_name[term.name] = current
        plans[current.id] = (current, _changes(current, title, term.body, areas))
    notes: dict[int, list[str]] = {}
    for rid, note in _links(tx, rows, by_name, view=view, at=at):
        notes.setdefault(rid, []).append(note)
    for rid, change in created.items():
        change.what += sorted(notes.get(rid, []))
        result.changes.append(change)
    for current, changed in plans.values():
        links = sorted(notes.get(current.id, []))
        _apply(tx, current, changed, links, origin=origin, at=at, session=session, result=result)
    for ident, rec in by_ident.items():  # gone from the file
        if rec.archived_at is not None or ident in keep:
            continue
        note = f"gone from {where}"
        records.add_event(tx, rec.id, "archived", at, note=note, session=session)
        records.touch(tx, rec.id, at, archived_at=at, synced_at=at)
        result.archived.append(rec.id)
        result.changes.append(Change(rec.id, rec.title, rec.title, "archived", [note]))
    return result


def _changes(current: records.Record, title: str, body: str, areas: list[str]) -> dict[str, Any]:
    """What the file changes on *current*: title, body, the way back from the archive, tags."""
    changed: dict[str, Any] = {}
    if current.title != title:
        changed["title"] = title
    if current.body != body:
        changed["body"] = body
    if current.archived_at is not None:
        changed["archived_at"] = None
    changed.update(adr.tag_changes(current, areas))
    return changed


def _apply(
    tx: ManagedTransaction,
    current: records.Record,
    changed: dict[str, Any],
    links: list[str],
    *,
    origin: adr.Origin,
    at: dt.datetime,
    session: str | None,
    result: Result,
) -> None:
    """Write one record's changes: a ``synced`` event naming them, or the bookkeeping alone
    (``synced_tags``), or nothing."""
    shown = sorted(k for k in changed if k != "synced_tags")
    if not shown and not links:
        if changed:
            tx.run("MATCH (r:Record {id: $id}) SET r += $props", id=current.id, props=changed)
        return
    payload: dict[str, Any] = {"changed": shown + (["links"] if links else [])}
    if links:
        payload["links"] = links
    records.add_event(tx, current.id, "synced", at, payload=payload, session=session)
    records.touch(tx, current.id, at, synced_at=at, **changed)
    what = [*adr.describe(current, changed, origin), *links]
    result.updated.append(current.id)
    result.changes.append(Change(current.id, current.title, current.title, "updated", what))


def _links(
    tx: ManagedTransaction,
    rows: list[tuple[Term, list[str]]],
    by_name: dict[str, records.Record],
    *,
    view: list[str],
    at: dt.datetime,
) -> list[tuple[int, str]]:
    """RELATED from each term to every record in *view* whose key (``external_id``) it names;
    a key kb does not hold is skipped. A term speaks for all of its edges of this origin, so
    one to a record it no longer names is removed, wherever that record is."""
    named: dict[int, list[str]] = {by_name[term.name].id: keys(term.text) for term, _ in rows}
    wanted_keys = sorted({k for ks in named.values() for k in ks})
    holders: dict[str, list[int]] = {}
    for row in tx.run(
        "MATCH (r:Record) WHERE r.external_id IN $keys AND r.scope IN $view "
        "RETURN r.external_id AS key, r.id AS id ORDER BY r.id",
        keys=wanted_keys,
        view=view,
    ):
        holders.setdefault(row["key"], []).append(row["id"])
    wanted = {
        ("RELATED", rid, other)
        for rid, ks in named.items()
        for key in ks
        for other in holders.get(key, [])
        if other != rid
    }
    terms = set(named)
    linked = {
        row["b"]
        for row in tx.run(
            "MATCH (a:Record)-[:RELATED {origin: $origin}]->(b:Record) WHERE a.id IN $ids "
            "RETURN DISTINCT b.id AS b",
            origin=ORIGIN,
            ids=sorted(terms),
        )
    }
    return records.reconcile_edges(
        tx,
        origin=ORIGIN,
        owner_end=LINK_OWNERS,
        wanted=wanted,
        owned={("RELATED", rid) for rid in terms},
        in_result=terms | linked | {b for _, _, b in wanted},
        at=at,
    )
