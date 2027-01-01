"""A python tool runs under Landlock where the kernel has it, and says `rlimit-only` where it does not.

Characterization tests run at every isolation level and pass before and after. The Landlock asserts skip cleanly on a kernel without it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time

import pytest

from primer.common import hardening
from primer.toolset.python_runner import runners as runners_mod
from primer.toolset.python_runner.protocol import build_request
from primer.toolset.python_runner.runners import IsolationLevel, LocalHardenedRunner

def _kernel_landlock_abi() -> int:
    """Asked straight of the kernel (syscall 444 with the VERSION flag), independent of the code under test."""
    if sys.platform != "linux":
        return 0
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    return max(int(libc.syscall(ctypes.c_long(444), None, ctypes.c_size_t(0), ctypes.c_uint32(1))), 0)


LANDLOCK = pytest.mark.skipif(_kernel_landlock_abi() < 1, reason="this kernel has no Landlock")

SANDBOX_EXEC = pytest.mark.skipif(
    runners_mod.detect_local_isolation() != IsolationLevel.SANDBOX_EXEC,
    reason="this host has no sandbox-exec confinement",
)
LOCKED_IN = pytest.mark.skipif(not runners_mod.confines_tools(), reason="this host does not keep a tool's code in")
CONFINED = pytest.mark.skipif(
    runners_mod.detect_local_isolation() not in (IsolationLevel.SANDBOX_EXEC, IsolationLevel.LANDLOCK),
    reason="nothing confines the files of a tool on this host",
)


def _req(module: str, args: dict | None = None, env: dict[str, str] | None = None) -> dict:
    return build_request(module=module, fn="run", phase="call", args=args or {}, ctx={}, env=env, cpu_seconds=10,
                         address_space_bytes=512 * 1024 * 1024)


async def _run(
    module: str, args: dict | None = None, runner: LocalHardenedRunner | None = None, env: dict[str, str] | None = None,
):
    resp = await (runner or LocalHardenedRunner()).run(_req(module, args, env), timeout_seconds=30)
    assert resp.ok, resp.error
    return resp.value


# A representative tool: the stdlib surface existing toolsets use, TLS and DNS files, and its scratch dir.
REPRESENTATIVE = '''
import json, os, re, ssl, datetime, urllib.request, zoneinfo

def run():
    out = {}
    out["json"] = json.loads(json.dumps({"a": 1}))
    out["re"] = re.sub(r"a+", "b", "caat")
    out["zone"] = datetime.datetime(2026, 1, 1, tzinfo=zoneinfo.ZoneInfo("Europe/Paris")).utcoffset().total_seconds()
    ctx = ssl.create_default_context()
    out["ctx"] = ctx.verify_mode == ssl.CERT_REQUIRED
    paths = ssl.get_default_verify_paths()
    bundle = next((p for p in (paths.cafile, paths.openssl_cafile, "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt")
                   if p and os.path.isfile(p)), None)
    out["bundle_bytes"] = len(open(bundle, "rb").read()) if bundle else -1
    try:
        import certifi
        out["certifi_bytes"] = len(open(certifi.where(), "rb").read())
    except ImportError:
        out["certifi_bytes"] = None            # -I -S keeps site-packages off sys.path
    for name in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf"):
        out[name] = len(open(name, "rb").read()) if os.path.exists(name) else -1
    out["urandom"] = len(open("/dev/urandom", "rb").read(8))
    out["urlopen"] = urllib.request.Request("https://example.invalid/").full_url
    return out
'''


async def test_representative_tool_runs():
    value = await _run(REPRESENTATIVE)
    assert value["json"] == {"a": 1} and value["re"] == "cbt"
    assert value["zone"] == 3600.0 and value["ctx"] is True
    assert value["bundle_bytes"] != 0
    assert value["urandom"] == 8


async def test_a_tool_writes_and_reads_a_file_in_its_scratch_dir():
    module = (
        "import os\n"
        "def run():\n"
        "    path = os.path.join(os.getcwd(), 'note.txt')\n"
        "    open(path, 'w').write('hello')\n"
        "    return {'text': open(path).read(), 'listing': os.listdir(os.getcwd())}\n"
    )
    assert await _run(module) == {"text": "hello", "listing": ["note.txt"]}


async def test_each_call_gets_its_own_scratch_dir_that_is_removed_after():
    module = "import os\ndef run():\n    return {'cwd': os.getcwd(), 'tmp': os.environ.get('TMPDIR')}\n"
    first = await _run(module)
    second = await _run(module)
    assert first["cwd"] != second["cwd"] and first["tmp"] == first["cwd"]
    assert not os.path.exists(first["cwd"])


def test_the_profile_closes_the_process_info_read_right_after_sysctl_read():
    """The shared process-info rules ride immediately after the profile's
    existing ``(allow sysctl-read)``, in order (last-match-wins)."""
    profile = runners_mod._macos_sandbox_profile("/tmp/does-not-need-to-exist")
    anchor = "(allow sysctl-read)"
    expected = anchor + "".join(hardening.MACOS_PROCESS_INFO_RULES)
    assert expected in profile
    assert "(allow file-read*)" not in profile, "a tool reads the folders that are named and no others"


@SANDBOX_EXEC
async def test_a_tool_cannot_write_outside_its_scratch_dir():
    outside = tempfile.mkdtemp()
    try:
        module = (
            "import os\n"
            "def run(outside):\n"
            "    path = os.path.join(outside, 'evil.txt')\n"
            "    try:\n"
            "        open(path, 'w').write('x')\n"
            "        return 'allowed'\n"
            "    except PermissionError:\n"
            "        return 'denied'\n"
        )
        value = await _run(module, {"outside": outside})
        assert value == "denied"
        assert not os.path.exists(os.path.join(outside, "evil.txt"))
    finally:
        shutil.rmtree(outside)


# A throwaway probe tool: reads a target pid's argv and environment through
# the given KERN_PROCARGS sysctl (the read path this fix closes), and
# returns only whether a given needle appears, never the raw buffer.
_READ_MARKER_TOOL = (
    "import ctypes, ctypes.util\n"
    "\n"
    "CTL_KERN = 1\n"
    "\n"
    "def read_procargs(pid, kern_id):\n"
    "    libc = ctypes.CDLL(ctypes.util.find_library('c'), use_errno=True)\n"
    "    mib = (ctypes.c_int * 3)(CTL_KERN, kern_id, pid)\n"
    "    size = ctypes.c_size_t(0)\n"
    "    rc = libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0)\n"
    "    if rc != 0 or size.value == 0:\n"
    "        return None\n"
    "    buf = ctypes.create_string_buffer(size.value)\n"
    "    rc = libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0)\n"
    "    if rc != 0:\n"
    "        return None\n"
    "    return buf.raw[: size.value]\n"
    "\n"
    "def run(pid, kern_id, needle):\n"
    "    raw = read_procargs(pid, kern_id)\n"
    "    return bool(raw and needle.encode() in raw)\n"
)


@SANDBOX_EXEC
@pytest.mark.parametrize(
    "kern_id", [49, 38], ids=["kern_procargs2", "kern_procargs_no_2"]
)
async def test_a_python_tool_cannot_read_another_programs_environment(kern_id):
    """The same made-up marker, read unsandboxed first (the
    control) then attempted from inside a confined python tool call. Tried
    against both the current (``KERN_PROCARGS2``, 49) and the older,
    deprecated (``KERN_PROCARGS``, no "2", 38) system values."""
    marker_name = "PRIMER_SANDBOX_LIVE_TEST_MARKER"
    marker_value = f"sentinel-{os.getpid()}-{kern_id}"
    needle = f"{marker_name}={marker_value}"
    target = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        env={**os.environ, marker_name: marker_value},
    )
    try:
        control_ns: dict = {}
        exec(compile(_READ_MARKER_TOOL, "<control>", "exec"), control_ns)
        # A process that has only just been made still has this one's environment, until it starts its own program.
        deadline = time.monotonic() + 10
        while not (seen := control_ns["run"](target.pid, kern_id, needle)) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert seen is True, f"the control read itself failed for kern_id={kern_id}"

        value = await _run(_READ_MARKER_TOOL, {"pid": target.pid, "kern_id": kern_id, "needle": needle})
        assert value is False, "a confined python tool could read another program's environment"
    finally:
        target.terminate()
        target.wait(timeout=5)


@SANDBOX_EXEC
async def test_a_python_tool_cannot_reach_a_local_socket():
    """A socket this test made, answered unsandboxed first (the control), then tried from inside a confined tool."""
    module = (
        "import socket\n"
        "def run(path):\n"
        "    try:\n"
        "        socket.socket(socket.AF_UNIX).connect(path)\n"
        "        return 'connected'\n"
        "    except PermissionError:\n"
        "        return 'blocked'\n"
    )
    with tempfile.TemporaryDirectory(prefix="psk-") as folder:
        path = os.path.join(folder, "s")
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(path)
            server.listen(4)
            control_ns: dict = {}
            exec(compile(module, "<control>", "exec"), control_ns)
            assert control_ns["run"](path) == "connected", "the control connection itself failed"

            value = await _run(module, {"path": path})
    assert value == "blocked"


@LOCKED_IN
async def test_a_python_tool_starts_no_process_and_signals_no_other():
    module = (
        "import os, subprocess\n"
        "def run(outside):\n"
        "    out = []\n"
        "    for act in (lambda: subprocess.run(['/bin/sleep', '0'], check=True), lambda: os.waitpid(os.fork() or os._exit(0), 0),\n"
        "                lambda: os.waitpid(os.posix_spawn('/bin/sleep', ['sleep', '0'], {}), 0), lambda: os.kill(outside, 0)):\n"
        "        try:\n"
        "            act()\n"
        "            out.append('done')\n"
        "        except PermissionError:\n"
        "            out.append('refused')\n"
        "    return out\n"
    )
    outside = subprocess.Popen(["/bin/sleep", "60"])
    try:
        # The control, in a process of its own: a fork of this one would take its threads' locks along.
        control = f"{module}\nprint(run({outside.pid}))"
        ran = subprocess.run([sys.executable, "-c", control], capture_output=True, text=True, timeout=60)
        assert ran.stdout.strip() == str(["done"] * 4), ran.stderr
        assert await _run(module, {"outside": outside.pid}) == ["refused"] * 4
    finally:
        outside.kill()
        outside.wait()


async def test_an_async_tool_waits_for_its_own_thread():
    module = "import asyncio\nasync def run():\n    return await asyncio.to_thread(sum, [1, 2])\n"
    assert await _run(module) == 3


@LANDLOCK
def test_the_runner_reports_landlock_where_the_kernel_has_it():
    assert LocalHardenedRunner().isolation_level is IsolationLevel.LANDLOCK


@LANDLOCK
async def test_a_tool_cannot_read_the_api_processs_environment():
    module = "import os\ndef run():\n    return len(open('/proc/%d/environ' % os.getppid(), 'rb').read())\n"
    resp = await LocalHardenedRunner().run(_req(module), timeout_seconds=30)
    assert resp.ok is False and resp.error["type"] == "PermissionError"


@CONFINED
async def test_a_tool_cannot_write_the_api_venv_or_read_outside_its_scratch_dir():
    site_packages = sysconfig.get_paths()["purelib"]
    module = (
        "import os\n"
        "def run(sp, files, folders):\n"
        "    out = {}\n"
        "    for path, fn in ([(sp, lambda path: open(os.path.join(path, 'evil.pth'), 'w'))]\n"
        "                     + [(path, open) for path in files] + [(path, os.listdir) for path in folders]):\n"
        "        try:\n"
        "            fn(path)\n"
        "            out[path] = 'allowed'\n"
        "        except PermissionError:\n"
        "            out[path] = 'denied'\n"
        "    return out\n"
    )
    files, folders = [os.path.abspath(__file__), "/etc/passwd"], [os.path.expanduser("~"), sys.prefix]
    if os.path.isdir("/System/Volumes/Data"):       # macOS: every file there has a second name
        files, folders = (paths + ["/System/Volumes/Data" + os.path.realpath(path) for path in paths] for paths in (files, folders))
    assert os.access(site_packages, os.W_OK)
    for path in files:
        open(path, "rb").close()                   # the control: this process reads what the tool must not
    for path in folders:
        os.listdir(path)
    value = await _run(module, {"sp": site_packages, "files": files, "folders": folders})
    assert value == dict.fromkeys([site_packages, *files, *folders], "denied")
    assert not os.path.exists(os.path.join(site_packages, "evil.pth"))


def test_no_folder_that_holds_the_home_is_readable_to_a_tool(monkeypatch, tmp_path):
    """An interpreter that lies in the home stays readable; one whose folder is the home, or is above it, is not."""
    home = tmp_path / "home"
    inside = home / "python"
    inside.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    readable = []
    for prefix in (inside, home, tmp_path):
        monkeypatch.setattr(sys, "base_prefix", str(prefix))
        readable.append(str(prefix) in runners_mod._readable_paths())
    assert readable == [True, False, False]


@pytest.mark.parametrize("level, confines, promised", [
    (IsolationLevel.LANDLOCK, True, True),
    (IsolationLevel.LANDLOCK, False, False),         # a kernel with Landlock and no libseccomp
    (IsolationLevel.SECCOMP, False, True),
    (IsolationLevel.SANDBOX_EXEC, True, False),
    (IsolationLevel.RLIMIT_ONLY, False, False),
])
async def test_the_process_is_told_when_the_filter_is_promised(monkeypatch, level, confines, promised):
    """It then refuses a tool when the filter is not in force."""
    monkeypatch.setattr(runners_mod, "detect_local_isolation", lambda: level)
    monkeypatch.setattr(runners_mod, "confines_tools", lambda: confines)
    runner = LocalHardenedRunner()
    script = "import json; print(json.dumps({'ok': True, 'value': json.loads(input())['filter']}), end='')"
    monkeypatch.setattr(runner, "_argv", lambda scratch: [sys.executable, "-c", script])
    assert await _run("", runner=runner) is promised


async def test_the_values_of_env_reach_the_tool_and_not_the_process_it_starts_as(monkeypatch):
    runner, env = LocalHardenedRunner(), {"API_KEY": "sentinel"}
    assert await _run("import os\ndef run():\n    return os.environ['API_KEY']\n", runner=runner, env=env) == "sentinel"
    script = """printf '{"ok": true, "value": "%s"}' "${API_KEY-unset}\""""
    monkeypatch.setattr(runner, "_argv", lambda scratch: ["/bin/sh", "-c", script])
    assert await _run("", runner=runner, env=env) == "unset"


