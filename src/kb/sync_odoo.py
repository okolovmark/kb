"""kb sync odoo: pull my open project.task rows over JSON-RPC (stdlib urllib) into Task records,
with what the task's agent layer offers where the Odoo has it: modules and type as tags, the
parent and the blockers as links, the brief, the estimate and the open question rows.

Each source (``[sources.odoo.<name>]``) owns the odoo tasks of its scope and no others: what one
sync reads, matches, closes and reports stays inside its scope, and its outcome has a status
record of its own."""

import datetime as dt
import json
import re
import stat
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kb import adr, records, similar, tags
from kb.calendar import local_date
from kb.changes import Change
from kb.config import LEGACY_SOURCE, Config, OdooSource
from kb.db import Tx

# the one status record of the configs before named sources: the status of the source
# `default` (what a flat [sources.odoo] loads as) until that source's first run renames it
LEGACY_META_NAME = "odoo_sync"
UNTRACKED_SHOWN = 8
# what every Odoo has
TASK_FIELDS = ["id", "name", "stage_id", "date_assign", "date_deadline", "create_date"]
# read where the Odoo has them (fields_get first): a search_read naming a field the model lacks
# fails as a whole. key: OCA project_key; the rest: the agent layer of an AI-driven project
OPTIONAL_FIELDS = [
    "key",
    "module_names",
    "task_type",
    "parent_id",
    "depend_on_ids",
    "planned_hours",
    "allocated_hours",
    "brief",
    "question_ids",
    "decision_record_ids",
]
# the estimate: allocated_hours from Odoo 17, planned_hours before
ESTIMATE_FIELDS = ("allocated_hours", "planned_hours")
# the task side of project.decision.record: an Odoo whose tasks have it has decision records
DECISIONS_MARKER = "decision_record_ids"
# asked for presence only: the open rows are counted in a read of their own, the decision
# records are read from their own model
PRESENCE_ONLY = frozenset({"question_ids", DECISIONS_MARKER})
QUESTION_MODEL = "project.task.question"
DECISION_MODEL = "project.decision.record"
PROJECT_MODEL = "project.project"
# every decision record of the project, each sync: small fields only
DECISION_FIELDS = [
    "key",
    "name",
    "state",
    "date_accepted",
    "task_ids",
    "module_names",
    "superseded_by_id",
    "amends_ids",
    "write_date",
]
# read again only for a record whose write_date moved since kb stored it
DECISION_BODY = ["body_markdown"]
# task types with a kb type tag of the same meaning; the others have none
TYPE_TAGS = {"bug": "bug", "feature": "feature"}
RECORD_REF = re.compile(r"\[(\d+)\]")
# read of a task no row of the answer names: what tells whether the answer is another Odoo's and
# what closing the task takes
UNNAMED_COLUMNS = (
    "id, kind, scope, title, body, external_id, created_at, synced_at, done_at, archived_at, origin"
)
# the first line of a body the sync wrote
TASK_LINK = re.compile(r"https?://\S+/web#id=(\d+)&model=project\.task&view_type=form")
# written with a row, never named as a change: the tags the sync gave, the task's Odoo id
BOOKKEEPING = frozenset({"odoo_tags", "odoo_id"})


class SyncError(Exception):
    """Anything that stops a sync: config, auth file, network, RPC fault, bad payload."""


class RefusedError(SyncError):
    """The answer looks like another Odoo's or project's than the records of the scope."""


@dataclass(frozen=True)
class Duplicate:
    """A task the sync just created for a new ticket, and the open thread it resembles."""

    new: records.Record
    old: records.Record
    key: str
    similarity: float

    def line(self) -> str:
        return (
            f"possible duplicate: [{self.new.id}] {self.new.title} ~ [{self.old.id}] "
            f"{self.old.title}: kb promote {self.old.id} {self.key}, "
            f"then kb merge {self.new.id} {self.old.id}"
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "new": self.new.id,
            "old": self.old.id,
            "key": self.key,
            "similarity": round(self.similarity, 3),
        }


@dataclass
class Fetched:
    """What one sync read from Odoo: the open task rows, the decision record rows of the
    project (None where the Odoo has no ``project.decision.record``), and what names the
    project (:func:`project_names`)."""

    tasks: list[dict[str, Any]]
    decisions: list[dict[str, Any]] | None = None
    project: tuple[str, ...] = ()


@dataclass(frozen=True)
class Held:
    """What kb has of a source's scope, read once for a whole sync (:func:`read_held`)."""

    tasks: list[records.Record]  # every one; whole only where a row of the answer names it
    history: dict[int, list[records.Event]]  # of the tasks a row names, newest first
    promoted: set[int]  # the tasks tied to an Odoo task by hand
    decisions: list[records.Record]
    came_from: dict[str, Any]  # what the last sync kept of its source (:func:`_came_from`)


@dataclass(frozen=True)
class Comparison:
    """An answer held against what kb has of its source: the *doubts* a sync refuses it for, and
    what the source's status keeps (*came_from*) for the next run to compare with."""

    doubts: list[str]
    came_from: dict[str, Any]


