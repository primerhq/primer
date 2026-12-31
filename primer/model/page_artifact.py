"""Pages people and agents make, kept as a draft and numbered versions. People know them as artifacts; ``Artifact`` is a
message attachment."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, ClassVar, Literal

from pydantic import AfterValidator, BaseModel, Field

from primer.common.toolset_ids import canonical_toolset_id
from primer.model.access import Owned
from primer.model.common import Identifiable

#: Most files in one page: its list of files is one row, and all of them are held in one transaction.
MAX_FILES = 2000
KEPT_VERSIONS = 20
#: Most things one page asks for: the viewer reads them all before they say yes.
MAX_NEEDS = 50
MAX_TITLE = 200
MAX_DESCRIPTION = 500
#: What a page brings into a question to its viewer: no control characters, none that show nothing, and none that change the direction of
#: the text around it.
_PLAIN = r"[^\x00-\x1f\x7f-\x9f\u00ad\u061c\u115f\u1160\u180e\u200b\u200e\u200f\u2028-\u202e\u2060-\u206f\u3164\ufeff\uffa0]"
PLAIN_TEXT = rf"^{_PLAIN}+$"
NeedId = Annotated[str, Field(min_length=1, max_length=200, pattern=PLAIN_TEXT)]
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def _named_as_now(tool: str) -> str:
    """The id with the name its toolset has now. An old name still works, and would pass for another tool."""
    toolset, separator, name = tool.rpartition("__")
    return f"{canonical_toolset_id(toolset)}{separator}{name}"


ToolId = Annotated[NeedId, AfterValidator(_named_as_now)]


class PageFile(BaseModel):
    """One file of a page, held in the object store."""

    object_id: str = Field(
        ...,
        description="The id of the object in the object store that holds the file's bytes.",
    )
    size: int = Field(
        ...,
        ge=0,
        description="The size of the file in bytes.",
    )
    mime_type: str = Field(
        ...,
        description="The MIME type of the file.",
    )
    sha256: str = Field(
        ...,
        description="The sha256 digest of the file's bytes, in hex.",
    )


class NeedAgent(BaseModel):
    """A page's need on an agent."""

    kind: Literal["agent"] = Field(
        default="agent",
        description="Always ``agent``; it marks the need as one on an agent.",
    )
    id: NeedId = Field(
        ...,
        description="Id of the agent.",
    )


class NeedGraph(BaseModel):
    """A page's need on a graph."""

    kind: Literal["graph"] = Field(
        default="graph",
        description="Always ``graph``; it marks the need as one on a graph.",
    )
    id: NeedId = Field(
        ...,
        description="Id of the graph.",
    )


class NeedTool(BaseModel):
    """A page's need on a tool."""

    kind: Literal["tool"] = Field(
        default="tool",
        description="Always ``tool``; it marks the need as one on a tool.",
    )
    id: ToolId = Field(
        ...,
        description="Id of the tool, as `toolset__tool`.",
    )


class NeedCollection(BaseModel):
    """A page's need on a collection."""

    kind: Literal["collection"] = Field(
        default="collection",
        description="Always ``collection``; it marks the need as one on a collection.",
    )
    id: NeedId = Field(
        ...,
        description="Id of the collection.",
    )
    change: bool = Field(
        default=False,
        description="Also change it, not only read it.",
    )


class NeedApi(BaseModel):
    """A page's need on one API call."""

    kind: Literal["api"] = Field(
        default="api",
        description="Always ``api``; it marks the need as one on an API call.",
    )
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = Field(
        ...,
        description="The HTTP method of the call.",
    )
    path: str = Field(
        ...,
        max_length=300,
        pattern=rf"^/v1/{_PLAIN}+$",
        description="The path of the call on this server.",
    )


class NeedEverything(BaseModel):
    """A page that needs everything it is given."""

    kind: Literal["everything"] = Field(
        default="everything",
        description="Always ``everything``; it marks the need as one for everything.",
    )


Need = Annotated[NeedAgent | NeedGraph | NeedTool | NeedCollection | NeedApi | NeedEverything, Field(discriminator="kind")]


class Snapshot(BaseModel):
    """The files of a page at one moment. It never changes; a new one takes its place."""

    entry: str = Field(
        ...,
        description="Path of the HTML file that opens the page.",
    )
    files: dict[str, PageFile] = Field(
        ...,
        description="The files of the page, by path.",
    )
    needs: list[Need] = Field(
        default_factory=list,
        description="What the page needs when it runs.",
    )
    taken_by: str | None = Field(
        default=None,
        description="Who made the snapshot, when known.",
    )
    taken_at: datetime = Field(
        ...,
        description="When the snapshot was taken.",
    )


#: Only the people it or its workspace is shared with, everybody signed in, or anybody.
Visibility = Literal["restricted", "authenticated", "public"]


class PublicRequest(BaseModel):
    """Somebody asks to open a page to people who are not signed in. An owner answers, in the console."""

    by: str | None = Field(
        default=None,
        description="Who asks, or whose run does, when known.",
    )
    at: datetime = Field(
        ...,
        description="When it was asked.",
    )
    session_id: str | None = Field(
        default=None,
        description="The session it was asked in, when it was one.",
    )


