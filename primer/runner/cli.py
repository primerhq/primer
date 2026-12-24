"""``primer-runner``: join this machine to primer, stay connected, and say what it offers (spec 5.2).

The join token is never a command argument (every user of the machine can see those), and nothing here prints a
token or the key.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import getpass
import json
import logging
import os
import signal
import ssl
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit

import httpx
import typer
import yaml
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from primer.model.workspace import MachineKind
from primer.runner import policy
from primer.runner.control import Identity, StopReason, run_control, ssl_context
from primer.runner.settings import RunnerSettings, _is_loopback_host, load_settings
from primer.workspace.remote.proof import public_key_text

if TYPE_CHECKING:  # never at the top: it brings the Docker adapter with it
    from primer.runner.workspaces import MachineWorkspaces

_SETTINGS_FILE = "runner.yaml"
_KEY_FILE = "key.pem"
_MACHINE_FILE = "machine.json"
#: A new runner.yaml's kubernetes section, written as text so that it keeps its comments (yaml.safe_dump drops them).
_KUBERNETES_SECTION = """\
# Off by default: turning it on lends primer this user's cluster credentials.
kubernetes:
  enabled: false
  # kubeconfig: ~/.kube/config  # required unless the runner runs inside the cluster
  # context: my-context
  # namespace: primer-workspaces  # required when enabled
  # image_pull_secrets: []
  # default_deny_egress: false
  # allowed_images: null
  # max_cpu_cores: 2
  # max_memory_gb: 4
  # max_disk_gb: 20
  # allow_cluster_options: false
"""

app = typer.Typer(
    name="primer-runner",
    help="Run primer's workspaces on this machine.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,  # a rich traceback prints local values
)


@app.callback()
def _windows_python_gate() -> None:
    """Refuse to run on Windows with a Python older than 3.12.4, before any command."""
    _check_windows_python()


_FOLDER = typer.Option(
    Path("~/.primer-runner"), "--folder", help="Where this machine's key and settings are kept."
)


@app.command(context_settings={"ignore_unknown_options": True, "allow_extra_args": True})
def join(
    ctx: typer.Context,
    primer_url: str = typer.Argument(..., help="primer's address, https://..."),
    folder: Path = _FOLDER,
    again: bool = typer.Option(False, "--again", help="Replace the key of a machine that has already joined."),
    ca_file: Path | None = typer.Option(None, "--ca-file", help="A private certificate authority primer uses."),
) -> None:
    """Join this machine to primer. The join token is asked for, or read from standard input."""
    if ctx.args:
        _fail(
            "join takes primer's address and nothing else. Never put the token on the command line: every user of "
            "this machine can see command arguments. Run join again without it: it asks for the token, or reads it "
            "from standard input."
        )
    url = _plain_address(primer_url)
    folder = folder.expanduser().absolute()
    if policy.outside_own_profile(folder):
        _fail(
            f"{folder} is outside your user folder. On Windows the runner's folder must be inside {Path.home()}, so "
            "that only you can read the machine's key."
        )
    if not again and any((folder / name).exists() for name in (_KEY_FILE, _MACHINE_FILE)):
        _fail(f"{folder} already holds a joined machine. Add --again to replace its key.")
    new_settings, settings = _settings_for(folder, url, ca_file)
    context = _context(settings)
    token = _read_token()
    key = Ed25519PrivateKey.generate()
    try:  # before the token is spent
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.chmod(0o700)
    except OSError as exc:
        _fail(f"cannot use {folder}: {exc.strerror}")

    try:
        answer = httpx.post(
            f"{url}/v1/runners/join",
            json={"token": token, "public_key": public_key_text(key)},
            verify=context,
            trust_env=not _is_loopback_host(urlsplit(url).hostname or ""),  # a proxy, except to this machine
            timeout=30,
        )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        _fail(f"cannot reach primer at {url}: {type(exc).__name__}")
    provider_id, machine_name = _read_join_answer(answer, url)

    if new_settings is not None:
        _write_private(folder / _SETTINGS_FILE, new_settings.encode())
    _write_private(
        folder / _KEY_FILE,
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ),
    )
    machine = {"provider_id": provider_id, "machine_name": machine_name}
    _write_private(folder / _MACHINE_FILE, json.dumps(machine).encode())
    typer.echo(f"Joined as {machine_name}. Start it with: primer-runner start --folder {folder}")


@app.command()
def start(folder: Path = _FOLDER) -> None:
    """Connect to primer and run its workspaces here, in the foreground."""
    folder = folder.expanduser().absolute()
    settings, identity = _load(folder)
    _context(settings)  # a ca_file that cannot be read is said here, not as a traceback
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    reason = asyncio.run(_run(settings, identity, folder))
    # Exit code 0 on purpose, also when primer ended it for good: launchd can only be told "do not restart after
    # success". The service files therefore use Restart=on-failure (systemd) and KeepAlive with SuccessfulExit
    # false (launchd); a plain KeepAlive would restart it for ever. A crash exits non-zero and is restarted.
    typer.echo(reason.advice.replace("<primer-url>", settings.primer_url))


@app.command()
def status(folder: Path = _FOLDER) -> None:
    """Show this machine's name, where primer is, and what the machine offers."""
    folder = folder.expanduser().absolute()
    settings, identity = _load(folder)
    typer.echo(f"Machine: {identity.machine_name}")
    typer.echo(f"Primer:  {settings.primer_url}")
    typer.echo("Offers:")
    for kind in asyncio.run(_kinds(settings, folder)):
        state = "available" if kind.available else "not available"
        said = f": {kind.reason}" if kind.reason else ""
        typer.echo(f"  {kind.kind:<11} {state}{said}")


