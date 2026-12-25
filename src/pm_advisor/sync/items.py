"""What the sync needs to know about a SharePoint file or folder.

Graph returns driveItems as JSON. The delta query has two habits the sync is
built around:

  * it does not return parentReference.path, so an item's place is its
    parent's ID and its own name, and paths are rebuilt from the tree;
  * renaming or moving a folder returns only the folder, not what is in it.

So every item, folders included, is tracked by its ID.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field


def parse_time(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass(frozen=True)
class DriveItem:
    item_id: str
    name: str
    parent_id: str | None
    is_folder: bool = False
    is_root: bool = False
    deleted: bool = False
    size: int | None = None
    etag: str | None = None
    ctag: str | None = None
    quick_xor_hash: str | None = None
    modified_at: dt.datetime | None = None

    @property
    def is_pdf(self) -> bool:
        return not self.is_folder and self.name.lower().endswith(".pdf")

    @classmethod
    def from_graph(cls, obj: dict) -> "DriveItem":
        parent = obj.get("parentReference") or {}
        file = obj.get("file") or {}
        return cls(
            item_id=obj["id"],
            name=obj.get("name") or "",
            parent_id=parent.get("id"),
            is_folder="folder" in obj or "root" in obj,
            is_root="root" in obj,
            deleted="deleted" in obj,
            size=obj.get("size"),
            etag=obj.get("eTag"),
            ctag=obj.get("cTag"),
            quick_xor_hash=(file.get("hashes") or {}).get("quickXorHash"),
            modified_at=parse_time(obj.get("lastModifiedDateTime")),
        )


@dataclass
class DeltaPage:
    items: list[DriveItem] = field(default_factory=list)
    next_link: str | None = None
    delta_link: str | None = None     # set on the last page only


class DeltaExpired(Exception):
    """The saved delta link is too old (Graph answers 410 Gone). Start over
    with a full listing and compare it with what we know."""
