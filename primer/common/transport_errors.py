"""The transport errors of the openai, anthropic and google SDKs, one tuple for every provider's classifier.

The SDKs run over httpx2, whose exceptions share no ancestry with httpx's: a dropped stream raises its error unwrapped.
httpx2 is a hard dependency of mcp, so a broken dependency tree fails loudly here.
"""

from __future__ import annotations

import httpx
import httpx2

TRANSPORT_ERRORS = (
    httpx.TransportError,
    httpx2.TransportError,
)
