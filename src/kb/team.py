"""Direct tasks (docs/adr/0017): a task one developer writes in their own kb for one other
developer of the team, its addressee, whose kb keeps a copy of its own.

The sender's record is a task with the addressee's handle in ``peer`` and origin ``sent``; the
addressee's copy has the sender's handle in ``peer``, origin ``team-sync``, source ``team`` and
``<sender>:<id>`` as its external id. Both are private (the database writes the flag from the
peer): no other developer reads either, and each party reads the other's through the team's
policy, which shows a reader a private record whose peer they are. Nobody writes another
developer's database: ``kb sync team`` reads the others' and writes its own.

The copy is loud from its first day, as an update task is. The sender's record is on the
standup from its first day and loud after ten working days; it closes when the copy is done,
and stays open, loud, the reason appended to its body, when the copy is declined (archived by
its addressee). The sender's edits of the title, summary and body reach an open copy, except
the fields its addressee edited by hand; the sender's record closed (done or archived) withdraws
an open copy. A copy closed is never touched again: a retry is a new task. A sender's record the
addressee can no longer read leaves the copy as it is: an empty read (a restore in progress, a
policy an older kb wrote) must never close a colleague's task.
"""

import datetime as dt
import json
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any

import psycopg

from kb import db, records
from kb.changes import Change
from kb.db import Tx
from kb.updates import hand_edited

# the sender's record, and the addressee's copy
SENT = "sent"
RECEIVED = "team-sync"
SOURCE = "team"
# on the standup from the first day, loud after ten working days without an answer
SENT_ESCALATION = {"whisper": 0, "normal": 0, "loud": 10}
# loud from the first day, on any day: an incoming task and a declined one
LOUD = {"whisper": 0, "normal": 0, "loud": 0}
RECEIVED_DAYS = "any"
# what the sender's record writes on an open copy, unless its addressee edited the field
TEXT_FIELDS = ("title", "summary", "body")
# where a copy goes when its addressee has no scope of the sender's scope's name: the
# addressee's personal scope is their own, never a colleague's task
FALLBACK_SCOPE = "global"
PREDATES = "their kb predates direct tasks (an upgrade of kb and kb-setup bring them)"


class TeamError(ValueError):
    """A direct task that cannot be sent: the CLI prints it as one line."""


def key(sender: str, record_id: int) -> str:
    """``<sender>:<id>``, a copy's external id: the sender's record, as kb show reads it."""
    return f"{sender}:{record_id}"


def is_open(rec: records.Record | dict[str, Any]) -> bool:
    if isinstance(rec, dict):
        return rec.get("done_at") is None and rec.get("archived_at") is None
    return rec.done_at is None and rec.archived_at is None


def escalation(levels: dict[str, int]) -> str:
    return records.check_escalation(json.dumps(levels))


def peer_note(rec: records.Record) -> str | None:
    """``from ivan`` on a copy, ``to petra`` on a sender's record; None on any other record."""
    if rec.peer is None:
        return None
    return f"from {rec.peer}" if rec.origin == RECEIVED else f"to {rec.peer}"


# --- sending ----------------------------------------------------------------------------


def check_addressee(tx: Tx, me: str, handle: str) -> str:
    """*handle* as an addressee: another developer of the team whose role can log in."""
    db.check_handle(handle)
    if handle == me:
        raise TeamError("a direct task goes to another developer of the team, not to yourself")
    login = tx.value(
        "SELECT rolcanlogin FROM pg_roles WHERE rolname = %(r)s", {"r": db.role_name(handle)}
    )
    if login is None or db.database_name(handle) not in db.team_databases(tx):
        raise TeamError(f"{handle} is not on the team: kb status lists who is")
    if not login:
        raise TeamError(
            f"{handle} can no longer log in to the team server: they would never read it"
        )
    return handle


