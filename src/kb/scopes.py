"""``[scopes]`` in the config file: register a project path, list them, find a path's scope;
a scope's decision-record key prefix, in ``[adr.prefixes]`` or a ``[sources.git.<name>]``; and
the glossary file a scope's git source reads.

The config file is edited by hand, so ``add``, ``set_adr`` and ``set_glossary`` change it as
text: one line inserted or one line rewritten (one table added for a git source), every other
line and comment left as it was.
"""

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from kb.config import PREFIX_RE, glossary_ok, render_default

NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
# scope names kb gives a meaning of its own; a project must not take them
RESERVED = frozenset({"global", "personal", "all"})
HEADER_RE = re.compile(r"^\s*\[\s*scopes\s*\]\s*(#.*)?$")
ADR_HEADER_RE = re.compile(r"^\s*\[\s*adr\s*\.\s*prefixes\s*\]\s*(#.*)?$")
TABLE_RE = re.compile(r"^\s*\[")


class ScopeConflictError(Exception):
    """NAME already maps to another path, or PATH to another name."""


class ScopeNameError(Exception):
    """A name or path ``add`` cannot take at all."""


class PrefixConflictError(Exception):
    """The scope has another prefix already, or keeps its decision records the other way."""


@dataclass(frozen=True)
class Outcome:
    """What ``add`` did: ``added``, ``exists`` (nothing written) or ``updated`` (--force)."""

    action: str
    name: str
    path: str


@dataclass(frozen=True)
class AdrOutcome:
    """What ``set_adr`` did, as ``Outcome``; ``mode`` is ``git`` or ``kb``."""

    action: str
    name: str
    prefix: str
    mode: str


@dataclass(frozen=True)
class GlossaryOutcome:
    """What ``set_glossary`` did, as ``Outcome``; ``glossary`` is the file's path in the repo."""

    action: str
    name: str
    glossary: str


def display(path: Path, home: Path) -> str:
    """*path* with the home directory written as ``~``."""
    try:
        rest = path.relative_to(home)
    except ValueError:
        return str(path)
    return "~" if rest == Path() else f"~/{rest}"


def normalise(raw: str, home: Path, cwd: Path) -> Path:
    """An absolute, resolved path from what the user typed (``~``, relative or absolute)."""
    if raw == "~" or raw.startswith("~/"):
        path = home / raw[2:] if raw != "~" else home
    else:
        path = Path(raw)
        if not path.is_absolute():
            path = cwd / path
    return path.resolve()


def scope_of(scopes: dict[str, Path], path: Path) -> str | None:
    """The scope whose path contains *path*; the longest (most specific) path wins."""
    target = path.resolve()
    best: tuple[int, str] | None = None
    for name, raw in scopes.items():
        root = raw.resolve()
        if target == root or root in target.parents:
            depth = len(root.parts)
            if best is None or depth > best[0]:
                best = (depth, name)
    return best[1] if best else None


def _expand(value: str, home: Path) -> Path:
    if value == "~":
        return home
    if value.startswith("~/"):
        return home / value[2:]
    return Path(value)


def _check(current: dict[str, Path], name: str, path: Path, home: Path, *, force: bool) -> bool:
    """True when NAME already points at PATH; raises when the pair clashes with the file."""
    shown = display(path, home)
    for other, other_path in current.items():
        if other != name and other_path == path:
            raise ScopeConflictError(
                f"{shown} is already the scope {other!r}; edit [scopes] by hand to rename it"
            )
    if name not in current:
        return False
    if current[name] == path:
        return True
    if not force:
        raise ScopeConflictError(
            f"scope {name!r} already points at {display(current[name], home)}; "
            f"--force rewrites it to {shown}"
        )
    return False


