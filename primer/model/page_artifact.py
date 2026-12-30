"""Pages people and agents make, kept as a draft and numbered versions. People know them as artifacts; ``Artifact`` is a
message attachment."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, Field

from primer.model.access import Owned
from primer.model.common import Identifiable

#: Most files in one page: its list of files is one row, and all of them are held in one transaction.
MAX_FILES = 2000
KEPT_VERSIONS = 20
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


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
    id: str = Field(
        ...,
        description="Id of the agent.",
    )


class NeedGraph(BaseModel):
    """A page's need on a graph."""

    kind: Literal["graph"] = Field(
        default="graph",
        description="Always ``graph``; it marks the need as one on a graph.",
    )
    id: str = Field(
        ...,
        description="Id of the graph.",
    )


class NeedTool(BaseModel):
    """A page's need on a tool."""

    kind: Literal["tool"] = Field(
        default="tool",
        description="Always ``tool``; it marks the need as one on a tool.",
    )
    id: str = Field(
        ...,
        description="Id of the tool, as `toolset/tool`.",
    )


class NeedCollection(BaseModel):
    """A page's need on a collection."""

    kind: Literal["collection"] = Field(
        default="collection",
        description="Always ``collection``; it marks the need as one on a collection.",
    )
    id: str = Field(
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
        pattern=r"^/v1/",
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
    def visibility(self) -> Literal["restricted", "authenticated", "public"]:
        """Who may see the page: anybody, everybody signed in, or only the people it or its workspace is shared with."""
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
    "ArtifactSites",
    "KEPT_VERSIONS",
    "MAX_FILES",
    "Need",
    "NeedAgent",
    "NeedApi",
    "NeedCollection",
    "NeedEverything",
    "NeedGraph",
    "NeedTool",
    "PageArtifact",
    "PageFile",
    "PageVersion",
    "SLUG",
    "Site",
    "Snapshot",
    "page_version_id",
]
