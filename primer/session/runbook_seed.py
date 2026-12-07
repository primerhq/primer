"""Resolving the runbook a session is seeded with (base_runbook at create).

The create names a page under ``runbooks/`` in the system wiki by slug
path, and the server reads it: the page's stored text becomes the
session's base prompt, copied verbatim, without the model ever seeing
or altering the page. Only pages under ``runbooks/`` may seed a session
(any other path, including ``..`` hops and their encoded forms, is a
ValidationError, a 422 at the API surface); a well-formed path with no
stored page is a NotFoundError, a 404. The row records the page with
the content hash of the wiki build that held it, and the stored text
outlives any later rename or removal of the page.
"""

from __future__ import annotations

import re
from typing import Any

from primer.knowledge.system_collection import SYSTEM_COLLECTION_ID
from primer.knowledge.tree import DocumentTreeService
from primer.knowledge.wiki.stamp import read_stamp
from primer.model.except_ import ValidationError
from primer.model.workspace_session import BaseRunbookRef

#: A runbook page path: ``runbooks/`` plus one or more strict slug
#: segments. Anything else (another tree, the bare directory, a ``..``
#: hop, an encoded hop, a leading slash, a ``.md`` suffix, a segment
#: outside the wiki's slug alphabet) is not a page the seed may name.
RUNBOOK_PATH_RE = re.compile(r"^runbooks/[a-z0-9-]+(?:/[a-z0-9-]+)*$")


def _normalize_runbook_path(path: str) -> str:
    """The page path the tree is asked for, or a 422 naming the problem."""
    normalized = path.strip()
    if not RUNBOOK_PATH_RE.fullmatch(normalized):
        raise ValidationError(
            "base_runbook must name a page under runbooks/ in the system wiki "
            f"(for example runbooks/plan-a-large-task); {path!r} is not such a path"
        )
    return normalized


async def resolve_base_runbook(
    storage_provider: Any, path: str,
) -> tuple[str, BaseRunbookRef]:
    """The page text and the reference a seeded session stores.

    Reads the runbook page with the tree read ``wiki_read`` uses (the
    system collection through :class:`DocumentTreeService`) and pairs its
    stored body, verbatim, with a :class:`BaseRunbookRef` carrying the
    page path and the content hash of the stored wiki stamp (None when no
    build has written one yet). A path that is not a page under
    ``runbooks/`` raises :class:`ValidationError`; a well-formed path
    without a stored page raises :class:`NotFoundError`.
    """
    normalized = _normalize_runbook_path(path)
    tree = DocumentTreeService(storage_provider)
    result = await tree.read(
        collection_id=SYSTEM_COLLECTION_ID, path=normalized, with_children=False,
    )
    stamp = await read_stamp(storage_provider)
    ref = BaseRunbookRef(
        path=normalized,
        wiki_content_hash=stamp.content_hash if stamp is not None else None,
    )
    return result.body, ref


__all__ = ["RUNBOOK_PATH_RE", "resolve_base_runbook"]