def _place(
    text: str,
    name: str,
    entry: str,
    header_re: re.Pattern[str] = HEADER_RE,
    header: str = "[scopes]",
) -> tuple[str, str]:
    """*text* with *entry* written into *header*'s table (``[scopes]`` unless named): NAME's
    line rewritten, else one line added; the table is added at the end when the file lacks it."""
    lines = text.splitlines(keepends=True)
    head = next((i for i, line in enumerate(lines) if header_re.match(line)), None)
    if head is None:
        tail = "" if text.endswith("\n") or not text else "\n"
        sep = "\n" if text.strip() else ""
        return f"{text}{tail}{sep}{header}\n{entry}\n", "added"
    end = next((i for i in range(head + 1, len(lines)) if TABLE_RE.match(lines[i])), len(lines))
    key_re = re.compile(rf'^\s*("?){re.escape(name)}\1\s*=')
    for i in range(head + 1, end):
        if key_re.match(lines[i]):
            lines[i] = entry + "\n"
            return "".join(lines), "updated"
    # after the section's last non-blank line, so a blank line before the next table stays
    last = max((i for i in range(head + 1, end) if lines[i].strip()), default=head)
    if not lines[last].endswith("\n"):
        lines[last] += "\n"
    lines.insert(last + 1, entry + "\n")
    return "".join(lines), "added"


def add(text: str | None, name: str, path: Path, home: Path, *, force: bool) -> tuple[str, Outcome]:
    """The config text with ``name = "path"`` in ``[scopes]``, and what changed.

    *text* None means the file does not exist yet: it starts from the default config.
    Raises ScopeNameError for a name kb cannot take, ScopeConflictError when the pair clashes
    with an existing one (``force`` rewrites NAME's line; a path that belongs to another name
    is never taken over, because renaming a scope would orphan its records).
    """
    if not NAME_RE.fullmatch(name):
        raise ScopeNameError(f"scope name {name!r}: use letters, digits, '_' and '-'")
    if name in RESERVED:
        raise ScopeNameError(f"scope name {name!r} is reserved by kb")
    text = render_default() if text is None else text
    try:
        raw = tomllib.loads(text).get("scopes", {})
    except tomllib.TOMLDecodeError as exc:
        raise ScopeNameError(f"the config file is not valid TOML: {exc}") from exc
    current = {key: _expand(str(value), home).resolve() for key, value in raw.items()}
    shown = display(path, home)
    if _check(current, name, path, home, force=force):
        return text, Outcome("exists", name, shown)
    entry = f"{name} = {json.dumps(shown, ensure_ascii=False)}"
    new, action = _place(text, name, entry)
    return new, Outcome(action, name, shown)


def _git_header_re(name: str) -> re.Pattern[str]:
    return re.compile(rf'^\s*\[\s*sources\s*\.\s*git\s*\.\s*("?){re.escape(name)}\1\s*\]\s*(#.*)?$')


def _set_table(text: str, header_re: re.Pattern[str], header: str, values: dict[str, str]) -> str:
    """*text* with each ``key = value`` of *values* in the table *header*: a key's line
    rewritten, else added after the table's last line; the table is added at the end of the
    file when it lacks it. Every other line, the table's other keys included, stays."""
    lines = text.splitlines(keepends=True)
    head = next((i for i, line in enumerate(lines) if header_re.match(line)), None)
    if head is None:
        tail = "" if text.endswith("\n") or not text else "\n"
        sep = "\n" if text.strip() else ""
        body = "".join(f"{key} = {value}\n" for key, value in values.items())
        return f"{text}{tail}{sep}{header}\n{body}"
    end = next((i for i in range(head + 1, len(lines)) if TABLE_RE.match(lines[i])), len(lines))
    for key, value in values.items():
        key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
        hit = next((i for i in range(head + 1, end) if key_re.match(lines[i])), None)
        if hit is not None:
            lines[hit] = f"{key} = {value}\n"
            continue
        last = max((i for i in range(head + 1, end) if lines[i].strip()), default=head)
        if not lines[last].endswith("\n"):
            lines[last] += "\n"
        lines.insert(last + 1, f"{key} = {value}\n")
        end += 1
    return "".join(lines)


