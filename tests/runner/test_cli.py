"""``primer-runner join``, ``start`` and ``status``, against a real local server."""

from __future__ import annotations

import asyncio
import getpass
import io
import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from aiohttp import WSMsgType
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from typer.testing import CliRunner

from primer.model.workspace import MachineKind
from primer.runner import cli, policy
from primer.runner.control import StopReason
from primer.runner.settings import load_settings
from primer.workspace.remote.proof import public_key_text
from tests.runner._primer import FakePrimer, FakeWorkspaces, certificates, create_params

_TOKEN = "join-token-made-up"


@pytest.fixture
def workspaces(monkeypatch: pytest.MonkeyPatch) -> FakeWorkspaces:
    fake = FakeWorkspaces()
    monkeypatch.setattr(cli, "_workspaces", lambda settings, folder: fake)
    return fake


async def _cli(*args: object, input: str | None = None):
    """The command, in a thread: it runs its own event loop and the server here must keep answering."""
    return await asyncio.to_thread(CliRunner().invoke, cli.app, [str(a) for a in args], input=input)


async def _join(primer: FakePrimer, folder: Path, *extra: str, token: str = _TOKEN):
    return await _cli("join", primer.url, "--folder", folder, *extra, input=f"{token}\n")


def _written(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _public_key_of(folder: Path) -> str:
    return public_key_text(load_pem_private_key((folder / "key.pem").read_bytes(), password=None))


async def test_join_writes_the_kubernetes_section_switched_off_with_its_keys_in_comments(tmp_path: Path) -> None:
    folder = tmp_path / "runner"
    async with FakePrimer() as primer:
        assert (await _join(primer, folder)).exit_code == 0
    text = (folder / "runner.yaml").read_text()
    assert "lends primer this user's cluster credentials" in text

    # Every commented key is a real setting: with the comment marks off and the kind on, the file loads.
    on = re.sub(r"^  # (?=[a-z_]+:)", "  ", text, flags=re.M)
    head, section = on.split("\nkubernetes:\n")
    section = section.replace("  enabled: false\n", "  enabled: true\n")
    (folder / "runner.yaml").write_text(f"{head}\nkubernetes:\n{section}")
    assert load_settings(folder).kubernetes.namespace == "primer-workspaces"


# ---------------------------------------------------------------------------
# join
# ---------------------------------------------------------------------------


async def test_join_writes_the_key_the_machine_and_the_settings(tmp_path: Path) -> None:
    folder = tmp_path / "runner"
    async with FakePrimer() as primer:
        result = await _join(primer, folder)

        assert result.exit_code == 0, result.output
        assert primer.joins == [{"token": _TOKEN, "public_key": _public_key_of(folder)}]
        assert "office-pc" in result.output and "primer-runner start" in result.output
        assert _TOKEN not in result.output

        assert _written(folder) == ["key.pem", "machine.json", "runner.yaml"]
        assert json.loads((folder / "machine.json").read_text()) == {
            "provider_id": "remote-1", "machine_name": "office-pc",
        }
        settings = load_settings(folder)
        assert (settings.primer_url, settings.root) == (primer.url, folder / "workspaces")
    assert settings.container.max_cpu_cores == os.cpu_count() / 2
    if sys.platform == "win32":
        assert settings.container.max_memory_gb > 0.5
    else:
        memory_gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3
        assert settings.container.max_memory_gb == pytest.approx(memory_gb / 2, abs=0.1)
    assert settings.container.enabled and settings.container.allowed_mounts == []
    assert settings.local.enabled and not settings.local.allow_privileged
    assert not settings.kubernetes.enabled


@pytest.mark.skipif(sys.platform == "win32", reason="Unix file modes")
async def test_only_the_owner_can_read_what_join_writes(tmp_path: Path) -> None:
    folder = tmp_path / "runner"
    folder.mkdir(mode=0o755)
    async with FakePrimer() as primer:
        assert (await _join(primer, folder)).exit_code == 0

    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert {name: stat.S_IMODE((folder / name).stat().st_mode) for name in _written(folder)} == {
        "key.pem": 0o600, "machine.json": 0o600, "runner.yaml": 0o600,
    }


def _sddl_aces(sddl: str) -> list[str]:
    """The account codes of the ``SDDL`` string's discretionary access-control entries, in order.

    A security descriptor is ``O:<owner> G:<group> D:<dacl> S:<sacl>``; this reads only the ``D:`` (dacl) section, so
    a system audit list (``S:``) is never counted. One entry is
    ``(ace_type;ace_flags;access_rights;object_guid;inherit_object_guid;account_sid)``, for example
    ``(A;OICI;FA;;;SY)``; the two empty fields are the object and inherited-object GUIDs, and the account is the last
    field. This returns that account of each ``(...)`` group, upper-cased, so
    ``"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)"`` reads ``["SY", "BA", "OW"]``. An account holding a name
    with spaces is written in quotes and keeps them, so the quotes are stripped too.
    """
    start = sddl.find("D:")
    if start == -1:
        raise ValueError(f"no discretionary access-control list in: {sddl!r}")
    dacl = sddl[start + 2:]
    # The dacl runs to the system audit list marker "S:" or to the end; an account code or a SID never holds a colon.
    sacl = dacl.find("S:")
    if sacl != -1:
        dacl = dacl[:sacl]
    aces = []
    for entry in re.findall(r"\(([^)]*)\)", dacl):
        fields = entry.split(";")
        # At least ace_type, flags, rights and an account region; the account is the last field.
        if len(fields) < 4:
            raise ValueError(f"not an access-control entry: {entry!r}")
        aces.append(fields[-1].strip().strip('"').upper())
    return aces


@pytest.mark.parametrize(
    ("sddl", "expected"),
    [
        # The exact discretionary list CPython >= 3.12.4 stamps on os.mkdir(mode=0o700) on Windows.
        ("D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)", ["SY", "BA", "OW"]),
        # One extra grant (Everyone): the parser must report it, so a folder that holds one fails the check below.
        ("D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)(A;;FA;;;WD)", ["SY", "BA", "OW", "WD"]),
    ],
)
def test_the_sddl_parser_reads_the_account_codes(sddl: str, expected: list[str]) -> None:
    """The parser is proved on every system: on the exact list CPython stamps, and on one with an extra grant."""
    assert _sddl_aces(sddl) == expected


def test_the_sddl_parser_reads_only_the_dacl_of_a_whole_descriptor() -> None:
    """A full descriptor (owner, group, dacl, sacl) yields the dacl's codes only, never the audit list's."""
    whole = (
        "O:NT AUTHORITY\\SYSTEM G:NT AUTHORITY\\SYSTEM "
        "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;OW) S:(A;OICI;GA;;;WD)"
    )
    assert _sddl_aces(whole) == ["SY", "OW"]


def test_a_descriptor_without_a_dacl_is_refused() -> None:
    with pytest.raises(ValueError):
        _sddl_aces("O:NT AUTHORITY\\SYSTEM G:NT AUTHORITY\\SYSTEM S:(A;;FA;;;WD)")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows access rules (SDDL)")
async def test_the_joined_folder_holds_only_the_user_system_and_administrators(tmp_path: Path) -> None:
    """On Windows a freshly made runner folder must grant access to nobody but the current user, SYSTEM and
    Administrators: it holds the machine's private key, and ``chmod`` does nothing there. ``os.mkdir(mode=0o700)`` on
    Python 3.12.4 and newer stamps exactly that set. The rules are read back from the folder's own SDDL, not from
    ``icacls``' text layout, and the account codes must be exactly the owner's (``OW``), ``SY`` and ``BA``. Skipped on
    every other system."""
    folder = tmp_path / "runner"
    async with FakePrimer() as primer:
        assert (await _join(primer, folder)).exit_code == 0

    # The path goes through an environment variable, never pasted into the command, so a path with spaces or quotes
    # cannot change what PowerShell runs.
    script = "$acl = Get-Acl -LiteralPath $env:RUNNER_TEST_DIR; $acl.Sddl"
    env = {**os.environ, "RUNNER_TEST_DIR": str(folder)}
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    sddl = result.stdout.strip()
    assert sddl, "PowerShell returned no security descriptor for the joined folder"
    # The discretionary list is protected (P, maybe with other flags), so no entry can be inherited from a parent folder.
    assert re.search(r"D:P[A-Z]*\(", sddl), f"the joined folder's access list is not protected: {sddl}"
    # Exactly the owner's, SYSTEM's and Administrators' codes, and nothing else: no Everyone (WD), no Users (AU).
    codes = _sddl_aces(sddl)
    assert sorted(codes) == ["BA", "OW", "SY"], f"the joined folder grants access to an unexpected account: {codes}"


def test_the_token_is_asked_at_a_hidden_prompt_on_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    terminal = io.StringIO("typed-in-the-open\n")
    terminal.isatty = lambda: True
    monkeypatch.setattr(sys, "stdin", terminal)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "typed-token ")
    assert cli._read_token() == "typed-token"

    monkeypatch.setattr(sys, "stdin", io.StringIO("piped-token\n"))
    assert cli._read_token() == "piped-token"


