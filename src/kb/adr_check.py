"""Whether the decision records kb holds for a scope can be read: ``kb adr check``, and the
warning the reads of decision records print.

kb holds a copy of each project's decision records, made by the last sync. An empty search must
mean "no record says so", never "kb has no copy": an unconfigured source, a sync that never ran
or keeps failing, an Odoo without the model all leave kb empty or behind without a word, and a
reader would take a deliberate design for a bug. So the copy is checked: *unavailable* when it
cannot be read at all or is older than ``[adr] stale_hours``, *out of date* when the last sync
failed and the copy is still younger than that. A source whose last sync saw no record has
none: that zero is no problem.
"""

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from neo4j import ManagedTransaction

from kb import sync_git, sync_odoo
from kb.config import Config, config_path

UNAVAILABLE = "decision records unavailable"
OUT_OF_DATE = "decision records may be out of date"
# past this many hours an age is said in days
HOURS_SHOWN = 48


@dataclass
class Check:
    """The state of one scope's decision records: how many kb holds and what is wrong."""

    scope: str
    count: int = 0
    configured: bool = False  # a source or a kb prefix gives the scope decision records
    unavailable: list[str] = field(default_factory=list)
    out_of_date: list[str] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return not self.unavailable

    @property
    def lines(self) -> list[str]:
        """The problems, the ones that stop a reader first."""
        return [*self.unavailable, *self.out_of_date]

    def to_json(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "count": self.count,
            "configured": self.configured,
            "available": self.available,
            "unavailable": self.unavailable,
            "out_of_date": self.out_of_date,
        }


def check(tx: ManagedTransaction, cfg: Config, scope: str, now: dt.datetime) -> Check:
    """The decision records of *scope*: every enabled Odoo source bound to it, every enabled git
    source with a prefix bound to it, and a kb prefix (kb mode, where kb is the truth)."""
    odoo = [name for name, s in cfg.sources.enabled_odoo().items() if s.scope == scope]
    git = [name for name, s in cfg.sources.enabled_git().items() if s.scope == scope and s.prefix]
    manual = scope in cfg.adr.prefixes
    result = Check(scope, count=_count(tx, scope), configured=bool(odoo or git or manual))
    if not result.configured:
        result.unavailable.append(
            f"{UNAVAILABLE}: no source of decision records is set for {scope}, so kb holds none "
            "and every ADR search comes back empty. Fix: add a [sources.odoo.<name>] (or a "
            f"[sources.git.<name>] with a prefix) bound to this scope to {config_file()} "
            "(kb docs/configuration.md), then kb sync odoo"
        )
        return result
    limit = dt.timedelta(hours=cfg.adr.stale_hours)
    # a zero is real when kb is the truth, or when a source's last sync saw no record
    zero_said = manual
    for kind, name, status in [
        *(("odoo", n, sync_odoo.read_status(tx, n)) for n in odoo),
        *(("git", n, sync_git.read_status(tx, n)) for n in git),
    ]:
        said = _source(result, status, kind=kind, name=name, limit=limit, now=now)
        zero_said = zero_said or said
    if result.count == 0 and not zero_said and not result.unavailable:
        command = "kb sync odoo" if odoo else "kb sync git"
        result.unavailable.append(
            f"{UNAVAILABLE}: kb holds no decision record of {scope} though a source is set for "
            f"it, and no sync said that source has none. Fix: {command}"
        )
    return result


def _source(
    result: Check,
    status: dict[str, Any] | None,
    *,
    kind: str,
    name: str,
    limit: dt.timedelta,
    now: dt.datetime,
) -> bool:
    """Add what is wrong with one source's copy to *result*; True when its last successful
    sync saw no decision record at all (a zero it explains)."""
    command = f"kb sync {kind}"
    what = f"the {'Odoo' if kind == 'odoo' else 'git'} source {name}"
    if status is None:
        if result.count:  # synced by a kb that kept no status (git): a copy of unknown age
            result.out_of_date.append(
                f"{OUT_OF_DATE}: {what} has no sync status yet, so the age of the copy kb holds "
                f"is unknown. Fix: {command}"
            )
        else:
            result.unavailable.append(
                f"{UNAVAILABLE}: {what} has never synced, so kb holds none of its decision "
                f"records. Fix: {command}"
            )
        return False
    at = status.get("at")
    ok = bool(status.get("ok"))
    # a status written before ok_at was kept: its time is the last success only when it was one
    ok_at = status.get("ok_at") or (at if ok else None)
    failed = f"the last sync failed at {stamp(at)}: {status.get('error')}"
    if ok_at is None:
        result.unavailable.append(
            f"{UNAVAILABLE}: {what} has never synced successfully; {failed}. "
            f"Fix: what the error names, then {command}"
        )
        return False
    age = now - ok_at
    if age > limit:
        hours = int(limit.total_seconds() // 3600)
        copy = f"the copy is from {stamp(ok_at)}, {span(age)} old (limit {hours} h)"
        result.unavailable.append(
            f"{UNAVAILABLE}: {copy}; {failed}. Fix: what the error names, then {command}"
            if not ok
            else f"{UNAVAILABLE}: {copy}. Fix: {command}"
        )
    elif not ok:
        result.out_of_date.append(
            f"{OUT_OF_DATE}: the last sync of {what} failed at {stamp(at)} "
            f"({status.get('error')}); reads use the copy from {stamp(ok_at)}, {span(age)} old"
        )
    if status.get("decision_model") is False:
        result.unavailable.append(
            f"{UNAVAILABLE}: the Odoo of the source {name} has no project.decision.record, so "
            "kb holds no decision record of it. Fix: install the model there, or bind the "
            "scope to the source that keeps the records"
        )
        return False
    return status.get("decisions") == 0


def _count(tx: ManagedTransaction, scope: str) -> int:
    """The live decision records of the scope: archived ones (superseded, retired) left out."""
    row = tx.run(
        "MATCH (r:Record:Adr {scope: $scope}) WHERE r.archived_at IS NULL RETURN count(r) AS n",
        scope=scope,
    ).single()
    return row["n"] if row else 0


def config_file() -> str:
    """The config file kb reads, under ``~`` when it is in the home directory."""
    path = config_path(Path.home())
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        return str(path)


def stamp(at: dt.datetime | None) -> str:
    """The instant as kb prints one: ``2026-09-14 08:02Z``."""
    return f"{at.astimezone(dt.UTC):%Y-%m-%d %H:%M}Z" if at else "-"


def span(age: dt.timedelta) -> str:
    """``43 h`` up to two days, ``3 days`` past them; never below ``0 h``."""
    hours = max(0, int(age.total_seconds() // 3600))
    return f"{hours} h" if hours < HOURS_SHOWN else f"{hours // 24} days"