def _workspaces(settings: RunnerSettings, folder: Path) -> MachineWorkspaces:
    from primer.runner.workspaces import MachineWorkspaces  # brings the Docker adapter: only when needed

    return MachineWorkspaces(settings, folder)


async def _run(settings: RunnerSettings, identity: Identity, folder: Path) -> StopReason:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):  # Windows, or not the main thread
            loop.add_signal_handler(signum, stop.set)
    workspaces = _workspaces(settings, folder)
    try:
        # The local kind tries the sandbox when it is first asked for. That runs a program, so it is done in a
        # thread, and before there is a connection that has to be kept up.
        await asyncio.to_thread(workspaces.sandbox)
        return await run_control(settings, identity, workspaces, stop=stop)
    finally:
        await workspaces.aclose()


async def _kinds(settings: RunnerSettings, folder: Path) -> list[MachineKind]:
    workspaces = _workspaces(settings, folder)
    try:
        return await workspaces.kinds()
    finally:
        await workspaces.aclose()


#: The Python release that first honours the mode of ``mkdir`` on Windows (gh-118486, CVE-2024-4030, fixed in 3.12.4).
#: Below it ``mkdir(mode=0o700)`` ignores the mode, so a joined folder would not be owner-only; the runner refuses to start.
_WINDOWS_MIN_PYTHON = (3, 12, 4)


def _check_windows_python() -> None:
    """Refuse to run on Windows with a Python older than 3.12.4, in one plain sentence naming the version it needs.

    Older releases ignore the mode of ``mkdir`` on Windows, so the owner-only folder and files the join writes would
    not actually be owner-only. The check is a no-op on every other platform.
    """
    if sys.platform != "win32" or sys.version_info >= _WINDOWS_MIN_PYTHON:
        return
    need = ".".join(str(part) for part in _WINDOWS_MIN_PYTHON)
    _fail(
        f"primer-runner needs Python {need} or newer on Windows; this is {'.'.join(str(p) for p in sys.version_info[:3])}. "
        "Older releases ignore the folder permissions the join writes, so the machine's key would not be owner-only."
    )