def sent_schedule(today: dt.date) -> dict[str, Any]:
    """A sender's record: an age task from today, on the standup at once, on any day and in
    any scope, loud after ten working days."""
    return {
        "sched": "age",
        "anchor": today,
        "days": RECEIVED_DAYS,
        "escalation": escalation(SENT_ESCALATION),
    }


# --- what the other kbs hold -------------------------------------------------------------


@dataclass
class Copy:
    """The addressee's copy of one of my records, as their kb holds it."""

    id: int
    done_at: dt.datetime | None
    archived_at: dt.datetime | None
    created_at: dt.datetime | None
    note: str | None  # the comment it was done with, or the reason it was archived for


@dataclass
class Peer:
    """What one other developer's kb holds for me: the tasks they sent me, and their copies of
    the tasks I sent them. ``error`` says why it could not be read; ``predates`` that their kb
    has no direct tasks yet (it was read: it holds none)."""

    handle: str
    error: str | None = None
    predates: bool = False
    sent: list[dict[str, Any]] = field(default_factory=list)
    copies: dict[int, Copy] = field(default_factory=dict)
    last_session: dt.datetime | None = None

    @property
    def readable(self) -> bool:
        return self.error is None and not self.predates


def read_peer(tx: Tx, handle: str, me: str, mine: Iterable[int]) -> Peer:
    """*handle*'s kb, read as *me* through the team's policy: the open and closed tasks they
    sent me, and their copy (the latest) of each of *mine* they hold. A kb without the peer
    column raises psycopg's UndefinedColumn: read_team takes it for one that predates direct
    tasks."""
    peer = Peer(handle)
    keys = [key(me, i) for i in mine]
    peer.sent = tx.all(
        "SELECT id, scope, title, summary, body, tags, done_at, archived_at FROM records "
        "WHERE kind = 'task' AND origin = %(o)s AND peer = %(me)s ORDER BY id",
        {"o": SENT, "me": me},
    )
    rows = tx.all(
        "SELECT id, external_id, done_at, archived_at, created_at FROM records "
        "WHERE origin = %(o)s AND peer = %(me)s AND external_id = ANY(%(k)s::text[]) "
        "ORDER BY id",
        {"o": RECEIVED, "me": me, "k": keys},
    )
    latest = {row["external_id"]: row for row in rows}  # a later copy wins
    notes = closing_notes(tx, [row["id"] for row in latest.values()])
    for ident, row in latest.items():
        peer.copies[int(ident.partition(":")[2])] = Copy(
            row["id"], row["done_at"], row["archived_at"], row["created_at"], notes.get(row["id"])
        )
    peer.last_session = tx.value("SELECT max(created_at) FROM records WHERE kind = 'session'")
    return peer


def closing_notes(tx: Tx, ids: list[int]) -> dict[int, str | None]:
    """``{id: note}``: what each closed record was last done, archived or superseded with (a
    merge archives with ``merged into [n]``)."""
    out: dict[int, str | None] = {}
    for row in tx.all(
        "SELECT record_id, note FROM events WHERE record_id = ANY(%(i)s::int[]) "
        "AND kind IN ('done', 'archived', 'superseded') ORDER BY at, id",
        {"i": ids},
    ):
        out[row["record_id"]] = row["note"]
    return out


Connect = Callable[[str], AbstractContextManager[psycopg.Connection[Any]]]


def read_team(
    connect: Connect, handles: Iterable[str], me: str, sent: dict[str, list[int]]
) -> dict[str, Peer]:
    """Every other developer's kb, read only; one that cannot be read says why."""
    peers: dict[str, Peer] = {}
    for handle in sorted(set(handles) - {me}):
        try:
            with connect(handle) as conn, db.transaction(conn, read_only=True) as tx:
                peers[handle] = read_peer(tx, handle, me, sent.get(handle, []))
        except psycopg.errors.UndefinedColumn:
            peers[handle] = Peer(handle, predates=True)
        except (psycopg.Error, db.DbError, OSError) as exc:
            peers[handle] = Peer(handle, error=db.first_line(exc))
    return peers


