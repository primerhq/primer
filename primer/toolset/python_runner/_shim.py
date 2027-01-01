"""What runs in a tool's process, shipped as source so a bare interpreter can run it.

Executed as ``python -I -S -c SHIM_SOURCE``. It sets its own resource limits as
its first real work, before the user module is compiled or run: an unprivileged
process can lower a limit but never raise the hard limit again, so user code
cannot undo them. Every limit is set with soft equal to hard, because a
soft-only limit is decorative - user code can raise it straight back to the
hard value.

RLIMIT_NPROC is deliberately absent. It caps processes per real UID rather than
per process tree, so a value low enough to stop forking would also be tripped
by unrelated primer processes running under the same UID. Forking is denied by
the seccomp filter instead, where there is one.
"""

from __future__ import annotations

SHIM_SOURCE = r'''
import json, os, socket, sys, threading, time, traceback


def _apply_limits(limits):
    try:
        import resource
    except ImportError:
        return
    cpu = int(limits.get("cpu_seconds", 30))
    mem = int(limits.get("address_space_bytes", 512 * 1024 * 1024))
    wanted = [
        (resource.RLIMIT_CPU, cpu),
        (resource.RLIMIT_AS, mem),
        (resource.RLIMIT_FSIZE, 8 * 1024 * 1024),
        (resource.RLIMIT_NOFILE, 64),
        (resource.RLIMIT_CORE, 0),
    ]
    for res, val in wanted:
        try:
            # soft == hard: a soft-only limit can be raised back by the tool.
            resource.setrlimit(res, (val, val))
        except (ValueError, OSError):
            pass


def _apply_seccomp():
    """Install a syscall filter via libseccomp, if this host has it.

    Driven through ctypes rather than a Python seccomp package on purpose:
    the shim runs under -I -S, so NO site-package is importable here. A
    dependency would simply never load. libseccomp is a system library, so
    ctypes reaches it while sys.path stays empty.

    Default-allow with a deny list, because a default-deny filter has to
    enumerate everything CPython touches to start up and one omission is a
    crash rather than a contained tool.

    Returns one of three states: "loaded" (the filter is in force),
    "unavailable" (this host has no libseccomp: the caller runs best
    effort, exactly as before this host gained nothing), and "failed"
    (libseccomp is present but the filter could not be built or loaded:
    the caller must REFUSE the call, because running unconfined under a
    claim of confinement is the hole the filter exists to close).
    """
    import ctypes
    import ctypes.util

    name = ctypes.util.find_library("seccomp")
    if not name:
        return "unavailable"
    try:
        lib = ctypes.CDLL(name, use_errno=True)
    except OSError:
        return "unavailable"

    SCMP_ACT_ALLOW = 0x7FFF0000
    EPERM = 1
    ENOSYS = 38
    SCMP_ACT_ERRNO = 0x00050000 | (EPERM & 0x0000FFFF)
    SCMP_ACT_ENOSYS = 0x00050000 | ENOSYS
    SCMP_ACT_ENOTSUP = 0x00050000 | 95
    SCMP_ACT_NOTHING = 0x00050000   # the call is not made and returns 0
    INT = 0xFFFFFFFF                # the kernel reads the low half of an int argument, so the filter compares that half
    SCMP_CMP_NE = 1
    SCMP_CMP_EQ = 4
    SCMP_CMP_MASKED_EQ = 7
    CLONE_THREAD = 0x00010000
    AF_UNIX = 1                     # 1 on every arch libseccomp supports

    class _ArgCmp(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                    ("datum_a", ctypes.c_uint64), ("datum_b", ctypes.c_uint64)]

    # glibc's fork() and posix_spawn() are clone(2) calls, so denying the fork syscall alone stops nothing. setsid and
    # setpgid are what would let a child leave the process group the runner kills on a timeout.
    denied = [
        "ptrace", "process_vm_readv", "process_vm_writev",
        "fork", "vfork", "execve", "execveat", "setsid", "setpgid",
        "mount", "umount2", "pivot_root", "chroot",
        "open_tree", "open_tree_attr", "move_mount", "fsopen", "fsconfig", "fsmount", "fspick", "mount_setattr",
        "init_module", "finit_module", "delete_module",
        "kexec_load", "reboot", "swapon", "swapoff", "bpf", "perf_event_open", "userfaultfd",
        "io_uring_setup", "io_uring_enter", "io_uring_register",
        # The other processes of this user, primer first: see also the rules on a process id below.
        "tkill", "pidfd_send_signal", "pidfd_getfd", "process_madvise", "process_mrelease",
        "move_pages", "migrate_pages", "kcmp",
        "setpriority", "ioprio_set", "sched_setscheduler", "sched_setparam", "sched_setattr", "sched_setaffinity",
        "shmget", "shmat", "shmctl", "semget", "semop", "semtimedop", "semtimedop_time64", "semctl",
        "msgget", "msgsnd", "msgrcv", "msgctl", "mq_open", "mq_unlink", "keyctl", "add_key", "request_key",
        # Landlock does not judge who watches a file or a folder.
        "inotify_init", "inotify_init1", "inotify_add_watch", "fanotify_init", "fanotify_mark",
        # What Landlock leaves open on a file that a tool may only read, all of it or on an older kernel.
        "truncate", "truncate64", "chown", "fchown", "lchown", "fchownat", "chown32", "fchown32", "lchown32",
        "setxattr", "lsetxattr", "fsetxattr", "setxattrat", "removexattr", "lremovexattr", "fremovexattr",
        "removexattrat", "file_setattr",
        "openat2", "open_by_handle_at", "unshare", "setns",
        # A connection comes from primer, over a socket that the process was started with (see _Primer.connect): it makes
        # none itself, and none that it was given goes anywhere else. recvmsg() stays, to receive one. sendmsg() names an
        # address behind a pointer, which the filter cannot read. socketpair() stays: asyncio wakes its loop with one.
        "connect", "bind", "listen", "accept", "accept4", "sendmsg", "sendmmsg", "recvmmsg",
    ]
    # Also left open. Answered as done and not done: a mode means nothing in a folder that goes with the call, and
    # shutil.copy and the archive modules set it. A time, which they set too, has a rule of its own below.
    ignored = ["chmod", "fchmod", "fchmodat", "fchmodat2"]
    # For a name that an older libseccomp does not know. From 424 on, a call has one number on every architecture.
    numbers = {
        "pidfd_send_signal": 424, "io_uring_setup": 425, "io_uring_enter": 426, "io_uring_register": 427,
        "open_tree": 428, "move_mount": 429, "fsopen": 430, "fsconfig": 431, "fsmount": 432, "fspick": 433,
        "clone3": 435, "openat2": 437, "pidfd_getfd": 438, "process_madvise": 440, "mount_setattr": 442,
        "process_mrelease": 448, "fchmodat2": 452, "setxattrat": 463, "removexattrat": 466, "open_tree_attr": 467,
        "file_setattr": 469,
    }

    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.restype = ctypes.c_int
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.restype = ctypes.c_int
    lib.seccomp_rule_add.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint,
    ]
    lib.seccomp_rule_add_array.restype = ctypes.c_int
    lib.seccomp_rule_add_array.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint,
        ctypes.POINTER(_ArgCmp),
    ]
    lib.seccomp_load.restype = ctypes.c_int
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]

    def number(sysname):
        """The call's number, or a negative one where this architecture does not have it."""
        nr = lib.seccomp_syscall_resolve_name(sysname.encode())
        return numbers.get(sysname, nr) if nr == -1 else nr

    ctx = lib.seccomp_init(ctypes.c_uint32(SCMP_ACT_ALLOW))
    if not ctx:
        return "failed"
    try:
        for sysname in denied + ignored:
            nr = number(sysname)
            if nr < 0:
                continue
            action = SCMP_ACT_NOTHING if sysname in ignored else SCMP_ACT_ERRNO
            if lib.seccomp_rule_add(
                ctypes.c_void_p(ctx), ctypes.c_uint32(action),
                ctypes.c_int(nr), ctypes.c_uint(0),
            ) != 0:
                # A half-built filter is worse than none: it would let the
                # tool run unconfined while the caller still claims a filter.
                return "failed"
        # clone without CLONE_THREAD is a new process; with it, a thread, which stays allowed. Flags are argument 0 on
        # x86_64 and arm64 (s390 swaps the first two arguments). The 4th C argument of seccomp_rule_add_array is
        # arg_cnt (how many comparison structs to read), not a flag: passing 0 builds an UNCONDITIONAL rule.
        nr = number("clone")
        if nr >= 0:
            # MASKED_EQ is (arg & datum_a) == datum_b: datum_a is the mask (seccomp_rule_add(3):
            # SCMP_CMP(arg, SCMP_CMP_MASKED_EQ, mask, datum)), so this refuses (flags & CLONE_THREAD) == 0.
            no_thread = _ArgCmp(0, SCMP_CMP_MASKED_EQ, CLONE_THREAD, 0)
            if lib.seccomp_rule_add_array(
                ctypes.c_void_p(ctx), ctypes.c_uint32(SCMP_ACT_ERRNO),
                ctypes.c_int(nr), ctypes.c_uint(1), ctypes.byref(no_thread),
            ) != 0:
                return "failed"
        # clone3 passes its flags behind a pointer the filter cannot read. ENOSYS makes glibc fall back to clone, which
        # the rule above judges.
        nr = number("clone3")
        if nr >= 0:
            if lib.seccomp_rule_add(
                ctypes.c_void_p(ctx), ctypes.c_uint32(SCMP_ACT_ENOSYS),
                ctypes.c_int(nr), ctypes.c_uint(0),
            ) != 0:
                return "failed"
        # No socket of any other family than AF_UNIX is ever made. family is argument 0 on every arch libseccomp supports.
        refused = [("socket", _ArgCmp(0, SCMP_CMP_NE, AF_UNIX, 0))]
        # With an address it is a message to somebody else; without one it is send().
        refused.append(("sendto", _ArgCmp(4, SCMP_CMP_NE, 0, 0)))
        # A signal goes to this process and no other, and only its own limits are its to read or set.
        refused += [(sysname, _ArgCmp(0, SCMP_CMP_NE, os.getpid(), 0))
                    for sysname in ("kill", "tgkill", "rt_sigqueueinfo", "rt_tgsigqueueinfo")]
        refused.append(("prlimit64", _ArgCmp(0, SCMP_CMP_NE, 0, 0)))
        # Nor does the kernel send one for it: F_SETOWN, F_SETSIG, F_SETOWN_EX, and FIOSETOWN and SIOCSPGRP.
        refused += [("fcntl", _ArgCmp(1, SCMP_CMP_MASKED_EQ, INT, cmd)) for cmd in (8, 10, 15)]
        refused += [("fcntl64", _ArgCmp(1, SCMP_CMP_MASKED_EQ, INT, cmd)) for cmd in (8, 10, 15)]
        refused += [("ioctl", _ArgCmp(1, SCMP_CMP_MASKED_EQ, INT, cmd)) for cmd in (0x8901, 0x8902)]
        # Before Linux 6.2 Landlock judges O_TRUNC only on an open for writing: 0 is one for reading, 3 one for neither.
        for mode in (0, 3):
            empties = (SCMP_CMP_MASKED_EQ, os.O_TRUNC | 3, os.O_TRUNC | mode)
            refused += [("open", _ArgCmp(1, *empties)), ("openat", _ArgCmp(2, *empties))]
        rules = [(sysname, SCMP_ACT_ERRNO, cmp) for sysname, cmp in refused]
        # A time that is given is answered as done. "Now", which is no time, is refused: Path.touch makes the file then.
        rules += [(sysname, action, _ArgCmp(arg, op, 0, 0))
                  for sysname, arg in (("utime", 1), ("utimes", 1), ("futimesat", 2), ("utimensat", 2), ("utimensat_time64", 2))
                  for op, action in ((SCMP_CMP_NE, SCMP_ACT_NOTHING), (SCMP_CMP_EQ, SCMP_ACT_ERRNO))]
        # A control whose number says that it carries data (bit 30 or 31) is a file system's or a device's, and may change
        # what is open for reading only. "Not supported" makes Python copy a file in another way. On x86 and Arm the
        # controls that Python uses on terminals and sockets have neither bit.
        rules += [("ioctl", SCMP_ACT_ENOTSUP, _ArgCmp(1, SCMP_CMP_MASKED_EQ, bit, bit)) for bit in (1 << 30, 1 << 31)]
        for sysname, action, cmp in rules:
            nr = number(sysname)
            if nr >= 0 and lib.seccomp_rule_add_array(
                ctypes.c_void_p(ctx), ctypes.c_uint32(action),
                ctypes.c_int(nr), ctypes.c_uint(1), ctypes.byref(cmp),
            ) != 0:
                return "failed"
        if lib.seccomp_load(ctypes.c_void_p(ctx)) != 0:
            return "failed"
        return "loaded"
    finally:
        lib.seccomp_release(ctypes.c_void_p(ctx))


def _apply_landlock(spec):
    """Confine file access with Landlock (ctypes, like seccomp: no site-package is importable here). Read-only on spec["read"], read and write on
    spec["read_write"], everything on spec["scratch"] except execute and device files, nothing else, and from ABI 6 on no signal and no
    abstract socket that leaves the process. Returns True when the ruleset is in force.

    Applied AFTER seccomp: loading libseccomp runs ctypes.util.find_library, which starts ldconfig, and the ruleset would refuse that.
    """
    import ctypes
    import os
    import platform

    if platform.system() != "Linux":
        return False
    libc = ctypes.CDLL(None, use_errno=True)

    def sys_(nr, *args):
        return libc.syscall(ctypes.c_long(nr), *args)

    abi = sys_(444, None, ctypes.c_size_t(0), ctypes.c_uint32(1))
    if abi < 1:
        return False
    EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
    handled = (1 << 13) - 1                # ABI 1: execute, read, write, remove and make-* rights
    if abi >= 2:
        handled |= 1 << 13                 # REFER
    if abi >= 3:
        handled |= 1 << 14                 # TRUNCATE
    if abi >= 5:
        handled |= 1 << 15                 # IOCTL_DEV
    FILE_RIGHTS = EXECUTE | WRITE_FILE | READ_FILE | (1 << 14) | (1 << 15)
    DEVICES = (1 << 6) | (1 << 11) | (1 << 15)      # MAKE_CHAR, MAKE_BLOCK, IOCTL_DEV

    class _Ruleset(ctypes.Structure):
        _fields_ = [("handled_access_fs", ctypes.c_uint64), ("handled_access_net", ctypes.c_uint64),
                    ("scoped", ctypes.c_uint64)]

    class _PathBeneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]

    # An older kernel takes the longer structure as long as what it does not know is zero.
    rules = _Ruleset(handled, 0, 3 if abi >= 6 else 0)
    ruleset = sys_(444, ctypes.byref(rules), ctypes.c_size_t(ctypes.sizeof(rules)), ctypes.c_uint32(0))
    if ruleset < 0:
        return False
    try:
        def allow(path, rights):
            try:
                fd = os.open(path, os.O_PATH)
            except OSError:
                return
            try:
                if not os.path.isdir(path):
                    rights &= FILE_RIGHTS
                rule = _PathBeneath(rights & handled, fd)
                sys_(445, ctypes.c_int(ruleset), ctypes.c_int(1), ctypes.byref(rule), ctypes.c_uint32(0))
            finally:
                os.close(fd)

        for path in spec.get("read") or ():
            allow(path, READ_FILE | READ_DIR)
        for path in spec.get("read_write") or ():
            allow(path, READ_FILE | READ_DIR | WRITE_FILE | (1 << 14))
        if spec.get("scratch"):
            allow(spec["scratch"], handled & ~EXECUTE & ~DEVICES)
        if libc.prctl(38, 1, 0, 0, 0) != 0:            # PR_SET_NO_NEW_PRIVS, required to restrict oneself
            return False
        return sys_(446, ctypes.c_int(ruleset), ctypes.c_uint32(0)) == 0
    finally:
        os.close(ruleset)


def _drop_capabilities():
    """Give up what root may do beyond the files it owns. Returns True when that is done; without root there is nothing to give up."""
    import ctypes

    header = (ctypes.c_uint32 * 2)(0x20080522, 0)      # _LINUX_CAPABILITY_VERSION_3, this process
    return ctypes.CDLL(None, use_errno=True).capset(header, (ctypes.c_uint32 * 6)()) == 0


class _Yield(Exception):
    def __init__(self, kind, params, meta):
        self.kind = kind
        self.params = params
        self.meta = meta


class PrimerError(Exception):
    """A call to primer that failed: ``type`` says how, the text says why."""

    def __init__(self, type, message):
        super().__init__(message)
        self.type = type


class _Primer:
    """Asks primer over the process's own input and output: one line out, one answer back, one at a time.

    It keeps private copies of both, and the tool gets an empty input and standard error in their place, so neither a
    print nor a started program can get between a call and its answer."""

    def __init__(self):
        self._in = os.fdopen(os.dup(0), "rb")
        self._out = os.fdopen(os.dup(1), "wb")
        nothing = os.open(os.devnull, os.O_RDONLY)
        os.dup2(nothing, 0)
        os.close(nothing)
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        self._lock = threading.Lock()
        self.refusal = self._over = None

    def request(self):
        return json.loads(self._in.readline())

    def finish(self, answer):
        """The tool's own answer, and the last thing written: it has no newline, which tells it from a call."""
        with self._lock:
            self.refusal = self._over = "the tool has already returned"
            self._out.write(json.dumps(answer).encode())
            self._out.flush()

    def call(self, tool, arguments):
        try:
            line = json.dumps({"tool": tool, "arguments": arguments}).encode() + b"\n"
        except (TypeError, ValueError) as exc:
            raise PrimerError("bad-request", "the arguments of %s must be plain data: %s" % (tool, exc)) from None
        with self._lock:
            if self.refusal:
                raise PrimerError("not-available", self.refusal)
            self._out.write(line)
            self._out.flush()
            line = self._in.readline()
        if not line:
            raise PrimerError("not-available", "primer did not answer")
        answer = json.loads(line)
        if not answer["ok"]:
            raise PrimerError(answer["error"]["type"], answer["error"]["message"])
        try:
            return json.loads(answer["text"])
        except ValueError:
            return answer["text"]

    def connect(self, host, port, timeout):
        """The descriptor of a connection that primer opened, or the OSError that says why there is none."""
        line = json.dumps({"connect": [host, port], "timeout": timeout}).encode() + b"\n"
        with self._lock:
            if self._over:
                raise OSError(self._over)
            self._out.write(line)
            self._out.flush()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM, 0, os.dup(self._in.fileno())) as way:
                way.setblocking(True)       # a default timeout that the code set would make the line to primer one that does not wait
                answer, opened, _, _ = socket.recv_fds(way, 65536, 1)
            if opened:
                self._out.write(b"\n")      # it is here: primer closes its own copy
                self._out.flush()
                return opened[0]
        raise OSError(*json.loads(answer or b'["primer did not answer"]'))


def _connect_through(primer):
    """This process opens no connection: primer does, where its rule for addresses allows it. Python's own clients
    (urllib, http.client, smtplib and the like) open theirs with the function that is replaced here."""
    def create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, *, all_errors=False):
        if source_address is not None:
            raise OSError("a tool cannot choose the address that its connection comes from")
        if timeout is socket._GLOBAL_DEFAULT_TIMEOUT:
            timeout = socket.getdefaulttimeout()
        connection = socket.socket(fileno=primer.connect(address[0], address[1], timeout))
        connection.settimeout(timeout)
        return connection

    socket.create_connection = create_connection


class _Tools:
    def __init__(self, primer):
        self._primer = primer

    def call(self, tool, /, **arguments):
        return self._primer.call(tool, arguments)


class _Agents:
    def __init__(self, tools):
        self._tools = tools

    def invoke(self, agent, input):
        return self._tools.call("system__invoke_agent", agent_id=agent, prompt=input)["output"]


class _Collections:
    def __init__(self, tools):
        self._tools = tools

    def search(self, collection, query, limit=20):
        return self._tools.call("collections__search", collection=collection, query=query, limit=limit)["hits"]

    def read(self, collection, path):
        return self._tools.call("collections__read_document", collection=collection, path=path)["body"]

    def write(self, collection, path, text):
        self._tools.call("system__put_document", collection_id=collection, path=path, content=text)

    def list(self, collection, folder=""):
        found, after = [], None
        while True:
            page = self._tools.call("system__list_documents", collection_id=collection, after_path=after,
                                    prefix=folder.rstrip("/") + "/" if folder.strip("/") else None)
            found += page["documents"]
            after = page.get("next_after_path")
            if not after:
                return found


class _Files:
    def __init__(self, tools, workspace):
        self._tools = tools
        self._workspace = workspace

    def _call(self, tool, **arguments):
        if not self._workspace:
            raise PrimerError("no-workspace", "this tool was not called from a workspace, so it has no files")
        return self._tools.call(tool, workspace_id=self._workspace, **arguments)

    def read(self, path):
        return self._call("workspaces__read_workspace_file", path=path)["content"]

    def write(self, path, text):
        self._call("workspaces__write_workspace_file", path=path, content=text)

    def list(self, path="."):
        found = []
        while True:
            page = self._call("workspaces__list_workspace_files", path=path, limit=2000, offset=len(found))
            found += page["items"]
            if not page["items"] or len(found) >= page["total"]:
                return found


class _Ctx(dict):
    """The call's ids, as a dictionary, and what the code can do with primer. What a call takes is decided by the tool
    behind it, in primer."""

    def __init__(self, data, primer):
        super().__init__(data)
        self.tools = _Tools(primer)
        self.agents = _Agents(self.tools)
        self.collections = _Collections(self.tools)
        self.files = _Files(self.tools, data.get("workspace_id"))


def _build_namespace():
    def ask_user(question, meta=None):
        raise _Yield("ask_user", {"question": question}, meta or {})

    def sleep_for(seconds, meta=None):
        raise _Yield("timer", {"seconds": seconds}, meta or {})

    def watch_files(paths, meta=None):
        raise _Yield("watch", {"paths": list(paths)}, meta or {})

    def primer_tool(*a, **k):
        if len(a) == 1 and not k and callable(a[0]):
            return a[0]

        def deco(fn):
            return fn

        return deco

    def resumes(_target):
        def deco(fn):
            return fn

        return deco

    return {
        "__name__": "primer_python_tool",
        "ask_user": ask_user,
        "sleep_for": sleep_for,
        "watch_files": watch_files,
        "primer_tool": primer_tool,
        "resumes": resumes,
        "PrimerError": PrimerError,
    }


def _err(kind, message, tb=""):
    return {"ok": False, "error": {"type": kind, "message": message,
                                   "traceback": tb}}


def _main(primer):
    req = primer.request()
    primer.refusal = req.get("no_calls")
    _apply_limits(req.get("limits") or {})
    filtered = _apply_seccomp()
    if filtered == "failed" or (req.get("filter") and filtered != "loaded"):
        # Running unconfined under a claim of confinement is exactly the hole the filter exists to close. "filter" is
        # that claim: the runner found libseccomp on this host.
        return _err("RunnerError",
                    "the seccomp filter could not be applied, so the tool "
                    "was refused rather than run unconfined")
    if req.get("landlock") is not None and not _apply_landlock(req["landlock"]):
        # The runner reported Landlock for this host: running unconfined under that claim would be a lie.
        return _err("RunnerError", "the Landlock confinement could not be applied")
    if sys.platform == "linux" and not _drop_capabilities():
        return _err("RunnerError", "the rights of root could not be given up")
    # Only now: a name in it (the loader's, PATH) must not steer the process before it is confined.
    os.environ.update(req.get("env") or {})
    time.tzset()
    _connect_through(primer)

    ns = _build_namespace()
    try:
        exec(compile(req["module"], "<tool>", "exec"), ns)
    except _Yield:
        return _err("RuntimeError",
                    "a yield helper was called at module scope")
    except Exception as exc:
        return _err(type(exc).__name__,
                    "the toolset module failed to load: %s" % exc,
                    traceback.format_exc()[-4000:])

    fn = ns.get(req["fn"])
    if fn is None:
        return _err("NameError",
                    "no function named %r in this toolset" % req["fn"])

    if req.get("phase") == "resume":
        kwargs = {"payload": req.get("payload"), "meta": req.get("meta")}
    else:
        kwargs = dict(req.get("args") or {})
    try:
        import inspect
        if "ctx" in inspect.signature(fn).parameters:
            kwargs["ctx"] = _Ctx(req.get("ctx") or {}, primer)
    except (TypeError, ValueError):
        pass

    try:
        result = fn(**kwargs)
        if hasattr(result, "__await__"):
            import asyncio
            loop = asyncio.new_event_loop()
            try:
                result = loop.run_until_complete(result)
            finally:
                loop.close()
    except _Yield as y:
        return {"ok": True, "yield": {"kind": y.kind, "params": y.params,
                                      "meta": y.meta}}
    except Exception as exc:
        return _err(type(exc).__name__, str(exc),
                    traceback.format_exc()[-4000:])

    try:
        json.dumps(result)
    except (TypeError, ValueError):
        return _err("TypeError",
                    "the tool returned a value that is not JSON "
                    "serialisable: %s" % type(result).__name__)
    return {"ok": True, "value": result}


_primer = _Primer()
try:
    _out = _main(_primer)
except Exception as _exc:
    _out = {"ok": False, "error": {"type": type(_exc).__name__,
                                   "message": str(_exc),
                                   "traceback": traceback.format_exc()[-4000:]}}
_primer.finish(_out)
'''
