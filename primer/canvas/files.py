"""Capability URLs for the workspace files a canvas shows (``file:<path>`` of an Image or Audio element).

The frame has an opaque origin, so its requests carry no cookie: ``GET .../canvas`` mints a URL per referenced file and
the URL is the credential. Its token signs the session id and the path under :data:`FILE_TOKEN_SALT`, is stamped with
the start of its :data:`FILE_URL_WINDOW_S` window (one URL per file and window) and is refused 900 seconds after it.

The route serves it only under that session, from that session's workspace, and while an element references the path
(:func:`referenced_files`). A path with an absolute, empty, ``.`` or ``..`` segment is refused before the workspace is
asked, and so are the reserved trees. Only :data:`MEDIA_TYPES`, at most :data:`MAX_FILE_BYTES`, no Range support.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Mapping
from typing import Any

from itsdangerous import BadData, TimestampSigner, URLSafeTimedSerializer

from primer.common.signing import timed_serializer

FILE_TOKEN_SALT = "primer.canvas.file.v1"
#: How long a URL is good for, in seconds, from the start of the window it was minted in (so 600 to 900 s after it was minted).
FILE_URL_TTL_S = 900
#: The window a token's time is rounded down to: every URL of one file minted in one window is the same URL.
FILE_URL_WINDOW_S = 300
#: The largest file a URL serves (25 MiB).
MAX_FILE_BYTES = 26_214_400
#: The media types served, by lowercased extension (the catalog's ``IMAGE_FILE_TYPES`` and ``AUDIO_FILE_TYPES``).
MEDIA_TYPES: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "avif": "image/avif",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "flac": "audio/flac",
    "weba": "audio/webm",
}

#: The element types whose ``src`` may name a workspace file.
_FILE_ELEMENTS = ("Image", "Audio")
_FILE_PREFIX = "file:"
#: The longest token :func:`verify_file_token` reads (a minted one is about 100 characters).
_MAX_TOKEN_CHARS = 2048


class _WindowSigner(TimestampSigner):
    """Signs with the start of the current :data:`FILE_URL_WINDOW_S` window as the time. Used to MINT only: a token is verified against
    the real time (the default signer), so its age is exact."""

    def get_timestamp(self) -> int:
        now = int(time.time())
        return now - now % FILE_URL_WINDOW_S


def _serializer(secret: str) -> URLSafeTimedSerializer:
    return timed_serializer(secret, FILE_TOKEN_SALT)


def _minting_serializer(secret: str) -> URLSafeTimedSerializer:
    return timed_serializer(secret, FILE_TOKEN_SALT, signer=_WindowSigner)


def canvas_file_secret(app_state: Any) -> str:
    """The key file URLs are signed with: the install's session secret; else (auth disabled, so there is none) one random secret kept on
    ``app_state`` for the life of the process. An auth-disabled install runs one API process, so the URLs it mints verify there."""
    secret = getattr(app_state, "session_secret", None)
    if secret:
        return secret
    own = getattr(app_state, "canvas_file_secret", None)
    if not own:
        own = secrets.token_urlsafe(32)
        app_state.canvas_file_secret = own
    return own


def mint_file_url(secret: str, session_id: str, path: str) -> str:
    """The capability URL of the workspace file ``path`` for the canvas of ``session_id``."""
    return f"/canvas/sessions/{session_id}/files/{_minting_serializer(secret).dumps({'s': session_id, 'p': path})}"


def verify_file_token(secret: str, token: str, *, max_age: int = FILE_URL_TTL_S) -> tuple[str, str] | None:
    """``(session id, path)`` of a token this install signed less than ``max_age`` seconds ago, else ``None``."""
    verified = verify_file_token_until(secret, token, max_age=max_age)
    return verified[:2] if verified is not None else None


def verify_file_token_until(secret: str, token: str, *, max_age: int = FILE_URL_TTL_S) -> tuple[str, str, int] | None:
    """:func:`verify_file_token`, and the second (epoch) at which the token stops being honoured, so a served file is cached no longer."""
    if not token or len(token) > _MAX_TOKEN_CHARS:
        return None
    try:
        payload, signed_at = _serializer(secret).loads(token, max_age=max_age, return_timestamp=True)
    except (BadData, ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or set(payload) != {"s", "p"}:
        return None
    session_id, path = payload["s"], payload["p"]
    if not isinstance(session_id, str) or not isinstance(path, str) or not session_id or not path:
        return None
    return session_id, path, int(signed_at.timestamp()) + max_age


def referenced_files(elements: Mapping[str, Any]) -> set[str]:
    """The workspace paths the Image and Audio elements of ``elements`` show (their ``file:`` sources, the scheme matched as the
    catalog matches it, in any case)."""
    paths: set[str] = set()
    for element in elements.values():
        if not isinstance(element, Mapping) or element.get("type") not in _FILE_ELEMENTS:
            continue
        src = (element.get("props") or {}).get("src")
        if isinstance(src, str) and src[: len(_FILE_PREFIX)].lower() == _FILE_PREFIX:
            paths.add(src[len(_FILE_PREFIX):])
    return paths


def safe_relative_path(path: str) -> bool:
    """Whether ``path`` is a plain workspace-relative path: no leading ``/``, no backslash, no control character, and no
    empty, ``.`` or ``..`` segment.
    """
    if not path or "\\" in path or any(ord(c) < 0x20 or ord(c) == 0x7F for c in path):
        return False
    return all(segment not in ("", ".", "..") for segment in path.split("/"))


def media_type_of(path: str) -> str | None:
    """The served media type of ``path`` by its extension, or ``None`` when it is not one of :data:`MEDIA_TYPES`."""
    name = path.rsplit("/", 1)[-1]
    if "." not in name:
        return None
    return MEDIA_TYPES.get(name.rsplit(".", 1)[1].lower())


__all__ = [
    "FILE_TOKEN_SALT",
    "FILE_URL_TTL_S",
    "FILE_URL_WINDOW_S",
    "MAX_FILE_BYTES",
    "MEDIA_TYPES",
    "canvas_file_secret",
    "media_type_of",
    "mint_file_url",
    "referenced_files",
    "safe_relative_path",
    "verify_file_token",
    "verify_file_token_until",
]