# --- my side ----------------------------------------------------------------------------


def received(tx: Tx) -> dict[str, records.Record]:
    """My copies, closed ones included, by external id; the latest wins."""
    rows = tx.all(
        "SELECT * FROM records WHERE origin = %(o)s AND source = %(s)s ORDER BY id",
        {"o": RECEIVED, "s": SOURCE},
    )
    return {row["external_id"]: records.Record.from_row(row) for row in rows}


def sent_records(tx: Tx, scopes: list[str] | None, *, every: bool = False) -> list[records.Record]:
    """My sent tasks in the view, the open ones (every: all), oldest first."""
    rows = tx.all(
        records.viewed(
            "SELECT r.* FROM records r WHERE r.kind = 'task' AND r.origin = %(o)s "
            "AND r.peer IS NOT NULL AND {view} "
            "AND (%(every)s OR (r.done_at IS NULL AND r.archived_at IS NULL)) "
            "ORDER BY r.created_at, r.id"
        ),
        {"o": SENT, "scopes": scopes, "every": every},
    )
    return [records.Record.from_row(row) for row in rows]


def inbox(tx: Tx, scopes: list[str] | None) -> list[records.Record]:
    """My open copies in the view, oldest first."""
    rows = tx.all(
        records.viewed(
            "SELECT r.* FROM records r WHERE r.kind = 'task' AND r.origin = %(o)s "
            "AND r.source = %(s)s AND r.done_at IS NULL AND r.archived_at IS NULL AND {view} "
            "ORDER BY r.created_at, r.id"
        ),
        {"o": RECEIVED, "s": SOURCE, "scopes": scopes},
    )
    return [records.Record.from_row(row) for row in rows]


def open_sent_by_peer(tx: Tx) -> dict[str, list[int]]:
    """``{addressee: [id]}``: my open sent tasks, every scope."""
    out: dict[str, list[int]] = {}
    for rec in sent_records(tx, None):
        out.setdefault(rec.peer or "", []).append(rec.id)
    return out


@dataclass
class Result:
    """What one ``kb sync team`` did: the copies it made, refreshed and withdrew, the sent tasks
    it closed and found declined, and the kbs it could not read."""

    read: int = 0
    open: int = 0
    created: list[int] = field(default_factory=list)
    updated: list[int] = field(default_factory=list)
    withdrawn: list[int] = field(default_factory=list)
    sent_open: int = 0
    done: list[int] = field(default_factory=list)
    declined: list[int] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)

    def line(self, prefix: str) -> str:
        text = (
            f"{prefix}: {self.open} from teammates open, {len(self.created)} new, "
            f"{len(self.updated)} updated, {len(self.withdrawn)} withdrawn; "
            f"sent: {self.sent_open} open, {len(self.done)} done, {len(self.declined)} declined"
        )
        if self.unreadable:
            text += f"; unreadable: {'; '.join(self.unreadable)}"
        return text

    def lines(self, prefix: str) -> list[str]:
        """The count line, then a line per change: a sync names each new, withdrawn, done and
        declined task once, to the session it ran in."""
        return [self.line(prefix), *(f"  {c.line()}" for c in self.changes)]

    def to_json(self) -> dict[str, Any]:
        return {
            "read": self.read,
            "open": self.open,
            "created": self.created,
            "updated": self.updated,
            "withdrawn": self.withdrawn,
            "sent_open": self.sent_open,
            "done": self.done,
            "declined": self.declined,
            "unreadable": self.unreadable,
            "changes": [c.to_json() for c in self.changes],
        }


def scope_for(scope: str, known: Iterable[str]) -> str:
    """The sender's scope when the addressee has one of that name, else global."""
    return scope if scope in set(known) and scope != db.PERSONAL else FALLBACK_SCOPE