async def test_join_without_a_token_asks_primer_nothing(tmp_path: Path) -> None:
    async with FakePrimer() as primer:
        result = await _join(primer, tmp_path / "r", token="")

        assert result.exit_code == 1 and "token" in result.output
        assert primer.joins == [] and _written(tmp_path / "r") == []


@pytest.mark.parametrize(
    "arguments",
    [
        ("{url}", _TOKEN),
        ("{url}", "--token", _TOKEN),
        ("{url}", f"--token={_TOKEN}"),
        (_TOKEN, "{url}"),
    ],
)
async def test_a_token_on_the_command_line_is_refused_and_not_repeated(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    async with FakePrimer() as primer:
        given = [a.format(url=primer.url) for a in arguments]

        result = await _cli("join", "--folder", tmp_path / "r", *given)

        assert result.exit_code == 1, result.output
        assert "command line" in result.output and _TOKEN not in result.output
        assert primer.joins == [] and _written(tmp_path / "r") == []


@pytest.mark.parametrize(
    "url",
    [
        "http://primer.example.com",
        "primer.example.com",
        "https://someone:made-up-password@primer.example.com",
        "https://primer.example.com/?token=made-up-password",
    ],
)
async def test_join_refuses_an_address_it_would_not_keep(tmp_path: Path, url: str) -> None:
    result = await _cli("join", url, "--folder", tmp_path / "r", input=f"{_TOKEN}\n")

    assert result.exit_code == 1, result.output
    assert "made-up-password" not in result.output
    assert _written(tmp_path / "r") == []


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        ((401, {"detail": "no"}), "token"),
        ((404, {"detail": "no"}), "404"),
        ((200, {"hello": "there"}), "join"),
        ((200, ["not", "an", "object"]), "join"),
    ],
)
async def test_a_join_primer_refuses_writes_nothing(tmp_path: Path, answer: tuple, says: str) -> None:
    async with FakePrimer() as primer:
        primer.join_answer = answer

        result = await _join(primer, tmp_path / "r")

        assert result.exit_code == 1 and says in result.output, result.output
        assert _written(tmp_path / "r") == []


