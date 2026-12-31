"""This machine's key file: made by ``join``, and replaced once when it is an older Ed25519 key.

The next key is on disk before primer hears of it and stays there until primer has said yes, so a crash or a lost
answer at any moment is repaired by asking again with the same key.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

from primer.workspace.remote.proof import MachineKey

KEY_FILE = "key.pem"
_NEXT_FILE = "key-next.pem"


def new_key() -> MachineKey:
    """ML-DSA-65, or Ed25519 where the cryptography library was built without it."""
    try:
        return MLDSA65PrivateKey.generate()
    except UnsupportedAlgorithm:
        return Ed25519PrivateKey.generate()


def read_key(folder: Path, name: str = KEY_FILE) -> MachineKey:
    """OSError, ValueError or UnsupportedAlgorithm when the file is not there or holds no machine key."""
    key = serialization.load_pem_private_key((folder / name).read_bytes(), password=None)
    if not isinstance(key, MLDSA65PrivateKey | Ed25519PrivateKey):
        raise ValueError("not a machine key")
    return key


def save_key(folder: Path, key: MachineKey) -> None:
    """The key primer knows from now on. A next key is then not needed, or belonged to the one this replaces."""
    _write_key(folder / KEY_FILE, key)
    (folder / _NEXT_FILE).unlink(missing_ok=True)


def next_key(folder: Path) -> MLDSA65PrivateKey | None:
    """The key to move to: the one an earlier try left, else a new one. None where there is no better kind. OSError
    when the one that is there cannot be read: primer may have it already, so it is not replaced.
    """
    with contextlib.suppress(FileNotFoundError, ValueError, UnsupportedAlgorithm):
        left = read_key(folder, _NEXT_FILE)
        if isinstance(left, MLDSA65PrivateKey):
            return left
    key = new_key()
    if not isinstance(key, MLDSA65PrivateKey):
        return None
    _write_key(folder / _NEXT_FILE, key)
    return key


def _write_key(path: Path, key: MachineKey) -> None:
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    write_private(path, pem)


def write_private(path: Path, data: bytes) -> None:
    """Readable by the owner alone (``mkstemp`` makes it 0600), whole or not at all, and still there after a power cut."""
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    with contextlib.suppress(OSError):  # the new name is in the folder's own data; Windows cannot open a folder
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


__all__ = ["KEY_FILE", "new_key", "next_key", "read_key", "save_key", "write_private"]