def upsert(
    tx: Tx,
    peers: dict[str, Peer],
    *,
    known_scopes: Iterable[str],
    today: dt.date,
    at: dt.datetime,
    session: str | None,
) -> Result:
    """Write my side of every direct task from what the other kbs hold. One sync at a time per
    kb: two sessions syncing at once would each make the same copy."""
    tx.exec("SELECT pg_advisory_xact_lock(hashtext('kb_sync_team'))")
    result = Result(read=sum(1 for p in peers.values() if p.error is None))
    result.unreadable = [f"{p.handle}: {p.error}" for p in peers.values() if p.error is not None]
    _incoming(tx, peers, result, known=list(known_scopes), today=today, at=at, session=session)
    _outgoing(tx, peers, result, today=today, at=at, session=session)
    result.open = len(inbox(tx, None))
    result.sent_open = len(sent_records(tx, None))
    return result


def _incoming(
    tx: Tx,
    peers: dict[str, Peer],
    result: Result,
    *,
    known: list[str],
    today: dt.date,
    at: dt.datetime,
    session: str | None,
) -> None:
    """Copies made for new tasks, refreshed from open ones, withdrawn for closed ones."""
    copies = received(tx)
    edited = hand_edited(tx, [c.id for c in copies.values() if is_open(c)])
    for handle, peer in peers.items():
        if not peer.readable:
            continue  # nothing known: every copy of theirs stays as it is
        for row in peer.sent:
            ident = key(handle, row["id"])
            copy = copies.get(ident)
            if copy is None:
                if is_open(row):
                    rec = _create(
                        tx, row, handle, ident, known=known, today=today, at=at, session=session
                    )
                    result.created.append(rec.id)
                    result.changes.append(
                        Change(rec.id, ident, rec.title, "new", [f"from {handle}"])
                    )
                continue
            if not is_open(copy):
                continue  # a task once
            if not is_open(row):
                _withdraw(tx, copy, f"withdrawn by {handle}", result, at=at, session=session)
                continue
            mine = edited.get(copy.id, set())
            changed = {
                name: _text(row, name)
                for name in TEXT_FIELDS
                if name not in mine and getattr(copy, name) != _text(row, name)
            }
            if changed:
                records.add_event(
                    tx, copy.id, "synced", at, payload={"changed": sorted(changed)}, session=session
                )
                records.touch(tx, copy.id, at, synced_at=at, **changed)
                result.updated.append(copy.id)
                result.changes.append(
                    Change(copy.id, ident, copy.title, "updated", [f"{handle} edited it"])
                )


def _text(row: dict[str, Any], name: str) -> str | None:
    """A text field of the sender's record as a copy holds it: an empty body is ``""``."""
    value = row[name]
    return (value or "") if name == "body" else (value or None)


def _create(
    tx: Tx,
    row: dict[str, Any],
    handle: str,
    ident: str,
    *,
    known: list[str],
    today: dt.date,
    at: dt.datetime,
    session: str | None,
) -> records.Record:
    return records.create(
        tx,
        kind="task",
        scope=scope_for(row["scope"], known),
        title=row["title"],
        at=at,
        body=row["body"] or "",
        summary=row["summary"],
        tags=list(row["tags"] or []),
        source=SOURCE,
        external_id=ident,
        schedule={
            "sched": "age",
            "anchor": today,
            "days": RECEIVED_DAYS,
            "escalation": escalation(LOUD),
        },
        session=session,
        synced_at=at,
        origin=RECEIVED,
        note=f"from {handle}",
        extra={"peer": handle},
    )


def _withdraw(
    tx: Tx,
    copy: records.Record,
    note: str,
    result: Result,
    *,
    at: dt.datetime,
    session: str | None,
) -> None:
    records.add_event(
        tx, copy.id, "archived", at, note=note, payload={"withdrawn": True}, session=session
    )
    records.touch(tx, copy.id, at, archived_at=at, synced_at=at)
    result.withdrawn.append(copy.id)
    result.changes.append(Change(copy.id, copy.external_id or "", copy.title, "archived", [note]))