def test_the_api_process_can_mark_itself_non_dumpable():
    from primer.common.hardening import make_non_dumpable

    code = (
        "import os, subprocess, sys\n"
        "from primer.common.hardening import make_non_dumpable\n"
        "assert make_non_dumpable() is True\n"
        "child = subprocess.run([sys.executable, '-c', "
        "\"import os; open('/proc/%d/environ' % os.getppid(), 'rb').read()\"], capture_output=True, text=True)\n"
        "print('PermissionError' in child.stderr)\n"
    )
    if sys.platform != "linux":
        assert make_non_dumpable() is False
        return
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "True", out.stderr


async def test_without_landlock_the_tool_still_runs_and_the_badge_is_not_landlock(monkeypatch, caplog):
    monkeypatch.setattr(runners_mod, "detect_landlock_abi", lambda: 0)
    runner = LocalHardenedRunner()
    assert runner.isolation_level in (IsolationLevel.SECCOMP, IsolationLevel.RLIMIT_ONLY, IsolationLevel.SANDBOX_EXEC)
    value = await _run(REPRESENTATIVE, runner=runner)
    assert value["urandom"] == 8
    with caplog.at_level(logging.WARNING, logger=runners_mod.logger.name):
        runners_mod.warn_if_unconfined(runner.isolation_level)
    assert "Landlock" in caplog.text


def test_no_warning_where_landlock_confines(caplog):
    with caplog.at_level(logging.WARNING, logger=runners_mod.logger.name):
        runners_mod.warn_if_unconfined(IsolationLevel.LANDLOCK)
    assert caplog.text == ""


@pytest.mark.parametrize("landlock", [True, False])
async def test_a_third_party_import_fails_the_same_way_with_or_without_landlock(monkeypatch, landlock):
    """`-I -S` keeps site-packages off sys.path, which is why Landlock grants no read there (and an editable install's .pth would expose the repo)."""
    if not landlock:
        monkeypatch.setattr(runners_mod, "detect_landlock_abi", lambda: 0)
    module = "def run():\n    import pydantic\n    return 1\n"
    resp = await LocalHardenedRunner().run(_req(module), timeout_seconds=30)
    assert resp.ok is False and resp.error["type"] == "ModuleNotFoundError"
