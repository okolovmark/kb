"""kb sync git: a repository's decision records, ``docs/adr/<number>-<slug>.md``, into
read-only ``adr`` records of the source's scope, its domain glossary (``CONTEXT.md``) into
read-only ``term`` records, one per term (kb.glossary), and its update notes
(``.kb/updates/<date>-<slug>.md``) into loud tasks (kb.updates).

The files are read at ``origin/<default branch>`` as the checkout last fetched it, through git
itself: the sync never reads the working tree or another branch, so a record in kb is one merged
to the default branch, and it fetches only when asked (``--fetch``). Each decision record file
carries a YAML front matter with its state and links
(docs/adr/0011-kb-holds-every-decision-record.md); the glossary is read per term
(docs/adr/0012-the-glossary-stays-in-git-and-kb-reads-it-per-term.md); an update note is a task
until the checkout holds its commit (docs/adr/0016).
"""

import datetime as dt
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from kb import adr, glossary, records, sync_odoo, tags
from kb.config import Config, GitSource, git_path
from kb.db import Tx

ADR_DIR = "docs/adr"
ORIGIN = "git-sync"
# 0011-kb-holds-every-decision-record.md: the number is the record's
FILE = re.compile(r"^(\d+)-[^/]+\.md$")
# "# 0011 Title", "# 11. Title", "# ADR 0011: Title": the title without its number
HEADING = re.compile(r"^#\s+(?:ADR[- ]?)?(?:\d+(?:[.:]\s*|\s+|$))?(.*?)\s*$")
FRONT_FIELDS = ("state", "date", "supersedes", "amends", "modules", "areas", "tasks")
LIST_FIELDS = ("supersedes", "amends", "modules", "areas", "tasks")
GIT_TIMEOUT = 30
# the update notes: .kb/updates/2026-12-15-postgres-18.md; a README beside them is no note
UPDATES_DIR = ".kb/updates"
NOTE_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9-]+\.md$")
# seconds a --fetch may take before the sync goes on with what the checkout has
FETCH_TIMEOUT = 10


class SyncError(Exception):
    """Anything that stops a git sync: no checkout, no origin/HEAD, a failing git."""


class FrontMatterError(ValueError):
    """A front matter this reader cannot take: the file is skipped and named."""


@dataclass(frozen=True)
class AdrFile:
    """One file of ``docs/adr`` at the default branch."""

    name: str  # the file name, without docs/adr/
    text: str


@dataclass(frozen=True)
class NoteFile:
    """One update note of ``.kb/updates`` at the default branch."""

    name: str  # the file name, without .kb/updates/
    text: str
    # the commit that added it to the default branch, the oldest when it was added again
    commit: str | None

    @property
    def stem(self) -> str:
        return self.name.removesuffix(".md")


@dataclass(frozen=True)
class Fetched:
    """What one git source reads at the default branch."""

    ref: str  # origin/<default branch>
    files: list[AdrFile] | None  # docs/adr; None when the source has no prefix
    # the glossary's text; None when the source names no glossary or the file is absent there
    glossary: str | None = None
    notes: list[NoteFile] = field(default_factory=list)  # .kb/updates, every source reads it
    path: Path | None = None  # the checkout


