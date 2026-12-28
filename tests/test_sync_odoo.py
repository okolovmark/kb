import dataclasses
import datetime as dt
import json
import os
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from conftest import at_once, present
from kb import db, records, similar, sync_odoo
from kb.cli import main
from kb.config import load

UID = 7
# the source the single-source tests configure, bound to the kb_env scope `proj`
SOURCE = "work"
READ_ALL = [
    *sync_odoo.TASK_FIELDS,
    "key",
    "module_names",
    "task_type",
    "parent_id",
    "depend_on_ids",
    "planned_hours",
    "brief",
]


@dataclass
class FakeOdoo:
    """A JSON-RPC server answering common.login and project.task search_read."""

    tasks: list[dict[str, Any]]
    password: str = "secret"
    calls: list[dict[str, Any]] = field(default_factory=list)
    url: str = ""
    users: dict[str, int] = field(default_factory=lambda: {"dev": 42})
    # task fields this Odoo does not have; by default project.decision.record is not installed
    # and the Odoo is one before 17
    missing: set[str] = field(
        default_factory=lambda: {sync_odoo.DECISIONS_MARKER, "allocated_hours"}
    )
    questions: list[dict[str, Any]] = field(default_factory=list)  # project.task.question rows
    # project.decision.record rows (with project_id and body_markdown), where it is installed
    decisions: list[dict[str, Any]] = field(default_factory=list)
    task_keys: dict[int, str] = field(default_factory=dict)  # tasks the user may read, by id
    # project.project rows by id: name, and key where the Odoo has project keys
    projects: dict[int, dict[str, Any]] = field(
        default_factory=lambda: {5: {"name": "The shop", "key": "SHOP"}}
    )


def fake_server(state: FakeOdoo) -> Iterator[FakeOdoo]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            request = json.loads(self.rfile.read(length))
            params = request["params"]
            state.calls.append(params)
            result: Any
            error: dict[str, Any] | None = None
            if self.path != "/jsonrpc":
                self.send_error(404)
                return
            if params["service"] == "common" and params["method"] == "login":
                _db, user, pwd = params["args"]
                result = UID if (user, pwd) == ("mark", state.password) else False
            elif params["service"] == "object" and params["method"] == "execute_kw":
                _db, uid, pwd, model, method, args, kwargs = params["args"]
                if pwd != state.password or uid != UID:
                    error = {"message": "Odoo Server Error", "data": {"message": "Access Denied"}}
                    result = None
                elif model == "res.users":
                    assert method == "search_read" and kwargs == {"fields": ["id"], "limit": 1}
                    login = args[0][0][2]
                    result = [{"id": state.users[login]}] if login in state.users else []
                elif model != "project.task.question" and (
                    model != "project.task" or "context" in kwargs
                ):
                    result = decision_rows(state, model, method, args, kwargs)
                elif method == "fields_get":
                    assert model == "project.task" and args == [sync_odoo.OPTIONAL_FIELDS]
                    assert kwargs == {"attributes": ["type"]}
                    result = {f: {"type": "char"} for f in args[0] if f not in state.missing}
                elif model == "project.task.question":
                    assert method == "search_read" and kwargs == {"fields": ["task_id"]}
                    (_f, _op, ids), wanted = args[0]
                    assert wanted == ["state", "=", "open"]
                    result = [
                        {"id": n, "task_id": [q["task_id"], "a task"]}
                        for n, q in enumerate(state.questions, 1)
                        if q["task_id"] in ids and q["state"] == "open"
                    ]
                elif lacking := [f for f in kwargs["fields"] if f in state.missing]:
                    message = f"Invalid field {lacking[0]!r} on model 'project.task'"
                    error = {"message": "Odoo Server Error", "data": {"message": message}}
                    result = None
                else:
                    assert (model, method) == ("project.task", "search_read")
                    fields = kwargs["fields"]
                    result = [
                        {k: t.get(k, [] if k == "depend_on_ids" else False) for k in fields}
                        for t in state.tasks
                    ]
            else:
                error = {"message": "unknown method"}
                result = None
            body = {"jsonrpc": "2.0", "id": request["id"]}
            body["error" if error else "result"] = error or result
            payload = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


