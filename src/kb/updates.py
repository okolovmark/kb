"""Update notes: what a project's developers do after a pull request lands, written as
``.kb/updates/<YYYY-MM-DD>-<slug>.md`` in the repository of a git source and read at the
default branch by ``kb sync git``.

Each note is one task in the developer's own kb, loud from the day it arrives. The sync closes
it once the checkout's ``HEAD`` holds the commit that added the note, unless the note says the
pull is not the whole update (``pull_only: false``): ``kb done`` closes that one. A note is a
task once: a task done or archived is never opened again, and a note gone from the branch
archives its open task (docs/adr/0016).
"""

import datetime as dt
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import psycopg

from kb import db, records
from kb.calendar import local_date
from kb.changes import Change
from kb.config import Config
from kb.db import Tx
from kb.sync_git import FrontMatterError, NoteFile, front_matter

# the mark on the tasks the sync made from notes
ORIGIN = "update-sync"
# loud from the first day: an age task whose every threshold is zero working days, on any day
ESCALATION = {"whisper": 0, "normal": 0, "loud": 0}
DAYS = "any"
# tooling, the built-in area of the developer's machine; config, the type tag of settings
TAGS = ("tooling", "config")
FRONT_FIELDS = ("title", "summary", "pull_only")
# what a note writes on its open task, unless the developer edited the field by hand
TEXT_FIELDS = ("title", "summary", "body")
BOOLEANS = {"true": True, "yes": True, "on": True, "false": False, "no": False, "off": False}
SHORT = 12


@dataclass(frozen=True)
class Note:
    """One update note as its file gives it."""

    stem: str  # the file name without .md: the task's identity in its scope
    title: str
    summary: str | None
    pull_only: bool
    body: str
    commit: str | None  # the commit that added the file to the default branch


@dataclass
class Result:
    """What one sync did to the update tasks of one scope; ``count`` is the notes at the
    branch."""

    count: int = 0
    created: list[int] = field(default_factory=list)
    updated: list[int] = field(default_factory=list)
    closed: list[int] = field(default_factory=list)
    archived: list[int] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)

    @property
    def said(self) -> bool:
        """Whether the sync's output names the notes: there are some, or something happened."""
        return bool(self.count or self.changes or self.skipped)

    def line(self, prefix: str) -> str:
        """``<prefix>: n update notes, n new, n updated, n closed, n archived[, skipped: …]``."""
        text = (
            f"{prefix}: {self.count} update notes, {len(self.created)} new, "
            f"{len(self.updated)} updated, {len(self.closed)} closed, "
            f"{len(self.archived)} archived"
        )
        if self.skipped:
            text += f", skipped: {'; '.join(self.skipped)}"
        return text

    def to_json(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "created": self.created,
            "updated": self.updated,
            "closed": self.closed,
            "archived": self.archived,
            "skipped": self.skipped,
            "changes": [c.to_json() for c in self.changes],
        }


def update_id(scope: str, stem: str) -> str:
    """``<scope>:update:<file stem>``, an update task's ``external_id``: the scope in front
    keeps it from reading as ``HANDLE:ID``, a record of another developer's kb."""
    return f"{scope}:update:{stem}"


def short(commit: str | None) -> str:
    return commit[:SHORT] if commit else "-"


def kind_of(pull_only: bool | None) -> str:
    return "steps after the pull" if pull_only is False else "pull only"


# --- the file ---------------------------------------------------------------------------


def _one_line(meta: dict[str, Any], name: str) -> str | None:
    """A front matter value that must be one line of text; None when absent or empty."""
    value = meta.get(name)
    if value is None or value == []:
        return None
    if not isinstance(value, str):
        raise FrontMatterError(f"{name}: one line of text, not a list")
    return " ".join(value.split()) or None


def parse(file: NoteFile) -> Note:
    """A note file as a Note; a FrontMatterError when it has no front matter, a key kb does not
    know, no title, or a ``pull_only`` that is not true or false."""
    if not file.text.splitlines() or file.text.splitlines()[0].strip() != "---":
        raise FrontMatterError("no front matter")
    meta, rest = front_matter(file.text)
    unknown = sorted(set(meta) - set(FRONT_FIELDS))
    if unknown:
        raise FrontMatterError(f"unknown front matter key {unknown[0]!r}")
    title = _one_line(meta, "title")
    if title is None:
        raise FrontMatterError("no title in the front matter")
    pull_only = True
    if "pull_only" in meta:
        value = meta["pull_only"]
        flag = BOOLEANS.get(value.lower()) if isinstance(value, str) else None
        if flag is None:
            raise FrontMatterError(f"pull_only: true or false, not {value!r}")
        pull_only = flag
    return Note(
        stem=file.stem,
        title=records.check_title(title[: records.TITLE_MAX]),
        summary=records.check_summary(_one_line(meta, "summary")),
        pull_only=pull_only,
        body=rest.strip("\n"),
        commit=file.commit,
    )