class PublicConfirmed(BaseModel):
    """The owner's yes to a page that opens without a sign-in."""

    by: str | None = Field(
        default=None,
        description="The owner who said yes, when known.",
    )
    at: datetime = Field(
        ...,
        description="When they did.",
    )


#: What a page has that is not public: written whenever it is taken off, so that the next time asks again.
NOT_PUBLIC: dict[str, Any] = {"anonymous": False, "public_request": None, "public_confirmed": None}


class PageArtifact(Owned, Identifiable):
    """A page: a draft nobody sees yet, and the numbered versions people do see."""

    _id_prefix: ClassVar[str] = "page"

    workspace_id: str | None = Field(
        default=None,
        description="The workspace it was made in; empty once that is deleted. Who may use the workspace may use the page.",
    )
    slug: str = Field(
        ...,
        pattern=r"^[a-z0-9][a-z0-9-]{0,62}$",
        description="Its address on this server, after /a/.",
    )
    title: str = Field(
        ...,
        min_length=1,
        max_length=MAX_TITLE,
        pattern=PLAIN_TEXT,
        description="What the page is called.",
    )
    description: str = Field(
        default="",
        description="A short line about the page.",
    )
    anonymous: bool = Field(
        default=False,
        description="Opens without a sign-in. Kept apart from `access`, which is rebuilt when sharing changes.",
    )
    public_request: PublicRequest | None = Field(
        default=None,
        description="Set while the page waits for its owner's yes to go public.",
    )
    public_confirmed: PublicConfirmed | None = Field(
        default=None,
        description="The owner's yes that made the page public.",
    )
    draft: Snapshot | None = Field(
        default=None,
        description="The working draft; empty when nothing is being worked on.",
    )
    live: int | None = Field(
        default=None,
        description="Number of the version people see; empty when nothing is published.",
    )
    last_version: int = Field(
        default=0,
        description="Number of the last version made; zero when none is.",
    )
    kept: list[int] = Field(
        default_factory=list,
        description="Numbers of the versions that are still kept, oldest first.",
    )
    created_at: datetime = Field(
        ...,
        description="When the page was created.",
    )
    updated_at: datetime = Field(
        ...,
        description="When the page was last changed.",
    )

    @property
    def visibility(self) -> Visibility:
        """Who may see the page."""
        if self.anonymous:
            return "public"
        if self.access.public:
            return "authenticated"
        return "restricted"


def page_version_id(page_id: str, number: int) -> str:
    """The id of one published version of a page."""
    return f"{page_id}-v{number}"


class PageVersion(Identifiable):
    """A published state of a page. It never changes."""

    page_id: str = Field(
        ...,
        description="Id of the page the version belongs to.",
    )
    number: int = Field(
        ...,
        ge=1,
        description="The number of the version, counted from 1 on the page.",
    )
    snapshot: Snapshot = Field(
        ...,
        description="The state of the page as it was published.",
    )
    published_by: str | None = Field(
        default=None,
        description="Who published the version, when known.",
    )
    published_at: datetime = Field(
        ...,
        description="When the version was published.",
    )


class ArtifactPermission(Identifiable):
    """What one person allowed one page to do as them. The page's own list decides what is asked for, never the page's code."""

    artifact_id: str = Field(
        ...,
        description="The page that may.",
    )
    viewer: str = Field(
        ...,
        description="The person it does it as; `system` when sign-in is switched off.",
    )
    items: list[Need] = Field(
        ...,
        description="What was allowed.",
    )
    given_at: datetime = Field(
        ...,
        description="When it was allowed. A pass names this moment, so one from before a change is no longer good.",
    )


#: One whole host over HTTPS: no wildcard, no path, and nothing that could end the policy it is written into.
Site = Annotated[str, Field(pattern=r"^https://[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?$")]

ARTIFACT_SITES_ID = "artifact-sites"


class ArtifactSites(Identifiable):
    """The other sites pages may use, one list per kind; one row for the whole install. Empty lists: a page reaches nothing but itself."""

    scripts: list[Site] = Field(
        default_factory=list,
        description="Hosts a page may load scripts from.",
    )
    styles: list[Site] = Field(
        default_factory=list,
        description="Hosts a page may load styles from.",
    )
    images: list[Site] = Field(
        default_factory=list,
        description="Hosts a page may load images, audio and video from.",
    )
    fonts: list[Site] = Field(
        default_factory=list,
        description="Hosts a page may load fonts from.",
    )
    data: list[Site] = Field(
        default_factory=list,
        description="Sites a page may exchange data with, each as https://<host>.",
    )


__all__ = [
    "ARTIFACT_SITES_ID",
    "ArtifactPermission",
    "ArtifactSites",
    "KEPT_VERSIONS",
    "MAX_DESCRIPTION",
    "MAX_FILES",
    "MAX_NEEDS",
    "MAX_TITLE",
    "NOT_PUBLIC",
    "Need",
    "NeedAgent",
    "NeedApi",
    "NeedCollection",
    "NeedEverything",
    "NeedGraph",
    "NeedTool",
    "PLAIN_TEXT",
    "PageArtifact",
    "PageFile",
    "PageVersion",
    "PublicConfirmed",
    "PublicRequest",
    "SLUG",
    "Site",
    "Snapshot",
    "Visibility",
    "page_version_id",
]
