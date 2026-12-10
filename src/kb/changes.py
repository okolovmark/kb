"""What a sync does to one record: the line its summary and dry run print, and the JSON."""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Change:
    """What one sync does to one record: ``new``, the fields and links it changes, closed (a
    task gone from Odoo) or archived (a decision record superseded, retired or gone)."""

    id: int | None  # None for a new record in a dry run: its id was rolled back
    key: str
    title: str
    kind: str  # new | updated | closed | archived
    what: list[str] = field(default_factory=list)

    def line(self) -> str:
        if self.kind == "new":
            return f"new {self.title}" + (f": {'; '.join(self.what)}" if self.what else "")
        return f"[{self.id}] {self.key}: {'; '.join(self.what)}"

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "key": self.key, "kind": self.kind, "changes": self.what}