def set_adr(
    text: str | None, name: str, prefix: str, *, git: bool, force: bool
) -> tuple[str, AdrOutcome]:
    """The config text with the decision-record key prefix of scope NAME, and what changed.

    kb mode (``git`` false): ``NAME = "PREFIX"`` in ``[adr.prefixes]``. Git mode: the table
    ``[sources.git.NAME]`` enabled, bound to scope NAME, with that prefix; its ``path`` is left
    as it is, so a new table reads the scope's own checkout. NAME must already be a scope in
    ``[scopes]``. Raises ScopeNameError for a prefix or a scope kb cannot take, and
    PrefixConflictError when NAME has another prefix (``force`` rewrites it, and the keys of
    its records change with it) or keeps its records the other way. Whether another source
    holds PREFIX is for the caller to learn by loading the result.
    """
    mode = "git" if git else "kb"
    if not PREFIX_RE.fullmatch(prefix):
        raise ScopeNameError(
            f"prefix {prefix!r}: upper case letters and digits, a letter first (KIO, NXA, KB)"
        )
    text, data = _scope_config(text, name)
    kb_prefix = data.get("adr", {}).get("prefixes", {}).get(name)
    table = _git_table(data, name)
    # an empty prefix reads no docs/adr: a glossary-only source keeps no decision records
    git_prefix = (table.get("prefix") or None) if table.get("enabled") is True else None
    current, other = (git_prefix, kb_prefix) if git else (kb_prefix, git_prefix)
    if other is not None:
        where = "[adr.prefixes]" if git else f"[sources.git.{name}]"
        kept = "in kb" if git else "in git"
        raise PrefixConflictError(
            f"scope {name!r} keeps its decision records {kept} ({where}); change that by hand"
        )
    if current == prefix and (not git or table.get("scope") == name):
        return text, AdrOutcome("exists", name, prefix, mode)
    if current is not None and current != prefix and not force:
        raise PrefixConflictError(
            f"scope {name!r} already has the prefix {current!r}; --force rewrites it to "
            f"{prefix!r}, and the keys of its decision records change with it"
        )
    if git:
        values = {"enabled": "true", "scope": json.dumps(name), "prefix": json.dumps(prefix)}
        new = _set_table(text, _git_header_re(name), f"[sources.git.{name}]", values)
    else:
        entry = f"{name} = {json.dumps(prefix)}"
        new, _ = _place(text, name, entry, ADR_HEADER_RE, "[adr.prefixes]")
    return new, AdrOutcome("added" if current is None else "updated", name, prefix, mode)


def set_glossary(text: str | None, name: str, glossary: str) -> tuple[str, GlossaryOutcome]:
    """The config text with the git source ``[sources.git.NAME]`` enabled, bound to scope NAME
    and reading the glossary file *glossary*, and what changed. A ``prefix`` and a ``path``
    already in the table stay as they are. NAME must already be a scope in ``[scopes]``; a path
    that is not a file of the repository is a ScopeNameError. Whether the result loads (another
    enabled source bound to NAME) is for the caller to learn by loading it.
    """
    if not glossary_ok(glossary):
        raise ScopeNameError(
            f"glossary {glossary!r}: the file's path inside the repository, relative "
            "(CONTEXT.md, docs/glossary.md)"
        )
    text, data = _scope_config(text, name)
    table = _git_table(data, name)
    enabled = table.get("enabled") is True
    current = table.get("glossary", "CONTEXT.md")  # the default a table leaves out
    if enabled and table.get("scope") == name and current == glossary:
        return text, GlossaryOutcome("exists", name, glossary)
    values = {"enabled": "true", "scope": json.dumps(name), "glossary": json.dumps(glossary)}
    new = _set_table(text, _git_header_re(name), f"[sources.git.{name}]", values)
    return new, GlossaryOutcome("updated" if enabled else "added", name, glossary)


def _scope_config(text: str | None, name: str) -> tuple[str, dict]:
    """The config text (the default one for a missing file) and its data; NAME must be a scope
    in ``[scopes]`` already."""
    text = render_default() if text is None else text
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ScopeNameError(f"the config file is not valid TOML: {exc}") from exc
    if name not in data.get("scopes", {}):
        raise ScopeNameError(f"scope {name!r} is not in [scopes]: kb scope add {name} PATH first")
    return text, data


def _git_table(data: dict, name: str) -> dict:
    """``[sources.git.NAME]`` as written, ``{}`` when the file has none."""
    table = data.get("sources", {}).get("git", {}).get(name)
    return table if isinstance(table, dict) else {}
