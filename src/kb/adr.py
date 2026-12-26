"""Decision records (kind ``adr``): the keys kb issues in kb mode, and the upsert the Odoo and
the git sync share.

A project keeps its decision records in one of three places: an Odoo (``project.decision.record``),
the ``docs/adr`` of its repository, or kb itself. kb holds every one, so agents read them the same
way. A synced record is a read-only copy: the sync writes it, kb's own commands do not
(docs/adr/0011-kb-holds-every-decision-record.md).
"""

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from kb import db, records
from kb.changes import Change
from kb.db import Tx

# the end of a decision record link the change is reported on: the replaced record of a
# SUPERSEDES, the amending one of a RELATED
LINK_OWNERS = {"SUPERSEDES": "b", "RELATED": "a"}
# written on the record for the sync, never shown as a change of its own; ``archived_at`` set
# is shown by its own archived event, cleared it is a change (``back from the archive``)
BOOKKEEPING = frozenset({"synced_tags", "odoo_id", "odoo_write_date", "archived_at"})


def _shown(changed: dict[str, Any]) -> list[str]:
    """The changed fields a ``synced`` event names: all but the bookkeeping, and ``archived_at``
    when it is cleared, so a record that comes back to its source is no silent write."""
    return sorted(
        k for k in changed if k not in BOOKKEEPING or (k == "archived_at" and changed[k] is None)
    )


@dataclass
class Row:
    """One decision record as its source gives it, mapped to kb.

    ``body`` and ``task_keys`` None: not read this time (Odoo reads them again only when the
    record's ``write_date`` moved), so the stored ones stay.
    """

    key: str  # what the record is matched by
    title: str  # <key> <name>, cut to the record limit
    state: str
    accepted_on: dt.date | None = None
    areas: list[str] = field(default_factory=list)
    body: str | None = None
    task_keys: list[str] | None = None
    supersedes: list[str] = field(default_factory=list)  # keys of the records it replaces
    amends: list[str] = field(default_factory=list)  # keys of the records it amends
    extra: dict[str, Any] = field(default_factory=dict)  # bookkeeping: odoo_id, odoo_write_date
    was: str | None = None  # the key its record in kb still has, when the source changed it


@dataclass(frozen=True)
class Origin:
    """Where one sync's decision records come from."""

    source: str  # odoo | git, the records' source
    origin: str  # the mark on the records and the edges the sync owns
    where: str  # how a note names the truth: Odoo, origin/main


@dataclass
class Result:
    """Counts of one sync of decision records, and its changes record by record."""

    count: int = 0
    created: list[int] = field(default_factory=list)
    updated: list[int] = field(default_factory=list)
    archived: list[int] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)

    def line(self, prefix: str) -> str:
        """``<prefix>: n decision records, n new, n updated, n archived[, skipped: …]``."""
        text = (
            f"{prefix}: {self.count} decision records, {len(self.created)} new, "
            f"{len(self.updated)} updated, {len(self.archived)} archived"
        )
        if self.skipped:
            text += f", skipped: {'; '.join(self.skipped)}"
        return text

    def to_json(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "created": self.created,
            "updated": self.updated,
            "archived": self.archived,
            "skipped": self.skipped,
            "changes": [c.to_json() for c in self.changes],
        }


# --- kb mode ----------------------------------------------------------------------------


def meta_name(prefix: str) -> str:
    """The Meta that remembers the highest number a prefix issued."""
    return f"adr_number:{prefix}"


def issue_key(tx: Tx, prefix: str) -> str:
    """The next kb-mode key of *prefix*: one above the highest number a decision record with that
    prefix carries, or the prefix ever issued, so no number is issued twice. The Meta's write
    lock is taken before the records are read: two adds at once queue on it."""
    name = meta_name(prefix)
    db.lock_meta(tx, name)
    issued = int((records.get_meta(tx, name) or {}).get("value") or 0)
    rows = tx.all(
        "SELECT external_id AS key FROM records WHERE kind = 'adr' "
        "AND starts_with(external_id, %(start)s)",
        {"start": f"{prefix}-ADR-"},
    )
    highest = 0
    for row in rows:
        found = records.ADR_KEY.match(row["key"] or "")
        if found and found[1] == prefix:
            highest = max(highest, int(found[2]))
    number = max(highest, issued) + 1
    records.set_meta(tx, name, value=number)
    return records.adr_key(prefix, number)


def state_changes(
    rec: records.Record, state: str, at: dt.datetime, today: dt.date
) -> dict[str, Any]:
    """The properties a new *state* sets: ``archived_at`` follows it (superseded and retired
    are archived), and the first move to accepted dates ``accepted_on``."""
    changes: dict[str, Any] = {}
    if state != rec.state:
        changes["state"] = state
    archived = state in records.ADR_ARCHIVED_STATES
    if archived and rec.archived_at is None:
        changes["archived_at"] = at
    elif not archived and rec.archived_at is not None:
        changes["archived_at"] = None
    if state == "accepted" and rec.accepted_on is None:
        changes["accepted_on"] = today
    return changes