@dataclass
class SyncResult:
    """Counts of one successful sync, and what it changed record by record; ``decisions`` is
    the decision records' part, None where the Odoo has none."""

    count: int = 0
    created: list[int] = field(default_factory=list)
    updated: list[int] = field(default_factory=list)
    closed: list[int] = field(default_factory=list)
    untracked: list[int] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    duplicates: list[Duplicate] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    decisions: adr.Result | None = None
    doubts: list[str] = field(default_factory=list)  # why a real sync refuses this answer

    def to_json(self) -> dict[str, Any]:
        data = {
            "count": self.count,
            "created": self.created,
            "updated": self.updated,
            "closed": self.closed,
            "untracked": self.untracked,
            "skipped": self.skipped,
            "possible_duplicates": [d.to_json() for d in self.duplicates],
            "changes": [c.to_json() for c in self.changes],
        }
        if self.decisions is not None:
            data["decisions"] = self.decisions.to_json()
        return data

    def summary(self, *, previous_untracked: int | None, label: str = "") -> list[str]:
        """One line of counts, a second one for the decision records where the Odoo has them;
        the untracked list (capped) only when its size changed. *label* names the source
        (`` (<name>)``) when more than one is enabled."""
        lines = [
            f"odoo{label}: {self.count} open tasks, {len(self.created)} new, "
            f"{len(self.updated)} updated, {len(self.closed)} closed"
        ]
        if self.skipped:
            lines[0] += f", skipped rows: {'; '.join(self.skipped)}"
        if self.decisions is not None:
            lines.append(self.decisions.line(f"odoo{label}"))
        if self.untracked and len(self.untracked) != previous_untracked:
            shown = ", ".join(str(i) for i in self.untracked[:UNTRACKED_SHOWN])
            more = len(self.untracked) - UNTRACKED_SHOWN
            if more > 0:
                shown += f", … and {more} more (kb show <id>)"
            lines.append(
                f"{len(self.untracked)} untracked odoo records (not in the result set): {shown}"
            )
        # once: a hint belongs to the run that created the record, the next run is silent
        lines += [d.line() for d in self.duplicates]
        return lines

    def dry_run(
        self, *, previous_untracked: int | None, label: str = ""
    ) -> tuple[list[str], dict[str, Any]]:
        """Text lines and JSON of a dry run. The records it would create were rolled back with
        their ids, which the next write hands out again: a new record is named by its key,
        never by its id, and a duplicate hint says to promote the thread before a real sync."""
        decided = self.decisions.changes if self.decisions is not None else []
        new = {c.id: c.key for c in [*self.changes, *decided] if c.kind == "new"}

        def named(text: str) -> str:
            return RECORD_REF.sub(
                lambda m: f"[new {new[int(m[1])]}]" if int(m[1]) in new else m[0], text
            )

        def renamed(found: list[Change]) -> list[Change]:
            return [
                Change(
                    None if c.id in new else c.id, c.key, c.title, c.kind, list(map(named, c.what))
                )
                for c in found
            ]

        changes, decision_changes = renamed(self.changes), renamed(decided)
        hints = [
            f"possible duplicate: new {d.new.title} ~ [{d.old.id}] {d.old.title}: "
            f"kb promote {d.old.id} {d.key} before a real sync creates it"
            for d in self.duplicates
        ]
        counts = self.summary(previous_untracked=previous_untracked, label=label)
        counts = counts[: -len(hints) or None]
        heads = 2 if self.decisions is not None else 1
        order = {"new": 0, "updated": 1, "closed": 2, "archived": 3}
        lines = [
            "dry run: nothing written",
            *(f"a sync refuses this answer: {doubt}" for doubt in self.doubts),
            *counts[:heads],
            *(c.line() for c in sorted(changes, key=lambda c: order[c.kind])),
            *(c.line() for c in sorted(decision_changes, key=lambda c: order[c.kind])),
            *counts[heads:],
            *hints,
        ]
        data = {
            **self.to_json(),
            "dry_run": True,
            "doubts": self.doubts,
            "created": [c.key for c in changes if c.kind == "new"],
            "changes": [c.to_json() for c in changes],
            "possible_duplicates": [
                {"new": d.key, "old": d.old.id, "similarity": round(d.similarity, 3)}
                for d in self.duplicates
            ],
        }
        if self.decisions is not None:
            data["decisions"] = {
                **self.decisions.to_json(),
                "created": [c.key for c in decision_changes if c.kind == "new"],
                "changes": [c.to_json() for c in decision_changes],
            }
        return lines, data


def read_password(path: Path) -> str:
    """The one-line password file, mode 0600 or 0400; missing, open or empty is a SyncError."""
    if not path.is_file():
        raise SyncError(f"password file {path} not found")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode not in (0o600, 0o400):
        raise SyncError(f"password file {path} must be mode 0600 or 0400, is {mode:04o}")
    password = path.read_text().strip().splitlines()
    if not password or not password[0]:
        raise SyncError(f"password file {path} is empty")
    return password[0]


