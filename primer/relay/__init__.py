"""The Primer relay: a standalone process that launches workspaces on a remote machine.

The relay registers with Primer over mutual TLS and materialises
workspaces locally in one of three modes:

* ``host`` — ordinary host directories under a root;
* ``container`` — a container runtime socket (Docker/Podman);
* ``kubernetes`` — a Kubernetes cluster.

The relay is deliberately dependency-light: it runs on the stdlib
(:mod:`ssl`, :mod:`http.server`, :mod:`asyncio`) so it installs anywhere
Python runs, on Windows, Linux or macOS. The platform-side backend lives
at :mod:`primer.workspace.relay`.

Cross-platform rules this package follows (Windows compatibility):

* no POSIX-only module imports at module scope (``fcntl``, ``termios``,
  ``resource`` are imported only where a platform needs them);
* paths are built with :mod:`pathlib` / :mod:`os.path`, never string
  concatenation with ``/``;
* processes are started with :mod:`subprocess` (no shell strings), and
  signals are handled through :mod:`signal` with a fallback when a
  platform lacks a signal;
* the TLS server binds with :mod:`ssl` and :mod:`socket`, whose
  ``socket.AF_INET`` / ``SO_REUSEADDR`` behaviour is cross-platform
  (``SO_REUSEADDR`` semantics differ between Windows and POSIX, but
  :func:`ssl.SSLContext.wrap_socket` over a plain listening socket is
  fine on both).
"""

from __future__ import annotations

from primer.relay.protocol import (
    PREFIX,
    PROTOCOL_VERSION,
    RELAY_ID_HEADER,
    RelayError,
)

__all__ = ["PREFIX", "PROTOCOL_VERSION", "RELAY_ID_HEADER", "RelayError"]