# --- the sync ---------------------------------------------------------------------------


def synced(tx: Tx, scope: str) -> list[records.Record]:
    """The update tasks the git sync made in one scope, closed and archived ones included."""
    rows = tx.all(
        "SELECT * FROM records WHERE kind = 'task' AND origin = %(origin)s AND scope = %(scope)s "
        "ORDER BY id",
        {"origin": ORIGIN, "scope": scope},
    )
    return [records.Record.from_row(row) for row in rows]


def is_open(rec: records.Record) -> bool:
    return rec.done_at is None and rec.archived_at is None


def hand_edited(tx: Tx, ids: list[int]) -> dict[int, set[str]]:
    """``{id: fields}``: the fields of each record an ``edited`` event names (kb edit,
    kb append), which stay the developer's."""
    out: dict[int, set[str]] = {}
    for row in tx.all(
        "SELECT record_id, payload FROM events WHERE kind = 'edited' "
        "AND record_id = ANY(%(ids)s::int[])",
        {"ids": ids},
    ):
        data = json.loads(row["payload"]) if row["payload"] else {}
        out.setdefault(row["record_id"], set()).update(data.get("fields") or [])
    return out


def upsert(
    tx: Tx,
    files: list[NoteFile],
    *,
    scope: str,
    where: str,
    today: dt.date,
    at: dt.datetime,
    session: str | None,
    holds: Callable[[str], bool],
) -> Result:
    """Create, refresh, archive and close the update tasks of one scope from its notes.

    A new note is a new task, loud from today. The note of an open task writes its title,
    summary, body and ``pull_only`` (a field edited by hand stays the developer's); a task done
    or archived is never touched again, whatever its note does. A note gone from the branch
    archives its open task (``gone from <where>``); a file that cannot be read is skipped and
    named, its task kept as it is. Then every open task with ``pull_only`` whose commit the
    checkout holds (*holds*) is closed as done, naming the commit.
    """
    result = Result(count=len(files))
    existing = synced(tx, scope)
    by_ident = {rec.external_id: rec for rec in existing}
    edited = hand_edited(tx, [rec.id for rec in existing if is_open(rec)])
    keep: set[str] = set()
    opened: list[records.Record] = []
    created: dict[int, Change] = {}
    for file in files:
        ident = update_id(scope, file.stem)
        try:
            note = parse(file)
        except (FrontMatterError, records.RecordError) as exc:
            keep.add(ident)
            result.skipped.append(f"{file.name} ({exc})")
            continue
        current = by_ident.pop(ident, None)
        if current is None:
            rec = _create(tx, note, ident, scope=scope, today=today, at=at, session=session)
            result.created.append(rec.id)
            change = Change(rec.id, ident, rec.title, "new", describe_new(note))
            created[rec.id] = change
            result.changes.append(change)
            opened.append(rec)
            continue
        if not is_open(current):
            continue  # a note is a task once
        changed = _changes(current, note, edited.get(current.id, set()))
        if changed:
            records.add_event(
                tx, current.id, "synced", at, payload={"changed": sorted(changed)}, session=session
            )
            rec = records.touch(tx, current.id, at, synced_at=at, **changed)
            result.updated.append(current.id)
            result.changes.append(
                Change(
                    current.id, ident, current.title, "updated", describe(current, changed, where)
                )
            )
            current = rec
        opened.append(current)
    for ident, rec in by_ident.items():  # gone from the branch, or skipped this time
        if not is_open(rec):
            continue
        if ident in keep:
            opened.append(rec)
            continue
        note_text = f"gone from {where}"
        records.add_event(tx, rec.id, "archived", at, note=note_text, session=session)
        records.touch(tx, rec.id, at, archived_at=at, synced_at=at)
        result.archived.append(rec.id)
        result.changes.append(Change(rec.id, ident, rec.title, "archived", [note_text]))
    for rec in opened:
        if rec.pull_only and rec.git_commit and holds(rec.git_commit):
            _close(tx, rec, at=at, session=session, result=result, created=created)
    return result


