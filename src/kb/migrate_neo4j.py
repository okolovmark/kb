"""kb migrate neo4j: the one-time move of a developer's local Neo4j store into their database on
the team server (docs/migration.md).

The Neo4j store is only read, over bolt: its service keeps running, and its data directory and
the dumps kb backup made of it stay as they are. What was read is written first to a JSON export
in ``[backup].dir``, which a later run can read instead (``--from-export``), Neo4j gone or not.

The copy runs in one transaction. A record already in the database is left alone with its
events, when it is the store's record: the same id, kind and creation time; another record
under one of the store's ids (a session opened before the copy, say) stops the copy and is named.
The links and the meta rows come with the records copied now, so a second run inserts nothing,
and a link deleted since the first run stays deleted. Before the commit, the database must hold
every record of the store under its id with its kind and creation time, every link of the
records copied now, and every event of them; a difference rolls everything back and says where
it is.
"""

import datetime as dt
import json
import typing
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kb import db, records
from kb.db import Tx

EXPORT_VERSION = 1
DEFAULT_BOLT_PORT = 7687
# the ids a refusal names before it says "..."
SHOWN_IDS = 10
DELETE_HINT = 'kb query "DELETE FROM records WHERE id IN (...)"'
COLUMN_TYPES = typing.get_type_hints(records.Record)


class MigrationError(Exception):
    """A copy that cannot go ahead, or does not check out; nothing was written."""


# --- reading Neo4j ----------------------------------------------------------------------


def _native(value: Any) -> Any:
    """Neo4j temporal values to stdlib ones, recursively; everything else unchanged."""
    to_native = getattr(value, "to_native", None)
    if callable(to_native):
        return to_native()
    if isinstance(value, list):
        return [_native(v) for v in value]
    return value


def _plain(props: Any) -> dict[str, Any]:
    return {k: _native(v) for k, v in dict(props).items()}


def read_neo4j(bolt_port: int, auth: tuple[str, str] | None) -> dict[str, Any]:
    """Everything kb kept in the local Neo4j: records, events, vocabulary links, meta, counter."""
    from neo4j import GraphDatabase  # noqa: PLC0415 - only this one-time command needs it
    from neo4j.exceptions import DriverError, Neo4jError  # noqa: PLC0415

    uri = f"bolt://127.0.0.1:{bolt_port}"
    try:
        with GraphDatabase.driver(
            uri, auth=auth, connection_timeout=5, max_transaction_retry_time=2
        ) as driver:

            def rows(query: str, **params: Any) -> list[Any]:
                found, _, _ = driver.execute_query(query, params, database_="neo4j")
                return found

            recs = [_plain(r["r"]) for r in rows("MATCH (r:Record) RETURN r ORDER BY r.id")]
            events = [
                {"record_id": r["rid"], **_plain(r["e"])}
                for r in rows(
                    "MATCH (e:Event)-[:ON]->(r:Record) RETURN r.id AS rid, e "
                    "ORDER BY r.id, e.at, coalesce(e.seq, 0)"
                )
            ]
            links = [
                {
                    "a": r["a"],
                    "type": r["type"],
                    "b": r["b"],
                    "created_at": _native(r["created_at"]),
                    "origin": r["origin"],
                }
                for r in rows(
                    "MATCH (a:Record)-[l]->(b:Record) RETURN a.id AS a, type(l) AS type, "
                    "b.id AS b, l.created_at AS created_at, l.origin AS origin "
                    "ORDER BY a, type, b"
                )
            ]
            meta = [_plain(r["m"]) for r in rows("MATCH (m:Meta) RETURN m ORDER BY m.name")]
            counter = rows("MATCH (c:Counter {name: 'record'}) RETURN c.value AS v")
    except (Neo4jError, DriverError, OSError) as exc:
        raise MigrationError(f"Neo4j on {uri}: {exc}") from exc
    return {
        "version": EXPORT_VERSION,
        "records": recs,
        "events": events,
        "links": links,
        "meta": meta,
        "counter": counter[0]["v"] if counter else None,
    }


def read_auth(path: Path) -> tuple[str, str] | None:
    """``neo4j:<password>`` from the old auth file; None when it is absent (auth was off)."""
    if not path.exists():
        return None
    user, sep, password = path.read_text().strip().partition(":")
    if not sep or not password:
        raise MigrationError(f"{path}: expected one line 'neo4j:<password>'")
    return user, password


# --- the export -------------------------------------------------------------------------


def _encode(value: Any) -> Any:
    if isinstance(value, dt.datetime | dt.date):
        return value.isoformat()
    return value


