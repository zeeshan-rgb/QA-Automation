"""What a read-only look at the Polarion user interface found. Facts only: verdicts are made in `engines/testing/ui_checks.py`."""
from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from urllib.parse import parse_qs, quote, unquote, urlparse

from pydantic import BaseModel, Field

from .errors import ConfigurationError
from .models import utcnow

MAX_PAGES = 10
DEFAULT_SPACE = "_default"
_ITEM = re.compile(r"^[A-Za-z][\w.]*-\d+$")


class UiTargetKind(str, Enum):
    WORK_ITEM = "work_item"
    DOCUMENT = "document"


class UiTarget(BaseModel):
    """One page to open. `ref`: the id of a Work Item, or 'space/name' of a document."""
    kind: UiTargetKind
    ref: str

    def url(self, base_url: str, project_id: str) -> str:
        head = f"{base_url.rstrip('/')}/#/project/{quote(project_id, safe='')}"
        if self.kind == UiTargetKind.WORK_ITEM:
            return f"{head}/workitem?id={quote(self.ref, safe='')}"
        space, name = self.ref.split("/", 1)
        return f"{head}/wiki/" + ("" if space == DEFAULT_SPACE else quote(space, safe="") + "/") + quote(name, safe="")

    @property
    def label(self) -> str:
        return self.ref.removeprefix(DEFAULT_SPACE + "/") if self.kind == UiTargetKind.DOCUMENT else self.ref


class UiLink(BaseModel):
    side: str                           # above | below (the title) | table (Linked Work Items)
    role: str = ""                      # as shown to the user, for example "is derived from"
    item: str = ""
    title: str = ""


class UiMenu(BaseModel):
    """A '+' menu next to the title. It was opened, read and closed; no entry was ever chosen."""
    side: str
    shown: bool = False                 # the '+' is there for this user
    opened: bool = False
    closed: bool = False
    entries: list[str] = Field(default_factory=list)
    problem: str = ""


class UiField(BaseModel):
    id: str
    label: str = ""
    value: str = ""
    panel: bool = False                 # a section with its own title, such as Description or Approvals


class UiShot(BaseModel):
    file: str                           # name inside the evidence folder of the run
    caption: str
    taken_at: datetime = Field(default_factory=utcnow)
    sha256: str = ""


class UiPageState(str, Enum):
    OK = "ok"
    NOT_FOUND = "not_found"             # Polarion says that it does not exist or may not be seen
    TIMEOUT = "timeout"
    UNKNOWN_LAYOUT = "unknown_layout"   # loaded, but not built the way this program knows: nothing is concluded from it
    ERROR = "error"


class UiPage(BaseModel):
    target: UiTarget
    url: str = ""
    state: UiPageState = UiPageState.ERROR
    problem: str = ""
    title: str = ""
    type: str = ""                      # Work Item type as shown
    links: list[UiLink] = Field(default_factory=list)
    has_link_table: bool = False
    menus: list[UiMenu] = Field(default_factory=list)
    fields: list[UiField] = Field(default_factory=list)
    headings: list[str] = Field(default_factory=list)           # documents
    items: list[str] = Field(default_factory=list)              # documents: Work Items in reading order
    messages: list[str] = Field(default_factory=list)           # warnings and errors the user sees
    js_errors: list[str] = Field(default_factory=list)
    shots: list[UiShot] = Field(default_factory=list)
    edit_mode: bool = False             # a Work Item that is in edit mode after the inspection

    def menu(self, side: str) -> UiMenu | None:
        return next((m for m in self.menus if m.side == side), None)


class UiInspection(BaseModel):
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    browser: str = ""
    user: str = ""                      # the name Polarion shows for the person who signed in
    pages: list[UiPage] = Field(default_factory=list)
    stopped_requests: list[str] = Field(default_factory=list)   # requests that could have changed something and were not sent


def parse_targets(text: str, base_url: str, project_id: str) -> list[UiTarget]:
    """'REQ-1, Space/Document' or pasted Polarion addresses, separated by commas, semicolons or new lines."""
    out: list[UiTarget] = []
    for part in (p.strip() for p in re.split(r"[;,\n]", text)):
        if not part:
            continue
        t = _from_url(part, base_url, project_id) if "://" in part else _from_name(part)
        if t not in out:
            out.append(t)
    if len(out) > MAX_PAGES:
        raise ConfigurationError(f"At most {MAX_PAGES} pages can be opened in one run; {len(out)} were given.")
    return out


def _from_name(part: str) -> UiTarget:
    if _ITEM.match(part):
        return UiTarget(kind=UiTargetKind.WORK_ITEM, ref=part)
    space, _, name = part.rpartition("/")
    if not name.strip() or "/" in space:
        raise ConfigurationError(f"'{part}' is neither a Work Item id nor a document. Write for example: REQ-12, or Space/Document name.")
    return UiTarget(kind=UiTargetKind.DOCUMENT, ref=f"{space.strip() or DEFAULT_SPACE}/{name.strip()}")


def _from_url(part: str, base_url: str, project_id: str) -> UiTarget:
    """Only an address of the chosen server and project: a pasted link must not lead the browser anywhere else."""
    u, base = urlparse(part), urlparse(base_url)
    if (u.scheme.lower(), u.netloc.lower(), u.path.strip("/")) != (base.scheme.lower(), base.netloc.lower(), base.path.strip("/")):
        raise ConfigurationError(f"This address does not belong to the chosen server: {part[:120]}")
    path, _, query = u.fragment.partition("?")
    bits = [unquote(b) for b in path.strip("/").split("/")]
    if len(bits) < 3 or bits[0] != "project":
        raise ConfigurationError(f"This is not the address of a Work Item or a document: {part[:120]}")
    if bits[1] != project_id:
        raise ConfigurationError(f"This address belongs to project '{bits[1]}', but the run is for '{project_id}'.")
    item = parse_qs(query).get("id", [""])[0]
    if bits[2] == "workitem" and item:
        return UiTarget(kind=UiTargetKind.WORK_ITEM, ref=item)
    if bits[2] == "wiki" and len(bits) in (4, 5) and bits[-1]:
        return UiTarget(kind=UiTargetKind.DOCUMENT, ref="/".join(bits[3:]) if len(bits) == 5 else f"{DEFAULT_SPACE}/{bits[3]}")
    raise ConfigurationError(f"This is not the address of a Work Item or a document: {part[:120]}")