def _outgoing(
    tx: Tx,
    peers: dict[str, Peer],
    result: Result,
    *,
    today: dt.date,
    at: dt.datetime,
    session: str | None,
) -> None:
    """My open sent tasks closed when their copy is done, made loud when it is declined."""
    for rec in sent_records(tx, None):
        peer = peers.get(rec.peer or "")
        copy = peer.copies.get(rec.id) if peer is not None and peer.readable else None
        if copy is None or (copy.done_at is None and copy.archived_at is None):
            continue
        handle = rec.peer or ""
        if copy.done_at is not None:
            note = f"done by {handle}" + (f": {copy.note}" if copy.note else "")
            records.add_event(
                tx,
                rec.id,
                "done",
                at,
                note=note,
                payload={"by": handle, "copy": copy.id, "comment": copy.note},
                session=session,
            )
            records.touch(tx, rec.id, at, done_at=at, synced_at=at)
            result.done.append(rec.id)
            result.changes.append(Change(rec.id, key(handle, copy.id), rec.title, "closed", [note]))
            continue
        if _declined_before(tx, rec.id, copy.id):
            continue
        reason = copy.note or "no reason given"
        note = f"declined by {handle}: {reason}"
        records.add_event(
            tx,
            rec.id,
            "synced",
            at,
            note=note,
            payload={"declined": copy.id, "by": handle, "reason": copy.note},
            session=session,
        )
        records.touch(
            tx,
            rec.id,
            at,
            body=append_paragraph(rec.body, today, note),
            escalation=escalation(LOUD),
            synced_at=at,
        )
        result.declined.append(rec.id)
        result.changes.append(Change(rec.id, key(handle, copy.id), rec.title, "updated", [note]))


def _declined_before(tx: Tx, record_id: int, copy_id: int) -> bool:
    return any(
        e.kind == "synced" and e.data.get("declined") == copy_id
        for e in records.events_of(tx, record_id)
    )


def append_paragraph(body: str, day: dt.date, text: str) -> str:
    """body += ``\\n\\n**<day>:** TEXT``, as kb append writes it."""
    paragraph = f"**{day}:** {text}"
    return f"{body}\n\n{paragraph}" if body else paragraph


# --- kb sent ----------------------------------------------------------------------------


def state(
    rec: records.Record, peer: Peer | None, day: Callable[[dt.datetime], str], note: str | None
) -> str:
    """Where one sent task stands, in a phrase: from my record when it is closed (*note*, what
    it was closed with), else from the addressee's kb as *peer* read it (None: not on the team).
    *day* prints a timestamp as a date."""
    if rec.done_at is not None:
        return note or "done"
    if rec.archived_at is not None:
        return f"withdrawn: {note}" if note else "withdrawn"
    return _live_state(rec.peer or "", rec.id, peer, day)


def _live_state(
    handle: str, record_id: int, peer: Peer | None, day: Callable[[dt.datetime], str]
) -> str:
    if peer is None or not peer.readable:
        why = (
            f"{handle} is not on the team"
            if peer is None
            else PREDATES
            if peer.predates
            else f"{handle}'s kb cannot be read: {peer.error}"
        )
        return f"not delivered: {why}"
    copy = peer.copies.get(record_id)
    if copy is None:
        last = day(peer.last_session) if peer.last_session else "none yet"
        return f"not delivered yet: {handle} has not synced since (last kb session: {last})"
    if copy.done_at is not None:
        return f"done by {handle}: kb sync team closes it here"
    if copy.archived_at is not None:
        return f"declined by {handle}: {copy.note or 'no reason given'}"
    since = day(copy.created_at) if copy.created_at else "-"
    return f"with {handle} since {since} as [{handle}:{copy.id}]"