def _fail(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(1)


def _context(settings: RunnerSettings) -> ssl.SSLContext:
    try:
        return ssl_context(settings)
    except OSError as exc:  # ssl.SSLError is one
        _fail(f"cannot read ca_file {settings.ca_file}: {type(exc).__name__}")


def _plain_address(primer_url: str) -> str:
    """The address without its last slash, refused when it carries more than an address."""
    url = primer_url.rstrip("/")
    try:
        parts = urlsplit(url)
    except ValueError:
        _fail("that is not an address. Give primer's address, like https://primer.example.com")
    if parts.username or parts.password or parts.query or parts.fragment:
        _fail("Give primer's address only: no user name, password or query.")
    return url


def _settings_for(folder: Path, url: str, ca_file: Path | None) -> tuple[str | None, RunnerSettings]:
    """The runner.yaml join is to write (None: the owner's file stays as it is) and what it says, both checked."""
    path = folder / _SETTINGS_FILE
    try:
        if path.exists():
            load_settings(folder)  # a broken file is the owner's to mend, never ours to replace
        old = path.read_text() if path.exists() else None
        data = _default_settings(folder) if old is None else yaml.safe_load(old)
        changes: dict[str, Any] = {"primer_url": url}
        if ca_file is not None:
            changes["ca_file"] = str(ca_file.expanduser().absolute())
        new = {**changes, **data, **changes}  # primer_url first in a new file
        if old is None:
            text = yaml.safe_dump(new, sort_keys=False) + _KUBERNETES_SECTION
        else:
            text = None if new == data else yaml.safe_dump(new, sort_keys=False)
        with tempfile.TemporaryDirectory() as staging:
            Path(staging, _SETTINGS_FILE).write_text(old if text is None else text)
            return text, load_settings(Path(staging))
    except (ValueError, OSError) as exc:
        _fail(str(exc))


def _default_settings(folder: Path) -> dict[str, Any]:
    """A new machine's policy: workspaces get half of its cores and memory, and no folder of it."""
    container: dict[str, Any] = {"enabled": True, "allowed_mounts": [], "max_cpu_cores": (os.cpu_count() or 1) / 2}
    if memory := _memory_bytes():
        container["max_memory_gb"] = round(memory / 2 / 1024**3, 1)
    return {
        "root": str(folder / "workspaces"),
        "max_workspaces": 20,
        "local": {"enabled": True, "allow_privileged": False},
        "container": container,
    }


def _memory_bytes() -> int | None:
    """The machine's physical memory."""
    if sys.platform != "win32":
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")

    class MemoryStatus(ctypes.Structure):  # MEMORYSTATUSEX
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (name, ctypes.c_ulonglong)
            for name in ("total", "free", "page", "free_page", "virtual", "free_virtual", "extended")
        ]

    status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
    return status.total if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None


def _read_token() -> str:
    token = (getpass.getpass("Join token: ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if not token:
        _fail("No join token given.")
    return token


def _read_join_answer(answer: httpx.Response, url: str) -> tuple[str, str]:
    if answer.status_code == 401:
        _fail("primer did not accept the join token. A token works once, for one hour: create a new one in primer.")
    if answer.status_code != 200:
        _fail(f"primer answered {answer.status_code} to the join. Is {url} primer's address?")
    try:
        body = answer.json()
        provider_id, machine_name = body["provider_id"], body["machine_name"]
        for value in (provider_id, machine_name):
            if not (isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable()):
                raise ValueError
    except (ValueError, KeyError, TypeError):
        _fail(f"the answer from {url} is not what primer sends for a join. Is that primer's address?")
    return provider_id, machine_name


def _write_private(path: Path, data: bytes) -> None:
    """Readable by the owner alone (``mkstemp`` makes it 0600), and there whole or not at all."""
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _load(folder: Path) -> tuple[RunnerSettings, Identity]:
    try:
        settings = load_settings(folder)
    except (ValueError, OSError) as exc:
        _fail(str(exc))
    try:
        machine = json.loads((folder / _MACHINE_FILE).read_text())
        key = serialization.load_pem_private_key((folder / _KEY_FILE).read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError
        identity = Identity(machine["provider_id"], machine["machine_name"], key)
    except (OSError, ValueError, KeyError, TypeError, UnsupportedAlgorithm):
        _fail(
            f"{folder} does not hold a joined machine, or its files are damaged. "
            "Run: primer-runner join <primer-url> --again"
        )
    return settings, identity
