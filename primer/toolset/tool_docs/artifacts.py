"""Docs for the ``artifacts`` toolset: pages that are made from files and opened in the browser."""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_DRAFT = (
    '{id: "page-3f2a", title: "Weekly sales", description: "", slug: "weekly-sales", visibility: "restricted", may: "owner", '
    'workspace_id: "ws-1", created_at: "2026-05-31T09:00:00Z", updated_at: "2026-05-31T09:00:00Z", preview_url: "/a/_draft/page-3f2a", '
    'draft: {entry: "index.html", files: 3, size: 20480, needs: [{kind: "agent", id: "sales"}], taken_at: "2026-05-31T09:00:00Z"}, '
    'versions: []}'
)
_LIVE = (
    '{id: "page-3f2a", title: "Weekly sales", ..., url: "/a/weekly-sales", visibility: "restricted", live: 2, versions: [1, 2]}'
)
_OFF = '{id: "page-3f2a", title: "Weekly sales", ..., visibility: "restricted", preview_url: "/a/_draft/page-3f2a", versions: [1, 2]}'
_THE_PAGE = "the page as `{id, title, description, slug, url, visibility, may, workspace_id, live, preview_url, draft, versions}`"
_FILES = (
    ToolErrorDoc(
        type="bad-request",
        meaning="no HTML file, no index.html among several, too many files, or needs that name something missing; the message says which",
    ),
)

DOCS: dict[str, ToolDoc] = {
    "create_artifact": ToolDoc(
        purpose="Make a web page from files you wrote, as a draft that only people who may change it can open.",
        when=(
            "Use when the user should get a page to open in the browser: a report, a dashboard, a small tool. Write plain HTML, CSS and "
            "JavaScript with an index.html first. A page can call tools and run agents and graphs as the person looking at it, with "
            "/a/_client/primer.js: list each of them in needs. Give the user preview_url, and publish_artifact when they like it."
        ),
        returns=f"{_THE_PAGE}; the addresses are paths on this primer server, give them to the user as they are.",
        errors=(*_FILES, ToolErrorDoc(type="conflict", meaning="the slug you chose is taken")),
        examples=(
            ToolExample(
                args={
                    "source": "disk", "path": "out/sales", "title": "Weekly sales", "needs": [{"kind": "agent", "id": "sales"}],
                },
                returns=_DRAFT,
            ),
        ),
    ),
    "update_draft": ToolDoc(
        purpose="Replace the draft of a page with the files as they are now.",
        when=(
            "Use when you changed the files of a page: a draft is a copy, so it does not follow them. What people see changes only with "
            "publish_artifact. needs stays as it was when you leave it out."
        ),
        returns=f"{_THE_PAGE}.",
        errors=_FILES,
        examples=(ToolExample(args={"artifact_id": "page-3f2a", "source": "disk", "path": "out/sales"}, returns=_DRAFT),),
    ),
    "publish_artifact": ToolDoc(
        purpose="Make the draft of a page the version that people see.",
        when=(
            "Use when the user wants the page, or its new state, to be seen. It opens at url for whoever its visibility lets in. Older "
            "versions stay, so activate_version can go back. The slug cannot change after this."
        ),
        returns=f"{_THE_PAGE}, live being the new number.",
        examples=(ToolExample(args={"artifact_id": "page-3f2a"}, returns=_LIVE),),
    ),
    "unpublish_artifact": ToolDoc(
        purpose="Take a page away from the people who see it, keeping its draft and versions.",
        when="Use when nobody should open the page for now. activate_version or publish_artifact brings it back at the same address.",
        returns=f"{_THE_PAGE}, without url and live.",
        examples=(ToolExample(args={"artifact_id": "page-3f2a"}, returns=_OFF),),
    ),
    "list_artifacts": ToolDoc(
        purpose="List the pages the user has, or that are shared with them, newest first.",
        when="Use when you need the id of a page or want to see what there is. With workspace_id only those made in that workspace.",
        returns=f"`{{next_cursor, artifacts}}`, each {_THE_PAGE}.",
        examples=(ToolExample(args={}, returns=f"{{next_cursor: null, artifacts: [{_LIVE}]}}"),),
    ),
    "get_artifact": ToolDoc(
        purpose="Read one page: its addresses, who may open it, its draft and its versions.",
        when="Use when you know the id and need its current state, such as whether the owner has confirmed that it goes public.",
        returns=f"{_THE_PAGE}. asks_public is there while it waits for that.",
        examples=(ToolExample(args={"artifact_id": "page-3f2a"}, returns=_LIVE),),
    ),
    "activate_version": ToolDoc(
        purpose="Make a version that is kept the one people see.",
        when="Use when a new version is wrong, or a page that was unpublished should come back. The newest 20 versions are kept.",
        returns=f"{_THE_PAGE}.",
        errors=(ToolErrorDoc(type="not-found", meaning="also that this version is not kept any more"),),
        examples=(ToolExample(args={"artifact_id": "page-3f2a", "number": 1}, returns=_LIVE),),
    ),
    "set_artifact_access": ToolDoc(
        purpose="Say who may open a page.",
        when=(
            "Use when the user says who should see it. restricted: its owners, the people of its workspace, and people. authenticated: "
            "everybody signed in. public: anybody on the internet; an owner has to confirm that in the console first, so tell the user. "
            "people is the whole list by user id, which lookup_users finds. Only owners may do this."
        ),
        returns=f"{_THE_PAGE}, and `note` when it waits for the owner.",
        errors=(ToolErrorDoc(type="validation-error", meaning="also that somebody in people is not a user it can be shared with"),),
        examples=(
            ToolExample(args={"artifact_id": "page-3f2a", "visibility": "authenticated"}, returns=_LIVE),
            ToolExample(
                args={"artifact_id": "page-3f2a", "visibility": "public"},
                returns='{..., visibility: "restricted", note: "Waiting for the owner to confirm. The page stays restricted until then."}',
            ),
        ),
    ),
    "delete_artifact": ToolDoc(
        purpose="Delete a page with its draft and all of its versions.",
        when=(
            "Use when the user wants it gone for good. It cannot be undone; unpublish_artifact hides a page and keeps it. Only owners may "
            "do this."
        ),
        returns="`{deleted: true}`.",
        examples=(ToolExample(args={"artifact_id": "page-3f2a"}, returns="{deleted: true}"),),
    ),
}