# --- the syncs --------------------------------------------------------------------------


def synced(tx: Tx, scope: str, source: str) -> list[records.Record]:
    """The decision records one source holds in one scope."""
    rows = tx.all(
        "SELECT * FROM records WHERE kind = 'adr' AND source = %(source)s AND scope = %(scope)s "
        "ORDER BY id",
        {"source": source, "scope": scope},
    )
    return [records.Record.from_row(row) for row in rows]


def upsert(
    tx: Tx,
    rows: list[Row],
    *,
    scope: str,
    origin: Origin,
    at: dt.datetime,
    session: str | None,
    keep: set[str] | frozenset[str] = frozenset(),
    existing: list[records.Record] | None = None,
) -> Result:
    """Create, refresh and archive the decision records of one source in one scope, matched by
    their key (or the one a row says it had); *keep* holds the keys the source still has
    although no row maps them (a row it skipped). *existing* is what :func:`synced` gave a caller
    that has read it in this transaction already.

    The source is the truth, so a matched record follows it in everything it says: title, body,
    state, the day accepted, the tasks and the area tags the sync gave (``synced_tags``; a tag
    added by hand stays). Superseded and retired records are archived, a record gone from the
    source as well; a state the source moves back unarchives it. Replacements and amendments
    become SUPERSEDES (replacement to replaced) and RELATED (amending to amended) edges marked
    with the sync's origin. An unchanged record is not written at all.
    """
    if existing is None:
        existing = synced(tx, scope, origin.source)
    gone = {rec.external_id or "": rec for rec in existing}
    result = Result(count=len(rows))
    by_key: dict[str, records.Record] = {}
    plans: dict[int, tuple[records.Record, Row, dict[str, Any]]] = {}
    created: dict[int, Change] = {}
    notes: dict[int, list[str]] = {}
    for row in rows:
        current = gone.pop(row.key, None) or gone.pop(row.was or "", None)
        if current is None:
            rec = _create(tx, row, scope=scope, origin=origin, at=at, session=session)
            result.created.append(rec.id)
            created[rec.id] = Change(rec.id, row.key, rec.title, "new", describe_new(row))
            by_key[row.key] = rec
            continue
        by_key[row.key] = current
        plans[current.id] = (current, row, _changes(current, row, at))
    for rid, note in _links(tx, rows, by_key, origin=origin, at=at):
        notes.setdefault(rid, []).append(note)
    for rid, change in created.items():
        change.what += sorted(notes.get(rid, []))
        result.changes.append(change)
    for current, row, changed in plans.values():
        _apply(
            tx,
            current,
            row,
            changed,
            sorted(notes.get(current.id, [])),
            origin=origin,
            at=at,
            session=session,
            result=result,
        )
    for key, rec in gone.items():
        if rec.archived_at is not None or key in keep:
            continue
        note = f"gone from {origin.where}"
        records.add_event(tx, rec.id, "archived", at, note=note, session=session)
        records.touch(tx, rec.id, at, archived_at=at, synced_at=at)
        result.archived.append(rec.id)
        result.changes.append(Change(rec.id, key, rec.title, "archived", [note]))
    return result


def _create(
    tx: Tx,
    row: Row,
    *,
    scope: str,
    origin: Origin,
    at: dt.datetime,
    session: str | None,
) -> records.Record:
    rec = records.create(
        tx,
        kind="adr",
        scope=scope,
        title=row.title,
        at=at,
        body=row.body or "",
        tags=row.areas,
        source=origin.source,
        external_id=row.key,
        session=session,
        synced_at=at,
        origin=origin.origin,
        extra={
            "state": row.state,
            "accepted_on": row.accepted_on,
            "task_keys": row.task_keys or [],
            "synced_tags": row.areas,
            **row.extra,
        },
    )
    if row.state in records.ADR_ARCHIVED_STATES:
        records.add_event(
            tx, rec.id, "archived", at, note=f"{row.state} in {origin.where}", session=session
        )
        rec = records.touch(tx, rec.id, at, archived_at=at)
    return rec


def _changes(current: records.Record, row: Row, at: dt.datetime) -> dict[str, Any]:
    """What *row* changes on *current*: the shown fields and the bookkeeping."""
    changed: dict[str, Any] = {}
    if current.external_id != row.key:
        changed["external_id"] = row.key
    if current.title != row.title:
        changed["title"] = row.title
    if row.body is not None and current.body != row.body:
        changed["body"] = row.body
    if current.state != row.state:
        changed["state"] = row.state
    archived = row.state in records.ADR_ARCHIVED_STATES
    if archived != (current.archived_at is not None):
        changed["archived_at"] = at if archived else None
    if current.accepted_on != row.accepted_on:
        changed["accepted_on"] = row.accepted_on
    if row.task_keys is not None and current.task_keys != row.task_keys:
        changed["task_keys"] = row.task_keys
    changed.update(tag_changes(current, row.areas))
    for name, value in row.extra.items():
        if getattr(current, name) != value:
            changed[name] = value
    return changed