async def test_join_says_when_primer_cannot_be_reached(tmp_path: Path) -> None:
    async with FakePrimer() as primer:
        url = primer.url

    result = await _cli("join", url, "--folder", tmp_path / "r", input=f"{_TOKEN}\n")

    assert result.exit_code == 1 and "cannot reach primer" in result.output
    assert _written(tmp_path / "r") == []


async def test_join_with_a_private_certificate_authority_keeps_it_for_start(tmp_path: Path) -> None:
    ca_file, server_context = certificates(tmp_path)
    async with FakePrimer(ssl_context=server_context) as primer:
        untrusted = await _join(primer, tmp_path / "r")

        assert untrusted.exit_code == 1 and "cannot reach primer" in untrusted.output
        assert primer.joins == []

        assert (await _join(primer, tmp_path / "r", "--ca-file", str(ca_file))).exit_code == 0

        assert load_settings(tmp_path / "r").ca_file == ca_file


async def test_a_certificate_authority_that_cannot_be_read_is_said_before_the_token_is_used(tmp_path: Path) -> None:
    async with FakePrimer() as primer:
        result = await _join(primer, tmp_path / "r", "--ca-file", str(tmp_path / "missing.pem"))

        assert result.exit_code == 1 and "ca_file" in result.output
        assert primer.joins == [] and _written(tmp_path / "r") == []


