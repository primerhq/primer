"""Every path at which two recorded values differ, not only the first."""

from __future__ import annotations

from typing import Any


def differences(got: Any, want: Any, path: str = "") -> list[str]:
    """Every path at which ``got`` and ``want`` differ, in a stable order."""
    out: list[str] = []
    _walk(got, want, path, out)
    return out


def _walk(got: Any, want: Any, path: str, out: list[str]) -> None:
    if type(got) is not type(want):
        out.append(f"{path or '/'}: type {type(got).__name__} != {type(want).__name__}")
    elif isinstance(got, dict):
        for key in sorted(set(got) | set(want)):
            if key not in got or key not in want:
                out.append(f"{path}/{key}: present in only one of them")
            else:
                _walk(got[key], want[key], f"{path}/{key}", out)
    elif isinstance(got, list):
        if len(got) != len(want):
            out.append(f"{path}: {len(got)} items != {len(want)}")
        for i, (a, b) in enumerate(zip(got, want)):
            _walk(a, b, f"{path}[{i}]", out)
    elif got != want:
        out.append(f"{path}: {got!r} != {want!r}")
