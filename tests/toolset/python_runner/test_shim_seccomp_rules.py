"""The shim's RULES, driven through a fake libseccomp and, for Landlock and the rights of root, a fake C library.

The real-enforcement tests in test_shim.py need a kernel and a library that have them. These run the same SHIM_SOURCE
with fakes that record what they are asked for, so the rules themselves and the fail-closed setup are asserted for
every version of either.

The subprocess runs the real interpreter with a bootstrap file that patches ``ctypes.CDLL`` and
``ctypes.util.find_library`` before the shim body runs; the shim never knows it is holding a fake.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

from primer.toolset.python_runner._shim import SHIM_SOURCE

# Deterministic name -> syscall-number mapping, known to the test too:
# never negative (the shim treats < 0 as "not on this arch"), never zero.
def _nr(name: str) -> int:
    return zlib.crc32(name.encode()) % 1000003 + 1


_BOOTSTRAP = r'''
import ctypes, ctypes.util, json, os, zlib


class _Fn:
    # A callable that still accepts ctypes' restype/argtypes assignment.
    def __init__(self, fn):
        self._fn = fn

    def __call__(self, *args):
        return self._fn(*args)


def _i(v):
    # The shim passes ctypes instances (int() on one is not portable); a
    # plain int is tolerated for safety.
    return v.value if hasattr(v, "value") and not isinstance(v, (int, bytes)) else int(v)


_CALLS = []


def _note(*entry):
    assert "API_KEY" not in os.environ, "the values of env are set before the process is confined"
    _CALLS.append(entry)
    with open(os.environ["FAKE_CALLS"], "w") as fh:
        json.dump(_CALLS, fh)


class _FakeLib:
    fail = os.environ.get("FAKE_FAIL", "")
    unknown = os.environ.get("FAKE_UNKNOWN", "").split()

    def _init(self, act):
        _note("init", _i(act))
        return 0 if self.fail == "init" else 0x1234

    def _resolve(self, name):
        return -1 if name.decode() in self.unknown else zlib.crc32(bytes(name)) % 1000003 + 1

    def _rule_add(self, ctx, act, nr, count):
        _note("rule_add", _i(nr), _i(act) & 0xFFFF)
        return 1 if self.fail == "rule" else 0

    def _rule_add_array(self, ctx, act, nr, count, cmp):
        assert _i(count) == 1, "a count of 0 makes the rule one without a condition"
        c = cmp._obj        # byref -> the shim's _ArgCmp struct
        _note("rule_add_array", _i(nr), _i(act) & 0xFFFF, int(c.arg), int(c.op), int(c.datum_a), int(c.datum_b))
        return 1 if self.fail == "rule" else 0

    def _load(self, ctx):
        _note("load")
        return 1 if self.fail == "load" else 0


_LIB = _FakeLib()
_LIB.seccomp_init = _Fn(_LIB._init)
_LIB.seccomp_syscall_resolve_name = _Fn(_LIB._resolve)
_LIB.seccomp_rule_add = _Fn(_LIB._rule_add)
_LIB.seccomp_rule_add_array = _Fn(_LIB._rule_add_array)
_LIB.seccomp_load = _Fn(_LIB._load)
_LIB.seccomp_release = _Fn(lambda ctx: None)


class _FakeLibc:
    def syscall(self, nr, *args):
        nr = _i(nr)
        if nr == 444 and args[0] is None:
            return int(os.environ["FAKE_ABI"])
        if nr == 444:
            rules = args[0]._obj
            _note("ruleset", rules.handled_access_fs, rules.handled_access_net, rules.scoped)
            return os.open("/", os.O_RDONLY)
        if nr == 445:
            rule = args[2]._obj
            _note("path", os.readlink("/proc/self/fd/%d" % rule.parent_fd), rule.allowed_access)
            return 0
        assert nr == 446, nr
        _note("restrict")
        return -1 if _LIB.fail == "restrict" else 0

    def prctl(self, *args):
        return -1 if _LIB.fail == "prctl" else 0

    def capset(self, header, data):
        _note("capset", list(header), list(data))
        return -1 if _LIB.fail == "capset" else 0


_REAL_CDLL = ctypes.CDLL


def _cdll(name, *args, **kwargs):
    if name == "libseccomp-fake":
        return _LIB
    if name is None and "FAKE_ABI" in os.environ:
        return _FakeLibc()
    return _REAL_CDLL(name, *args, **kwargs)


ctypes.CDLL = _cdll
_real_find = ctypes.util.find_library
ctypes.util.find_library = (
    lambda libname: os.environ.get("FAKE_SECCOMP") if libname == "seccomp" else _real_find(libname)
)
'''

MODULE = '''
def greet(name: str) -> str:
    return "hello " + name
'''

EPERM, ENOSYS, ENOTSUP = 1, 38, 95
SCMP_CMP_NE, SCMP_CMP_EQ, SCMP_CMP_MASKED_EQ = 1, 4, 7
LINUX = pytest.mark.skipif(sys.platform != "linux", reason="Landlock and the rights of root are Linux's")


def _answer(calls: list, name: str, args: tuple[int, ...]) -> int | None:
    """What the recorded filter answers for a call: an error number, 0 for "not made, and reported as done", or None
    where the call goes to the kernel (the filter allows what no rule names)."""
    for entry in calls:
        if entry[0] == "rule_add" and entry[1] == _nr(name):
            return entry[2]
        if entry[0] == "rule_add_array" and entry[1] == _nr(name):
            _, _, errno, arg, op, datum_a, datum_b = entry
            value = args[arg]
            if {SCMP_CMP_NE: value != datum_a, SCMP_CMP_EQ: value == datum_a, SCMP_CMP_MASKED_EQ: value & datum_a == datum_b}[op]:
                return errno
    return None


def _req(**extra) -> dict:
    return {
        "module": MODULE,
        "fn": "greet",
        "phase": "call",
        "args": {"name": "ada"},
        "ctx": {"tool_call_id": "tc-1", "session_id": "s-1"},
        "limits": {"cpu_seconds": 5, "address_space_bytes": 512 * 1024 * 1024},
        **extra,
    }


def _run_fake(request: dict, tmp_path: Path, *, available: bool = True, **fake: object) -> tuple[dict, list]:
    """``fake``: ``fail`` names the step that fails, ``unknown`` the calls that the library has no number for, ``abi`` the
    version of Landlock."""
    bootstrap = tmp_path / "bootstrap.py"
    calls_path = tmp_path / "calls.json"
    bootstrap.write_text(_BOOTSTRAP + SHIM_SOURCE)
    calls_path.write_text("[]")
    env = {"PATH": "/usr/bin:/bin", "FAKE_CALLS": str(calls_path)}
    env |= {"FAKE_SECCOMP": "libseccomp-fake"} if available else {}
    env |= {f"FAKE_{key.upper()}": str(value) for key, value in fake.items()}
    proc = subprocess.run(
        [sys.executable, "-I", "-S", str(bootstrap)],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout), json.loads(calls_path.read_text())


def _run_confined(request: dict, tmp_path: Path, **fake: object) -> tuple[dict, list]:
    """With every means of this host: on Linux also Landlock, over the fake C library."""
    if sys.platform == "linux":
        request = {**request, "landlock": {"read": [], "read_write": [], "scratch": str(tmp_path)}}
        fake = {"abi": 6, **fake}
    return _run_fake(request, tmp_path, **fake)


AF_UNIX, AF_INET, AF_INET6, AF_NETLINK, AF_PACKET, AF_VSOCK = 1, 2, 10, 16, 17, 40
HIGH = 1 << 32                          # a bit that the kernel does not read from an int argument
CLONE_THREAD = 0x10000

# A call and its arguments, and whether it is refused.
JUDGED = [
    *[("socket", (family,), True) for family in (AF_INET, AF_INET6, AF_NETLINK, AF_PACKET, AF_VSOCK, AF_UNIX | HIGH)],
    # A pair of local ones makes asyncio work, and carries nothing out.
    *[(name, (AF_UNIX,), False) for name in ("socket", "socketpair")],
    *[(name, (3,), True) for name in ("connect", "bind", "listen", "accept", "accept4", "sendmsg", "sendmmsg", "recvmmsg")],
    ("recvmsg", (3,), False),       # a connection that primer opened arrives with it
    # send() and recv(), and a message to an address.
    ("sendto", (3, 0, 1, 0, 0), False),
    ("recvfrom", (3, 0, 1, 0, 0), False),
    ("sendto", (3, 0, 1, 0, 0x7F00), True),
    *[(name, (1, 0), True) for name in ("kill", "tgkill", "rt_sigqueueinfo", "rt_tgsigqueueinfo", "prlimit64")],
    ("prlimit64", (0, 0), False),
    *[(name, (3, command | high), True) for name in ("fcntl", "fcntl64") for command in (8, 10, 15) for high in (0, HIGH)],
    *[(name, (3, 4), False) for name in ("fcntl", "fcntl64")],       # F_SETFL
    *[("ioctl", (3, command | high), True) for command in (0x8901, 0x8902) for high in (0, HIGH)],
    # A terminal asked for its settings, a socket made non-blocking, a file closed for children, a socket's interfaces.
    *[("ioctl", (3, command), False) for command in (0x5401, 0x5421, 0x5451, 0x8912)],
    *[call for mode, refused in ((os.O_RDONLY, True), (3, True), (os.O_WRONLY, False), (os.O_RDWR, False))
      for call in (("open", (0, mode | os.O_TRUNC), refused), ("openat", (0, 0, mode | os.O_TRUNC), refused),
                   ("open", (0, mode), False), ("openat", (0, 0, mode), False))],
    ("clone", (0,), True),
    ("clone", (CLONE_THREAD,), False),
]

# A time that is given is reported as set, and "now" is refused. The controls are a file's flags (two sizes), its
# attributes and its seal, a snapshot, a copy that shares its blocks, and a folder's encryption.
ANSWERED = {
    **{(name, (3, times)): answer for name in ("utime", "utimes") for times, answer in ((0, EPERM), (0x7F00, 0), (HIGH, 0))},
    **{(name, (3, 0, times)): answer for name in ("futimesat", "utimensat", "utimensat_time64")
       for times, answer in ((0, EPERM), (0x7F00, 0), (HIGH, 0))},
    **{("ioctl", (3, command | high)): ENOTSUP for high in (0, HIGH)
       for command in (0x40086602, 0x40046602, 0x401C5820, 0x40806685, 0x50009401, 0x40049409, 0x800C6613)},
}

# Refused whatever the arguments.
REFUSED = """
    ptrace process_vm_readv process_vm_writev fork vfork execve execveat setsid setpgid
    mount umount2 pivot_root chroot open_tree open_tree_attr move_mount fsopen fsconfig fsmount fspick mount_setattr
    init_module finit_module delete_module kexec_load reboot swapon swapoff bpf perf_event_open userfaultfd
    io_uring_setup io_uring_enter io_uring_register
    tkill pidfd_send_signal pidfd_getfd process_madvise process_mrelease move_pages migrate_pages kcmp
    setpriority ioprio_set sched_setscheduler sched_setparam sched_setattr sched_setaffinity
    shmget shmat shmctl semget semop semtimedop semtimedop_time64 semctl msgget msgsnd msgrcv msgctl mq_open mq_unlink
    keyctl add_key request_key inotify_init inotify_init1 inotify_add_watch fanotify_init fanotify_mark
    truncate truncate64 chown fchown lchown fchownat chown32 fchown32 lchown32
    setxattr lsetxattr fsetxattr setxattrat removexattr lremovexattr fremovexattr removexattrat file_setattr
    openat2 open_by_handle_at unshare setns