def tag_changes(current: records.Record, areas: list[str]) -> dict[str, Any]:
    """``tags`` and ``synced_tags`` when a sync now gives *current* the area tags *areas*: the
    ones it gave before and no longer gives are taken away, a tag added by hand stays, and a
    tag the record carried before the sync named it is not the sync's to take away."""
    changed: dict[str, Any] = {}
    dropped = {t for t in current.synced_tags if t not in areas}
    tags = [t for t in current.tags if t not in dropped]
    tags += [t for t in areas if t not in tags]
    if tags != current.tags:
        changed["tags"] = tags
    owned = [t for t in current.synced_tags if t not in dropped]
    owned += [t for t in areas if t not in owned and t not in current.tags]
    if owned != current.synced_tags:
        changed["synced_tags"] = owned
    return changed


def _apply(
    tx: Tx,
    current: records.Record,
    row: Row,
    changed: dict[str, Any],
    links: list[str],
    *,
    origin: Origin,
    at: dt.datetime,
    session: str | None,
    result: Result,
) -> None:
    """Write one record's changes: a ``synced`` event naming them (and ``archived`` when the
    state archives it), or the bookkeeping alone, or nothing."""
    shown = _shown(changed)
    if not shown and not links:
        if changed:
            records.update(tx, current.id, changed)
        return
    payload: dict[str, Any] = {"changed": shown + (["links"] if links else [])}
    if links:
        payload["links"] = links
    records.add_event(tx, current.id, "synced", at, payload=payload, session=session)
    archiving = changed.get("archived_at") is not None
    if archiving:
        note = f"{row.state} in {origin.where}"
        records.add_event(tx, current.id, "archived", at, note=note, session=session)
    records.touch(tx, current.id, at, synced_at=at, **changed)
    what = [*describe(current, changed, origin), *links]
    if archiving:
        result.archived.append(current.id)
        result.changes.append(Change(current.id, row.key, current.title, "archived", what))
    else:
        result.updated.append(current.id)
        result.changes.append(Change(current.id, row.key, current.title, "updated", what))


def _links(
    tx: Tx,
    rows: list[Row],
    by_key: dict[str, records.Record],
    *,
    origin: Origin,
    at: dt.datetime,
) -> list[tuple[int, str]]:
    """SUPERSEDES from each replacement to what it replaces and RELATED from each amending
    record to what it amends, between the records of the result. The source lists every one of
    its records, so it speaks for every edge of its origin between two of them."""
    wanted: set[tuple[str, int, int]] = set()
    for row in rows:
        rec = by_key[row.key]
        for rel, keys in (("SUPERSEDES", row.supersedes), ("RELATED", row.amends)):
            for key in keys:
                other = by_key.get(key)
                if other is not None and other.id != rec.id:
                    wanted.add((rel, rec.id, other.id))
    in_result = {rec.id for rec in by_key.values()}
    return records.reconcile_edges(
        tx,
        origin=origin.origin,
        owner_end=LINK_OWNERS,
        wanted=wanted,
        owned={(rel, rid) for rid in in_result for rel in LINK_OWNERS},
        in_result=in_result,
        at=at,
    )


def _plain(value: Any) -> str:
    return "-" if value is None else str(value)


def describe_new(row: Row) -> list[str]:
    """What a new record arrives with, beyond its title."""
    what = [f"state {row.state}"]
    if row.areas:
        what.append("tags " + " ".join(f"+{t}" for t in row.areas))
    if row.task_keys:
        what.append(f"tasks {', '.join(row.task_keys)}")
    return what


def describe(current: records.Record, changed: dict[str, Any], origin: Origin) -> list[str]:
    """One phrase per changed field, in a fixed order."""
    what = []
    if "title" in changed:
        what.append(f"title follows {origin.where}")
    if "state" in changed:
        what.append(f"state {_plain(current.state)} -> {changed['state']}")
    elif "archived_at" in changed and changed["archived_at"] is None:
        what.append("back from the archive")
    if "accepted_on" in changed:
        what.append(f"accepted {_plain(current.accepted_on)} -> {_plain(changed['accepted_on'])}")
    if "body" in changed:
        what.append(f"body changed ({len(changed['body'])} chars)")
    if "task_keys" in changed:
        what.append(f"tasks {', '.join(changed['task_keys']) or '-'}")
    if "tags" in changed:
        added = [f"+{t}" for t in changed["tags"] if t not in current.tags]
        removed = [f"-{t}" for t in current.tags if t not in changed["tags"]]
        what.append("tags " + " ".join(added + removed))
    return what
