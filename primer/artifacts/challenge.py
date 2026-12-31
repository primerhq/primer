"""The question put to a viewer before a page's tool call runs that needs approval.

Nothing is kept while they think: the question goes out signed and comes back with the answer. It is good for one day, for that viewer, tool
and arguments, for as long as the page may still act for them, and once: the first answer is the approval's record, and there is only one.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any

from itsdangerous import BadData

from primer.artifacts.passes import Pass
from primer.common.signing import timed_serializer

_SALT = "primer-artifact-approval"
_TTL_S = 24 * 60 * 60


@dataclass(frozen=True)
class Challenge:
    """Who was asked on which page, and about what."""

    asked: Pass
    toolset_id: str
    tool_name: str
    arguments: str
    #: The gate as a session's wait would hold it: its id, its policy, and who may decide.
    gate: dict[str, Any]


def digest(arguments: dict[str, Any]) -> str:
    """Stands for the arguments, which come back with the answer."""
    return hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()


def mint_challenge(secret: str, challenge: Challenge) -> str:
    """The question as it goes to the shell."""
    return timed_serializer(secret, _SALT).dumps(asdict(challenge))


def read_challenge(secret: str, token: str) -> Challenge | None:
    """The question this install asked less than a day ago, else ``None``."""
    try:
        payload = timed_serializer(secret, _SALT).loads(token, max_age=_TTL_S)
        return Challenge(**{**payload, "asked": Pass(**payload["asked"])})
    except (BadData, ValueError, TypeError, KeyError):
        return None


__all__ = ["Challenge", "digest", "mint_challenge", "read_challenge"]