def _create(
    tx: Tx,
    note: Note,
    ident: str,
    *,
    scope: str,
    today: dt.date,
    at: dt.datetime,
    session: str | None,
) -> records.Record:
    return records.create(
        tx,
        kind="task",
        scope=scope,
        title=note.title,
        at=at,
        body=note.body,
        summary=note.summary,
        tags=list(TAGS),
        source="git",
        external_id=ident,
        schedule={
            "sched": "age",
            "anchor": today,
            "days": DAYS,
            "escalation": records.check_escalation(json.dumps(ESCALATION)),
        },
        session=session,
        synced_at=at,
        origin=ORIGIN,
        extra={"git_commit": note.commit, "pull_only": note.pull_only},
    )


def _changes(current: records.Record, note: Note, edited: set[str]) -> dict[str, Any]:
    """What *note* changes on its open task: the text fields the developer has not edited,
    ``pull_only``, and the commit when the task has none yet."""
    changed: dict[str, Any] = {}
    for name in TEXT_FIELDS:
        value = getattr(note, name)
        if name not in edited and getattr(current, name) != value:
            changed[name] = value
    if current.pull_only != note.pull_only:
        changed["pull_only"] = note.pull_only
    if current.git_commit is None and note.commit:
        changed["git_commit"] = note.commit
    return changed


def _close(
    tx: Tx,
    rec: records.Record,
    *,
    at: dt.datetime,
    session: str | None,
    result: Result,
    created: dict[int, Change],
) -> None:
    """Done: the checkout holds the commit that added the note."""
    note = f"pulled: HEAD holds {short(rec.git_commit)}"
    records.add_event(
        tx, rec.id, "done", at, note=note, payload={"commit": rec.git_commit}, session=session
    )
    records.touch(tx, rec.id, at, done_at=at)
    result.closed.append(rec.id)
    if rec.id in created:  # made and closed in one sync: one change says both
        created[rec.id].what.append(f"closed, {note}")
    else:
        result.changes.append(Change(rec.id, rec.external_id or "", rec.title, "closed", [note]))


def describe_new(note: Note) -> list[str]:
    """What a new task arrives with, beyond its title."""
    return [kind_of(note.pull_only), f"commit {short(note.commit)}"]


def describe(current: records.Record, changed: dict[str, Any], where: str) -> list[str]:
    """One phrase per changed field, in a fixed order."""
    what = []
    if "title" in changed:
        what.append(f"title follows {where}")
    if "summary" in changed:
        what.append(f"summary follows {where}")
    if "body" in changed:
        what.append(f"body changed ({len(changed['body'])} chars)")
    if "pull_only" in changed:
        what.append(f"{kind_of(current.pull_only)} -> {kind_of(changed['pull_only'])}")
    if "git_commit" in changed:
        what.append(f"commit {short(changed['git_commit'])}")
    return what


# --- kb updates -------------------------------------------------------------------------


def open_updates(tx: Tx, scopes: list[str] | None) -> list[records.Record]:
    """The open update tasks in the view (None = every scope), oldest first. The columns are
    named, so a kb whose schema predates update notes fails (psycopg UndefinedColumn) instead
    of answering that it has none."""
    rows = tx.all(
        records.viewed(
            "SELECT r.id, r.kind, r.scope, r.title, r.summary, r.external_id, r.created_at, "
            "r.pull_only, r.git_commit FROM records r WHERE r.kind = 'task' "
            "AND r.origin = %(origin)s AND r.done_at IS NULL AND r.archived_at IS NULL "
            "AND {view} ORDER BY r.created_at, r.id"
        ),
        {"scopes": scopes, "origin": ORIGIN},
    )
    return [records.Record.from_row(row) for row in rows]


def entry(rec: records.Record, cfg: Config) -> dict[str, Any]:
    """One open update as ``kb updates --json`` prints it."""
    return {
        "id": rec.id,
        "key": rec.external_id,
        "scope": rec.scope,
        "title": rec.title,
        "summary": rec.summary,
        "created": local_date(rec.created_at, cfg).isoformat() if rec.created_at else None,
        "pull_only": rec.pull_only is not False,
        "commit": rec.git_commit,
    }


def unreadable(exc: BaseException) -> str:
    """Why another developer's open updates cannot be read, in one line."""
    if isinstance(exc, psycopg.errors.UndefinedColumn):
        return "their kb predates update notes (an upgrade of kb and kb-setup bring them)"
    return db.first_line(exc)