def git(path: Path, *args: str, stdin: bytes | None = None) -> bytes:
    """``git -C <path> <args>``; a failure is a SyncError naming git's own message."""
    try:
        done = subprocess.run(
            ["git", "-C", str(path), *args],
            input=stdin,
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError(f"git -C {path}: {exc}") from exc
    if done.returncode != 0:
        message = done.stderr.decode(errors="replace").strip().splitlines()
        raise SyncError(f"git -C {path} {args[0]}: {message[-1] if message else 'failed'}")
    return done.stdout


def default_branch(path: Path) -> str:
    """``origin/<default branch>`` from ``refs/remotes/origin/HEAD``, which a clone sets."""
    try:
        ref = git(path, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    except SyncError as exc:
        raise SyncError(
            f"{path}: origin/HEAD is not set, so the default branch is unknown; "
            "git remote set-head origin --auto sets it"
        ) from exc
    return ref.decode().strip()


def _blobs(path: Path, ref: str, names: list[str]) -> list[str]:
    """The texts of the files *names* (paths in the repository) at *ref*, in their order, read
    in one ``git cat-file --batch``."""
    if not names:
        return []
    batch = git(path, "cat-file", "--batch", stdin="".join(f"{ref}:{n}\n" for n in names).encode())
    texts: list[str] = []
    at = 0
    for name in names:
        end = batch.index(b"\n", at)
        header = batch[at:end].decode().split()
        if len(header) != 3 or header[1] != "blob":  # noqa: PLR2004
            raise SyncError(f"git cat-file: unexpected answer for {name}: {' '.join(header)}")
        size = int(header[2])
        texts.append(batch[end + 1 : end + 1 + size].decode(errors="replace"))
        at = end + 1 + size + 1
    return texts


def _listed(path: Path, ref: str, directory: str) -> list[str]:
    """The paths of the files directly under *directory* at *ref*, sorted; none when the
    directory is absent there."""
    listed = git(path, "ls-tree", "-z", "--name-only", ref, "--", f"{directory}/")
    depth = directory.count("/") + 1
    return sorted(n for n in listed.decode().split("\0") if n and n.count("/") == depth)


def read_files(path: Path, ref: str) -> list[AdrFile]:
    """The Markdown files directly under ``docs/adr`` at *ref*, by name; none when the
    directory is absent there."""
    names = [n for n in _listed(path, ref, ADR_DIR) if n.endswith(".md")]
    texts = _blobs(path, ref, names)
    return [AdrFile(n.removeprefix(f"{ADR_DIR}/"), t) for n, t in zip(names, texts, strict=True)]


def added_by(path: Path, ref: str, directory: str) -> dict[str, str]:
    """``{path: commit}``: the commit of *ref*'s history that added each file under
    *directory*, the oldest when a file was added more than once. One ``git log``; renames are
    not followed, so a renamed file was added by the commit that renamed it."""
    out = git(
        path,
        "log",
        "--diff-filter=A",
        "--no-renames",
        "--name-only",
        "--format=format:%x00%H",
        ref,
        "--",
        f"{directory}/",
    ).decode()
    added: dict[str, str] = {}
    for chunk in out.split("\0"):
        lines = [line for line in chunk.splitlines() if line.strip()]
        if not lines:
            continue
        sha, names = lines[0].strip(), lines[1:]
        for name in names:
            added[name] = sha  # newest first: the last one written is the oldest add
    return added


def read_notes(path: Path, ref: str) -> list[NoteFile]:
    """The update notes directly under ``.kb/updates`` at *ref* (``<YYYY-MM-DD>-<slug>.md``),
    by name, each with the commit that added it; none when the directory is absent there."""
    names = [n for n in _listed(path, ref, UPDATES_DIR) if NOTE_FILE.match(PurePosixPath(n).name)]
    if not names:
        return []
    texts = _blobs(path, ref, names)
    added = added_by(path, ref, UPDATES_DIR)
    return [
        NoteFile(PurePosixPath(n).name, t, added.get(n)) for n, t in zip(names, texts, strict=True)
    ]


def is_ancestor(path: Path, commit: str) -> bool:
    """Whether the checkout's ``HEAD`` holds *commit*: ``git merge-base --is-ancestor``. A
    commit the checkout does not know, or a checkout without a HEAD, holds nothing."""
    try:
        done = subprocess.run(
            ["git", "-C", str(path), "merge-base", "--is-ancestor", commit, "HEAD"],
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return done.returncode == 0


def fetch_origin(path: Path) -> str | None:
    """``git fetch --quiet origin <default branch>`` in the checkout, at most FETCH_TIMEOUT
    seconds and never a prompt for credentials; None when it worked, else why it did not."""
    try:
        branch = default_branch(path).removeprefix("origin/")
    except SyncError as exc:
        return str(exc)
    try:
        done = subprocess.run(
            ["git", "-C", str(path), "fetch", "--quiet", "origin", branch],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=FETCH_TIMEOUT,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired:
        return f"git fetch origin {branch}: no answer in {FETCH_TIMEOUT} s"
    except OSError as exc:
        return f"git fetch origin {branch}: {exc}"
    if done.returncode != 0:
        message = done.stderr.decode(errors="replace").strip().splitlines()
        return f"git fetch origin {branch}: {message[-1] if message else 'failed'}"
    return None


def read_glossary(path: Path, ref: str, file: str) -> str | None:
    """The glossary file *file* (a path in the repository) at *ref*; None when it is absent
    there."""
    name = str(PurePosixPath(file))
    listed = git(path, "ls-tree", "-z", ref, "--", name).decode()
    for entry in listed.split("\0"):
        info, _, found = entry.partition("\t")
        parts = info.split()
        if found == name and len(parts) == 3 and parts[1] == "blob":  # noqa: PLR2004
            return git(path, "cat-file", "blob", parts[2]).decode(errors="replace")
    return None


# --- front matter -----------------------------------------------------------------------


def _scalar(text: str) -> str:
    """A YAML scalar as text: quotes taken off, a trailing ``# comment`` dropped."""
    text = text.strip()
    if text[:1] in ('"', "'"):
        quote = text[0]
        end = text.find(quote, 1)
        if end < 0:
            raise FrontMatterError(f"unclosed quote in {text!r}")
        return text[1:end]
    return re.sub(r"\s+#.*$", "", text).strip()


def _value(text: str) -> str | list[str]:
    """``[a, b]`` as a list, anything else as a scalar."""
    text = text.strip()
    if not text.startswith("["):
        return _scalar(text)
    text = re.sub(r"\]\s+#.*$", "]", text)
    if not text.endswith("]"):
        raise FrontMatterError(f"unclosed list {text!r}")
    inner = text[1:-1].strip()
    return [_scalar(item) for item in inner.split(",")] if inner else []


def front_matter(text: str) -> tuple[dict[str, Any], str]:
    """The front matter between the first two ``---`` lines, and the text after it; ``{}`` and
    the whole text for a file without one.

    A flat YAML mapping is read: ``key: value``, ``key: [a, b]``, and ``key:`` followed by
    ``- item`` lines. Anything else is a FrontMatterError naming the line.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise FrontMatterError("the front matter has no closing ---") from None
    data: dict[str, Any] = {}
    current: str | None = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.match(r"^\s+-\s*(.*)$", line) or re.match(r"^-\s+(.*)$", line)
        if item and current is not None and isinstance(data[current], list):
            data[current].append(_scalar(item[1]))
            continue
        pair = re.match(r"^([A-Za-z_][\w-]*)\s*:(.*)$", line)
        if not pair:
            raise FrontMatterError(f"cannot read the front matter line {line.strip()!r}")
        current = pair[1]
        rest = pair[2].strip()
        data[current] = [] if not rest or rest.startswith("#") else _value(rest)
    return data, "\n".join(lines[end + 1 :])


def _list(meta: dict[str, Any], name: str) -> list[str]:
    value = meta.get(name)
    if value is None or value == "":
        return []
    return value if isinstance(value, list) else [value]


def _number(item: str, prefix: str) -> int:
    """A reference to another record of the repo: its number (``16``, ``0016``), its file name
    (``0016-slug.md``) or its key (``KB-ADR-16``)."""
    keyed = records.ADR_KEY.match(item)
    if keyed and keyed[1] == prefix:
        return int(keyed[2])
    found = re.match(r"^(\d+)", item.strip())
    if not found:
        raise FrontMatterError(f"{item!r} names no record: a number, a file name or a key")
    return int(found[1])


def file_row(file: AdrFile, number: int, prefix: str, vocab: tags.Vocabulary) -> adr.Row:
    """One file as an adr.Row: key ``<prefix>-ADR-<number>``, the title from its first
    heading (its slug without one), the body after the heading, and what the front matter says.
    A file without a known ``state`` is a FrontMatterError."""
    meta, rest = front_matter(file.text)
    unknown = sorted(set(meta) - set(FRONT_FIELDS))
    if unknown:
        raise FrontMatterError(f"unknown front matter key {unknown[0]!r}")
    state = meta.get("state")
    if not state:
        raise FrontMatterError("no state in the front matter")
    if state not in records.ADR_STATES:
        raise FrontMatterError(f"unknown state {state!r}")
    for name in LIST_FIELDS:
        if any(isinstance(v, list) for v in _list(meta, name)):
            raise FrontMatterError(f"{name}: a list of scalars")
    body_lines = rest.splitlines()
    heading = next((i for i, line in enumerate(body_lines) if line.strip()), None)
    title = ""
    if heading is not None and body_lines[heading].startswith("# "):
        found = HEADING.match(body_lines[heading])
        title = found[1] if found else ""
        body_lines = body_lines[heading + 1 :]
    if not title:
        title = file.name.removesuffix(".md").split("-", 1)[1].replace("-", " ")
    key = records.adr_key(prefix, number)
    text = " ".join(f"{key} {title}".split())
    date = meta.get("date")
    try:
        accepted_on = dt.date.fromisoformat(date) if date else None
    except (TypeError, ValueError) as exc:
        raise FrontMatterError(f"date {date!r} is not YYYY-MM-DD") from exc
    modules = [m.strip().lower() for m in _list(meta, "modules")]
    areas = [a.strip().lower() for a in _list(meta, "areas")]
    return adr.Row(
        ident=key,
        key=key,
        title=records.check_title(text[: records.TITLE_MAX]),
        state=state,
        accepted_on=accepted_on,
        areas=list(dict.fromkeys(t for t in modules + areas if t in vocab.areas)),
        body="\n".join(body_lines).strip("\n"),
        task_keys=[t.strip() for t in _list(meta, "tasks")],
        supersedes=[records.adr_key(prefix, _number(i, prefix)) for i in _list(meta, "supersedes")],
        amends=[records.adr_key(prefix, _number(i, prefix)) for i in _list(meta, "amends")],
    )


# --- status -----------------------------------------------------------------------------

META_NAME = "git_sync"


def meta_name(source: str) -> str:
    """The status record of one git source: ``git_sync:<name>``."""
    return f"{META_NAME}:{source}"


def read_status(tx: Tx, source: str) -> dict[str, Any] | None:
    """The outcome of the source's last run, None before its first."""
    return records.get_meta(tx, meta_name(source))


def write_meta(
    tx: Tx,
    source: str,
    at: dt.datetime,
    *,
    ok: bool,
    error: str | None,
    decisions: int | None = None,
) -> None:
    """``(:Meta {name: 'git_sync:<source>'})``: the outcome of the last run, as the Odoo sync
    keeps its own: ``ok_at`` the last success, which a failure keeps, and ``decisions`` the
    decision records the branch held then (removed for a source without a prefix)."""
    props: dict[str, Any] = {"at": at, "ok": ok, "error": error}
    if ok:
        props["ok_at"] = at
        props["decisions"] = decisions  # None removes the property
    records.set_meta(tx, meta_name(source), **props)


# --- sync -------------------------------------------------------------------------------


def checkout(cfg: Config, source: GitSource) -> Path:
    """The source's checkout; a SyncError when there is none."""
    path = git_path(cfg, source)
    if path is None or not path.is_dir():
        raise SyncError(f"{path or source.path}: no such checkout")
    return path


def fetch(cfg: Config, source: GitSource) -> Fetched:
    """The default branch of the source's checkout, its ``docs/adr`` files there when the source
    has a prefix, its glossary when it names one, and its update notes."""
    path = checkout(cfg, source)
    ref = default_branch(path)
    files = read_files(path, ref) if source.prefix else None
    text = read_glossary(path, ref, source.glossary) if source.glossary else None
    return Fetched(ref, files, text, read_notes(path, ref), path)


def upsert(
    tx: Tx,
    files: list[AdrFile],
    cfg: Config,
    source: GitSource,
    *,
    ref: str,
    at: dt.datetime,
    session: str | None,
) -> adr.Result:
    """The files as read-only decision records of the source's scope (adr.upsert). A file
    whose name has no number, whose front matter cannot be read or names no known state, or
    whose number another file has too, is skipped and named; its record stays as it is."""
    try:
        vocab = tags.load(cfg, source.scope)
    except tags.VocabularyError as exc:
        raise SyncError(str(exc)) from exc
    numbered: dict[int, list[AdrFile]] = {}
    skipped: list[str] = []
    for file in files:
        found = FILE.match(file.name)
        if found is None:
            continue  # a README or a template: not a record
        numbered.setdefault(int(found[1]), []).append(file)
    rows: list[adr.Row] = []
    keep: set[str] = set()
    for number, group in sorted(numbered.items()):
        key = records.adr_key(source.prefix, number)
        if len(group) > 1:
            keep.add(key)
            names = ", ".join(f.name for f in group)
            skipped.append(f"{names} (the number {number} twice)")
            continue
        try:
            rows.append(file_row(group[0], number, source.prefix, vocab))
        except (FrontMatterError, records.RecordError) as exc:
            keep.add(key)
            skipped.append(f"{group[0].name} ({exc})")
    origin = adr.Origin(source="git", match="external_id", origin=ORIGIN, where=ref)
    result = adr.upsert(
        tx, rows, scope=source.scope, origin=origin, at=at, session=session, keep=keep
    )
    result.count = len(numbered)
    result.skipped = skipped
    return result


def upsert_terms(
    tx: Tx,
    text: str | None,
    cfg: Config,
    source: GitSource,
    *,
    ref: str,
    at: dt.datetime,
    session: str | None,
) -> glossary.Result:
    """The glossary *text* as read-only term records of the source's scope (glossary.upsert),
    linked to the records of its scope and global whose keys the terms name. A file absent at
    the branch (*text* None) holds no term: the records of every one are archived as gone."""
    try:
        vocab = tags.load(cfg, source.scope)
    except tags.VocabularyError as exc:
        raise SyncError(str(exc)) from exc
    result = glossary.upsert(
        tx,
        glossary.parse(text or ""),
        scope=source.scope,
        view=sync_odoo.view_of(source.scope),
        vocab=vocab,
        where=ref,
        at=at,
        session=session,
    )
    if text is None:
        result.missing = f"no {source.glossary} at {ref}"
    return result