def write_export(store: dict[str, Any], path: Path) -> None:
    """*store* as JSON, private: personal records are in it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(store, default=_encode, ensure_ascii=False, sort_keys=True)
    path.touch(mode=0o600, exist_ok=True)
    path.write_text(text)


def read_export(path: Path) -> dict[str, Any]:
    try:
        store = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise MigrationError(f"{path}: not a kb export ({exc})") from exc
    if not isinstance(store, dict) or store.get("version") != EXPORT_VERSION:
        raise MigrationError(f"{path}: not a kb export of version {EXPORT_VERSION}")
    return store


def export_target(backup_dir: Path, today: dt.date) -> Path:
    base = backup_dir / f"neo4j-export-{today.isoformat()}"
    target, n = base.with_suffix(".json"), 2
    while target.exists():
        target = backup_dir / f"{base.name}-{n}.json"
        n += 1
    return target


# --- writing ----------------------------------------------------------------------------


def _typed(name: str, value: Any) -> Any:
    """An exported value back to the type of its column (dates and datetimes come as text)."""
    if not isinstance(value, str):
        return value
    hint = COLUMN_TYPES.get(name)
    args = typing.get_args(hint) or (hint,)
    if dt.datetime in args:
        return dt.datetime.fromisoformat(value)
    if dt.date in args:
        return dt.date.fromisoformat(value)
    return value


def _when(value: Any) -> dt.datetime | None:
    return dt.datetime.fromisoformat(value) if isinstance(value, str) else value


@dataclass
class Report:
    """What a run found and did, and the counts it checked."""

    kinds: dict[str, int] = field(default_factory=dict)
    link_types: dict[str, int] = field(default_factory=dict)
    events: int = 0
    meta: int = 0
    inserted: int = 0
    kept: int = 0
    events_inserted: int = 0
    links_inserted: int = 0
    meta_inserted: int = 0
    counter: int | None = None
    skipped_links: dict[str, int] = field(default_factory=dict)
    dropped_properties: dict[str, int] = field(default_factory=dict)
    export: str | None = None

    def to_json(self) -> dict[str, Any]:
        return dict(self.__dict__)

    def lines(self) -> list[str]:
        out = [
            f"records:  {sum(self.kinds.values())} in Neo4j ("
            + ", ".join(f"{k} {n}" for k, n in sorted(self.kinds.items()))
            + f"); {self.inserted} copied, {self.kept} already here",
            f"links:    {sum(self.link_types.values())} ("
            + ", ".join(f"{k} {n}" for k, n in sorted(self.link_types.items()))
            + f"); {self.links_inserted} copied",
            f"events:   {self.events}; {self.events_inserted} copied with their records",
            f"meta:     {self.meta}; {self.meta_inserted} copied",
            f"counter:  {self.counter}",
            "check:    every record under its id, kind and time; the links and events of the "
            "records copied now: ok",
        ]
        if self.skipped_links:
            out.append(
                "skipped:  relationships outside kb's vocabulary: "
                + ", ".join(f"{k} {n}" for k, n in sorted(self.skipped_links.items()))
            )
        if self.dropped_properties:
            out.append(
                "dropped:  record properties this kb does not know: "
                + ", ".join(f"{k} ({n})" for k, n in sorted(self.dropped_properties.items()))
            )
        if self.export:
            out.append(f"export:   {self.export}")
        return out


def apply(tx: Tx, store: dict[str, Any]) -> Report:
    """Copy *store* into the database of *tx* (see the module docstring), then check it."""
    report = Report()
    recs = store["records"]
    report.kinds = dict(Counter(r["kind"] for r in recs))
    by_id = {r["id"]: r for r in recs}
    present = {
        row["id"]: (row["kind"], row["created_at"])
        for row in tx.all(
            "SELECT id, kind, created_at FROM records WHERE id = ANY(%(ids)s::int[])",
            {"ids": list(by_id)},
        )
    }
    others = sorted(i for i, found in present.items() if found != identity(by_id[i]))
    if others:
        shown = ", ".join(f"[{i}]" for i in others[:SHOWN_IDS])
        shown += " ..." if len(others) > SHOWN_IDS else ""
        raise MigrationError(
            f"{len(others)} records of this database are not the store's but carry its ids: "
            f"{shown}; nothing was copied. They were made here before the copy (a session the "
            f"hook opened, say): delete them ({DELETE_HINT}) and run again, before Claude Code "
            "writes here once more"
        )
    dropped: Counter[str] = Counter()
    new_ids: set[int] = set()
    for rec in recs:
        if rec["id"] in present:
            report.kept += 1
            continue
        props = {k: _typed(k, v) for k, v in rec.items() if k in records.RECORD_COLUMNS}
        dropped.update(k for k in rec if k not in records.RECORD_COLUMNS)
        _check_unique(tx, props)
        records.insert(tx, props)
        new_ids.add(rec["id"])
    report.inserted = len(new_ids)
    report.dropped_properties = dict(dropped)

    events = store["events"]
    report.events = len(events)
    for event in events:
        if event["record_id"] not in new_ids:
            continue
        # a second skip of one window (a merge in Neo4j could make one) is the same skip
        report.events_inserted += tx.exec(
            "INSERT INTO events (record_id, kind, at, note, payload, session, skip_window) "
            "VALUES (%(r)s, %(kind)s, %(at)s, %(note)s, %(payload)s, %(session)s, %(window)s) "
            "ON CONFLICT DO NOTHING",
            {
                "r": event["record_id"],
                "kind": event["kind"],
                "at": _when(event["at"]),
                "note": event.get("note"),
                "payload": event.get("payload"),
                "session": event.get("session"),
                "window": event.get("window") if event["kind"] == "skip" else None,
            },
        )

    vocabulary = [lk for lk in store["links"] if lk["type"] in records.REL_TYPES]
    skipped = Counter(lk["type"] for lk in store["links"] if lk["type"] not in records.REL_TYPES)
    report.skipped_links = dict(skipped)
    report.link_types = dict(Counter(lk["type"] for lk in vocabulary))
    # a record's links come with it: one between two records here already was copied before,
    # and if it is gone, it was taken away since
    wanted = [lk for lk in vocabulary if lk["a"] in new_ids or lk["b"] in new_ids]
    for lk in wanted:
        report.links_inserted += tx.exec(
            "INSERT INTO links (a, type, b, created_at, origin) "
            "VALUES (%(a)s, %(type)s, %(b)s, %(at)s, %(origin)s) ON CONFLICT DO NOTHING",
            {**lk, "at": _when(lk.get("created_at"))},
        )

    report.meta = len(store["meta"])
    for meta in store["meta"]:
        name = meta.get("name")
        if not name or db.get_meta(tx, name) is not None:
            continue
        db.set_meta(tx, name, **{k: _decode_meta(v) for k, v in meta.items() if k != "name"})
        report.meta_inserted += 1

    if store.get("counter") is not None:
        records.raise_counter(tx, int(store["counter"]))
    records.raise_counter(tx, max(by_id, default=0))
    report.counter = db.counter_value(tx)
    check(tx, store, new_ids, wanted)
    return report


def identity(rec: dict[str, Any]) -> tuple[str, dt.datetime | None]:
    """What tells a record of the store from another one under its id: kind and creation."""
    return rec["kind"], _typed("created_at", rec.get("created_at"))


def _decode_meta(value: Any) -> Any:
    if isinstance(value, str) and db.DATETIME_RE.fullmatch(value):
        return dt.datetime.fromisoformat(value)
    return value


def _check_unique(tx: Tx, props: dict[str, Any]) -> None:
    """A record of the store whose slug or session id another record here carries already."""
    for column in ("slug", "session_id"):
        value = props.get(column)
        if value is None:
            continue
        other = tx.value(
            f"SELECT id FROM records WHERE {column} = %(v)s",  # noqa: S608 - a fixed column name
            {"v": value},
        )
        if other is not None:
            raise MigrationError(
                f"[{props['id']}] has the {column} {value!r}, which [{other}] here carries "
                f"already; nothing was copied. Rename or remove [{other}] here, then run again"
            )


def check(tx: Tx, store: dict[str, Any], new_ids: set[int], links: list[dict[str, Any]]) -> None:
    """The database holds the store: every record under its id with its kind and creation
    time, every link of the records copied now, and every event of them; a MigrationError
    otherwise."""
    wanted = {r["id"]: identity(r) for r in store["records"]}
    kinds = {i: kind for i, (kind, _) in wanted.items()}
    found = {
        row["id"]: (row["kind"], row["created_at"])
        for row in tx.all(
            "SELECT id, kind, created_at FROM records WHERE id = ANY(%(ids)s::int[])",
            {"ids": list(wanted)},
        )
    }
    wrong = sorted(i for i, ident in wanted.items() if found.get(i) != ident)
    if wrong:
        kind = kinds[wrong[0]]
        raise MigrationError(
            f"check failed: {len(wrong)} records of the store are not here as they were, "
            f"[{wrong[0]}] ({kind}) first; nothing was copied"
        )
    triples = {(lk["a"], lk["type"], lk["b"]) for lk in links}
    here = {
        (row["a"], row["type"], row["b"])
        for row in tx.all(
            "SELECT a, type, b FROM links WHERE a = ANY(%(ids)s::int[]) OR b = ANY(%(ids)s::int[])",
            {"ids": list(kinds)},
        )
    }
    wanted_types = Counter(t for _, t, _ in triples)
    found_types = Counter(t for _, t, _ in triples & here)
    for rel in sorted(wanted_types):
        if found_types[rel] != wanted_types[rel]:
            raise MigrationError(
                f"check failed: {wanted_types[rel]} {rel} links in Neo4j, {found_types[rel]} "
                "here; nothing was copied"
            )
    expected: Counter[int] = Counter()
    windows: set[tuple[int, str]] = set()
    for event in store["events"]:
        if event["record_id"] not in new_ids:
            continue
        window = event.get("window") if event["kind"] == "skip" else None
        if window is not None:
            if (event["record_id"], window) in windows:
                continue
            windows.add((event["record_id"], window))
        expected[event["record_id"]] += 1
    counted = {
        row["record_id"]: row["n"]
        for row in tx.all(
            "SELECT record_id, count(*) AS n FROM events WHERE record_id = ANY(%(ids)s::int[]) "
            "GROUP BY record_id",
            {"ids": sorted(new_ids)},
        )
    }
    short = [i for i, n in expected.items() if counted.get(i, 0) != n]
    if short:
        raise MigrationError(
            f"check failed: the events of {len(short)} records differ, [{short[0]}] first; "
            "nothing was copied"
        )