""".split()
# Reported as done, and not done.
IGNORED = "chmod fchmod fchmodat fchmodat2".split()

# The kernel's numbers for the calls that an older libseccomp has no name for. They are the same on every architecture.
NUMBERS = {
    "pidfd_send_signal": 424, "io_uring_setup": 425, "io_uring_enter": 426, "io_uring_register": 427, "open_tree": 428,
    "move_mount": 429, "fsopen": 430, "fsconfig": 431, "fsmount": 432, "fspick": 433, "clone3": 435, "openat2": 437,
    "pidfd_getfd": 438, "process_madvise": 440, "mount_setattr": 442, "process_mrelease": 448, "fchmodat2": 452,
    "setxattrat": 463, "removexattrat": 466, "open_tree_attr": 467, "file_setattr": 469,
}


def test_what_the_filter_answers(tmp_path) -> None:
    out, calls = _run_fake(_req(), tmp_path)
    assert out == {"ok": True, "value": "hello ada"}
    assert ["load"] in calls
    expected = {(name, args): EPERM if refused else None for name, args, refused in JUDGED}
    expected |= ANSWERED | {(name, ()): EPERM for name in REFUSED} | {(name, ()): 0 for name in IGNORED}
    expected[("clone3", ())] = ENOSYS       # the C library then falls back to clone, which the filter can judge
    assert {call: _answer(calls, *call) for call in expected} == expected


def test_a_call_that_the_library_has_no_name_for_is_judged_by_its_number(tmp_path) -> None:
    out, calls = _run_fake(_req(), tmp_path, unknown=" ".join([*NUMBERS, "semop"]))
    assert out["ok"] is True, out
    answers = {entry[1]: entry[2] for entry in calls if entry[0] == "rule_add"}
    assert {name: answers.get(number) for name, number in NUMBERS.items()} == {
        name: ENOSYS if name == "clone3" else 0 if name == "fchmodat2" else EPERM for name in NUMBERS
    }
    assert all(number > 0 for number in answers), "a call that this architecture does not have gets no rule"


@pytest.mark.skipif(not ctypes.util.find_library("seccomp"), reason="libseccomp not present on this host")
def test_the_numbers_are_the_ones_the_library_knows() -> None:
    resolve = ctypes.CDLL(ctypes.util.find_library("seccomp")).seccomp_syscall_resolve_name
    assert {name: nr for name, nr in NUMBERS.items() if resolve(name.encode()) not in (-1, nr)} == {}


def test_the_values_of_env_are_set_once_the_process_is_confined(tmp_path) -> None:
    """The fakes fail when they see one: nothing that confines the process may run with a name from ``env`` set."""
    module = "import os\ndef greet(name):\n    return os.environ['API_KEY']\n"
    out, calls = _run_confined(_req(module=module, env={"API_KEY": "sentinel"}), tmp_path)
    assert out == {"ok": True, "value": "sentinel"}
    steps = ["load", "restrict", "capset"]
    assert [entry[0] for entry in calls if entry[0] in steps] == (steps if sys.platform == "linux" else ["load"])


@LINUX
@pytest.mark.parametrize("abi, scoped", [(5, 0), (6, 3)])
def test_landlock_opens_what_is_named_and_the_scratch_folder(tmp_path, abi: int, scoped: int) -> None:
    """From version 6 on it also keeps signals and abstract sockets in; an older one refuses a field it does not know."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    spec = {"read": ["/usr"], "read_write": ["/dev/null"], "scratch": str(scratch)}
    out, calls = _run_fake(_req(landlock=spec), tmp_path, abi=abi)
    assert out == {"ok": True, "value": "hello ada"}
    execute, write, read, read_folder, make_char, make_block, truncate, device = (1 << bit for bit in (0, 1, 2, 3, 6, 11, 14, 15))
    every = (1 << 16) - 1
    assert [entry for entry in calls if entry[0] in ("ruleset", "path")] == [
        ["ruleset", every, 0, scoped],
        ["path", "/usr", read | read_folder],
        ["path", "/dev/null", read | write | truncate],
        ["path", str(scratch), every & ~(execute | make_char | make_block | device)],
    ]


@LINUX
def test_the_rights_of_root_are_given_up(tmp_path) -> None:
    _, calls = _run_fake(_req(), tmp_path, abi=6)
    assert calls[-1] == ["capset", [0x20080522, 0], [0] * 6]


@pytest.mark.parametrize("fail", ["init", "rule", "load", *(pytest.param(step, marks=LINUX) for step in ("prctl", "restrict", "capset"))])
def test_a_failed_setup_refuses_the_call(tmp_path, fail: str) -> None:
    """A host that has the means and cannot apply them must refuse the call, never run the tool unconfined."""
    out, _ = _run_confined(_req(), tmp_path, fail=fail)
    assert out["ok"] is False
    assert out["error"]["type"] == "RunnerError"


def test_without_the_library_a_tool_runs_only_where_no_filter_was_promised(tmp_path) -> None:
    assert _run_fake(_req(), tmp_path, available=False)[0] == {"ok": True, "value": "hello ada"}
    out, _ = _run_fake(_req(filter=True), tmp_path, available=False)
    assert out["ok"] is False and out["error"]["type"] == "RunnerError"
