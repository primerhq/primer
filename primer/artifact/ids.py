"""Ids of the artifacts a non-database backend mints: ``artifact-`` plus 32 hex (database ids have 12, so no collision).

The filesystem store turns an id into a path, so it is checked first; ``\\Z`` because ``$`` also matches before a
trailing newline.
"""

from __future__ import annotations

import re
from uuid import uuid4

BACKEND_ARTIFACT_ID_RE = re.compile(r"\Aartifact-[0-9a-f]{32}\Z")


def new_backend_artifact_id() -> str:
    """A fresh backend id: ``artifact-`` and the 32 hex digits of a uuid4."""
    return "artifact-" + uuid4().hex


def is_backend_artifact_id(value: object) -> bool:
    """True only for a string in the backend id format."""
    return isinstance(value, str) and BACKEND_ARTIFACT_ID_RE.match(value) is not None


__all__ = ["BACKEND_ARTIFACT_ID_RE", "is_backend_artifact_id", "new_backend_artifact_id"]