async def test_a_primer_that_takes_no_long_key_gets_an_older_one_until_it_is_updated(
    tmp_path: Path, workspaces: FakeWorkspaces
) -> None:
    folder = tmp_path / "r"
    async with FakePrimer() as primer:
        primer.longest_key = 128
        assert (await _join(primer, folder)).exit_code == 0
        assert [join["token"] for join in primer.joins] == [_TOKEN, _TOKEN]
        assert primer.joins[0]["public_key"].startswith("ml-dsa-65:")
        assert primer.joins[1]["public_key"] == _public_key_of(folder)

        running = asyncio.create_task(_cli("start", "--folder", folder))
        await (await primer.joined()).close(4410)
        assert (await running).exit_code == 0
        assert primer.new_keys[0]["public_key"] == _public_key_of(folder)


async def test_a_joined_folder_is_only_replaced_with_again(tmp_path: Path) -> None:
    folder = tmp_path / "r"
    async with FakePrimer() as primer:
        assert (await _join(primer, folder)).exit_code == 0
        first_key = (folder / "key.pem").read_bytes()
        owners = (folder / "runner.yaml").read_text() + "# only this folder\nmax_workspaces: 3\n"
        (folder / "runner.yaml").write_text(owners.replace("max_workspaces: 20\n", ""))
        owners = (folder / "runner.yaml").read_text()

        refused = await _join(primer, folder)

        assert refused.exit_code == 1 and "--again" in refused.output
        assert len(primer.joins) == 1 and (folder / "key.pem").read_bytes() == first_key

        (folder / "key-next.pem").write_bytes(first_key)  # what a trade that never ended left
        assert (await _join(primer, folder, "--again")).exit_code == 0

        assert (folder / "key.pem").read_bytes() != first_key
        assert not (folder / "key-next.pem").exists()
        assert primer.joins[-1]["public_key"] == _public_key_of(folder)
        assert (folder / "runner.yaml").read_text() == owners  # the owner's file, comment and all


async def test_again_with_another_address_keeps_the_owners_policy(tmp_path: Path) -> None:
    folder = tmp_path / "r"
    async with FakePrimer() as old:
        assert (await _join(old, folder)).exit_code == 0
    (folder / "runner.yaml").write_text(
        (folder / "runner.yaml").read_text().replace("enabled: true", "enabled: false")
    )
    async with FakePrimer() as new:
        assert (await _join(new, folder, "--again")).exit_code == 0

        settings = load_settings(folder)
        assert settings.primer_url == new.url
        assert not settings.container.enabled and not settings.local.enabled


# ---------------------------------------------------------------------------
# status and start
# ---------------------------------------------------------------------------


async def test_join_on_windows_refuses_a_folder_outside_the_user_folder(tmp_path: Path, monkeypatch) -> None:
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    monkeypatch.setattr(policy, "WINDOWS", True, raising=False)
    folder = tmp_path / "elsewhere" / "runner"
    async with FakePrimer() as primer:
        result = await _join(primer, folder)

        assert result.exit_code == 1
        assert "user folder" in result.output
        assert primer.joins == [] and not folder.exists()


async def test_status_says_what_an_available_kind_is_limited_to(
    tmp_path: Path, workspaces: FakeWorkspaces, monkeypatch
) -> None:
    async def kinds() -> list[MachineKind]:
        return [MachineKind(kind="local", available=True, reason="privileged templates only")]

    monkeypatch.setattr(workspaces, "kinds", kinds)
    folder = tmp_path / "r"
    async with FakePrimer() as primer:
        assert (await _join(primer, folder)).exit_code == 0

        result = await _cli("status", "--folder", folder)

        assert "local available: privileged templates only" in [
            " ".join(line.split()) for line in result.output.splitlines()
        ]


