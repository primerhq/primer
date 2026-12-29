"""The files kept with a workspace, and the links to them."""

from __future__ import annotations

from fastapi import APIRouter, Body, Path, Query, Request, Response
from fastapi.responses import PlainTextResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from primer.access.person import person_from_request
from primer.api.deps import get_storage_provider, require_auth
from primer.api.errors import common_responses
from primer.api.return_to import sign_in_url
from primer.api.route_tools import route_tool
from primer.api.stored_file_response import answer_file
from primer.model.except_ import BadRequestError, NotFoundError
from primer.model.stored_file import StoredFileInfo
from primer.model.user import User
from primer.object_store.stored_files import StoredFiles, StoredFilesUsage

stored_files_router = APIRouter(tags=["stored files"])
file_links_router = APIRouter(tags=["stored files"])


def _files(request: Request) -> StoredFiles:
    return StoredFiles(get_storage_provider(request), request.app.state.object_store_registry)


class StoredFileListing(BaseModel):
    """One page of a workspace's stored files."""

    folders: list[str] = Field(default_factory=list, description="Full paths of the folders directly in the folder listed; on the first page only.")
    files: list[StoredFileInfo] = Field(default_factory=list, description="The files, by path.")
    next_cursor: str | None = Field(default=None, description="Pass it as ``cursor`` for the next page; null on the last.")


class MoveStoredFile(BaseModel):
    """Body of ``POST /workspaces/{id}/stored_files/move``."""

    model_config = ConfigDict(extra="forbid")

    src: str = Field(..., description="The path of the file or folder to move.")
    dst: str = Field(..., description="The path to move it to.")


class MovedStoredFiles(BaseModel):
    """Answer of the move: how many files moved."""

    moved: int = Field(..., description="The number of files that moved.")


class DeletedStoredFiles(BaseModel):
    """Answer of the deletion: how many files were deleted."""

    deleted: int = Field(..., description="The number of files deleted.")


@stored_files_router.get(
    "/workspaces/{workspace_id}/stored_files",
    response_model=StoredFileListing,
    summary="List a workspace's stored files",
    responses=common_responses(400, 403, 404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def list_stored_files(
    request: Request,
    workspace_id: str = Path(...),
    under: str = Query("", description="List the folder's contents, or every file below it with ``recursive``."),
    recursive: bool = Query(False, description="List every file below ``under``, not only the direct ones."),
    cursor: str | None = Query(None, description="The ``next_cursor`` of the previous page."),
    limit: int = Query(200, ge=1, le=200, description="The most files one page answers."),
) -> StoredFileListing:
    person = person_from_request(request)
    page = await _files(request).list(person, workspace_id, under=under, recursive=recursive, cursor=cursor, limit=limit)
    return StoredFileListing(
        folders=page.folders, files=[StoredFileInfo.of(row) for row in page.files], next_cursor=page.next_cursor,
    )


@stored_files_router.get(
    "/workspaces/{workspace_id}/stored_files/usage",
    response_model=StoredFilesUsage,
    summary="How much a workspace's stored files take",
    responses=common_responses(400, 403, 404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def stored_files_usage(request: Request, workspace_id: str = Path(...)) -> StoredFilesUsage:
    person = person_from_request(request)
    return await _files(request).usage(person, workspace_id)


@stored_files_router.get(
    "/workspaces/{workspace_id}/stored_files/content",
    response_class=Response,
    summary="Read a stored file's bytes",
    responses=common_responses(400, 403, 404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def read_stored_file(
    request: Request, workspace_id: str = Path(...), path: str = Query(..., description="The file's path within the workspace."),
) -> Response:
    person = person_from_request(request)
    files = _files(request)
    row = await files.get(person, workspace_id, path)
    return answer_file(request, files, row, inline=False)


@stored_files_router.put(
    "/workspaces/{workspace_id}/stored_files/content",
    response_model=StoredFileInfo,
    summary="Write a stored file's bytes",
    responses=common_responses(400, 403, 404, 409, 500),
    openapi_extra={"requestBody": {
        "required": True, "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    }},
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def write_stored_file(
    request: Request,
    workspace_id: str = Path(...),
    path: str = Query(..., description="The file's path within the workspace."),
    overwrite: bool = Query(True, description="Replace a file already at the path."),
) -> StoredFileInfo:
    person = person_from_request(request)
    content_type = request.headers.get("content-type", "").lower()
    if content_type.startswith("multipart/form-data"):
        raise BadRequestError("send the file itself as the body, not a form")
    mime_type = None if content_type.startswith("application/x-www-form-urlencoded") else content_type
    row = await _files(request).write(person, workspace_id, path, request.stream(), mime_type=mime_type, overwrite=overwrite)
    return StoredFileInfo.of(row)


@stored_files_router.post(
    "/workspaces/{workspace_id}/stored_files/move",
    response_model=MovedStoredFiles,
    summary="Move or rename a stored file or folder",
    responses=common_responses(400, 403, 404, 409, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def move_stored_file(request: Request, workspace_id: str = Path(...), body: MoveStoredFile = Body(...)) -> MovedStoredFiles:
    person = person_from_request(request)
    moved = await _files(request).move(person, workspace_id, body.src, body.dst)
    return MovedStoredFiles(moved=moved)


@stored_files_router.delete(
    "/workspaces/{workspace_id}/stored_files",
    response_model=DeletedStoredFiles,
    summary="Delete a stored file, or a folder with all in it",
    responses=common_responses(400, 403, 404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def delete_stored_file(
    request: Request,
    workspace_id: str = Path(...),
    path: str = Query(..., description="The file's or folder's path within the workspace."),
    recursive: bool = Query(False, description="Delete a folder and everything in it."),
) -> DeletedStoredFiles:
    person = person_from_request(request)
    deleted = await _files(request).delete(person, workspace_id, path, recursive=recursive)
    return DeletedStoredFiles(deleted=deleted)


@file_links_router.get("/files/{workspace_id}/{path:path}", include_in_schema=False)
async def open_stored_file_link(request: Request, workspace_id: str, path: str) -> Response:
    """The file a stored-file link names, inline for a browser and by the rules of the workspace."""
    browser = "text/html" in request.headers.get("accept", "")
    if not isinstance(getattr(request.state, "user", None), User):
        # Before anything is read: this answer says nothing about what exists.
        if browser:
            return RedirectResponse(sign_in_url(request), status_code=302, headers={"Cache-Control": "no-store"})
        require_auth(request)
    files = _files(request)
    try:
        row = await files.get(person_from_request(request), workspace_id, path)
    except (NotFoundError, BadRequestError):
        if not browser:
            raise
        return PlainTextResponse("There is no such file, or you may not open it.", status_code=404)
    return answer_file(request, files, row, inline=True)


__all__ = ["file_links_router", "stored_files_router"]