def project_rows(state: FakeOdoo, method: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
    """project.project: whether it has a key, and the project of an id the user may read."""
    if method == "fields_get":
        assert args == [["key"]]
        keyed = any("key" in p for p in state.projects.values())
        return {"key": {"type": "char"}} if keyed else {}
    assert method == "search_read" and kwargs["context"] == {"active_test": False}
    ((_f, _op, wanted),) = args[0]
    return [
        {"id": i, **{f: p[f] for f in kwargs["fields"]}}
        for i, p in state.projects.items()
        if i == wanted
    ]


DECISION_DEFAULTS: dict[str, Any] = {
    "task_ids": [],
    "amends_ids": [],
    "superseded_by_id": False,
    "date_accepted": False,
    "module_names": False,
}


def decision_rows(
    state: FakeOdoo, model: str, method: str, args: list[Any], kwargs: dict[str, Any]
) -> list[dict[str, Any]]:
    """project.decision.record: the small fields of every record of the project, or the body
    of some by id; project.task with a context: the keys of the tasks the user may read;
    project.project: its rows."""
    if model == sync_odoo.PROJECT_MODEL:
        return project_rows(state, method, args, kwargs)
    assert sync_odoo.DECISIONS_MARKER not in state.missing
    if model == "project.task":
        assert method == "search_read"
        assert kwargs == {"fields": ["key"], "context": {"active_test": False}}
        ((_f, _op, ids),) = args[0]
        return [{"id": i, "key": key} for i, key in state.task_keys.items() if i in ids]
    if method == "search_read":
        assert kwargs == {"fields": sync_odoo.DECISION_FIELDS}
        (domain,) = args
        wanted = [d for d in state.decisions if all(d[f] == v for f, _op, v in domain)]
        return [
            {"id": d["id"], **{k: d.get(k, DECISION_DEFAULTS.get(k)) for k in kwargs["fields"]}}
            for d in wanted
        ]
    assert method == "read" and kwargs == {"fields": sync_odoo.DECISION_BODY}
    (ids,) = args
    return [
        {"id": d["id"], "body_markdown": d.get("body_markdown", False)}
        for d in state.decisions
        if d["id"] in ids
    ]


TASKS = [
    {
        "id": 101,
        "key": "KIO-1700",
        "name": "First task",
        "stage_id": [3, "In Progress"],
        "date_assign": "2026-08-31 20:00:00",  # 04:00 on 2026-09-01 in Manila
        "date_deadline": "2026-09-20",
        "create_date": "2026-08-30 10:00:00",
    },
    {
        "id": 102,
        "key": "KIO-1701",
        "name": "Second task",
        "stage_id": [2, "To Do"],
        "date_assign": False,
        "date_deadline": False,
        "create_date": "2026-09-05 10:00:00",
    },
    {
        "id": 103,
        "key": False,
        "name": "Keyless task",
        "stage_id": [2, "To Do"],
        "date_assign": "2026-09-08 01:00:00",
        "date_deadline": False,
        "create_date": "2026-09-08 01:00:00",
    },
]


@pytest.fixture
def odoo() -> Iterator[FakeOdoo]:
    yield from fake_server(FakeOdoo(tasks=[dict(t) for t in TASKS]))


@pytest.fixture(autouse=True)
def _in_the_project(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The session hook runs ``kb sync odoo`` from the project checkout: so do these tests, in
    the scope `proj` their source is bound to (kb_env starts them outside every scope)."""
    if "kb_env" in request.fixturenames:
        monkeypatch.chdir(request.getfixturevalue("kb_env").proj)


def write_auth(auth: Path, password: str | None) -> Path:
    if password is not None:
        auth.write_text(password + "\n")
        auth.chmod(0o600)
    return auth


def source_table(
    name: str | None,
    url: str,
    auth: Path,
    *,
    scope: str = "proj",
    enabled: bool = True,
    assignee: str = "",
) -> str:
    """``[sources.odoo.<name>]``; ``[sources.odoo]``, the flat form of old, for name None."""
    return (
        ("[sources.odoo]\n" if name is None else f"[sources.odoo.{name}]\n")
        + f"enabled = {'true' if enabled else 'false'}\n"
        + f'url = "{url}"\ndatabase = "prod"\nusername = "mark"\nassignee_login = "{assignee}"\n'
        + f'password_file = "{auth}"\nproject_id = 5\nscope = "{scope}"\ntimeout = 3\n'
    )


def write_sources(kb_env, *tables: str, scopes: dict[str, Path] | None = None) -> None:
    """The kb_env config with these source tables, and these scopes beside `proj`."""
    base = kb_env.config_file.read_text().split("[sources.odoo")[0]
    extra = "".join(
        f'{name} = "{path}"\n'
        for name, path in (scopes or {}).items()
        if f"\n{name} = " not in base
    )
    kb_env.config_file.write_text(base + extra + "".join(tables))


def configure(
    kb_env,
    url: str,
    *,
    enabled: bool = True,
    password: str | None = "secret",
    assignee: str = "",
) -> Path:
    """One source, `work`, bound to `proj`."""
    auth = write_auth(kb_env.home / "odoo-auth", password)
    write_sources(kb_env, source_table(SOURCE, url, auth, enabled=enabled, assignee=assignee))
    return auth


def meta(kb_env, source: str = SOURCE) -> dict[str, Any] | None:
    """The status record of one source; ``source=None``: the one of old, ``odoo_sync``."""
    name = "odoo_sync" if source is None else f"odoo_sync:{source}"
    with db.transaction(kb_env.conn) as tx:
        return db.get_meta(tx, name)


def set_meta(kb_env, name: str, **props: Any) -> None:
    """Merge *props* into the meta row *name* (None removes a key), as a test's hand edit."""
    with db.transaction(kb_env.conn) as tx:
        db.set_meta(tx, name, **props)


def odoo_tasks(kb_env, scope: str | None = None) -> dict[str, dict[str, Any]]:
    """The odoo tasks by external_id: of one scope, or of every scope."""
    rows = kb_env.sql(
        "SELECT t.*, coalesce((SELECT array_agg(e.kind ORDER BY e.at, e.id) FROM events e "
        "WHERE e.record_id = t.id), '{}') AS kinds, coalesce((SELECT array_agg(e.note "
        "ORDER BY e.at, e.id) FILTER (WHERE e.note IS NOT NULL) FROM events e "
        "WHERE e.record_id = t.id), '{}') AS notes "
        "FROM records t WHERE t.kind = 'task' AND t.source = 'odoo' "
        "AND (%(scope)s::text IS NULL OR t.scope = %(scope)s) ORDER BY t.id",
        scope=scope,
    )
    return {r["external_id"]: present(r) for r in rows}


def assert_first_run(odoo: FakeOdoo, first) -> None:
    assert first.exit_code == 0, first.output
    assert first.output.strip() == "odoo: 3 open tasks, 3 new, 0 updated, 0 closed"
    login, fields, search, questions, project_fields, project = odoo.calls
    assert login["args"] == ["prod", "mark", "secret"]
    assert fields["args"][3:6] == ["project.task", "fields_get", [sync_odoo.OPTIONAL_FIELDS]]
    assert search["args"][3:5] == ["project.task", "search_read"]
    # a task in a folded stage is closed whatever its state (Odoo 17+ keeps the state on a move)
    assert search["args"][5] == [
        [
            ["user_ids", "in", [UID]],
            ["is_closed", "=", False],
            "|",
            ["stage_id", "=", False],
            ["stage_id.fold", "=", False],
            ["project_id", "=", 5],
        ]
    ]
    # every optional field the Odoo has, but question_ids: the open rows are counted apart
    assert search["args"][6] == {"fields": READ_ALL}
    assert questions["args"][3:6] == [
        "project.task.question",
        "search_read",
        [[["task_id", "in", [101, 102, 103]], ["state", "=", "open"]]],
    ]
    assert project_fields["args"][3:6] == ["project.project", "fields_get", [["key"]]]
    assert project["args"][3:6] == ["project.project", "search_read", [[["id", "=", 5]]]]


def test_first_run_creates_then_second_run_closes_and_updates(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert_first_run(odoo, runner.invoke(main, ["sync", "odoo"]))
    tasks = odoo_tasks(kb_env)
    assert sorted(tasks) == ["103", "KIO-1700", "KIO-1701"]
    first_task = tasks["KIO-1700"]
    assert first_task["title"] == "KIO-1700 First task"
    assert first_task["scope"] == "proj"
    assert first_task["sched"] == "soft"
    assert str(first_task["due"]) == "2026-09-20"
    assert str(first_task["anchor"]) == "2026-09-01"  # UTC 20:00 the day before, Manila date
    assert first_task["days"] == "work"
    assert first_task["body"] == f"{odoo.url}/web#id=101&model=project.task&view_type=form"
    assert first_task["stage"] == "In Progress"
    assert first_task["synced_at"] is not None
    assert first_task["kinds"] == ["created"]
    second_task = tasks["KIO-1701"]
    assert second_task["sched"] == "age"
    assert "due" not in second_task
    assert str(second_task["anchor"]) == "2026-09-05"  # create_date fallback
    assert tasks["103"]["title"] == "103 Keyless task"
    state = meta(kb_env)
    assert state["ok"] is True and state["count"] == 3 and state.get("error") is None

    # KIO-1701 closed in Odoo, KIO-1700's deadline moved, the keyless one unchanged
    odoo.tasks = [dict(TASKS[0], date_deadline="2026-09-25"), dict(TASKS[2])]
    second = runner.invoke(main, ["sync", "odoo"])
    assert second.exit_code == 0, second.output
    assert second.output.strip() == "odoo: 2 open tasks, 0 new, 1 updated, 1 closed"
    tasks = odoo_tasks(kb_env)
    assert len(tasks) == 3  # no duplicates
    assert str(tasks["KIO-1700"]["due"]) == "2026-09-25"
    assert tasks["KIO-1700"]["kinds"] == ["created", "synced"]
    shown = runner.invoke(main, ["show", str(tasks["KIO-1700"]["id"])]).output.splitlines()
    assert shown[1].endswith("source: odoo  external: KIO-1700  stage: In Progress")
    assert tasks["KIO-1701"]["kinds"] == ["created", "done"]
    assert tasks["KIO-1701"]["notes"] == ["closed in Odoo"]  # collect() drops nulls
    assert tasks["KIO-1701"]["done_at"] is not None
    assert tasks["103"]["kinds"] == ["created"]

    # a third run changes nothing: no new events, no reopen
    third = runner.invoke(main, ["sync", "odoo"])
    assert third.output.strip() == "odoo: 2 open tasks, 0 new, 0 updated, 0 closed"
    assert odoo_tasks(kb_env)["KIO-1700"]["kinds"] == ["created", "synced"]

    today = runner.invoke(main, ["today", "--scope", "proj"])
    assert today.exit_code == 0
    assert today.output.splitlines() == [
        "kb today 2026-09-14 (proj)",
        "+1 quiet (whisper), kb next",  # KIO-1700 is T-11: whisper; 103 is 4 working days old
    ]
    nxt = runner.invoke(main, ["next", "--scope", "proj"])
    assert f"[{tasks['KIO-1700']['id']}] L1 whisper  KIO-1700 First task  · T-11" in nxt.output
    assert "KIO-1701" not in nxt.output


def test_server_down_sets_meta_ok_false_and_today_says_so(kb_env) -> None:
    configure(kb_env, "http://127.0.0.1:1")  # nothing listens on port 1
    runner = CliRunner()
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert result.stderr.startswith("kb sync odoo: http://127.0.0.1:1:")
    state = meta(kb_env)
    assert state["ok"] is False
    assert "127.0.0.1:1" in state["error"]
    today = runner.invoke(main, ["today", "--scope", "proj"])
    assert today.exit_code == 0
    lines = today.output.splitlines()
    assert lines[0] == "kb today 2026-09-14 (proj)"
    # never synced successfully: no copy, so no time to name
    assert lines[1].startswith("Odoo: sync failed at ")
    assert ", data as of an earlier sync: http://127.0.0.1:1:" in lines[1]


def test_bad_password_and_missing_auth_file(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url, password="wrong")
    result = CliRunner().invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0
    assert result.stderr.strip() == "kb sync odoo: login as mark on prod failed"
    assert meta(kb_env)["ok"] is False
    assert len(odoo.calls) == 1

    auth = configure(kb_env, odoo.url, password=None)
    auth.unlink(missing_ok=True)
    result = CliRunner().invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0
    assert result.stderr.strip() == f"kb sync odoo: password file {auth} not found"
    assert len(odoo.calls) == 1  # the missing file made no network call


def test_disabled_makes_no_network_call_and_prints_nothing(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url, enabled=False)
    result = CliRunner().invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0
    assert result.output == ""
    assert odoo.calls == []
    assert meta(kb_env) is None


def test_rpc_fault_is_a_sync_error(odoo: FakeOdoo, tmp_path: Path) -> None:
    defaults = load(path=tmp_path / "none.toml", home=tmp_path).sources.odoo["default"]
    cfg = dataclasses.replace(defaults, url=odoo.url, database="prod", username="mark")
    with pytest.raises(sync_odoo.SyncError, match="login as mark on prod failed"):
        sync_odoo.fetch_tasks(cfg, "nope")
    rows = sync_odoo.fetch_tasks(cfg, "secret")
    assert [r["id"] for r in rows] == [101, 102, 103]
    with pytest.raises(sync_odoo.SyncError, match="must start with http"):
        sync_odoo.rpc("ftp://x", "common", "login", [], 1)
    with pytest.raises(sync_odoo.SyncError, match="url is not set"):
        sync_odoo.fetch_tasks(dataclasses.replace(cfg, url=""), "secret")


def test_sync_never_overwrites_local_title_and_body(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    runner.invoke(main, ["sync", "odoo"])
    tasks = odoo_tasks(kb_env)
    first = tasks["KIO-1700"]["id"]
    runner.invoke(main, ["append", str(first), "my note"])
    runner.invoke(main, ["edit", str(first), "--title", "My own title"])
    odoo.tasks = [
        dict(TASKS[0], name="Renamed in Odoo", stage_id=[4, "Done-ish"]),
        dict(TASKS[1], name="Second renamed"),
        dict(TASKS[2]),
    ]
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.output.strip() == "odoo: 3 open tasks, 0 new, 2 updated, 0 closed"
    tasks = odoo_tasks(kb_env)
    kept = tasks["KIO-1700"]
    assert kept["title"] == "My own title"
    assert kept["body"].endswith("**2026-09-14:** my note")
    assert kept["stage"] == "Done-ish"
    synced = json.loads(runner.invoke(main, ["--json", "log", str(first)]).stdout)["events"][0]
    assert synced["kind"] == "synced" and synced["payload"] == {"changed": ["stage"]}
    second = tasks["KIO-1701"]  # created by the sync, never edited: the title follows Odoo
    assert second["title"] == "KIO-1701 Second renamed"
    assert second["origin"] == "odoo-sync"
    assert second["kinds"] == ["created", "synced"]
    assert len(tasks) == 3


def test_promoted_record_keeps_its_text_and_is_never_closed(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    mine = json.loads(
        runner.invoke(
            main,
            [
                "--json",
                "add",
                "Ship the widget",
                "--scope",
                "proj",
                "--body",
                "plan",
                "--tag",
                "demo",
            ],
        ).stdout
    )["id"]
    runner.invoke(main, ["promote", str(mine), "KIO-1700"])
    outside = json.loads(
        runner.invoke(
            main, ["--json", "add", "Other ticket", "--scope", "proj", "--tag", "demo"]
        ).stdout
    )["id"]
    runner.invoke(main, ["promote", str(outside), "KIO-9999"])  # not in the result set
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "odoo: 3 open tasks, 2 new, 1 updated, 0 closed",
        f"1 untracked odoo records (not in the result set): {outside}",
    ]
    tasks = odoo_tasks(kb_env)
    assert len(tasks) == 4
    promoted = tasks["KIO-1700"]
    assert promoted["id"] == mine
    assert promoted["title"] == "Ship the widget"
    assert promoted["body"] == "plan"
    assert promoted["sched"] == "soft" and str(promoted["due"]) == "2026-09-20"
    assert promoted["stage"] == "In Progress"
    assert promoted["kinds"] == ["created", "promoted", "synced"]
    other = tasks["KIO-9999"]
    assert "done_at" not in other and "synced_at" not in other
    again = runner.invoke(main, ["sync", "odoo"])
    assert again.output.splitlines() == ["odoo: 3 open tasks, 0 new, 0 updated, 0 closed"]
    assert meta(kb_env)["untracked"] == 1  # unchanged since the last run: not repeated


def legacy_task(kb_env, rid: int, text: str, *, external_id: str | None = None) -> None:
    """A task under its own id, as kb migrate state made them: title and body the item's text,
    an age task from its day, source odoo with the Odoo id as the key when it had one."""
    at = dt.datetime(2026, 9, 8, 16, tzinfo=dt.UTC)
    with db.transaction(kb_env.conn) as tx:
        records.create(
            tx,
            kind="task",
            scope="proj",
            title=text[: records.TITLE_MAX],
            at=at,
            body=text,
            tags=["tooling"],
            source="odoo" if external_id else "manual",
            external_id=external_id,
            schedule={"sched": "age", "anchor": dt.date(2026, 9, 9), "days": "work"},
            record_id=rid,
        )


def test_migrated_items_are_matched_by_odoo_id_not_closed(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    # two items as the state.md migration of 2026-09 left them: ids kept, the Odoo id as the key
    legacy_task(
        kb_env,
        256,
        "KIO-1001 the 2,906 parts whose distributor rows sit outside the convention get neither "
        "update nor new row",
        external_id="33172",
    )
    legacy_task(kb_env, 251, "decide whether product create should render the description")
    odoo.tasks = [
        {
            "id": 33172,
            "key": "KIO-1001",
            "name": "distributor rows outside the convention",
            "stage_id": [2, "To Do"],
            "date_assign": "2026-09-09 02:00:00",
            "date_deadline": False,
            "create_date": "2026-09-09 02:00:00",
        }
    ]
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == "odoo: 1 open tasks, 0 new, 1 updated, 0 closed"
    tasks = odoo_tasks(kb_env)
    assert sorted(tasks) == ["KIO-1001"]  # normalised from 33172, no duplicate
    item = tasks["KIO-1001"]
    assert item["id"] == 256
    assert "done_at" not in item
    assert item["title"].startswith("KIO-1001 the 2,906 parts")  # migrated: the title is kept
    assert "origin" not in item
    assert item["body"].startswith("KIO-1001 the 2,906 parts")  # the migrated text stays
    assert item["kinds"] == ["created", "synced"]
    payload = json.loads(runner.invoke(main, ["--json", "log", "256"]).stdout)["events"][0][
        "payload"
    ]
    # the Odoo has question rows: the count arrives with the first sync that sees the task
    assert payload == {"changed": ["external_id", "open_questions", "stage"]}
    odoo.tasks[0]["name"] = "renamed again in Odoo"
    runner.invoke(main, ["sync", "odoo"])
    assert odoo_tasks(kb_env)["KIO-1001"]["title"].startswith("KIO-1001 the 2,906 parts")
    # the verifier's second step: a migrated item promoted to a key outside the result set
    assert runner.invoke(main, ["promote", "251", "KIO-9999"]).exit_code == 0
    second = runner.invoke(main, ["sync", "odoo"])
    assert second.output.splitlines() == [
        "odoo: 1 open tasks, 0 new, 0 updated, 0 closed",
        "1 untracked odoo records (not in the result set): 251",
    ]
    again = odoo_tasks(kb_env)
    assert again["KIO-9999"]["kinds"] == ["created", "promoted"]
    assert "done_at" not in again["KIO-9999"]


def test_two_records_on_one_odoo_id_are_both_kept_in_sync(kb_env, odoo: FakeOdoo) -> None:
    """The live state.md shares three Odoo ids between two items each: external_id is not unique."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    ids = [
        json.loads(
            runner.invoke(
                main,
                [
                    "--json",
                    "add",
                    title,
                    "--scope",
                    "proj",
                    "--tag",
                    "demo",
                    "--source",
                    "odoo",
                    "--external-id",
                    "33052",
                ],
            ).stdout
        )["id"]
        for title in ("first angle on the ticket", "second angle on the ticket")
    ]
    odoo.tasks = [
        dict(TASKS[0], id=33052, key="KIO-1500", name="Shared ticket", date_deadline="2026-10-01")
    ]
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "odoo: 1 open tasks, 0 new, 2 updated, 0 closed"
    tasks = [
        present(r)
        for r in kb_env.sql(
            "SELECT * FROM records WHERE kind = 'task' AND source = 'odoo' ORDER BY id"
        )
    ]
    assert [t["id"] for t in tasks] == ids  # no third record
    for t, title in zip(
        tasks, ("first angle on the ticket", "second angle on the ticket"), strict=True
    ):
        assert t["external_id"] == "KIO-1500"
        assert t["sched"] == "soft" and str(t["due"]) == "2026-10-01"
        assert t["stage"] == "In Progress"
        assert t["title"] == title  # added by hand, not by the sync: the title is yours
        assert t["synced_at"] is not None
    odoo.tasks = []
    gone = runner.invoke(main, ["sync", "odoo"])
    assert gone.output.strip() == "odoo: 0 open tasks, 0 new, 0 updated, 2 closed"
    closed = odoo_tasks(kb_env)  # keyed by external_id: both share KIO-1500, take the raw rows
    assert (
        kb_env.value(
            "SELECT count(*) FROM records WHERE kind = 'task' AND source = 'odoo' "
            "AND done_at IS NOT NULL"
        )
        == 2
    )
    assert len(closed) == 1


def test_long_names_are_truncated_and_bad_rows_skipped(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    odoo.tasks = [
        dict(TASKS[0], name="x" * 129),
        dict(TASKS[1], id=104, key="KIO-1704", date_assign=False, create_date=False),
    ]
    result = CliRunner().invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        "odoo: 2 open tasks, 1 new, 0 updated, 0 closed, "
        "skipped rows: 104 (no date_assign and no create_date)"
    )
    tasks = odoo_tasks(kb_env)
    assert list(tasks) == ["KIO-1700"]
    assert len(tasks["KIO-1700"]["title"]) == 120
    assert tasks["KIO-1700"]["title"].startswith("KIO-1700 xxx")
    assert meta(kb_env)["ok"] is True and meta(kb_env)["count"] == 2


def test_a_row_skipped_later_keeps_its_record_open_and_blocking(kb_env, odoo: FakeOdoo) -> None:
    """Odoo still lists a task whose row the mapping rejects: its record is neither refreshed
    nor closed as gone from Odoo, so the task it blocks stays blocked."""
    odoo.tasks = [dict(TASKS[0], depend_on_ids=[102]), dict(TASKS[1])]
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    blocked = odoo_tasks(kb_env)["KIO-1700"]["id"]
    assert "blocked by" in kb_json(runner, "show", str(blocked))["urgency"]["reason"]
    odoo.tasks[1].update(date_assign=False, create_date=False, stage_id=[4, "Review"])
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.output.strip() == (
        "odoo: 2 open tasks, 0 new, 0 updated, 0 closed, "
        "skipped rows: 102 (no date_assign and no create_date)"
    )
    skipped = odoo_tasks(kb_env)["KIO-1701"]
    assert "done_at" not in skipped and skipped["kinds"] == ["created"]
    assert skipped["stage"] == "To Do"  # not refreshed either
    assert "blocked by" in kb_json(runner, "show", str(blocked))["urgency"]["reason"]


def test_a_failure_inside_the_write_still_records_meta(kb_env, odoo: FakeOdoo, monkeypatch) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    first = runner.invoke(main, ["sync", "odoo"])
    assert first.exit_code == 0, first.output
    assert meta(kb_env)["count"] == 3

    def boom(*_args, **_kwargs):
        raise ValueError("boom")

    # a nested context: undoing the shared monkeypatch would also drop kb_env's KB_CONFIG
    # and point the CLI at the live ~/.config/kb/config.toml
    with pytest.MonkeyPatch.context() as inner:
        inner.setattr(sync_odoo, "upsert", boom)
        result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0
    assert result.stderr.strip() == "kb sync odoo: boom"
    state = meta(kb_env)
    assert (state["ok"], state["error"], state["count"]) == (False, "boom", 3)
    assert sync_odoo.upsert is not boom
    assert os.environ["KB_CONFIG"] == str(kb_env.config_file)

    configure(kb_env, "http://127.0.0.1:1")  # a transport failure before any row: count kept
    down = runner.invoke(main, ["sync", "odoo"])
    assert down.exit_code == 0
    state = meta(kb_env)
    assert state["ok"] is False and state["count"] == 3
    assert os.environ["KB_CONFIG"] == str(kb_env.config_file)
    assert Path(os.environ["KB_CONFIG"]).is_relative_to(kb_env.home)


def test_password_file_must_be_private(kb_env, odoo: FakeOdoo) -> None:
    auth = configure(kb_env, odoo.url)
    auth.chmod(0o640)
    result = CliRunner().invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0
    assert result.stderr.strip() == (
        f"kb sync odoo: password file {auth} must be mode 0600 or 0400, is 0640"
    )
    assert odoo.calls == []
    assert meta(kb_env)["ok"] is False
    auth.chmod(0o400)
    accepted = CliRunner().invoke(main, ["sync", "odoo"])
    assert accepted.exit_code == 0, accepted.output
    assert accepted.output.startswith("odoo: 3 open tasks")


def test_unchanged_rows_leave_updated_at_alone_and_local_done_is_reopened(
    kb_env, odoo: FakeOdoo
) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    runner.invoke(main, ["sync", "odoo"])
    before = {k: (v["updated_at"], v["synced_at"]) for k, v in odoo_tasks(kb_env).items()}
    runner.invoke(main, ["sync", "odoo"])
    after = odoo_tasks(kb_env)
    for key, (updated, synced) in before.items():
        assert after[key]["updated_at"] == updated  # nothing changed: not touched
        assert after[key]["synced_at"] > synced  # but seen again
    # kb done on an Odoo task does not stick while Odoo keeps it open
    first = after["KIO-1700"]["id"]
    runner.invoke(main, ["done", str(first)])
    assert odoo_tasks(kb_env)["KIO-1700"].get("done_at") is not None
    runner.invoke(main, ["sync", "odoo"])
    reopened = odoo_tasks(kb_env)["KIO-1700"]
    assert "done_at" not in reopened
    assert reopened["kinds"][-1] == "synced"


def test_two_syncs_at_once_make_one_task_each(kb_env, odoo: FakeOdoo, monkeypatch) -> None:
    configure(kb_env, odoo.url)
    at_once(monkeypatch, sync_odoo, "read_held", "sync", "odoo")
    made = kb_env.sql("SELECT external_id FROM records WHERE source = 'odoo' ORDER BY id")
    assert sorted(r["external_id"] for r in made) == ["103", "KIO-1700", "KIO-1701"]


def test_a_sync_reads_kb_once_and_the_long_parts_of_named_tasks_only(
    kb_env, odoo: FakeOdoo
) -> None:
    """A scope keeps every task it ever closed, and the database may be behind a slow network."""
    for task in odoo.tasks:
        task["brief"] = f"the brief of {task['id']}"
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    gone = odoo.tasks.pop(0)
    assert "1 closed" in runner.invoke(main, ["sync", "odoo"]).output
    held = odoo_tasks(kb_env)
    closed, every = held["KIO-1700"]["id"], {r["id"] for r in held.values()}

    reads: list[tuple[str, list[dict[str, Any]]]] = []
    real = db.Tx.all

    def spy(self, query, params=None):
        rows = real(self, query, params)
        reads.append((query if isinstance(query, str) else query.as_string(None), rows))
        return rows

    with pytest.MonkeyPatch.context() as inner:
        inner.setattr(db.Tx, "all", spy)
        assert "0 updated, 0 closed" in runner.invoke(main, ["sync", "odoo"]).output
    tasks = [r for text, rows in reads if "kind = 'task' AND source = 'odoo'" in text for r in rows]
    assert sorted(r["id"] for r in tasks) == sorted(every)
    assert [r["id"] for r in tasks if "brief" not in r] == [closed]
    [events] = [rows for text, rows in reads if "SELECT * FROM events" in text]
    assert {r["record_id"] for r in events} == every - {closed}

    # back in Odoo, its brief is read again: a dry run names only what changed
    odoo.tasks.insert(0, gone)
    again = runner.invoke(main, ["sync", "odoo", "--dry-run"]).output
    assert "1 updated" in again and "reopened" in again and "brief" not in again


def test_assignee_login_resolves_the_uid_the_tasks_are_filtered_on(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url, assignee="dev")
    runner = CliRunner()
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "odoo: 3 open tasks, 3 new, 0 updated, 0 closed"
    login, users, _fields, search, *_ = odoo.calls
    assert login["method"] == "login"
    assert users["args"][3:6] == ["res.users", "search_read", [[["login", "=", "dev"]]]]
    assert users["args"][6] == {"fields": ["id"], "limit": 1}
    assert search["args"][5][0][0] == ["user_ids", "in", [42]]  # the resolved id, not the RPC uid

    configure(kb_env, odoo.url, assignee="nobody")
    missing = runner.invoke(main, ["sync", "odoo"])
    assert missing.exit_code == 0
    assert missing.stderr.strip() == "kb sync odoo: assignee 'nobody' not found in res.users"
    assert meta(kb_env)["ok"] is False
    assert odoo.calls[-1]["args"][3] == "res.users"  # no task query after the failed lookup


def test_untracked_list_is_capped_and_printed_only_when_it_changes(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    ids = []
    for n in range(10):
        rec = json.loads(
            runner.invoke(
                main,
                [
                    "--json",
                    "add",
                    f"old {n}",
                    "--scope",
                    "proj",
                    "--tag",
                    "demo",
                    "--source",
                    "odoo",
                    "--external-id",
                    f"OLD-{n}",
                ],
            ).stdout
        )
        ids.append(rec["id"])
    first = runner.invoke(main, ["sync", "odoo"])
    assert first.output.splitlines()[1] == (
        "10 untracked odoo records (not in the result set): "
        + ", ".join(str(i) for i in ids[:8])
        + ", … and 2 more (kb show <id>)"
    )
    assert meta(kb_env)["untracked"] == 10
    second = runner.invoke(main, ["sync", "odoo"])
    assert second.output.splitlines() == ["odoo: 3 open tasks, 0 new, 0 updated, 0 closed"]
    runner.invoke(main, ["archive", str(ids[0]), "--reason", "gone"])
    third = runner.invoke(main, ["sync", "odoo"])
    assert third.output.splitlines()[1].startswith("9 untracked odoo records")


def test_odoo_without_project_key_files_tasks_under_their_id(kb_env, odoo: FakeOdoo) -> None:
    # asking a keyless Odoo for "key" fails the whole search_read
    odoo.missing.add("key")
    configure(kb_env, odoo.url)
    result = CliRunner().invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "odoo: 3 open tasks, 3 new, 0 updated, 0 closed"
    search = odoo.calls[2]
    assert search["args"][6] == {"fields": [f for f in READ_ALL if f != "key"]}
    tasks = odoo_tasks(kb_env)
    assert sorted(tasks) == ["101", "102", "103"]
    assert tasks["101"]["title"] == "101 First task"


def test_an_odoo_without_the_agent_layer_syncs_as_before(kb_env, odoo: FakeOdoo) -> None:
    """No modules, type, links, estimate, brief or question rows: the seven fields of old."""
    odoo.missing = set(sync_odoo.OPTIONAL_FIELDS) - {"key"}
    odoo.tasks[0].update(brief="never asked for", module_names="demo", task_type="bug")
    configure(kb_env, odoo.url)
    runner = CliRunner()
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "odoo: 3 open tasks, 3 new, 0 updated, 0 closed"
    _login, _fields, search, *project = odoo.calls  # no question rows asked for
    assert [c["args"][3] for c in project] == ["project.project"] * 2
    assert search["args"][6] == {"fields": [*sync_odoo.TASK_FIELDS, "key"]}
    first = odoo_tasks(kb_env)["KIO-1700"]
    assert first["tags"] == []
    for name in ("brief", "estimate", "open_questions"):
        assert name not in first
    again = runner.invoke(main, ["sync", "odoo"])
    assert again.output.strip() == "odoo: 3 open tasks, 0 new, 0 updated, 0 closed"


def kb_json(runner: CliRunner, *args: str) -> Any:
    result = runner.invoke(main, ["--json", *args])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_modules_and_type_become_tags_that_follow_odoo(kb_env, odoo: FakeOdoo) -> None:
    """A module with an area of the same name tags the task, one without is skipped; bug and
    feature are the only task types with a kb type tag; tags added by hand are never removed."""
    odoo.tasks[0].update(module_names="demo, sale_stock", task_type="bug")
    odoo.tasks[1].update(module_names=False, task_type="improvement")
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    tasks = odoo_tasks(kb_env)
    first, second = tasks["KIO-1700"], tasks["KIO-1701"]
    assert first["tags"] == ["demo", "bug"]
    assert second["tags"] == []  # no module: no area, as before
    context = kb_json(runner, "context", str(first["id"]), "--scope", "proj")
    assert (context["areas"], context["types"]) == (["demo"], ["bug"])
    # by hand: an area on the first, the module's own area on the second
    assert runner.invoke(main, ["edit", str(first["id"]), "--tag", "tooling"]).exit_code == 0
    assert runner.invoke(main, ["edit", str(second["id"]), "--tag", "demo"]).exit_code == 0
    odoo.tasks[0].update(module_names="sale_stock", task_type="feature")
    odoo.tasks[1].update(module_names="demo")  # the second has demo already, by hand
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.output.strip() == "odoo: 3 open tasks, 0 new, 1 updated, 0 closed"
    tasks = odoo_tasks(kb_env)
    assert tasks["KIO-1700"]["tags"] == ["tooling", "feature"]
    assert tasks["KIO-1701"]["tags"] == ["demo"]
    # Odoo drops the module again: the area the user gave the task by hand stays
    odoo.tasks[1].update(module_names=False)
    runner.invoke(main, ["sync", "odoo"])
    assert odoo_tasks(kb_env)["KIO-1701"]["tags"] == ["demo"]
    # a tag from Odoo the user took off comes back: Odoo still names the module
    runner.invoke(main, ["edit", str(first["id"]), "--untag", "feature"])
    runner.invoke(main, ["sync", "odoo"])
    assert odoo_tasks(kb_env)["KIO-1700"]["tags"] == ["tooling", "feature"]
    # retagging is not authorship: the title still follows Odoo
    odoo.tasks[0]["name"] = "First task, renamed"
    runner.invoke(main, ["sync", "odoo"])
    assert odoo_tasks(kb_env)["KIO-1700"]["title"] == "KIO-1700 First task, renamed"


PARENT = {
    "id": 201,
    "key": "KIO-1800",
    "name": "The parent",
    "stage_id": [2, "To Do"],
    "date_assign": "2026-09-01 01:00:00",
    "date_deadline": False,
    "create_date": "2026-09-01 01:00:00",
}
CHILD = dict(
    PARENT,
    id=202,
    key="KIO-1801",
    name="The child",
    date_deadline="2026-09-15",  # T-1 on 2026-09-14: loud, unless blocked
    parent_id=[201, "KIO-1800 The parent"],
    depend_on_ids=[203, 999],  # 999 is not one of my open tasks: no record, no link
)
BLOCKER = dict(PARENT, id=203, key="KIO-1802", name="The blocker")


def links(kb_env) -> list[tuple[str, str, str, str | None]]:
    rows = kb_env.sql(
        "SELECT a.external_id AS a, l.type AS t, b.external_id AS b, l.origin FROM links l "
        "JOIN records a ON a.id = l.a JOIN records b ON b.id = l.b "
        "WHERE l.type IN ('BLOCKS', 'PART_OF') ORDER BY a, t, b"
    )
    return [(r["a"], r["t"], r["b"], r["origin"]) for r in rows]


def test_parent_and_blockers_become_links_and_a_blocked_task_waits(kb_env, odoo: FakeOdoo) -> None:
    odoo.tasks = [dict(PARENT), dict(CHILD), dict(BLOCKER)]
    configure(kb_env, odoo.url)
    runner = CliRunner()
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert links(kb_env) == [
        ("KIO-1801", "PART_OF", "KIO-1800", "odoo-sync"),
        ("KIO-1802", "BLOCKS", "KIO-1801", "odoo-sync"),
    ]
    tasks = odoo_tasks(kb_env)
    child, blocker = tasks["KIO-1801"]["id"], tasks["KIO-1802"]["id"]
    # blocked: silent, so today and next leave it out; next --all says why
    assert "KIO-1801" not in runner.invoke(main, ["today", "--scope", "proj"]).output
    assert "KIO-1801" not in runner.invoke(main, ["next", "--scope", "proj"]).output
    listed = runner.invoke(main, ["next", "--all", "--scope", "proj"]).output
    assert f"[{child}] L0 silent  KIO-1801 The child  · blocked by [{blocker}]" in listed
    why = runner.invoke(main, ["why", str(child)]).output.splitlines()
    assert f"blocked by: [{blocker}]" in why
    assert why[-1] == f"result: L0 silent — blocked by [{blocker}]"
    shown = kb_json(runner, "show", str(child))
    assert shown["urgency"]["reason"] == f"blocked by [{blocker}]"
    # unchanged links are not rewritten
    again = runner.invoke(main, ["sync", "odoo"])
    assert again.output.strip() == "odoo: 3 open tasks, 0 new, 0 updated, 0 closed"
    # the blocker closes in Odoo: its record is done and blocks no more; the edge stays, as
    # the sync cannot tell a dependency dropped from a blocker gone from my open tasks
    odoo.tasks = [dict(PARENT), dict(CHILD)]
    closed = runner.invoke(main, ["sync", "odoo"])
    assert closed.output.strip() == "odoo: 2 open tasks, 0 new, 0 updated, 1 closed"
    assert ("KIO-1802", "BLOCKS", "KIO-1801", "odoo-sync") in links(kb_env)
    today = runner.invoke(main, ["today", "--scope", "proj"]).output
    assert f"[{child}] L3 loud  KIO-1801 The child  · T-1" in today
    # Odoo drops the parent and the dependency: the edges the sync made go, a manual one stays
    manual = kb_json(runner, "add", "Wait for the vendor", "--scope", "proj", "--tag", "demo")
    assert runner.invoke(main, ["link", str(manual["id"]), "BLOCKS", str(child)]).exit_code == 0
    odoo.tasks = [dict(PARENT), dict(CHILD, parent_id=False, depend_on_ids=[]), dict(BLOCKER)]
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.output.strip() == "odoo: 3 open tasks, 0 new, 2 updated, 0 closed"
    assert links(kb_env) == [(None, "BLOCKS", "KIO-1801", None)]
    log = kb_json(runner, "log", str(child))["events"][0]
    assert log["kind"] == "synced"
    assert log["payload"] == {
        "changed": ["links"],
        "links": [f"-BLOCKS <- [{blocker}]", f"-PART_OF -> [{tasks['KIO-1800']['id']}]"],
    }
    # the manual blocker is open: the child waits again
    assert "KIO-1801" not in runner.invoke(main, ["today", "--scope", "proj"]).output


def test_brief_estimate_and_open_questions_are_kept_and_refreshed(kb_env, odoo: FakeOdoo) -> None:
    brief = "# KIO-1700 First task\n\nThe widget export loses the split delivery dates.\n"
    odoo.tasks[0].update(brief=brief, planned_hours=6)
    odoo.tasks[1].update(planned_hours=0)  # never estimated
    odoo.questions = [
        {"task_id": 101, "state": "open"},
        {"task_id": 101, "state": "open"},
        {"task_id": 102, "state": "answered"},
    ]
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    tasks = odoo_tasks(kb_env)
    first, second = tasks["KIO-1700"], tasks["KIO-1701"]
    assert (first["brief"], first["estimate"], first["open_questions"]) == (brief, 6.0, 2)
    assert first["body"].endswith("/web#id=101&model=project.task&view_type=form")
    assert "brief" not in second and "estimate" not in second
    assert second["open_questions"] == 0
    shown = runner.invoke(main, ["show", str(first["id"])]).output.splitlines()
    assert "estimate: 6h  open questions: 2" in shown
    assert shown[shown.index("brief:") + 1 :][:3] == [
        "# KIO-1700 First task",
        "",
        "The widget export loses the split delivery dates.",
    ]
    found = kb_json(runner, "search", "split delivery", "--scope", "proj")
    assert [r["id"] for r in found["hits"]] == [first["id"]]
    # the body is the user's: a note appended to it stays; the brief follows Odoo
    runner.invoke(main, ["append", str(first["id"]), "my note"])
    runner.invoke(main, ["edit", str(first["id"]), "--title", "My own title"])
    odoo.tasks[0].update(brief=brief + "\n## Questions\n\nWhich dates?\n", planned_hours=7.5)
    odoo.questions[0]["state"] = "answered"
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.output.strip() == "odoo: 3 open tasks, 0 new, 1 updated, 0 closed"
    first = odoo_tasks(kb_env)["KIO-1700"]
    assert first["brief"].endswith("Which dates?\n")
    assert (first["estimate"], first["open_questions"]) == (7.5, 1)
    assert first["title"] == "My own title"
    assert first["body"].endswith("**2026-09-14:** my note")
    log = kb_json(runner, "log", str(first["id"]))["events"][0]
    assert log["payload"] == {"changed": ["brief", "estimate", "open_questions"]}
    # the task leaves Odoo's brief field behind: the copy goes too
    odoo.tasks[0]["brief"] = False
    runner.invoke(main, ["sync", "odoo"])
    assert "brief" not in odoo_tasks(kb_env)["KIO-1700"]


def test_a_brief_does_not_rank_the_duplicate_candidates(kb_env, odoo: FakeOdoo) -> None:
    """kb add takes the search's top candidates, then decides on titles and summaries: a brief full
    of the same words must not push the closer record out of them. One candidate makes the
    ranking visible: the brief alone would put the synced task first."""
    title = "Widget split delivery dates"
    odoo.tasks = [dict(TASKS[1], name=title, brief="widget split delivery dates " * 40)]
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    args = ["add", title, "--scope", "proj", "--tag", "demo"]
    thread = kb_json(runner, *args, "--distinct")
    with pytest.MonkeyPatch.context() as inner:
        inner.setattr(similar, "CANDIDATES", 1)
        again = runner.invoke(main, args)
    assert again.exit_code == 5, again.output
    assert again.stderr.splitlines()[0] == f"similar: [{thread['id']}] task {title}"


def test_dry_run_prints_what_would_change_and_writes_nothing(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    planned = runner.invoke(main, ["sync", "odoo", "--dry-run"])
    assert planned.exit_code == 0, planned.output
    assert planned.output.splitlines() == [
        "dry run: nothing written",
        "odoo: 3 open tasks, 3 new, 0 updated, 0 closed",
        "new KIO-1700 First task",
        "new KIO-1701 Second task",
        "new 103 Keyless task",
    ]
    assert odoo_tasks(kb_env) == {}
    assert meta(kb_env) is None
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    before = odoo_tasks(kb_env)
    stamp = meta(kb_env)["at"]
    first = before["KIO-1700"]["id"]
    odoo.tasks = [
        dict(
            TASKS[0],
            stage_id=[4, "Review"],
            module_names="demo",
            task_type="feature",
            planned_hours=3,
            brief="# KIO-1700 First task\n",
        ),
        dict(TASKS[2]),
    ]
    odoo.questions = [{"task_id": 101, "state": "open"}]
    planned = runner.invoke(main, ["sync", "odoo", "--dry-run"])
    assert planned.output.splitlines() == [
        "dry run: nothing written",
        "odoo: 2 open tasks, 0 new, 1 updated, 1 closed",
        f"[{first}] KIO-1700: stage In Progress -> Review; tags +demo +feature; "
        "brief added (22 chars); estimate - -> 3h; open questions 0 -> 1",
        f"[{before['KIO-1701']['id']}] KIO-1701: closed in Odoo",
    ]
    assert odoo_tasks(kb_env) == before
    assert meta(kb_env)["at"] == stamp
    as_json = kb_json(runner, "sync", "odoo", "--dry-run")
    assert as_json["dry_run"] is True and as_json["updated"] == [first]
    assert odoo_tasks(kb_env) == before


def test_a_new_ticket_like_an_open_thread_gets_one_duplicate_hint(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()

    def add(title: str, *extra: str) -> int:
        args = ["--json", "add", title, "--scope", "proj", "--tag", "demo", *extra]
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)["id"]

    # the thread a ticket was filed for, never promoted: the sync brings the ticket in again
    odoo.tasks[1]["name"] = "Keep the widget dates on a split order"
    thread = add("Keep the widget dates on a split order")
    # an Odoo task is the ticket itself: never the "old" side of the hint
    add(
        "Keep the widget dates on a split order",
        "--source",
        "odoo",
        "--external-id",
        "KIO-1009",
        "--distinct",
    )
    add("Unrelated chore")
    first = runner.invoke(main, ["sync", "odoo"])
    assert first.exit_code == 0, first.output
    new = odoo_tasks(kb_env)["KIO-1701"]["id"]
    hints = [line for line in first.output.splitlines() if line.startswith("possible")]
    title = "Keep the widget dates on a split order"
    assert hints == [
        f"possible duplicate: [{new}] KIO-1701 {title} ~ [{thread}] {title}: "
        f"kb promote {thread} KIO-1701, then kb merge {new} {thread}"
    ]
    # once: the record exists now, the next run says nothing about it
    second = runner.invoke(main, ["--json", "sync", "odoo"])
    assert json.loads(second.stdout)["possible_duplicates"] == []


def test_the_hint_skips_done_threads_and_other_scopes(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    done = json.loads(
        runner.invoke(
            main, ["--json", "add", "First task", "--scope", "proj", "--tag", "demo"]
        ).stdout
    )["id"]
    runner.invoke(main, ["done", str(done)])
    runner.invoke(main, ["add", "Keyless task", "--scope", "personal"])
    result = runner.invoke(main, ["--json", "sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["possible_duplicates"] == []


def test_tagging_a_synced_task_keeps_its_title_following_odoo(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    runner.invoke(main, ["sync", "odoo"])
    rid = str(odoo_tasks(kb_env)["KIO-1700"]["id"])
    tagged = runner.invoke(main, ["edit", rid, "--tag", "demo"])
    assert tagged.exit_code == 0, tagged.output
    odoo.tasks[0]["name"] = "First task, renamed"
    runner.invoke(main, ["sync", "odoo"])
    assert odoo_tasks(kb_env)["KIO-1700"]["title"] == "KIO-1700 First task, renamed"
    runner.invoke(main, ["edit", rid, "--summary", "mine now"])
    odoo.tasks[0]["name"] = "First task, renamed twice"
    runner.invoke(main, ["sync", "odoo"])
    assert odoo_tasks(kb_env)["KIO-1700"]["title"] == "KIO-1700 First task, renamed"


def test_a_dry_run_names_new_records_by_key_never_by_id(kb_env, odoo: FakeOdoo) -> None:
    """The records a dry run would create are rolled back with their ids, and the next write
    hands those ids out again: an id printed for one could name another record by then."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    odoo.tasks = [dict(CHILD, parent_id=False, depend_on_ids=[])]
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    child = odoo_tasks(kb_env)["KIO-1801"]["id"]
    title = "Unblock the widget export"
    thread = kb_json(runner, "add", title, "--scope", "proj", "--tag", "demo")
    odoo.tasks = [dict(CHILD, parent_id=False, depend_on_ids=[203]), dict(BLOCKER, name=title)]
    planned = runner.invoke(main, ["sync", "odoo", "--dry-run"])
    assert planned.exit_code == 0, planned.output
    assert planned.output.splitlines() == [
        "dry run: nothing written",
        "odoo: 2 open tasks, 1 new, 1 updated, 0 closed",
        f"new KIO-1802 {title}",
        f"[{child}] KIO-1801: +BLOCKS <- [new KIO-1802]",
        f"possible duplicate: new KIO-1802 {title} ~ [{thread['id']}] {title}: "
        f"kb promote {thread['id']} KIO-1802 before a real sync creates it",
    ]
    data = kb_json(runner, "sync", "odoo", "--dry-run")
    assert data["created"] == ["KIO-1802"]
    assert [(c["id"], c["key"], c["kind"]) for c in data["changes"]] == [
        (None, "KIO-1802", "new"),
        (child, "KIO-1801", "updated"),
    ]
    assert [(d["new"], d["old"]) for d in data["possible_duplicates"]] == [
        ("KIO-1802", thread["id"])
    ]
    assert sorted(odoo_tasks(kb_env)) == ["KIO-1801"]


# --- several sources --------------------------------------------------------------------


@pytest.fixture
def warehouse() -> Iterator[FakeOdoo]:
    """A second Odoo, without project_key: its tasks are filed under the same numeric ids as
    the first one's (101, 102, 103), one of them (103) under the very external_id."""
    yield from fake_server(
        FakeOdoo(tasks=[dict(t) for t in TASKS], missing={"key", sync_odoo.DECISIONS_MARKER})
    )


def two_sources(kb_env, work: str, wh: str, *, wh_enabled: bool = True) -> Path:
    """`work` bound to `proj`, `wh` (its own password file) to `other`; returns other's path."""
    other = kb_env.home / "other"
    other.mkdir(exist_ok=True)
    write_sources(
        kb_env,
        source_table("work", work, write_auth(kb_env.home / "odoo-auth", "secret")),
        source_table(
            "wh",
            wh,
            write_auth(kb_env.home / "odoo-auth-wh", "secret"),
            scope="other",
            enabled=wh_enabled,
        ),
        scopes={"other": other},
    )
    return other


def test_a_source_never_matches_closes_or_reports_another_ones_records(
    kb_env, odoo: FakeOdoo, warehouse: FakeOdoo, monkeypatch
) -> None:
    other = two_sources(kb_env, odoo.url, warehouse.url)
    runner = CliRunner()
    monkeypatch.chdir(other)
    first = runner.invoke(main, ["sync", "odoo"])
    assert first.exit_code == 0, first.output
    assert first.output.strip() == "odoo (wh): 3 open tasks, 3 new, 0 updated, 0 closed"
    wh_before = odoo_tasks(kb_env, "other")
    assert sorted(wh_before) == ["101", "102", "103"]
    # a ticket promoted in the other scope: wh's to report, never work's
    mine = kb_json(runner, "add", "Count the pallets", "--scope", "other", "--tag", "tooling")["id"]
    assert runner.invoke(main, ["promote", str(mine), "WH-77"]).exit_code == 0

    monkeypatch.chdir(kb_env.proj)
    # 101 and 103 are external_ids in `other` too: a sync of every scope would take them over
    second = runner.invoke(main, ["sync", "odoo"])
    assert second.exit_code == 0, second.output
    assert second.output.splitlines() == ["odoo (work): 3 open tasks, 3 new, 0 updated, 0 closed"]
    work = odoo_tasks(kb_env, "proj")
    assert sorted(work) == ["103", "KIO-1700", "KIO-1701"]
    assert work["KIO-1700"]["body"] == f"{odoo.url}/web#id=101&model=project.task&view_type=form"
    assert work["103"]["body"].startswith(odoo.url)
    unchanged = {k: v for k, v in odoo_tasks(kb_env, "other").items() if k != "WH-77"}
    assert unchanged == wh_before

    # every task leaves work's Odoo: its three records close, wh's stay open
    odoo.tasks = odoo.tasks[:1]
    assert "2 closed" in runner.invoke(main, ["sync", "odoo"]).output
    odoo.tasks = []
    gone = runner.invoke(main, ["sync", "odoo"])
    assert gone.output.splitlines() == ["odoo (work): 0 open tasks, 0 new, 0 updated, 1 closed"]
    assert all(t.get("done_at") is not None for t in odoo_tasks(kb_env, "proj").values())
    after = odoo_tasks(kb_env, "other")
    assert all("done_at" not in t for t in after.values())
    assert {k: v for k, v in after.items() if k != "WH-77"} == wh_before

    monkeypatch.chdir(other)
    again = runner.invoke(main, ["sync", "odoo"])
    assert again.output.splitlines() == [
        "odoo (wh): 3 open tasks, 0 new, 0 updated, 0 closed",
        f"1 untracked odoo records (not in the result set): {mine}",
    ]
    assert meta(kb_env, "wh")["untracked"] == 1
    assert meta(kb_env, "work")["untracked"] == 0


def test_colliding_odoo_ids_of_two_servers_stay_apart(
    kb_env, odoo: FakeOdoo, warehouse: FakeOdoo
) -> None:
    """Both servers have a task 101 (and a keyless 103): each source keeps its own records."""
    odoo.missing.add("key")
    two_sources(kb_env, odoo.url, warehouse.url)
    runner = CliRunner()
    result = runner.invoke(main, ["sync", "odoo", "--all"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "odoo (work): 3 open tasks, 3 new, 0 updated, 0 closed",
        "odoo (wh): 3 open tasks, 3 new, 0 updated, 0 closed",
    ]
    work, wh = odoo_tasks(kb_env, "proj"), odoo_tasks(kb_env, "other")
    assert sorted(work) == sorted(wh) == ["101", "102", "103"]
    assert {t["id"] for t in work.values()}.isdisjoint(t["id"] for t in wh.values())
    assert work["101"]["body"].startswith(odoo.url)
    assert wh["101"]["body"].startswith(warehouse.url)
    # the second server renames its 101: only its own record follows
    warehouse.tasks[0]["name"] = "Renamed in the warehouse"
    again = runner.invoke(main, ["sync", "odoo", "--all"])
    assert again.output.splitlines() == [
        "odoo (work): 3 open tasks, 0 new, 0 updated, 0 closed",
        "odoo (wh): 3 open tasks, 0 new, 1 updated, 0 closed",
    ]
    assert odoo_tasks(kb_env, "other")["101"]["title"] == "101 Renamed in the warehouse"
    assert odoo_tasks(kb_env, "proj")["101"]["title"] == "101 First task"


def test_each_source_has_its_own_status_and_today_shows_its_scopes(
    kb_env, warehouse: FakeOdoo, monkeypatch
) -> None:
    two_sources(kb_env, "http://127.0.0.1:1", warehouse.url)  # work's server is down
    runner = CliRunner()
    result = runner.invoke(main, ["sync", "odoo", "--all"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "odoo (wh): 3 open tasks, 3 new, 0 updated, 0 closed\n"
    assert result.stderr.startswith("kb sync odoo (work): http://127.0.0.1:1:")
    assert meta(kb_env, "work")["ok"] is False
    assert (meta(kb_env, "wh")["ok"], meta(kb_env, "wh")["count"]) == (True, 3)
    assert meta(kb_env, None) is None

    proj = runner.invoke(main, ["today", "--scope", "proj"]).output.splitlines()
    assert proj[1].startswith("Odoo (work): sync failed at ")
    assert "127.0.0.1:1" in proj[1]
    assert runner.invoke(main, ["today"]).output.splitlines()[1] == proj[1]  # the cwd is proj
    other = runner.invoke(main, ["today", "--scope", "other"]).output
    assert "Odoo" not in other
    as_json = kb_json(runner, "today", "--scope", "other")
    assert (as_json["odoo"]["source"], as_json["odoo"]["ok"]) == ("wh", True)
    assert [s["source"] for s in as_json["odoo_sources"]] == ["wh"]
    assert kb_json(runner, "today", "--scope", "proj")["odoo"]["ok"] is False
    assert kb_json(runner, "today", "--scope", "global")["odoo"] is None

    # outside every scope the view is all of them: every source speaks
    monkeypatch.chdir(kb_env.home)
    everything = runner.invoke(main, ["today"]).output.splitlines()
    assert everything[0] == "kb today 2026-09-14 (all)"
    assert [line.split(":")[0] for line in everything if line.startswith("Odoo")] == ["Odoo (work)"]
    whole = kb_json(runner, "today")
    assert whole["odoo"] is None  # two sources: no one status
    assert {s["source"]: s["ok"] for s in whole["odoo_sources"]} == {"work": False, "wh": True}


def test_a_plain_sync_takes_the_source_of_the_cwd_scope(
    kb_env, odoo: FakeOdoo, warehouse: FakeOdoo, monkeypatch
) -> None:
    other = two_sources(kb_env, odoo.url, warehouse.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0  # from proj
    assert odoo.calls and warehouse.calls == []
    calls = len(odoo.calls)
    (other / "sub").mkdir()
    monkeypatch.chdir(other / "sub")
    data = kb_json(runner, "sync", "odoo")
    assert (data["source"], data["scope"], data["count"]) == ("wh", "other", 3)
    assert len(odoo.calls) == calls and warehouse.calls
    # --scope picks a source from anywhere
    monkeypatch.chdir(kb_env.home)
    named = runner.invoke(main, ["sync", "odoo", "--scope", "proj"])
    assert named.output.strip() == "odoo (work): 3 open tasks, 0 new, 0 updated, 0 closed"
    assert len(odoo.calls) > calls


def test_a_plain_sync_from_any_directory_of_the_scope(kb_env, odoo: FakeOdoo, monkeypatch) -> None:
    """A scope with two directories has its one source, synced from either into the scope."""
    configure(kb_env, odoo.url)
    second = kb_env.home / "proj-next" / "addons"
    second.mkdir(parents=True)
    runner = CliRunner()
    added = runner.invoke(main, ["scope", "add", "proj", str(second.parent)])
    assert added.exit_code == 0, added.output
    monkeypatch.chdir(second)
    assert_first_run(odoo, runner.invoke(main, ["sync", "odoo"]))
    assert len(odoo_tasks(kb_env, "proj")) == 3
    monkeypatch.chdir(kb_env.proj)
    again = runner.invoke(main, ["sync", "odoo"])
    assert again.output.strip() == "odoo: 3 open tasks, 0 new, 0 updated, 0 closed"


def test_no_source_bound_to_the_scope_is_a_silent_no_op(
    kb_env, odoo: FakeOdoo, warehouse: FakeOdoo, monkeypatch
) -> None:
    """The session hook runs a plain sync in every project: one without a source says nothing."""
    other = two_sources(kb_env, odoo.url, warehouse.url, wh_enabled=False)
    runner = CliRunner()
    for cwd in (kb_env.home, other):  # outside every scope; a scope whose source is disabled
        monkeypatch.chdir(cwd)
        for args in (["sync", "odoo"], ["--json", "sync", "odoo"], ["sync", "odoo", "--dry-run"]):
            result = runner.invoke(main, args)
            assert (result.exit_code, result.stdout, result.stderr) == (0, "", ""), args
    assert odoo.calls == [] and warehouse.calls == []
    assert meta(kb_env, "work") is None and meta(kb_env, "wh") is None
    # asked for by name, the missing source is worth a line
    named = runner.invoke(main, ["sync", "odoo", "--scope", "other"])
    assert (named.exit_code, named.stdout) == (0, "")
    assert named.stderr == "kb sync odoo: no enabled source has the scope 'other'\n"
    both = runner.invoke(main, ["sync", "odoo", "--all", "--scope", "proj"])
    assert both.exit_code == 2
    assert "--all and --scope are exclusive" in both.output
    assert runner.invoke(main, ["sync", "odoo", "--scope", "nowhere"]).exit_code == 2


def test_all_syncs_every_enabled_source_and_one_failure_stops_none(
    kb_env, odoo: FakeOdoo, warehouse: FakeOdoo, monkeypatch
) -> None:
    two_sources(kb_env, odoo.url, warehouse.url)
    (kb_env.home / "odoo-auth").chmod(0o644)  # work fails before any network call
    monkeypatch.chdir(kb_env.home)
    runner = CliRunner()
    planned = runner.invoke(main, ["sync", "odoo", "--all", "--dry-run"])
    assert planned.exit_code == 0, planned.output
    assert planned.stdout.splitlines() == [
        "dry run: nothing written",
        "odoo (wh): 3 open tasks, 3 new, 0 updated, 0 closed",
        "new 101 First task",
        "new 102 Second task",
        "new 103 Keyless task",
    ]
    assert planned.stderr.startswith("kb sync odoo (work): password file ")
    assert meta(kb_env, "work") is None  # a dry run records nothing, not even a failure
    data = kb_json(runner, "sync", "odoo", "--all")
    work, wh = data["sources"]
    assert work["source"] == "work" and work["scope"] == "proj"
    assert "must be mode 0600 or 0400" in work["error"]
    assert (wh["source"], wh["scope"], len(wh["created"])) == ("wh", "other", 3)
    assert meta(kb_env, "work")["ok"] is False and meta(kb_env, "wh")["ok"] is True
    assert odoo.calls == []
    (kb_env.home / "odoo-auth").chmod(0o600)
    fixed = runner.invoke(main, ["sync", "odoo", "--all"])
    assert fixed.output.splitlines() == [
        "odoo (work): 3 open tasks, 3 new, 0 updated, 0 closed",
        "odoo (wh): 3 open tasks, 0 new, 0 updated, 0 closed",
    ]


def test_a_flat_odoo_table_syncs_as_before_and_takes_its_status_over(
    kb_env, odoo: FakeOdoo
) -> None:
    """A config of old: one [sources.odoo], and the one status record (:Meta {odoo_sync})."""
    auth = write_auth(kb_env.home / "odoo-auth", "secret")
    write_sources(kb_env, source_table(None, "http://127.0.0.1:1", auth))
    set_meta(
        kb_env,
        "odoo_sync",
        at=dt.datetime(2026, 9, 13, 1, tzinfo=dt.UTC),
        ok=False,
        error="old failure",
        count=7,
        untracked=0,
    )
    runner = CliRunner()
    today = runner.invoke(main, ["today"]).output.splitlines()  # from proj
    # a status of old has no ok_at: the failure's time is no copy's
    assert today[1] == (
        "Odoo: sync failed at 2026-09-13 01:00Z, data as of an earlier sync: old failure"
    )
    assert kb_json(runner, "today")["odoo"]["source"] == "default"
    down = runner.invoke(main, ["sync", "odoo"])
    assert down.exit_code == 0
    assert down.stderr.startswith("kb sync odoo: http://127.0.0.1:1:")
    assert meta(kb_env, None) is None  # renamed, not copied
    state = meta(kb_env, "default")
    assert (state["ok"], state["count"], state["untracked"]) == (False, 7, 0)  # counts kept
    assert "127.0.0.1:1" in state["error"]

    write_sources(kb_env, source_table(None, odoo.url, auth))
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "odoo: 3 open tasks, 3 new, 0 updated, 0 closed"
    assert (meta(kb_env, "default")["ok"], meta(kb_env, "default")["count"]) == (True, 3)
    assert sorted(odoo_tasks(kb_env, "proj")) == ["103", "KIO-1700", "KIO-1701"]
    assert "Odoo" not in runner.invoke(main, ["today"]).output


# --- another Odoo ------------------------------------------------------------------------


def move(odoo: FakeOdoo, ids: dict[int, int], project: int) -> None:
    """The same tasks and project in a new database: the keys stay, the ids do not."""
    odoo.tasks = [{**t, "id": ids[t["id"]]} for t in odoo.tasks]
    odoo.projects = {project: odoo.projects[5], 5: {"name": "Another", "key": "OTHER"}}


def reconfigure(kb_env, **values: Any) -> None:
    """Change keys of the one source in the config."""
    lines = kb_env.config_file.read_text().splitlines()
    for key, value in values.items():
        at = max(n for n, line in enumerate(lines) if line.startswith(f"{key} = "))
        lines[at] = f"{key} = {json.dumps(value)}"
    kb_env.config_file.write_text("\n".join(lines) + "\n")


def snapshot(kb_env) -> list[dict[str, Any]]:
    """Every record with its events, to prove that a run wrote nothing."""
    return [
        *kb_env.sql("SELECT * FROM records ORDER BY id"),
        *kb_env.sql("SELECT * FROM events ORDER BY id"),
    ]


def test_tasks_keep_their_records_when_a_new_database_renumbers_them(
    kb_env, odoo: FakeOdoo
) -> None:
    """The key finds the record, never the id: the ids of the new database are the old ids of
    other tasks. The link the sync wrote follows, the text below it stays."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    odoo.tasks = odoo.tasks[:2]
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    before = odoo_tasks(kb_env)
    first, second = before["KIO-1700"], before["KIO-1701"]
    assert runner.invoke(main, ["append", str(second["id"]), "my own line"]).exit_code == 0
    # a record of the old database by its id, which now is the id of KIO-1700
    legacy_task(kb_env, 251, "an old item", external_id="102")
    move(odoo, {101: 102, 102: 101}, project=77)
    reconfigure(kb_env, database="new", project_id=77)

    refused = runner.invoke(main, ["sync", "odoo"])
    assert refused.exit_code == 0 and refused.stdout == ""
    assert "database was prod, is new" in refused.stderr and "project was" not in refused.stderr
    result = runner.invoke(main, ["sync", "odoo", "--new-source"])
    assert result.output.splitlines() == [
        "odoo: 2 open tasks, 0 new, 2 updated, 0 closed",
        "1 untracked odoo records (not in the result set): 251",
    ]
    after = odoo_tasks(kb_env)
    assert (after["KIO-1700"]["id"], after["KIO-1701"]["id"]) == (first["id"], second["id"])
    link = f"{odoo.url}/web#id={{}}&model=project.task&view_type=form"
    assert after["KIO-1700"]["body"] == link.format(102)
    kept = second["body"].replace("id=102", "id=101")
    assert after["KIO-1701"]["body"].startswith(kept + "\n")
    assert after["KIO-1701"]["body"].endswith("my own line")
    assert after["KIO-1700"]["title"] == "KIO-1700 First task"
    assert after["102"]["id"] == 251 and "synced_at" not in after["102"]
    log = kb_json(runner, "log", str(first["id"]))["events"][0]
    assert log["payload"] == {"changed": ["body"]}
    again = runner.invoke(main, ["sync", "odoo"])  # the new source is the source now
    assert again.output.strip() == "odoo: 2 open tasks, 0 new, 0 updated, 0 closed"


def test_a_link_somebody_put_there_is_not_the_sync_s(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    other = f"{odoo.url}/web#id=9&model=project.task&view_type=form"
    mine = kb_json(runner, "add", "See the other one", "--body", other, "--tag", "demo")["id"]
    assert runner.invoke(main, ["promote", str(mine), "KIO-1700"]).exit_code == 0
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    assert odoo_tasks(kb_env)["KIO-1700"]["body"] == other
    theirs = odoo_tasks(kb_env)["KIO-1701"]["id"]
    assert runner.invoke(main, ["edit", str(theirs), "--body", f"see {other}"]).exit_code == 0
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    assert odoo_tasks(kb_env)["KIO-1701"]["body"] == f"see {other}"


def odoo_urls(runner: CliRunner) -> dict[int, str | None]:
    """The link of each open task, as the pane's list reads it; kb show gives the same one."""
    urls = {t["id"]: t["odoo_url"] for t in kb_json(runner, "next", "--all")["tasks"]}
    for rid, url in urls.items():
        assert kb_json(runner, "show", str(rid))["odoo_url"] == url
    return urls


def test_every_task_tracked_in_odoo_has_its_link(kb_env, odoo: FakeOdoo) -> None:
    """A record the sync made, a promoted one whatever its text links to, and one whose link
    somebody edited away; a task that is in no Odoo has none."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    link = f"{odoo.url}/web#id={{}}&model=project.task&view_type=form"
    plain = kb_json(runner, "add", "Not a ticket", "--body", link.format(9), "--tag", "demo")["id"]
    mine = kb_json(runner, "add", "Ship the widget", "--body", link.format(9), "--tag", "demo")
    mine = mine["id"]  # its text names another ticket: the link is its own ticket's
    assert runner.invoke(main, ["promote", str(mine), "KIO-1700"]).exit_code == 0
    assert odoo_urls(runner)[mine] is None  # its id comes with the sync
    odoo.tasks = odoo.tasks[:2]
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    made = odoo_tasks(kb_env)["KIO-1701"]["id"]
    expected = {plain: None, mine: link.format(101), made: link.format(102)}
    assert odoo_urls(runner) == expected
    assert runner.invoke(main, ["edit", str(made), "--body", "my own words"]).exit_code == 0
    assert odoo_urls(runner) == expected

    # tied to another ticket, the old one's link is gone at once
    assert runner.invoke(main, ["promote", str(mine), "KIO-9999"]).exit_code == 0
    assert odoo_urls(runner)[mine] is None


def test_the_odoo_id_of_a_record_from_before_is_filled_in_without_a_change(
    kb_env, odoo: FakeOdoo
) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    kb_env.sql("UPDATE records SET odoo_id = NULL RETURNING id")
    before = odoo_tasks(kb_env)
    again = runner.invoke(main, ["sync", "odoo"])
    assert again.output.splitlines() == ["odoo: 3 open tasks, 0 new, 0 updated, 0 closed"]
    after = odoo_tasks(kb_env)
    for key, rec in before.items():
        assert after[key]["odoo_id"] is not None and "odoo_id" not in rec
        assert after[key]["updated_at"] == rec["updated_at"] and after[key]["kinds"] == rec["kinds"]


def test_a_closed_task_keeps_the_link_of_its_own_odoo_only(kb_env, odoo: FakeOdoo) -> None:
    """Its id may name another task once the Odoo is a new database: the link in the body still
    names the old one, the stored id of a promoted record names nothing."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    mine = kb_json(runner, "add", "Ship the widget", "--body", "plan", "--tag", "demo")["id"]
    assert runner.invoke(main, ["promote", str(mine), "KIO-1700"]).exit_code == 0
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    made = odoo_tasks(kb_env)["KIO-1701"]["id"]
    odoo.tasks = [t for t in odoo.tasks if t["id"] not in (101, 102)]
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    reconfigure(kb_env, url="http://new.example.invalid")
    link = f"{odoo.url}/web#id=102&model=project.task&view_type=form"
    assert kb_json(runner, "show", str(made))["done_at"] is not None
    assert kb_json(runner, "show", str(made))["odoo_url"] == link
    assert kb_json(runner, "show", str(mine))["done_at"] is not None
    assert kb_json(runner, "show", str(mine))["odoo_url"] is None


@pytest.mark.parametrize(
    ("project_id", "said"),
    [
        (5, "project was SHOP, is OTHER"),
        (6, "project_id 6 names no project this user may read"),
    ],
    ids=["another project has the id", "no project has it"],
)
def test_an_old_project_id_in_a_new_database_changes_nothing(
    kb_env, odoo_adr: FakeOdoo, project_id: int, said: str
) -> None:
    """The project's key says that the id names another project now: refused, whatever the answer
    holds, and the failure is said. A dry run shows what taking it would do."""
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    before, good = snapshot(kb_env), meta(kb_env)
    move(odoo_adr, {101: 11, 102: 12, 103: 13}, project=77)
    odoo_adr.tasks, odoo_adr.decisions = [], []
    reconfigure(kb_env, project_id=project_id)

    refused = runner.invoke(main, ["sync", "odoo"])
    assert refused.exit_code == 0 and refused.stdout == ""
    for part in (said, "none of the 3 open tasks", "none of the 3 decision records"):
        assert part in refused.stderr
    assert snapshot(kb_env) == before
    now = meta(kb_env)
    assert now["ok"] is False and said in now["error"]
    assert (now["ok_at"], now["project"]) == (good["ok_at"], "SHOP")
    assert now["count"] == 3  # what kb holds, not what the refused answer had
    assert "sync failed" in runner.invoke(main, ["today"]).output

    dry = runner.invoke(main, ["sync", "odoo", "--dry-run"]).output.splitlines()
    assert dry[:2] == ["dry run: nothing written", f"a sync refuses this answer: {said}"]
    assert "odoo: 0 open tasks, 0 new, 0 updated, 3 closed" in dry
    data = kb_json(runner, "sync", "odoo", "--dry-run")
    assert data["doubts"][0] == said and len(data["closed"]) == 3
    assert snapshot(kb_env) == before
    taken = runner.invoke(main, ["sync", "odoo", "--new-source"])
    assert "3 closed" in taken.output and meta(kb_env)["ok"] is True


def test_an_empty_answer_closes_the_last_task_but_never_several(kb_env, odoo: FakeOdoo) -> None:
    """The same project, and none of my tasks: my last one may have been closed, three at once
    were not (lost rights). An answer with a task in it says that the source still speaks."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    tasks, odoo.tasks = odoo.tasks, []
    before = snapshot(kb_env)
    refused = runner.invoke(main, ["sync", "odoo"])
    assert "it has none of the 3 open tasks" in refused.stderr and refused.stdout == ""
    assert snapshot(kb_env) == before
    odoo.tasks = [{**tasks[0], "id": 104, "key": "KIO-1704"}]
    assert "1 new, 0 updated, 3 closed" in runner.invoke(main, ["sync", "odoo"]).output
    odoo.tasks = []
    last = runner.invoke(main, ["sync", "odoo"])
    assert last.output.strip() == "odoo: 0 open tasks, 0 new, 0 updated, 1 closed"


def test_the_tasks_of_another_user_are_not_taken_for_mine(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    odoo.tasks = [{**odoo.tasks[0], "id": 104, "key": "KIO-1704"}]
    reconfigure(kb_env, assignee_login="dev")
    refused = runner.invoke(main, ["sync", "odoo"])
    assert "it has none of the 3 open tasks" in refused.stderr


def test_all_tasks_may_be_closed_when_the_decision_records_are_there(
    kb_env, odoo_adr: FakeOdoo
) -> None:
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    odoo_adr.tasks = []
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.output.splitlines()[0] == "odoo: 0 open tasks, 0 new, 0 updated, 3 closed"


def test_one_task_stays_open_when_its_project_cannot_be_read(kb_env, odoo: FakeOdoo) -> None:
    """One task alone may be closed, but not by an answer without a project; and an answer
    without a project is right when my tasks are in it (a private project)."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    odoo.tasks = odoo.tasks[:1]
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    odoo.projects = {}
    assert "0 closed" in runner.invoke(main, ["sync", "odoo"]).output
    assert meta(kb_env)["project"] == "SHOP"
    odoo.tasks = []
    refused = runner.invoke(main, ["sync", "odoo"])
    assert "project_id 5 names no project this user may read" in refused.stderr
    assert "done_at" not in odoo_tasks(kb_env)["KIO-1700"]


def test_a_project_without_a_key_is_known_by_its_name(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    odoo.projects = {}  # a private project: its tasks are mine, the project I may not read
    assert "3 new" in runner.invoke(main, ["sync", "odoo"]).output
    assert "project" not in meta(kb_env)
    odoo.projects = {5: {"name": "The shop"}}
    assert "0 closed" in runner.invoke(main, ["sync", "odoo"]).output
    assert meta(kb_env)["project"] == "The shop"
    odoo.projects = {5: {"name": "The yard"}}
    refused = runner.invoke(main, ["sync", "odoo"])
    assert "project was The shop, is The yard" in refused.stderr


def test_tasks_filed_under_their_id_keep_their_records_when_the_odoo_gets_keys(
    kb_env, odoo: FakeOdoo
) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    odoo.missing.add("key")
    odoo.projects = {5: {"name": "The shop"}}
    odoo.tasks = odoo.tasks[:2]
    assert "2 new" in runner.invoke(main, ["sync", "odoo"]).output
    before = odoo_tasks(kb_env)
    odoo.missing.discard("key")
    odoo.projects = {5: {"name": "The shop", "key": "SHOP"}}
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.output.strip() == "odoo: 2 open tasks, 0 new, 2 updated, 0 closed"
    after = odoo_tasks(kb_env)
    assert after["KIO-1700"]["id"] == before["101"]["id"]
    assert (meta(kb_env)["project"], meta(kb_env).get("ids_since")) == ("SHOP", None)


def test_new_ids_behind_the_same_url_and_database_name_are_noticed(kb_env, odoo: FakeOdoo) -> None:
    """Nothing but the ids says that the database is new: a record filed under an id of the old
    one is not the task that has the id now, nor is one promoted then; one promoted since is."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    before = odoo_tasks(kb_env)
    legacy_task(kb_env, 251, "an old item", external_id="900")
    # KIO-1700 has the id of the keyless task, KIO-1701 the one of the old item
    move(odoo, {101: 103, 102: 900, 103: 102}, project=77)
    reconfigure(kb_env, project_id=77)
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.output.splitlines() == [
        "odoo: 3 open tasks, 1 new, 2 updated, 1 closed",
        "1 untracked odoo records (not in the result set): 251",
    ]
    after = odoo_tasks(kb_env)
    for key in ("KIO-1700", "KIO-1701"):
        assert after[key]["id"] == before[key]["id"]
    assert after["103"]["title"] == "103 Keyless task" and after["103"]["done_at"] is not None
    assert after["102"]["title"] == "102 Keyless task"
    moved_at = meta(kb_env)["ids_since"]
    odoo.tasks.append({**odoo.tasks[0], "id": 555, "key": "KIO-1704", "name": "Mine"})
    mine = kb_json(runner, "add", "Mine", "--tag", "demo")["id"]
    assert runner.invoke(main, ["promote", str(mine), "555"]).exit_code == 0
    assert "0 new" in runner.invoke(main, ["sync", "odoo"]).output
    assert odoo_tasks(kb_env)["KIO-1704"]["id"] == mine
    assert meta(kb_env)["ids_since"] == moved_at


def test_another_url_of_the_same_database_moves_no_id(kb_env, odoo: FakeOdoo) -> None:
    """Refused, as the url says another Odoo; taken, the ids are the ones of before."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    url = odoo.url.replace("127.0.0.1", "localhost")
    reconfigure(kb_env, url=url + "/")
    assert f"url was {odoo.url}, is {url}" in runner.invoke(main, ["sync", "odoo"]).stderr
    taken = runner.invoke(main, ["sync", "odoo", "--new-source"])
    assert taken.output.strip() == "odoo: 3 open tasks, 0 new, 3 updated, 0 closed"
    assert odoo_tasks(kb_env)["KIO-1700"]["body"].startswith(f"{url}/web#id=101&")
    assert "ids_since" not in meta(kb_env)


def test_a_source_under_another_name_is_compared_with_the_one_before(
    kb_env, odoo: FakeOdoo
) -> None:
    auth = configure(kb_env, odoo.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    odoo.tasks = odoo.tasks[:1]
    write_sources(kb_env, source_table("newer", odoo.url, auth).replace('"prod"', '"staging"'))
    refused = runner.invoke(main, ["sync", "odoo"])
    assert "database was prod, is staging" in refused.stderr
    assert runner.invoke(main, ["sync", "odoo", "--new-source"]).exit_code == 0
    # under its first name again: compared with the last sync, not with its own older status
    write_sources(kb_env, source_table(SOURCE, odoo.url, auth).replace('"prod"', '"staging"'))
    again = runner.invoke(main, ["sync", "odoo"])
    assert again.stderr == "" and "0 closed" in again.output


@pytest.mark.parametrize("project_id", [0, 5])
def test_a_project_that_was_not_known_does_not_vouch_for_an_answer(
    kb_env, odoo: FakeOdoo, project_id: int
) -> None:
    """No project was set, or it could not be read; now the id names one, with a task of mine."""
    configure(kb_env, odoo.url)
    reconfigure(kb_env, project_id=project_id)
    odoo.projects = {}
    runner = CliRunner()
    assert "3 new" in runner.invoke(main, ["sync", "odoo"]).output
    odoo.projects = {5: {"name": "Another", "key": "OTHER"}}
    odoo.tasks = [{**odoo.tasks[0], "id": 900, "key": "OTHER-1"}]
    reconfigure(kb_env, project_id=5)
    refused = runner.invoke(main, ["sync", "odoo"])
    assert "it has none of the 3 open tasks" in refused.stderr and refused.stdout == ""


def test_a_record_promoted_to_another_task_says_nothing_about_the_ids(
    kb_env, odoo: FakeOdoo
) -> None:
    """Its link is still the one of the task it had: no sign of a new database."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    first, second = odoo.tasks[:2]
    odoo.tasks = [first]
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    tied = odoo_tasks(kb_env)["KIO-1700"]["id"]
    mine = kb_json(runner, "add", "Mine", "--tag", "demo")["id"]
    assert runner.invoke(main, ["promote", str(mine), "555"]).exit_code == 0
    assert runner.invoke(main, ["promote", str(tied), "KIO-1701"]).exit_code == 0
    odoo.tasks = [second, {**first, "id": 555, "key": "KIO-1704", "name": "Mine"}]
    assert "0 new" in runner.invoke(main, ["sync", "odoo"]).output
    assert odoo_tasks(kb_env)["KIO-1704"]["id"] == mine
    # an older kb left the old link there after its sync, too
    old = f"{odoo.url}/web#id=101&model=project.task&view_type=form"
    kb_env.sql(f"UPDATE records SET body = '{old}' WHERE id = {tied}")
    assert "0 new, 1 updated, 0 closed" in runner.invoke(main, ["sync", "odoo"]).output
    assert meta(kb_env).get("ids_since") is None


def test_a_source_without_a_project_and_new_source_for_all(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    reconfigure(kb_env, project_id=0)
    runner = CliRunner()
    assert "3 new" in runner.invoke(main, ["sync", "odoo"]).output
    assert not [c for c in odoo.calls if c["args"][3:4] == ["project.project"]]
    assert "0 closed" in runner.invoke(main, ["sync", "odoo", "--new-source"]).output
    assert runner.invoke(main, ["sync", "odoo", "--all", "--new-source"]).exit_code == 2


def test_the_estimate_is_the_field_the_odoo_has(kb_env, odoo: FakeOdoo) -> None:
    configure(kb_env, odoo.url)
    runner = CliRunner()
    odoo.tasks[0]["planned_hours"] = 3.0
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    assert odoo_tasks(kb_env)["KIO-1700"]["estimate"] == 3.0
    odoo.missing = {sync_odoo.DECISIONS_MARKER, "planned_hours"}  # from 17
    odoo.tasks[0]["allocated_hours"] = 5.0
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    assert odoo_tasks(kb_env)["KIO-1700"]["estimate"] == 5.0


# --- decision records (project.decision.record) -------------------------------------------

DECISIONS = [
    {
        "id": 1,
        "key": "SHOP-ADR-1",
        "name": "Draft idea",
        "project_id": 5,
        "state": "draft",
        "module_names": "demo, sale",
        "body_markdown": "A proposal nobody accepted yet.",
        "write_date": "2026-09-10 08:00:00",
    },
    {
        "id": 2,
        "key": "SHOP-ADR-2",
        "name": "Accepted rule",
        "project_id": 5,
        "state": "accepted",
        "date_accepted": "2026-09-01",
        "module_names": "demo",
        "task_ids": [101, 555],
        "body_markdown": "We do it this way.",
        "write_date": "2026-09-11 08:00:00",
    },
    {
        "id": 3,
        "key": "SHOP-ADR-3",
        "name": "Old way",
        "project_id": 5,
        "state": "superseded",
        "superseded_by_id": [4, "SHOP-ADR-4 New way"],
        "body_markdown": "The old way.",
        "write_date": "2026-09-02 08:00:00",
    },
    {
        "id": 4,
        "key": "SHOP-ADR-4",
        "name": "New way",
        "project_id": 5,
        "state": "accepted",
        "amends_ids": [2],
        "body_markdown": "The new way.",
        "write_date": "2026-09-03 08:00:00",
    },
    {
        "id": 5,
        "key": "SHOP-ADR-5",
        "name": "Dropped rule",
        "project_id": 5,
        "state": "retired",
        "body_markdown": "Nobody follows it any more.",
        "write_date": "2026-09-04 08:00:00",
    },
    {
        "id": 6,
        "key": "OTHER-ADR-1",
        "name": "Another project's decision",
        "project_id": 9,
        "state": "accepted",
        "write_date": "2026-09-05 08:00:00",
    },
]


@pytest.fixture
def odoo_adr() -> Iterator[FakeOdoo]:
    """An Odoo with project.decision.record installed: its tasks have decision_record_ids."""
    yield from fake_server(
        FakeOdoo(
            tasks=[dict(t) for t in TASKS],
            missing={"planned_hours"},
            decisions=[dict(d) for d in DECISIONS],
            task_keys={101: "KIO-1700"},  # 555: a task the user may not read
        )
    )


def decisions(kb_env) -> dict[str, dict[str, Any]]:
    """The decision records by key, with their events' kinds and notes."""
    rows = kb_env.sql(
        "SELECT r.*, coalesce((SELECT array_agg(e.kind ORDER BY e.at, e.id) FROM events e "
        "WHERE e.record_id = r.id), '{}') AS kinds, coalesce((SELECT array_agg(e.note "
        "ORDER BY e.at, e.id) FILTER (WHERE e.note IS NOT NULL) FROM events e "
        "WHERE e.record_id = r.id), '{}') AS notes "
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


def decision_calls(odoo: FakeOdoo) -> list[tuple[str, str]]:
    return [
        (c["args"][3], c["args"][4])
        for c in odoo.calls
        if c["method"] == "execute_kw" and c["args"][3] == sync_odoo.DECISION_MODEL
    ]


def test_a_draft_is_synced_marked_draft_and_shown_in_search_and_context(
    kb_env, odoo_adr: FakeOdoo
) -> None:
    """a Draft arrives as a live record marked draft; search and context show it
    with the mark."""
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "odoo: 3 open tasks, 3 new, 0 updated, 0 closed",
        "odoo: 5 decision records, 5 new, 0 updated, 0 archived",
    ]
    draft = decisions(kb_env)["SHOP-ADR-1"]
    assert (draft["kind"], draft["source"], draft["scope"]) == ("adr", "odoo", "proj")
    assert draft["state"] == "draft" and draft.get("archived_at") is None
    assert draft["title"] == "SHOP-ADR-1 Draft idea"
    assert draft["body"] == "A proposal nobody accepted yet."
    assert draft["tags"] == ["demo"]  # sale is no area of proj
    found = runner.invoke(main, ["search", "proposal", "--kind", "adr"]).output
    assert f"[{draft['id']}] adr shop_adr_1_draft_idea SHOP-ADR-1 Draft idea (draft)" in found
    note = kb_json(runner, "add", "How we test the demo", "--kind", "note", "--tag", "demo")
    context = runner.invoke(main, ["context", str(note["id"])]).output
    assert f"[{draft['id']}] adr SHOP-ADR-1 Draft idea (draft)" in context
    rule = decisions(kb_env)["SHOP-ADR-2"]
    assert f"[{rule['id']}] adr SHOP-ADR-2 Accepted rule" in context
    states = {
        k["title"]: k["state"] for k in kb_json(runner, "context", str(note["id"]))["knowledge"]
    }
    assert states == {"SHOP-ADR-1 Draft idea": "draft", "SHOP-ADR-2 Accepted rule": "accepted"}
    shown = runner.invoke(main, ["show", "SHOP-ADR-1"]).output.splitlines()
    assert shown[0] == f"[{draft['id']}] SHOP-ADR-1 Draft idea (draft)"
    assert shown[2] == "state: draft  accepted: -  tasks: -"


def test_an_accepted_record_is_live_whoever_wrote_it_and_follows_odoo(
    kb_env, odoo_adr: FakeOdoo
) -> None:
    """every record of the project is read, not only the user's; a body
    change is updated; a second sync writes nothing; the sync never writes to Odoo."""
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    search = next(
        c
        for c in odoo_adr.calls
        if c["method"] == "execute_kw"
        and c["args"][3:5] == [sync_odoo.DECISION_MODEL, "search_read"]
    )
    # the project's records whoever wrote them: no user in the domain, another project's left out
    assert search["args"][5] == [[["project_id", "=", 5]]]
    rule = decisions(kb_env)["SHOP-ADR-2"]
    assert rule["state"] == "accepted" and rule.get("archived_at") is None
    assert str(rule["accepted_on"]) == "2026-09-01"
    assert rule["task_keys"] == ["KIO-1700", "555"]  # a task the user may not read: its id
    assert rule["odoo_id"] == "2" and rule["odoo_write_date"] == "2026-09-11 08:00:00"
    assert "OTHER-ADR-1" not in decisions(kb_env)
    assert runner.invoke(main, ["show", "SHOP-ADR-2"]).output.splitlines()[2] == (
        "state: accepted  accepted: 2026-09-01  tasks: KIO-1700, 555"
    )

    odoo_adr.calls.clear()
    odoo_adr.decisions[1].update(
        body_markdown="We do it another way.", write_date="2026-09-14 02:00:00"
    )
    second = runner.invoke(main, ["sync", "odoo"])
    assert second.output.splitlines()[1] == "odoo: 5 decision records, 0 new, 1 updated, 0 archived"
    read = next(c for c in odoo_adr.calls if c["args"][3:5] == [sync_odoo.DECISION_MODEL, "read"])
    assert read["args"][5] == [[2]]  # only the record whose write_date moved
    rule = decisions(kb_env)["SHOP-ADR-2"]
    assert rule["body"] == "We do it another way."
    assert rule["kinds"] == ["created", "synced"]
    log = kb_json(runner, "log", "SHOP-ADR-2")["events"][0]
    assert log["payload"] == {"changed": ["body"]}

    odoo_adr.calls.clear()
    before = decisions(kb_env)
    third = runner.invoke(main, ["sync", "odoo"])
    assert third.output.splitlines()[1] == "odoo: 5 decision records, 0 new, 0 updated, 0 archived"
    assert decision_calls(odoo_adr) == [(sync_odoo.DECISION_MODEL, "search_read")]  # no bodies
    assert decisions(kb_env) == before  # not a property, not an event: nothing written

    # every call the syncs made reads: login, fields_get, search_read, read
    methods = {c["args"][4] for c in odoo_adr.calls if c["method"] == "execute_kw"}
    assert methods <= {"fields_get", "search_read", "read"}


def test_superseded_is_archived_under_its_replacement_and_retired_is_archived(
    kb_env, odoo_adr: FakeOdoo
) -> None:
    """Superseded archived with SUPERSEDES from its replacement, Retired
    archived; an amendment is RELATED; a later supersede in Odoo archives the record then."""
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    found = decisions(kb_env)
    old, retired = found["SHOP-ADR-3"], found["SHOP-ADR-5"]
    assert old["state"] == "superseded" and old["archived_at"] is not None
    assert old["kinds"] == ["created", "archived"] and old["notes"] == ["superseded in Odoo"]
    assert retired["state"] == "retired" and retired["archived_at"] is not None
    assert retired["notes"] == ["retired in Odoo"]
    assert edges(kb_env, "SUPERSEDES") == {("SHOP-ADR-4", "SHOP-ADR-3", "odoo-sync")}
    assert edges(kb_env, "RELATED") == {("SHOP-ADR-4", "SHOP-ADR-2", "odoo-sync")}
    assert "Old way" not in runner.invoke(main, ["search", "way", "--kind", "adr"]).output
    assert "Old way" in runner.invoke(main, ["search", "way", "--kind", "adr", "--all"]).output

    # SHOP-ADR-6 replaces SHOP-ADR-2; the draft is deleted (only a draft may be)
    odoo_adr.decisions[1].update(
        state="superseded", superseded_by_id=[7, "SHOP-ADR-6"], write_date="2026-09-14 03:00:00"
    )
    odoo_adr.decisions.append(
        {
            "id": 7,
            "key": "SHOP-ADR-6",
            "name": "Newer rule",
            "project_id": 5,
            "state": "accepted",
            "body_markdown": "Newer.",
            "write_date": "2026-09-14 03:00:00",
        }
    )
    del odoo_adr.decisions[0]
    second = runner.invoke(main, ["sync", "odoo", "--dry-run"])
    assert second.exit_code == 0, second.output
    rule, draft = found["SHOP-ADR-2"], found["SHOP-ADR-1"]
    assert second.output.splitlines() == [
        "dry run: nothing written",
        "odoo: 3 open tasks, 0 new, 0 updated, 0 closed",
        "odoo: 5 decision records, 1 new, 0 updated, 2 archived",
        "new SHOP-ADR-6 Newer rule: state accepted",
        f"[{rule['id']}] SHOP-ADR-2: state accepted -> superseded; +SUPERSEDES <- [new SHOP-ADR-6]",
        f"[{draft['id']}] SHOP-ADR-1: gone from Odoo",
    ]
    assert decisions(kb_env)["SHOP-ADR-2"]["state"] == "accepted"  # rolled back
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    found = decisions(kb_env)
    assert found["SHOP-ADR-2"]["state"] == "superseded"
    assert found["SHOP-ADR-2"]["archived_at"] is not None
    assert found["SHOP-ADR-2"]["notes"][-1] == "superseded in Odoo"
    assert found["SHOP-ADR-1"]["archived_at"] is not None
    assert found["SHOP-ADR-1"]["notes"][-1] == "gone from Odoo"
    assert ("SHOP-ADR-6", "SHOP-ADR-2", "odoo-sync") in edges(kb_env, "SUPERSEDES")


def test_decision_records_keep_theirs_when_a_new_database_renumbers_them(
    kb_env, odoo_adr: FakeOdoo
) -> None:
    """Each id is the old id of another record, with the same write_date: the text follows the
    key, nothing is made again or archived."""
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    before = decisions(kb_env)
    moved = {1: 2, 2: 1, 3: 4, 4: 3, 5: 6, 6: 5}
    odoo_adr.decisions = [
        {
            **d,
            "id": moved[d["id"]],
            "write_date": "2026-09-13 08:00:00",
            "amends_ids": [moved[i] for i in d.get("amends_ids", [])],
            "superseded_by_id": [3, "SHOP-ADR-4 New way"] if d["id"] == 3 else False,
        }
        for d in DECISIONS
    ]
    odoo_adr.calls.clear()
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.output.splitlines()[1] == "odoo: 5 decision records, 0 new, 0 updated, 0 archived"
    after = decisions(kb_env)
    for key, rec in before.items():
        assert {k: v for k, v in after[key].items() if not k.startswith("odoo_")} == {
            k: v for k, v in rec.items() if not k.startswith("odoo_")
        }
        assert after[key]["odoo_id"] == str(moved[int(rec["odoo_id"])])
    odoo_adr.calls.clear()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    assert decision_calls(odoo_adr) == [(sync_odoo.DECISION_MODEL, "search_read")]  # no bodies


def test_a_decision_record_with_a_new_key_keeps_its_record(kb_env, odoo_adr: FakeOdoo) -> None:
    """The same id and the same name: only the key changed. With another name it is another
    record."""
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    before = decisions(kb_env)
    odoo_adr.projects = {5: {"name": "The shop", "key": "STORE"}}
    for row in odoo_adr.decisions:
        row["key"] = row["key"].replace("SHOP", "STORE")
    odoo_adr.decisions[1]["name"] = "Something else"
    refused = runner.invoke(main, ["sync", "odoo"])
    assert "project was SHOP, is STORE" in refused.stderr
    assert "decision records" not in refused.stderr
    assert runner.invoke(main, ["sync", "odoo", "--new-source"]).exit_code == 0
    after = decisions(kb_env)
    assert after["STORE-ADR-1"]["id"] == before["SHOP-ADR-1"]["id"]
    assert after["STORE-ADR-1"]["title"] == "STORE-ADR-1 Draft idea"
    assert "SHOP-ADR-1" not in after
    assert after["STORE-ADR-2"]["id"] != before["SHOP-ADR-2"]["id"]
    assert after["SHOP-ADR-2"]["archived_at"] is not None


def test_a_new_key_is_found_where_an_older_kb_changed_the_title_alone(
    kb_env, odoo_adr: FakeOdoo
) -> None:
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    before = decisions(kb_env)["SHOP-ADR-1"]["id"]
    kb_env.sql(
        "UPDATE records SET title = 'STORE-ADR-1 Draft idea' WHERE external_id = 'SHOP-ADR-1'"
    )
    odoo_adr.decisions[0]["key"] = "STORE-ADR-1"
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    assert decisions(kb_env)["STORE-ADR-1"]["id"] == before


def test_a_key_that_changes_back_leaves_one_live_decision_record(
    kb_env, odoo_adr: FakeOdoo
) -> None:
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    row = odoo_adr.decisions[0]
    row.update(key="SHOP-ADR-9", name="Better idea")
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    row["key"] = "SHOP-ADR-1"
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    live = {key for key, rec in decisions(kb_env).items() if not rec.get("archived_at")}
    assert "SHOP-ADR-1" in live and "SHOP-ADR-9" not in live


def test_ids_that_just_moved_vouch_for_nothing(kb_env, odoo_adr: FakeOdoo) -> None:
    """Every decision record is there under its key and a new id: the database of before in a new
    place, where my tasks are not mine yet. They are not closed."""
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    tasks = odoo_adr.tasks
    for row in odoo_adr.decisions:
        row.update(id=row["id"] + 50, amends_ids=[], superseded_by_id=False)
    odoo_adr.tasks = []
    refused = runner.invoke(main, ["sync", "odoo"])
    assert "it has none of the 3 open tasks" in refused.stderr and refused.stdout == ""
    odoo_adr.tasks = tasks
    assert "0 closed" in runner.invoke(main, ["sync", "odoo"]).output


def test_decision_records_numbered_the_same_do_not_hide_that_the_tasks_moved(
    kb_env, odoo_adr: FakeOdoo
) -> None:
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    legacy_task(kb_env, 251, "an old item", external_id="900")
    odoo_adr.tasks = [{**row, "id": 900 + i} for i, row in enumerate(odoo_adr.tasks[:2])]
    result = runner.invoke(main, ["sync", "odoo"])
    assert "1 untracked odoo records (not in the result set): 251" in result.output
    assert meta(kb_env)["ids_since"] is not None


def test_an_odoo_without_decision_records_syncs_tasks_as_before(kb_env, odoo: FakeOdoo) -> None:
    """an Odoo without project.decision.record is skipped silently: the tasks
    line alone, no call to the model, no decisions in the JSON, exit 0."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    result = runner.invoke(main, ["sync", "odoo"])
    assert result.exit_code == 0 and result.stderr == ""
    assert result.output.strip() == "odoo: 3 open tasks, 3 new, 0 updated, 0 closed"
    assert decision_calls(odoo) == []
    assert "decisions" not in kb_json(runner, "sync", "odoo")
    assert decisions(kb_env) == {}


def test_a_synced_decision_record_is_a_read_only_copy(kb_env, odoo_adr: FakeOdoo) -> None:
    """Its title, body and state are Odoo's: kb refuses to write them, tags stay kb's."""
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    for args in (
        ["edit", "SHOP-ADR-2", "--body", "mine"],
        ["edit", "SHOP-ADR-2", "--state", "retired"],
        ["edit", "SHOP-ADR-2"],  # $EDITOR on the body
        ["append", "SHOP-ADR-2", "a finding"],
        ["archive", "SHOP-ADR-2", "--reason", "old"],
    ):
        refused = runner.invoke(main, args)
        assert refused.exit_code == 1, args
        assert "is a read-only copy" in refused.output and "in Odoo" in refused.output
    tagged = runner.invoke(main, ["edit", "SHOP-ADR-2", "--tag", "tooling"])
    assert tagged.exit_code == 0, tagged.output
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    assert decisions(kb_env)["SHOP-ADR-2"]["tags"] == ["demo", "tooling"]  # a hand tag stays


# --- whether the copy can be read (kb adr check) -----------------------------------------


def check(runner: CliRunner, *args: str) -> tuple[int, list[str]]:
    """``kb adr check``'s exit code and lines."""
    result = runner.invoke(main, ["adr", "check", *args])
    return result.exit_code, result.output.splitlines()


def age_copy(kb_env, hours: int, *, ok: bool | None = None) -> None:
    """Move the source's last success (and, for an ok status, its last run) *hours* back."""
    name = f"odoo_sync:{SOURCE}"
    found = meta(kb_env, SOURCE)
    ok_at = found["ok_at"] - dt.timedelta(hours=hours)
    set_meta(kb_env, name, ok_at=ok_at, **({"at": ok_at} if found["ok"] else {}))
    if ok is not None:
        set_meta(kb_env, name, ok=ok)


def test_a_scope_without_a_source_of_decision_records_is_said_unavailable(
    kb_env, monkeypatch
) -> None:
    """No source, no kb prefix: kb adr check exits 1 and names the fix; an ADR search
    and a show of an ADR key say it on stderr; kb context, a read of everything, stays quiet."""
    runner = CliRunner()
    code, lines = check(runner)
    assert code == 1
    assert lines == [
        "decision records unavailable: no source of decision records is set for proj, so kb "
        "holds none and every ADR search comes back empty. Fix: add a [sources.odoo.<name>] (or "
        f"a [sources.git.<name>] with a prefix) bound to this scope to {kb_env.config_file} (kb "
        "docs/configuration.md), then kb sync odoo"
    ]
    data = json.loads(runner.invoke(main, ["--json", "adr", "check"]).stdout)
    assert (data["scope"], data["count"], data["configured"], data["available"]) == (
        "proj",
        0,
        False,
        False,
    )
    searched = runner.invoke(main, ["search", "context flag", "--kind", "adr"])
    assert (searched.exit_code, searched.stdout) == (0, "")
    assert searched.stderr.startswith(
        "kb search: decision records unavailable: no source of decision records is set for proj"
    )
    missed = runner.invoke(main, ["show", "SHOP-ADR-55"])
    assert missed.exit_code == 1
    assert "kb show: decision records unavailable: no source" in missed.stderr
    assert "no record SHOP-ADR-55" in missed.output
    note = kb_json(runner, "add", "How we test the demo", "--kind", "note", "--tag", "demo")
    context = runner.invoke(main, ["context", str(note["id"])])
    assert (context.exit_code, context.stderr) == (0, "")
    # other reads say nothing either: a search of every kind is no ADR read
    assert runner.invoke(main, ["search", "demo"]).stderr == ""
    # outside every scope there is no scope to check, unless one is named
    monkeypatch.chdir(kb_env.home)
    outside = runner.invoke(main, ["adr", "check"])
    assert outside.exit_code == 2 and "outside every scope" in outside.output
    assert check(runner, "--scope", "proj")[0] == 1
    assert runner.invoke(main, ["search", "x", "--kind", "adr"]).stderr == ""


def test_a_synced_copy_is_available_and_its_status_keeps_what_the_sync_saw(
    kb_env, odoo_adr: FakeOdoo
) -> None:
    """A successful sync sets ok_at, decision_model and decisions; check is quiet with
    --quiet, one line without; the reads print nothing on stderr."""
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    state = meta(kb_env)
    assert state["ok"] is True and state["ok_at"] == state["at"]
    assert (state["decision_model"], state["decisions"]) == (True, 5)
    # three live: the superseded and the retired one are archived
    assert check(runner) == (0, ["decision records available: 3 of proj"])
    quiet = runner.invoke(main, ["adr", "check", "--quiet"])
    assert (quiet.exit_code, quiet.output) == (0, "")
    assert runner.invoke(main, ["search", "rule", "--kind", "adr"]).stderr == ""
    assert runner.invoke(main, ["show", "SHOP-ADR-2"]).stderr == ""
    note = kb_json(runner, "add", "How we test the demo", "--kind", "note", "--tag", "demo")
    assert runner.invoke(main, ["context", str(note["id"])]).stderr == ""


def test_an_odoo_without_the_model_and_a_copy_never_made_are_unavailable(
    kb_env, odoo: FakeOdoo
) -> None:
    """A source that never synced; one whose Odoo has no project.decision.record; a status
    of an older kb (no decision_model) with no record in kb: each is unavailable."""
    configure(kb_env, odoo.url)
    runner = CliRunner()
    code, lines = check(runner)
    assert code == 1
    assert lines == [
        "decision records unavailable: the Odoo source work has never synced, so kb holds none "
        "of its decision records. Fix: kb sync odoo"
    ]
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    state = meta(kb_env)
    assert state["decision_model"] is False and "decisions" not in state
    code, lines = check(runner)
    assert code == 1
    assert lines == [
        "decision records unavailable: the Odoo of the source work has no "
        "project.decision.record, so kb holds no decision record of it. Fix: install the model "
        "there, or bind the scope to the source that keeps the records"
    ]
    # an older kb's status says nothing of decision records: the empty scope speaks
    set_meta(kb_env, f"odoo_sync:{SOURCE}", decision_model=None, ok_at=None)
    code, lines = check(runner)
    assert code == 1
    assert lines == [
        "decision records unavailable: kb holds no decision record of proj though a source is "
        "set for it, and no sync said that source has none. Fix: kb sync odoo"
    ]


def test_a_project_without_decision_records_is_no_warning(kb_env, odoo_adr: FakeOdoo) -> None:
    """The Odoo has the model and the project none: a real zero, said by the sync."""
    odoo_adr.decisions = []
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    assert (meta(kb_env)["decision_model"], meta(kb_env)["decisions"]) == (True, 0)
    assert check(runner) == (0, ["decision records available: 0 of proj"])
    assert runner.invoke(main, ["search", "anything", "--kind", "adr"]).stderr == ""


def test_a_failed_sync_warns_with_the_copy_s_age_until_the_limit(
    kb_env, odoo_adr: FakeOdoo
) -> None:
    """A failure keeps ok_at: under [adr] stale_hours the copy is out of date (exit 0, reads
    warn and go on), past it unavailable (exit 1); a successful sync that old is unavailable too;
    a failure before any success has no copy at all."""
    configure(kb_env, odoo_adr.url)
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    synced = meta(kb_env)["ok_at"]
    configure(kb_env, "http://127.0.0.1:1")  # the Odoo goes away
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    state = meta(kb_env)
    assert state["ok"] is False and state["ok_at"] == synced and state["at"] > synced
    at, ok_at = (f"{v:%Y-%m-%d %H:%M}Z" for v in (state["at"], synced))
    error = state["error"]
    out_of_date = (
        f"decision records may be out of date: the last sync of the Odoo source work failed at "
        f"{at} ({error}); reads use the copy from {ok_at}, 0 h old"
    )
    assert check(runner) == (0, [out_of_date])
    searched = runner.invoke(main, ["search", "rule", "--kind", "adr"])
    assert "SHOP-ADR-2 Accepted rule" in searched.stdout
    assert searched.stderr == f"kb search: {out_of_date}\n"
    note = kb_json(runner, "add", "How we test the demo", "--kind", "note", "--tag", "demo")
    context = runner.invoke(main, ["context", str(note["id"])])
    assert context.stderr == f"kb context: {out_of_date}\n"
    shown = runner.invoke(main, ["show", "SHOP-ADR-2"])
    assert shown.exit_code == 0 and shown.stderr == f"kb show: {out_of_date}\n"

    age_copy(kb_env, 25)
    ok_at = f"{meta(kb_env)['ok_at']:%Y-%m-%d %H:%M}Z"
    code, lines = check(runner)
    assert code == 1
    assert lines == [
        f"decision records unavailable: the copy is from {ok_at}, 25 h old (limit 24 h); the "
        f"last sync failed at {at}: {error}. Fix: what the error names, then kb sync odoo"
    ]
    # the limit is the config's
    kb_env.config_file.write_text(kb_env.config_file.read_text() + "[adr]\nstale_hours = 48\n")
    assert check(runner)[0] == 0
    age_copy(kb_env, 48)  # 73 h: said in days past two
    assert ", 3 days old (limit 48 h); the last sync failed at " in check(runner)[1][0]

    # a sync that succeeded long ago and never ran since: old, not failed
    age_copy(kb_env, 0, ok=True)
    set_meta(kb_env, f"odoo_sync:{SOURCE}", at=meta(kb_env, SOURCE)["ok_at"])
    code, lines = check(runner)
    assert code == 1
    assert lines[0].endswith(", 3 days old (limit 48 h). Fix: kb sync odoo")


def test_a_failure_before_any_success_has_no_copy_to_read(kb_env) -> None:
    configure(kb_env, "http://127.0.0.1:1")
    runner = CliRunner()
    assert runner.invoke(main, ["sync", "odoo"]).exit_code == 0
    code, lines = check(runner)
    assert code == 1
    assert lines[0].startswith(
        "decision records unavailable: the Odoo source work has never synced successfully; the "
        "last sync failed at "
    )
    assert lines[0].endswith("Connection refused. Fix: what the error names, then kb sync odoo")


def test_stale_hours_must_be_an_hour_or_more(kb_env) -> None:
    kb_env.config_file.write_text(kb_env.config_file.read_text() + "[adr]\nstale_hours = 0\n")
    result = CliRunner().invoke(main, ["adr", "check"])
    assert result.exit_code != 0
    assert "adr.stale_hours: 0 is not a number of hours" in result.output