def rpc(url: str, service: str, method: str, args: list[Any], timeout: int) -> Any:
    """One ``call`` on ``<url>/jsonrpc``; an RPC fault or transport error is a SyncError."""
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "call",
            "params": {"service": service, "method": method, "args": args},
            "id": 1,
        }
    ).encode()
    if not url.startswith(("http://", "https://")):
        raise SyncError(f"sources.odoo.url must start with http:// or https://, got {url!r}")
    request = urllib.request.Request(  # noqa: S310
        url.rstrip("/") + "/jsonrpc", data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            payload = json.loads(response.read().decode())
    except urllib.error.URLError as exc:
        raise SyncError(f"{url}: {exc.reason}") from exc
    except (TimeoutError, OSError, ValueError) as exc:
        raise SyncError(f"{url}: {exc}") from exc
    if "error" in payload:
        error = payload["error"]
        data = error.get("data") or {}
        raise SyncError(data.get("message") or error.get("message") or "rpc error")
    return payload.get("result")


def present_fields(cfg: OdooSource, uid: int, password: str) -> list[str]:
    """The OPTIONAL_FIELDS this Odoo's ``project.task`` has (``fields_get``): a keyless task is
    filed under its id, a task without the agent layer syncs as before."""
    found = rpc(
        cfg.url,
        "object",
        "execute_kw",
        [
            cfg.database,
            uid,
            password,
            "project.task",
            "fields_get",
            [OPTIONAL_FIELDS],
            {"attributes": ["type"]},
        ],
        cfg.timeout,
    )
    if not isinstance(found, dict):
        return []
    return [name for name in OPTIONAL_FIELDS if name in found]


def project_names(cfg: OdooSource, uid: int, password: str) -> tuple[str, ...]:
    """What names the source's project whatever its id: its key (OCA project_key) where it has
    one, then its name. Empty without a ``project_id``, and for a project the user may not
    read."""
    if not cfg.project_id:
        return ()
    found = rpc(
        cfg.url,
        "object",
        "execute_kw",
        [
            cfg.database,
            uid,
            password,
            PROJECT_MODEL,
            "fields_get",
            [["key"]],
            {"attributes": ["type"]},
        ],
        cfg.timeout,
    )
    keyed = ["key"] if isinstance(found, dict) and "key" in found else []
    rows = _call(
        cfg,
        uid,
        password,
        PROJECT_MODEL,
        "search_read",
        args=[[["id", "=", cfg.project_id]]],
        kwargs={"fields": ["name", *keyed], "context": {"active_test": False}},
    )
    return tuple(n for n in (rows[0].get("key"), rows[0]["name"]) if n) if rows else ()


def open_questions(cfg: OdooSource, uid: int, password: str, task_ids: list[int]) -> dict[int, int]:
    """``{task id: open question rows}`` for the tasks that have any."""
    found = rpc(
        cfg.url,
        "object",
        "execute_kw",
        [
            cfg.database,
            uid,
            password,
            QUESTION_MODEL,
            "search_read",
            [[["task_id", "in", task_ids], ["state", "=", "open"]]],
            {"fields": ["task_id"]},
        ],
        cfg.timeout,
    )
    if not isinstance(found, list):
        raise SyncError(f"{QUESTION_MODEL} search_read did not return a list")
    counts: dict[int, int] = {}
    for row in found:
        task = row.get("task_id")
        if isinstance(task, list) and task:
            counts[task[0]] = counts.get(task[0], 0) + 1
    return counts


def fetch_tasks(cfg: OdooSource, password: str) -> list[dict[str, Any]]:
    """The open task rows of :func:`fetch`."""
    return fetch(cfg, password).tasks


def fetch(
    cfg: OdooSource, password: str, known: dict[str, tuple[str | None, str | None]] | None = None
) -> Fetched:
    """Login, resolve the assignee (``assignee_login`` or the RPC user), then ``project.task``
    search_read of that user's open tasks, neither closed nor in a folded stage (project filter
    if configured); where the Odoo has decision records, every one of the project, whoever
    wrote it. *known* maps the key of each decision record kb holds to the Odoo id and the
    ``write_date`` it stored: only a record where one of them moved has its body and tasks read
    again."""
    for key in ("url", "database", "username"):
        if not getattr(cfg, key):
            raise SyncError(f"sources.odoo.{key} is not set")
    uid = rpc(cfg.url, "common", "login", [cfg.database, cfg.username, password], cfg.timeout)
    if not uid:
        raise SyncError(f"login as {cfg.username} on {cfg.database} failed")
    assignee = uid
    if cfg.assignee_login:
        # the RPC user may be a service account: the tasks wanted are somebody else's
        found = rpc(
            cfg.url,
            "object",
            "execute_kw",
            [
                cfg.database,
                uid,
                password,
                "res.users",
                "search_read",
                [[["login", "=", cfg.assignee_login]]],
                {"fields": ["id"], "limit": 1},
            ],
            cfg.timeout,
        )
        if not isinstance(found, list) or not found:
            raise SyncError(f"assignee {cfg.assignee_login!r} not found in res.users")
        assignee = found[0]["id"]
    # From Odoo 17 is_closed is the task's state (done or canceled) alone, and moving a task
    # into a folded stage (Delivered, Canceled) leaves its state as it was: such a task is
    # closed too. Up to 16 is_closed is the fold, so the second test changes nothing there.
    domain: list[Any] = [
        ["user_ids", "in", [assignee]],
        ["is_closed", "=", False],
        "|",
        ["stage_id", "=", False],
        ["stage_id.fold", "=", False],
    ]
    if cfg.project_id:
        domain.append(["project_id", "=", cfg.project_id])
    present = present_fields(cfg, uid, password)
    result = rpc(
        cfg.url,
        "object",
        "execute_kw",
        [
            cfg.database,
            uid,
            password,
            "project.task",
            "search_read",
            [domain],
            {"fields": TASK_FIELDS + [f for f in present if f not in PRESENCE_ONLY]},
        ],
        cfg.timeout,
    )
    if not isinstance(result, list):
        raise SyncError("search_read did not return a list")
    if "question_ids" in present and result:
        counts = open_questions(cfg, uid, password, [row["id"] for row in result])
        for row in result:
            row["open_questions"] = counts.get(row["id"], 0)
    decisions = None
    if DECISIONS_MARKER in present:
        decisions = fetch_decisions(cfg, uid, password, known or {}, keyed="key" in present)
    return Fetched(result, decisions, project_names(cfg, uid, password))


def _call(
    cfg: OdooSource,
    uid: int,
    password: str,
    model: str,
    method: str,
    *,
    args: list[Any],
    kwargs: dict[str, Any],
) -> list[dict[str, Any]]:
    """One ``execute_kw`` that must answer with a list of rows."""
    found = rpc(
        cfg.url,
        "object",
        "execute_kw",
        [cfg.database, uid, password, model, method, args, kwargs],
        cfg.timeout,
    )
    if not isinstance(found, list):
        raise SyncError(f"{model} {method} did not return a list")
    return found


def decision_key(row: dict[str, Any]) -> str:
    """The key a decision record row is matched by; its id where it has none."""
    return str(row.get("key") or row["id"])


def decision_title(key: str, row: dict[str, Any]) -> str:
    """The title of a decision record under *key*, cut to the record limit."""
    return " ".join(f"{key} {row.get('name') or ''}".split())[: records.TITLE_MAX]


def fetch_decisions(
    cfg: OdooSource,
    uid: int,
    password: str,
    known: dict[str, tuple[str | None, str | None]],
    *,
    keyed: bool,
) -> list[dict[str, Any]]:
    """Every ``project.decision.record`` of the source's project (of every project at
    ``project_id = 0``), whoever wrote it. Rows whose id or ``write_date`` differs from what kb
    stored get ``body_markdown`` and ``task_keys`` (the keys of their tasks, ids where the Odoo
    has no task keys); the others leave both out, and kb keeps what it has."""
    domain = [["project_id", "=", cfg.project_id]] if cfg.project_id else []
    rows = _call(
        cfg,
        uid,
        password,
        DECISION_MODEL,
        "search_read",
        args=[domain],
        kwargs={"fields": DECISION_FIELDS},
    )
    moved = [
        row
        for row in rows
        if known.get(decision_key(row)) != (str(row["id"]), row.get("write_date"))
    ]
    if not moved:
        return rows
    bodies = _call(
        cfg,
        uid,
        password,
        DECISION_MODEL,
        "read",
        args=[[row["id"] for row in moved]],
        kwargs={"fields": DECISION_BODY},
    )
    body_of = {row["id"]: row.get("body_markdown") or "" for row in bodies}
    task_ids = sorted({i for row in moved for i in row.get("task_ids") or []})
    key_of = {i: str(i) for i in task_ids}
    if task_ids and keyed:
        # search_read, not read: a task the user may not read is left out, not an error
        for task in _call(
            cfg,
            uid,
            password,
            "project.task",
            "search_read",
            args=[[["id", "in", task_ids]]],
            kwargs={"fields": ["key"], "context": {"active_test": False}},
        ):
            key_of[task["id"]] = task.get("key") or str(task["id"])
    for row in moved:
        if row["id"] in body_of:
            row["body_markdown"] = body_of[row["id"]]
            row["task_keys"] = [key_of[i] for i in row.get("task_ids") or []]
    return rows


def known_decisions(tx: Tx, scope: str) -> dict[str, tuple[str | None, str | None]]:
    """``{key: (Odoo id, write_date) stored}`` of the decision records an Odoo source holds in
    *scope*."""
    rows = tx.all(
        "SELECT external_id, odoo_id, odoo_write_date FROM records WHERE kind = 'adr' "
        "AND source = 'odoo' AND scope = %(scope)s AND external_id IS NOT NULL",
        {"scope": scope},
    )
    return {row["external_id"]: (row["odoo_id"], row["odoo_write_date"]) for row in rows}


def read_held(tx: Tx, name: str, scope: str, fetched: Fetched) -> Held:
    """What kb has in *scope* to hold an answer against. A scope keeps every task it ever
    closed, and the database may be behind a slow network: the brief and the events, the long
    parts, are read for the tasks a row names only, by its key or its id."""
    names = {str(row[col]) for row in fetched.tasks for col in ("key", "id") if row.get(col)}
    tasks = _odoo_tasks(tx, scope, names)
    promoted = tx.all(
        "SELECT DISTINCT record_id FROM events WHERE kind = 'promoted' "
        "AND record_id = ANY(%(ids)s::int[])",
        {"ids": [r.id for r in tasks]},
    )
    return Held(
        tasks,
        records.events_for(tx, [r.id for r in tasks if r.external_id in names]),
        {row["record_id"] for row in promoted},
        adr.synced(tx, scope, "odoo"),
        _came_from(tx, name, scope),
    )


def _came_from(tx: Tx, name: str, scope: str) -> dict[str, Any]:
    """What the last successful sync of *scope* kept of where its records came from: in the status
    of the source, or under the name its table had then."""
    row = tx.one(
        "SELECT name FROM meta WHERE name LIKE %(any)s AND props->>'scope' = %(scope)s "
        "ORDER BY (props->>'ok_at')::timestamptz DESC NULLS LAST, name = %(own)s DESC LIMIT 1",
        {"any": LEGACY_META_NAME + ":%", "scope": scope, "own": meta_name(name)},
    )
    return (records.get_meta(tx, row["name"]) if row else None) or {}


def compare(source: OdooSource, fetched: Fetched, held: Held, at: dt.datetime) -> Comparison:
    """Hold an answer against the records of the scope before anything is written: taking the
    answer of another Odoo or project would close every task and archive every decision record.

    The doubts: the url, the database or the project is not the last sync's; the answer has none
    of the open tasks, or of the live decision records, kb has (one alone may well have gone);
    the project cannot be read and the answer is empty. Open tasks that are all gone are no
    doubt when something else says that this is the source of before: a decision record kb has,
    or the url, the database, the project and the user of the last sync and an answer with other
    tasks in it. Nothing says so when the ids have just become those of another database.

    ``ids_since`` is when the database behind the source became another one, so that an id kb
    stored before it names something else now: see :func:`_ids_moved`."""
    before = held.came_from
    url, user = source.url.rstrip("/"), source.assignee_login or source.username
    found = [
        f"{part} was {before[part]}, is {now or '-'}"
        for part, now in (("url", url), ("database", source.database))
        if before.get(part) and before[part] != now
    ]
    tasks = [r for r in held.tasks if r.synced_at is not None]
    decisions = held.decisions
    ids_since = before.get("ids_since")
    links = _task_ids(tasks, held.promoted, since=ids_since)
    if _ids_moved(links, decisions, fetched, other=bool(found)):
        ids_since = at
    label = before.get("project")
    if label and fetched.project and label not in fetched.project:
        found.append(f"project was {label}, is {fetched.project[0]}")
    same = (
        not found
        and before.get("url") is not None
        and before.get("user") == user
        and bool(fetched.project) == bool(label)
    )

    keys = {str(row["key"]) for row in fetched.tasks if row.get("key")}
    if ids_since != at:
        keys |= {str(row["id"]) for row in fetched.tasks}
    live = {r.external_id for r in tasks if r.done_at is None and r.archived_at is None}
    rows = fetched.decisions or []
    named = {decision_key(row) for row in rows} | set(renamed(decisions, rows).values())
    kept = {r.external_id for r in decisions if r.archived_at is None}
    if source.project_id and not fetched.project and not (fetched.tasks or rows) and live | kept:
        found.append(f"project_id {source.project_id} names no project this user may read")
    known = ids_since != at and (not kept.isdisjoint(named) or (same and bool(fetched.tasks)))
    if len(live) > 1 and live.isdisjoint(keys) and not known:
        found.append(f"it has none of the {len(live)} open tasks")
    if fetched.decisions is not None and len(kept) > 1 and kept.isdisjoint(named):
        found.append(f"it has none of the {len(kept)} decision records")
    return Comparison(
        found,
        {
            "scope": source.scope,
            "url": url,
            "database": source.database,
            # a project the user may no longer read is still the one of the records
            "project": fetched.project[0]
            if fetched.project
            else (label if source.project_id else None),
            "user": user,
            "ids_since": ids_since,
        },
    )


def _task_ids(
    tasks: list[records.Record], promoted: set[int], *, since: dt.datetime | None
) -> dict[str | None, str]:
    """``{key: Odoo id}`` of the tasks whose link says it: made by the sync, never *promoted* to
    another task, and seen since *since* (the last move of the ids). In the others the link may
    still be an old one."""
    found = {}
    for rec in tasks:
        if rec.origin != ORIGIN or rec.id in promoted:
            continue
        link = TASK_LINK.fullmatch(rec.body.partition("\n")[0])
        seen = rec.synced_at or rec.created_at
        if link and (since is None or seen >= since):
            found[rec.external_id] = link[1]
    return found


def _ids_moved(
    stored: dict[str | None, str],
    decisions: list[records.Record],
    fetched: Fetched,
    *,
    other: bool,
) -> bool:
    """Whether the ids of the answer are those of another database: most of the tasks kb finds by
    their key have another id than the one it *stored*. The decision records are asked where kb
    finds no task: a short table can be numbered the same again. Where it finds neither, whether
    the url or the database changed (*other*). An Odoo without keys has nothing to tell it by."""
    ids = {str(row["key"]): str(row["id"]) for row in fetched.tasks if row.get("key")}
    pairs = [(ids[k], stored[k]) for k in ids.keys() & stored.keys()]
    rows = fetched.decisions or []
    ids_of = {str(row["key"]): str(row["id"]) for row in rows if row.get("key")}
    stored_of = {r.external_id: r.odoo_id for r in decisions}
    pairs = pairs or [(ids_of[k], stored_of[k]) for k in ids_of.keys() & stored_of.keys()]
    if not pairs:
        return other and bool(ids or ids_of)
    moved = sum(now != then for now, then in pairs)
    return moved > len(pairs) - moved


def renamed(held: list[records.Record], rows: list[dict[str, Any]]) -> dict[str, str]:
    """``{key now: key in kb}`` of the decision records whose key alone changed: the same id
    and the same name, under the old key or, from a kb that updated the title alone, the new."""
    keys = {decision_key(row) for row in rows}
    lost = {r.odoo_id: r for r in held if r.external_id and r.external_id not in keys}
    found = {}
    for row in rows:
        rec = lost.get(str(row["id"]))
        key = decision_key(row)
        if rec and rec.title in {decision_title(k, row) for k in (str(rec.external_id), key)}:
            found[key] = str(rec.external_id)
    return found


def task_link(url: str, odoo_id: int | str) -> str:
    """The address of a task in the web client of the Odoo at *url*."""
    return f"{url.rstrip('/')}/web#id={odoo_id}&model=project.task&view_type=form"


def task_url(rec: records.Record, cfg: Config) -> str | None:
    """Where a task tracked in Odoo opens; None for any other record. A record the sync made has
    its link in the body, which follows the task while it is open and keeps the Odoo of its day
    once closed. A promoted one has the text its author gave it: the id the last sync stored and
    the url of the scope's source, while it is open (a closed one's id is never renumbered)."""
    if rec.kind != "task" or rec.source != "odoo":
        return None
    link = rec.body.partition("\n")[0]
    if rec.origin == ORIGIN and TASK_LINK.fullmatch(link):
        return link
    if rec.odoo_id is None or rec.done_at is not None or rec.archived_at is not None:
        return None
    sources = cfg.sources.enabled_odoo().values()
    url = next((s.url for s in sources if s.scope == rec.scope), None)
    return task_link(url, rec.odoo_id) if url else None


def _date(value: Any, cfg: Config) -> dt.date | None:
    """Odoo's ``YYYY-MM-DD`` stays a date; ``YYYY-MM-DD HH:MM:SS`` is UTC -> kb-timezone date."""
    if not value:
        return None
    text = str(value)
    if len(text) > 10:  # noqa: PLR2004
        at = dt.datetime.fromisoformat(text).replace(tzinfo=dt.UTC)
        return local_date(at, cfg)
    return dt.date.fromisoformat(text)


def desired_props(
    row: dict[str, Any], cfg: Config, source: OdooSource, vocab: tags.Vocabulary | None = None
) -> dict[str, Any]:
    """The Task properties one Odoo row maps to; the title is cut to the record limit.

    A field the row lacks (the Odoo has none) leaves its properties out, so the sync keeps
    what an earlier run stored: ``tags`` (with ``tag_kinds``, the kinds of tag the row speaks
    for), ``brief``, ``estimate``, ``open_questions``, ``parent``, ``blockers``.
    """
    key = row.get("key") or str(row["id"])
    stage = row.get("stage_id")
    stage_name = stage[1] if isinstance(stage, list) and len(stage) > 1 else None
    deadline = _date(row.get("date_deadline"), cfg)
    anchor = _date(row.get("date_assign"), cfg) or _date(row.get("create_date"), cfg)
    if anchor is None:
        raise records.RecordError("no date_assign and no create_date")
    title = " ".join(f"{key} {row.get('name') or ''}".split())
    props: dict[str, Any] = {
        "external_id": str(key),
        "odoo_id": str(row["id"]),
        "title": records.check_title(title[: records.TITLE_MAX]),
        "sched": "soft" if deadline else "age",
        "due": deadline,
        "anchor": anchor,
        "days": "work",
        "stage": stage_name,
        "body": task_link(source.url, row["id"]),
    }
    if "module_names" in row or "task_type" in row:
        props["tags"], props["tag_kinds"] = row_tags(row, vocab)
    if "brief" in row:
        props["brief"] = row["brief"] or None
    hours = next((f for f in ESTIMATE_FIELDS if f in row), None)
    if hours:
        props["estimate"] = float(row[hours]) if row[hours] else None
    if "open_questions" in row:
        props["open_questions"] = int(row["open_questions"])
    if "parent_id" in row:
        parent = row["parent_id"]
        props["parent"] = parent[0] if isinstance(parent, list) and parent else None
    if "depend_on_ids" in row:
        props["blockers"] = [i for i in row["depend_on_ids"] or [] if isinstance(i, int)]
    return props


def row_tags(row: dict[str, Any], vocab: tags.Vocabulary | None) -> tuple[list[str], set[str]]:
    """The kb tags a row maps to, and the kinds of tag (``area``, ``type``) it speaks for: a
    module whose name is an area of the vocabulary, never a new one; the task type where kb
    has a type of the same meaning."""
    found: list[str] = []
    kinds: set[str] = set()
    if "module_names" in row:
        kinds.add("area")
        areas = vocab.areas if vocab is not None else {}
        names = (n.strip().lower() for n in (row["module_names"] or "").split(","))
        found += [n for n in names if n in areas]
    if "task_type" in row:
        kinds.add("type")
        mapped = TYPE_TAGS.get(row["task_type"] or "")
        if mapped:
            found.append(mapped)
    return list(dict.fromkeys(found)), kinds


def tag_kind(tag: str) -> str:
    return "type" if tag in tags.TYPE_TAGS else "area"


def merge_tags(
    current: list[str], synced: list[str], wanted: list[str], kinds: set[str]
) -> tuple[list[str], list[str]]:
    """``(tags, odoo_tags)`` after a row: the wanted tags added, a tag the sync gave before and
    Odoo no longer names taken away (for the kinds the row speaks for); a tag given by hand is
    never taken away, even when Odoo named it too."""
    dropped = {t for t in synced if t not in wanted and tag_kind(t) in kinds}
    merged = [t for t in current if t not in dropped] + [t for t in wanted if t not in current]
    owned = [t for t in synced if t not in dropped]
    owned += [t for t in wanted if t not in current and t not in synced]
    return merged, owned


SYNCED_FIELDS = ("sched", "due", "anchor", "stage")
# refreshed only when the row carries them (the Odoo has the field)
AGENT_FIELDS = ("brief", "estimate", "open_questions")
LOCAL_AUTHORSHIP = ("edited", "promoted")
# tagging a ticket is how it is taken into work (kb context asks for it), not a rewrite
NOT_AUTHORSHIP_FIELDS = frozenset({"tags"})
ORIGIN = "odoo-sync"
DECISIONS_ORIGIN = adr.Origin(source="odoo", origin=ORIGIN, where="Odoo")
# the end of a task link the change is reported on: the child of a PART_OF, the blocked task
TASK_LINK_OWNERS = {"PART_OF": "a", "BLOCKS": "b"}


def authored_locally(event: records.Event) -> bool:
    """An edit or a promote, except an edit of the tags alone."""
    if event.kind not in LOCAL_AUTHORSHIP:
        return False
    if event.kind == "edited":
        return bool(set(event.data.get("fields", [])) - NOT_AUTHORSHIP_FIELDS)
    return True


def id_given_at(rec: records.Record, history: list[records.Event]) -> dt.datetime:
    """When kb last got the record's ``external_id``: made, synced or promoted."""
    promoted = [e.at for e in history if e.kind == "promoted"]
    return max([rec.created_at, *promoted, *([rec.synced_at] if rec.synced_at else [])])


def view_of(scope: str) -> list[str]:
    """The scope a synced task lands in, plus global (ADR 0003)."""
    return ["global"] if scope == "global" else [scope, "global"]


@dataclass
class _Plan:
    """The changes one matched record gets from its row, written once the links are known."""

    record: records.Record
    key: str
    changed: dict[str, Any]
    what: list[str]
    links: list[str] = field(default_factory=list)


def upsert(
    tx: Tx,
    rows: list[dict[str, Any]],
    cfg: Config,
    source: OdooSource,
    held: Held,
    *,
    at: dt.datetime,
    session: str | None,
    ids_since: dt.datetime | None = None,
) -> SyncResult:
    """Create/update Task records per row; odoo tasks the sync has seen before and that vanished
    from the result are closed. Only the odoo tasks of the source's scope take part: two
    sources never match, close or report each other's records, even on one numeric id.

    A row matches every existing odoo Task whose ``external_id`` is the key or the Odoo id
    (several state.md items can point at one ticket); each gets the schedule update and its
    ``external_id`` normalised to the key. *ids_since* is when the source became another Odoo: an
    id kb was given before it (by a sync, a promote, a migration) names another task now, so no
    row matches it. Schedule, stage, the tags from modules and type, brief, estimate and open
    questions are refreshed; the body is written once, but for its link when the task's id or the
    source's url changed, the title only on records the sync itself created
    (``origin = odoo-sync``) and nobody edited. The parent and the blockers become PART_OF and
    BLOCKS edges between the records of the rows.
    Records with ``source = odoo`` the sync has never seen (promoted, migrated) are left alone
    and reported.
    """
    scope = source.scope
    if not scope:
        raise SyncError("the source's scope is not set")
    vocab = _vocabulary(cfg, scope)
    result = SyncResult(count=len(rows))
    existing, events = held.tasks, held.history
    by_external: dict[str, list[records.Record]] = {}
    for rec in existing:
        if rec.external_id is not None:
            by_external.setdefault(rec.external_id, []).append(rec)
    matched: set[int] = set()
    corpus: similar.Corpus | None = None
    # the records of each row, by Odoo id: what the links are drawn between
    by_odoo: dict[int, list[records.Record]] = {}
    props_of: dict[int, dict[str, Any]] = {}
    plans: dict[int, _Plan] = {}
    created: dict[int, Change] = {}

    def records_of(row: dict[str, Any]) -> list[records.Record]:
        """The existing records of the row: by its key, then by its id."""
        key, rid = str(row.get("key") or ""), str(row.get("id") or "")
        by_id = by_external.get(rid, []) if rid != key else []
        if ids_since is not None:
            by_id = [r for r in by_id if id_given_at(r, events[r.id]) >= ids_since]
        return [*by_external.get(key, []), *by_id]

    for row in rows:
        try:
            props = desired_props(row, cfg, source, vocab)
        except (records.RecordError, KeyError, ValueError) as exc:
            result.skipped.append(f"{row.get('id', '?')} ({exc})")
            # Odoo still lists the task: its records stay as they are, neither refreshed nor
            # closed as gone from Odoo (closing a blocker would unblock what it blocks)
            matched.update(rec.id for rec in records_of(row))
            continue
        props_of[row["id"]] = props
        group = [rec for rec in records_of(row) if rec.id not in matched]
        if not group:
            rec = _create(tx, props, scope, at, session)
            by_odoo[row["id"]] = [rec]
            result.created.append(rec.id)
            created[rec.id] = Change(
                rec.id, props["external_id"], rec.title, "new", describe_new(props)
            )
            corpus = corpus or similar.Corpus.load(tx)
            _check_duplicate(tx, corpus, rec, key=props["external_id"], scope=scope, result=result)
            continue
        by_odoo[row["id"]] = group
        for current in group:
            matched.add(current.id)
            plans[current.id] = _plan(current, props, events[current.id])
    for rid, note in _sync_links(tx, by_odoo, props_of, at):
        if rid in plans:
            plans[rid].links.append(note)
        elif rid in created:
            created[rid].what.append(note)
    result.changes += created.values()
    for plan in plans.values():
        _apply(tx, plan, at=at, session=session, result=result)
    _close_vanished(tx, existing, matched, at=at, session=session, result=result)
    return result


def upsert_decisions(
    tx: Tx,
    rows: list[dict[str, Any]],
    cfg: Config,
    source: OdooSource,
    held: Held,
    *,
    at: dt.datetime,
    session: str | None,
) -> adr.Result:
    """The decision records of the source's project as read-only ``adr`` records of its scope
    (adr.upsert): draft and accepted live, superseded and retired archived, the replacement
    SUPERSEDES what it replaced, an amendment RELATED to what it amends. A row the mapping
    rejects is skipped and named; its record stays as it is."""
    scope = source.scope
    if not scope:
        raise SyncError("the source's scope is not set")
    vocab = _vocabulary(cfg, scope)
    key_of = {row["id"]: decision_key(row) for row in rows}
    replaced: dict[int, list[str]] = {}
    for row in rows:
        by = row.get("superseded_by_id")
        if isinstance(by, list) and by:
            replaced.setdefault(by[0], []).append(key_of[row["id"]])
    was = renamed(held.decisions, rows)
    mapped: list[adr.Row] = []
    skipped: list[str] = []
    keep: set[str] = set()
    for row in rows:
        try:
            mapped.append(decision_row(row, cfg, vocab, key_of, replaced.get(row["id"], [])))
            mapped[-1].was = was.get(mapped[-1].key)
        except (records.RecordError, KeyError, ValueError) as exc:
            key = decision_key(row)
            skipped.append(f"{key} ({exc})")
            keep |= {key, was.get(key, key)}
    result = adr.upsert(
        tx,
        mapped,
        scope=scope,
        origin=DECISIONS_ORIGIN,
        at=at,
        session=session,
        # a skipped row is still in Odoo: its record is neither refreshed nor archived as gone
        keep=keep,
        existing=held.decisions,
    )
    result.count = len(rows)
    result.skipped = skipped
    return result


def decision_row(
    row: dict[str, Any],
    cfg: Config,
    vocab: tags.Vocabulary,
    key_of: dict[int, str],
    supersedes: list[str],
) -> adr.Row:
    """One ``project.decision.record`` row as an adr.Row: key and title, state, the day
    accepted, area tags from its modules (as a task's), the body and tasks when read."""
    key = key_of[row["id"]]
    state = row.get("state") or ""
    if state not in records.ADR_STATES:
        raise records.RecordError(f"unknown state {state!r}")
    areas, _ = row_tags({"module_names": row.get("module_names")}, vocab)
    extra: dict[str, Any] = {"odoo_id": str(row["id"])}
    body = None
    if "body_markdown" in row:
        body = row["body_markdown"] or ""
        extra["odoo_write_date"] = row.get("write_date") or None
    amends = [key_of[i] for i in row.get("amends_ids") or [] if i in key_of]
    return adr.Row(
        key=key,
        title=records.check_title(decision_title(key, row)),
        state=state,
        accepted_on=_date(row.get("date_accepted"), cfg),
        areas=areas,
        body=body,
        task_keys=row.get("task_keys"),
        supersedes=supersedes,
        amends=amends,
        extra=extra,
    )


def _vocabulary(cfg: Config, scope: str) -> tags.Vocabulary:
    """The tags the synced tasks may get; a broken tags.toml fails the sync, loud."""
    try:
        return tags.load(cfg, scope)
    except tags.VocabularyError as exc:
        raise SyncError(str(exc)) from exc


def _close_vanished(
    tx: Tx,
    existing: list[records.Record],
    matched: set[int],
    *,
    at: dt.datetime,
    session: str | None,
    result: SyncResult,
) -> None:
    """Close the open odoo tasks the sync has seen before and the result no longer holds;
    report the ones it has never seen (promoted, migrated) as untracked."""
    for rec in existing:
        if rec.id in matched or rec.done_at is not None or rec.archived_at is not None:
            continue
        if rec.synced_at is None:
            result.untracked.append(rec.id)
            continue
        records.add_event(tx, rec.id, "done", at, note="closed in Odoo", session=session)
        records.touch(tx, rec.id, at, done_at=at)
        result.closed.append(rec.id)
        key = rec.external_id or str(rec.id)
        result.changes.append(Change(rec.id, key, rec.title, "closed", ["closed in Odoo"]))


def _create(
    tx: Tx,
    props: dict[str, Any],
    scope: str,
    at: dt.datetime,
    session: str | None,
) -> records.Record:
    synced_tags = props.get("tags", [])
    return records.create(
        tx,
        kind="task",
        scope=scope,
        title=props["title"],
        at=at,
        body=props["body"],
        tags=synced_tags,
        source="odoo",
        external_id=props["external_id"],
        schedule={k: props[k] for k in ("sched", "due", "anchor", "days")},
        session=session,
        stage=props["stage"],
        synced_at=at,
        origin=ORIGIN,
        extra={
            **{k: props[k] for k in AGENT_FIELDS if k in props},
            "odoo_tags": synced_tags,
            "odoo_id": props["odoo_id"],
        },
    )


def _plan(current: records.Record, props: dict[str, Any], history: list[records.Event]) -> _Plan:
    """What one row changes on one matched record: schedule, stage, key, tags, brief, estimate,
    open questions; on a record the sync created, the link its body starts with when it is not
    the task's any more, and the title unless somebody edited the record."""
    changed = {k: props[k] for k in SYNCED_FIELDS if getattr(current, k) != props[k]}
    for name in ("external_id", "odoo_id"):
        if getattr(current, name) != props[name]:
            changed[name] = props[name]
    link = current.body.partition("\n")[0]
    if current.origin == ORIGIN and link != props["body"] and TASK_LINK.fullmatch(link):
        changed["body"] = props["body"] + current.body[len(link) :]
    authored = current.origin != ORIGIN or any(authored_locally(e) for e in history)
    if not authored and current.title != props["title"]:
        changed["title"] = props["title"]
    if current.done_at is not None:
        # reopened in Odoo after kb saw it closed
        changed["done_at"] = None
    if "tags" in props:
        merged, owned = merge_tags(
            current.tags, current.odoo_tags, props["tags"], props["tag_kinds"]
        )
        if merged != current.tags:
            changed["tags"] = merged
        if owned != current.odoo_tags:
            changed["odoo_tags"] = owned
    for name in AGENT_FIELDS:
        if name in props and getattr(current, name) != props[name]:
            changed[name] = props[name]
    return _Plan(current, props["external_id"], changed, describe(current, changed))


def _apply(
    tx: Tx,
    plan: _Plan,
    *,
    at: dt.datetime,
    session: str | None,
    result: SyncResult,
) -> None:
    """Write one plan: a ``synced`` event naming what changed, or only ``synced_at``."""
    current, changed = plan.record, plan.changed
    if not changed and not plan.links:
        records.mark_synced(tx, current.id, at)
        return
    shown = sorted(k for k in changed if k not in BOOKKEEPING)
    links = sorted(plan.links)
    payload: dict[str, Any] = {"changed": shown + (["links"] if links else [])}
    if links:
        payload["links"] = links
    if payload["changed"]:
        records.add_event(tx, current.id, "synced", at, payload=payload, session=session)
        result.updated.append(current.id)
        result.changes.append(
            Change(current.id, plan.key, current.title, "updated", [*plan.what, *links])
        )
        records.touch(tx, current.id, at, synced_at=at, **changed)
    else:
        records.mark_synced(tx, current.id, at)
        records.update(tx, current.id, changed)


def _sync_links(
    tx: Tx,
    by_odoo: dict[int, list[records.Record]],
    props_of: dict[int, dict[str, Any]],
    at: dt.datetime,
) -> list[tuple[int, str]]:
    """Draw the parent (PART_OF, child to parent) and the blockers (BLOCKS, blocker to blocked)
    between the records of the rows, as edges marked ``origin = odoo-sync``. Such an edge is
    removed once Odoo drops the link between two tasks both still in the result; an edge to a
    task gone from the result stays (closed or no longer mine: the sync cannot tell), and an
    edge drawn by hand is never touched. Returns ``(record id, note)`` for the record each
    change belongs to: the child of a PART_OF, the blocked task of a BLOCKS."""
    wanted: set[tuple[str, int, int]] = set()
    owned: set[tuple[str, int]] = set()  # (type, record) whose edges of that type Odoo speaks for
    for odoo_id, recs in by_odoo.items():
        props = props_of[odoo_id]
        if "parent" in props:
            for child in recs:
                owned.add(("PART_OF", child.id))
                for parent in by_odoo.get(props["parent"] or 0, []):
                    wanted.add(("PART_OF", child.id, parent.id))
        if "blockers" in props:
            for task in recs:
                owned.add(("BLOCKS", task.id))
                for blocker_id in props["blockers"]:
                    for blocker in by_odoo.get(blocker_id, []):
                        wanted.add(("BLOCKS", blocker.id, task.id))
    in_result = {rec.id for recs in by_odoo.values() for rec in recs}
    return records.reconcile_edges(
        tx,
        origin=ORIGIN,
        owner_end=TASK_LINK_OWNERS,
        wanted=wanted,
        owned=owned,
        in_result=in_result,
        at=at,
    )


def _hours(value: float | None) -> str:
    return "-" if value is None else f"{value:g}h"


def _plain(value: Any) -> str:
    return "-" if value is None else str(value)


def describe_new(props: dict[str, Any]) -> list[str]:
    """What a new record arrives with, beyond its title and schedule."""
    what = []
    if props.get("tags"):
        what.append("tags " + " ".join(f"+{t}" for t in props["tags"]))
    if props.get("brief"):
        what.append(f"brief ({len(props['brief'])} chars)")
    if props.get("estimate") is not None:
        what.append(f"estimate {_hours(props['estimate'])}")
    if props.get("open_questions"):
        what.append(f"open questions {props['open_questions']}")
    return what


def describe(current: records.Record, changed: dict[str, Any]) -> list[str]:
    """One phrase per changed field, in a fixed order."""
    what = []
    if "title" in changed:
        what.append("title follows Odoo")
    if "body" in changed:
        what.append("link follows Odoo")
    if "external_id" in changed:
        what.append(f"key {_plain(current.external_id)} -> {changed['external_id']}")
    for name in SYNCED_FIELDS:
        if name in changed:
            what.append(f"{name} {_plain(getattr(current, name))} -> {_plain(changed[name])}")
    if "done_at" in changed:
        what.append("reopened")
    if "tags" in changed:
        added = [f"+{t}" for t in changed["tags"] if t not in current.tags]
        removed = [f"-{t}" for t in current.tags if t not in changed["tags"]]
        what.append("tags " + " ".join(added + removed))
    if "brief" in changed:
        brief = changed["brief"]
        if brief is None:
            what.append("brief removed")
        else:
            verb = "added" if current.brief is None else "changed"
            what.append(f"brief {verb} ({len(brief)} chars)")
    if "estimate" in changed:
        what.append(f"estimate {_hours(current.estimate)} -> {_hours(changed['estimate'])}")
    if "open_questions" in changed:
        old, new = current.open_questions, changed["open_questions"]
        what.append(f"open questions {_plain(old)} -> {_plain(new)}")
    return what


def _check_duplicate(
    tx: Tx,
    corpus: similar.Corpus,
    rec: records.Record,
    *,
    key: str,
    scope: str,
    result: SyncResult,
) -> None:
    """The duplicate check of ``kb add``, against the open threads that are not Odoo tasks:
    a ticket filed for a thread nobody promoted arrives as a second task (five of the six
    duplicates merged by 2026-10-22 came in this way, the sixth through kb add)."""
    found = similar.find(
        tx,
        corpus,
        title=rec.title,
        summary=None,
        kind="task",
        scopes=view_of(scope),
        exclude=[rec.id],
        no_odoo=True,
        limit=1,
    )
    if found:
        result.duplicates.append(Duplicate(rec, found[0].record, key, found[0].similarity))


def _odoo_tasks(tx: Tx, scope: str, names: set[str]) -> list[records.Record]:
    """The odoo tasks of one scope: the records of the source bound to it. Whole where the
    ``external_id`` is one of *names*; of the others only what :data:`UNNAMED_COLUMNS` lists."""
    of_scope = "FROM records WHERE kind = 'task' AND source = 'odoo' AND scope = %(scope)s "
    params = {"scope": scope, "names": sorted(names)}
    whole = tx.all(f"SELECT * {of_scope} AND external_id = ANY(%(names)s::text[])", params)
    others = tx.all(
        f"SELECT {UNNAMED_COLUMNS} {of_scope} "
        "AND (external_id = ANY(%(names)s::text[])) IS NOT TRUE",
        params,
    )
    return [
        records.Record.from_row(row) for row in sorted([*whole, *others], key=lambda r: r["id"])
    ]


def meta_name(source: str) -> str:
    """The status record of one source: ``odoo_sync:<name>``."""
    return f"{LEGACY_META_NAME}:{source}"


def read_status(tx: Tx, source: str) -> dict[str, Any] | None:
    """The outcome of the source's last run, None before its first; the source ``default``
    reads the legacy record until its first run renames it."""
    found = records.get_meta(tx, meta_name(source))
    if found is None and source == LEGACY_SOURCE:
        found = records.get_meta(tx, LEGACY_META_NAME)
    return found


def write_meta(
    tx: Tx,
    source: str,
    at: dt.datetime,
    *,
    ok: bool,
    error: str | None,
    count: int | None,
    untracked: int | None = None,
    decisions: int | None = None,
    came_from: dict[str, Any] | None = None,
) -> None:
    """``(:Meta {name: 'odoo_sync:<source>'})``: the outcome of the last run; counts kept when
    None. A successful run sets ``ok_at``, which a failure keeps: the time of the copy kb holds.
    It also says whether the Odoo has ``project.decision.record`` (``decision_model``) and how
    many records of the project it gave (``decisions``, removed when it has none), so kb adr
    check tells a project without decision records from a copy that never came, and
    *came_from* (:class:`Comparison`), which the next run compares its answer with. The first run
    of the source ``default`` takes the legacy record over, counts and all."""
    if source == LEGACY_SOURCE:
        tx.exec(
            "UPDATE meta SET name = %(name)s WHERE name = %(legacy)s "
            "AND NOT EXISTS (SELECT 1 FROM meta WHERE name = %(name)s)",
            {"legacy": LEGACY_META_NAME, "name": meta_name(source)},
        )
    props: dict[str, Any] = {"at": at, "ok": ok, "error": error}
    if ok:
        props["ok_at"] = at
        props["decision_model"] = decisions is not None
        props["decisions"] = decisions  # None removes the property
        props.update(came_from or {})
    if count is not None:
        props["count"] = count
    if untracked is not None:
        props["untracked"] = untracked
    records.set_meta(tx, meta_name(source), **props)