async def test_status_says_who_this_machine_is_and_what_it_offers(
    tmp_path: Path, workspaces: FakeWorkspaces
) -> None:
    folder = tmp_path / "r"
    async with FakePrimer() as primer:
        assert (await _join(primer, folder)).exit_code == 0

        result = await _cli("status", "--folder", folder)

        assert result.exit_code == 0, result.output
        lines = [" ".join(line.split()) for line in result.output.splitlines()]
        assert "Machine: office-pc" in lines and f"Primer: {primer.url}" in lines
        assert "local not available: Not supported by this version" in lines
        assert "container available" in lines
        assert (folder / "key.pem").read_text().splitlines()[1] not in result.output
        assert workspaces.events == ["closed"]


@pytest.mark.parametrize("command", ["status", "start"])
async def test_a_folder_that_is_not_joined_says_so(tmp_path: Path, command: str) -> None:
    result = await _cli(command, "--folder", tmp_path / "nothing")

    assert result.exit_code == 1 and "join" in result.output
    assert not isinstance(result.exception, ValueError | OSError)


async def test_the_folder_is_under_the_home_folder_unless_told_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # what Windows expands ~ with

    result = await _cli("status")

    assert str(tmp_path / ".primer-runner") in result.output


async def test_a_damaged_key_is_said_without_showing_it(tmp_path: Path) -> None:
    folder = tmp_path / "r"
    async with FakePrimer() as primer:
        assert (await _join(primer, folder)).exit_code == 0
    (folder / "key.pem").write_text("made-up-damaged-key")

    result = await _cli("start", "--folder", folder)

    assert result.exit_code == 1 and "join" in result.output
    assert "made-up-damaged-key" not in result.output


async def test_start_runs_until_primer_ends_it_for_good_and_exits_0(
    tmp_path: Path, workspaces: FakeWorkspaces
) -> None:
    folder = tmp_path / "r"
    async with FakePrimer() as primer:
        assert (await _join(primer, folder)).exit_code == 0
        running = asyncio.create_task(_cli("start", "--folder", folder))
        link = await primer.joined()
        assert link.hello.provider_id == "remote-1"

        await link.close(4410)

        result = await running
        assert result.exit_code == 0, result.output
        assert f"primer-runner join {primer.url} --again" in result.output
        assert workspaces.events == ["closed"]


@pytest.mark.skipif(sys.platform == "win32", reason="Unix signals")
async def test_a_service_stop_closes_the_link_cleanly(tmp_path: Path, workspaces: FakeWorkspaces) -> None:
    folder = tmp_path / "r"
    loop = asyncio.get_running_loop()
    async with FakePrimer() as primer:
        assert (await _join(primer, folder)).exit_code == 0
        before = signal.signal(signal.SIGTERM, lambda *_: None)  # a runner without a handler must not end pytest
        try:
            running = asyncio.create_task(cli._run(*cli._load(folder), folder))
            link = await primer.joined()

            os.kill(os.getpid(), signal.SIGTERM)

            closing = await link.frame()
            assert (closing.type, closing.data) == (WSMsgType.CLOSE, 1000)
            assert await running is StopReason.STOPPED
            assert workspaces.events == ["closed"]
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
            loop.remove_signal_handler(signal.SIGINT)
            signal.signal(signal.SIGTERM, before)


async def test_the_sandbox_is_tried_off_the_loop_before_the_runner_connects(
    tmp_path: Path, workspaces: FakeWorkspaces, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The trial is a program run: on the loop, or behind an open connection, primer waits for it.
    order: list[str] = []
    loop_thread = threading.get_ident()

    def tried() -> str:
        order.append("tried on the loop" if threading.get_ident() == loop_thread else "tried")
        return "sandbox-exec"

    async def connect(*args: object, **kwargs: object) -> StopReason:
        order.append("connect")
        return StopReason.STOPPED

    monkeypatch.setattr(workspaces, "sandbox", tried)
    monkeypatch.setattr(cli, "run_control", connect)
    await cli._run(None, None, tmp_path)

    assert order == ["tried", "connect"]


async def test_join_refuses_a_root_that_holds_the_runners_folder(tmp_path: Path) -> None:
    folder = tmp_path / "runner"
    folder.mkdir()
    (folder / "runner.yaml").write_text(f"primer_url: https://primer.example.com\nroot: {tmp_path}\n")
    async with FakePrimer() as primer:
        result = await _join(primer, folder)

    assert result.exit_code != 0
    assert "root must not be the runner's own folder" in result.output
    assert _written(folder) == ["runner.yaml"]


async def test_nothing_secret_is_printed_or_logged(
    tmp_path: Path, workspaces: FakeWorkspaces, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    folder = tmp_path / "r"
    value, ticket, runtime_token = "env-value-made-up", "ticket-made-up", workspaces.address[1]
    workspaces.raises = RuntimeError(f"boom {value} {runtime_token} {ticket}")
    env = {"API_KEY": value}
    stream = {"workspace_id": "ws-1", "stream_id": "s-1", "ticket": ticket, "env": env}
    async with FakePrimer() as primer:
        joined = await _join(primer, folder)
        running = asyncio.create_task(_cli("start", "--folder", folder))
        link = await primer.joined()
        failed = await link.call("1", "create", create_params(env=env))
        assert failed.error.message == "RuntimeError"
        await link.call("2", "open_stream", stream)
        await link.ws.send_str(json.dumps({"type": "call", "id": "3", "method": "reboot", "params": stream}))
        await link.read()
        await link.ws.send_str(json.dumps({"type": "call", "id": "4", "method": "create", "params": stream}))
        await link.read()
        await link.close(4410)
        started = await running
        status = await _cli("status", "--folder", folder)

    key_body = (folder / "key.pem").read_text().splitlines()[1]
    everything = "\n".join([joined.output, started.output, status.output, caplog.text])
    assert "RuntimeError" in caplog.text  # the failure was logged, so the search below searches something
    for secret in (_TOKEN, value, ticket, runtime_token, key_body):
        assert secret not in everything


# ---------------------------------------------------------------------------
# Importing
# ---------------------------------------------------------------------------


_PROBE = """
import asyncio, sys  # asyncio itself loads fcntl on Unix, so it comes first
for name in ("fcntl", "pty", "termios"):
    sys.modules[name] = None
try:
    import fcntl
except ImportError:
    pass
else:
    sys.exit("fcntl was not blocked")
import primer.runner.cli
assert "primer.runner.workspaces" not in sys.modules, "workspaces imported at the top"
print("ok")
"""


def test_the_command_line_imports_without_unix_only_modules() -> None:
    result = subprocess.run([sys.executable, "-c", _PROBE], capture_output=True, text=True, timeout=60)

    assert result.stdout.strip() == "ok", result.stderr


# ---------------------------------------------------------------------------
# the Windows Python version gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", [(3, 12, 4), (3, 12, 10), (3, 13, 0)])
def test_windows_at_or_above_3_12_4_is_allowed(monkeypatch: pytest.MonkeyPatch, version: tuple[int, int, int]) -> None:
    """3.12.4 and every release above it honour the mode of mkdir on Windows, so they run."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "version_info", version)
    cli._check_windows_python()  # no raise


@pytest.mark.parametrize("version", [(3, 12, 3), (3, 11, 9)])
def test_windows_below_3_12_4_is_refused_with_one_plain_sentence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, version: tuple[int, int, int]
) -> None:
    """Python older than 3.12.4 ignores the mode of mkdir on Windows, so a joined folder would not be owner-only.
    The command refuses to start there with one plain sentence naming the version it needs. 3.11.x is older than
    3.12.4 whatever its patch, so it is refused too."""
    import typer

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "version_info", version)
    with pytest.raises(typer.Exit) as excinfo:
        cli._check_windows_python()
    assert excinfo.value.exit_code == 1
    # One plain sentence naming the version it needs, on stderr, and nothing secret.
    assert "3.12.4" in capsys.readouterr().err


def test_a_non_windows_platform_is_never_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    for platform in ("linux", "darwin"):
        monkeypatch.setattr(sys, "platform", platform)
        monkeypatch.setattr(sys, "version_info", (3, 8, 0))  # ancient, but not Windows
        cli._check_windows_python()  # no raise
