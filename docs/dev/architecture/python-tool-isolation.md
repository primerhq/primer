# Python tool isolation

## 1. Purpose

A python tool runs code that any user, or an agent, supplied. This page states
what each deployment actually enforces, and what it does not.

The honesty is the point. Every level below is a real, different guarantee,
and the weakest of them is one most deployments will land on. A single
"sandboxed" badge over all four would be a lie in most of them.

## 2. Visual overview

A tool runs in its own process on the host of primer, whatever workspace it is
called from. `GET /v1/toolsets/{id}/runtime` reports the level of the host that
answers, which is the API's. A worker on another host may have another level.

| Level | Enforced by | Where |
| --- | --- | --- |
| `landlock` | Landlock file confinement (read-only on the interpreter, TLS and DNS files; read-write on the call's scratch dir; nothing else), plus the seccomp filter and rlimits where libseccomp exists | Linux 5.13+ with Landlock enabled |
| `seccomp` | syscall filter via libseccomp, plus rlimits | Linux with libseccomp, no Landlock |
| `sandbox-exec` | macOS sandbox profile, plus rlimits | macOS with sandbox-exec |
| `rlimit-only` | resource limits only | anywhere else |

```mermaid
graph TD
    Start["tool invocation"] --> Detect{"isolation available?"}
    Detect -->|"linux + landlock"| Landlock["landlock: file confinement + seccomp + rlimits"]
    Detect -->|"linux + libseccomp"| Seccomp["seccomp: syscall filter + rlimits"]
    Detect -->|"macos + sandbox-exec"| MacOS["sandbox-exec: profile + rlimits"]
    Detect -->|"none of the above"| Rlimit["rlimit-only: resource limits"]
    Landlock --> Shim["python -I -S shim"]
    Seccomp --> Shim
    MacOS --> Shim
    Rlimit --> Shim
    Shim --> Run["compile + run the user module"]
```

## 3. Public surface

`GET /v1/toolsets/{id}/runtime` reports the level this deployment resolved,
by name. A caller deciding whether to trust a
python toolset reads that field; there is no other supported way to ask.

A user who is not an admin writes a python toolset only where `confines_tools` (`runners.py`) says yes: at
`sandbox-exec`, and at `landlock` with libseccomp. On every other host the code could reach primer's own files, network
or process, so an admin writes it. The image ships `libseccomp2` for this.

The server that runs a tool may be another one than the server that took its source. The toolset therefore keeps
`needs_confinement`, which the server sets when somebody who is not an admin changes the source, and
`PythonToolsetProvider` asks `confines_tools` again before each run of such code.

## 4. How to add a new implementation

A new level is a new enforcement mechanism plus its detection. Detect it at
startup, name it in the table above, and report the name through the runtime
endpoint. Two rules bind any new level: it must sit ABOVE `rlimit-only` in
what it actually enforces (otherwise it is `rlimit-only` under another name),
and it must keep every guarantee in "What holds at every level" below, since
those are what the weakest level already promises.

## 5. Existing implementations

### What `rlimit-only` does NOT cover

It bounds CPU, memory, file size, descriptors and core dumps. It does **not**
stop a tool reading the filesystem, and it does **not** stop outbound network.
Treat a `rlimit-only` deployment as running the tool with the same filesystem
and network reach as the primer process itself.

The route names this level instead of saying "sandboxed", because that would be
untrue here.

### What `sandbox-exec` does not cover

The memory rlimit is not enforced on macOS. The shim's `_apply_limits` calls
`resource.setrlimit(RLIMIT_AS, ...)` the same way on every platform, but on
macOS that call itself raises `ValueError` (the current limit cannot be
lowered to any finite value there), and the shim swallows that error the same
way it swallows any other rlimit it cannot set. A tool that allocates past
the configured `address_space_bytes` is not stopped by this mechanism on a
Mac; it is stopped only where the timeout or the caller's own judgment ends
the call. CPU, file size, descriptor and core-dump limits are unaffected and
still apply.

### What holds at every level

Primer's own packages are never importable from a tool. The runner
executes `python -I -S` with no `PYTHONPATH`, so `sys.path` carries the
standard library and nothing else. This matters more than the resource limits:
a tool that could `import primer.storage` would reach the database with
ambient credentials, and no rlimit or syscall filter touches that.

Resource limits are set by the shim itself, before it compiles the user
module, with soft equal to hard. A soft-only limit is decorative, because the
tool could raise it straight back to the hard value.

A tool asks primer over its own stdin and stdout, without an address and without
a password. It can do no more than the person the tool runs for.

## 6. Wiring

### What a tool reads

`_readable_paths` in `runners.py` is the list for both systems: the interpreter and its library, the system's
libraries, name resolution and TLS files, zone data and `/dev/urandom`. macOS adds what a program needs to start and
the folders of Homebrew's libraries (`_MACOS_READ`). Everything else is closed, primer's home and the home of the
server's user included: a folder that holds that home is left out of the list, wherever the interpreter was installed.
The name of a file and other facts about it (size, times, owner, mode) stay visible on both systems.

### Notes on the syscall filter

It is driven through `ctypes` against the system libseccomp rather than a
Python seccomp package. It has to be: the shim runs under `-I -S`, so no
site-package is importable there, and a pip dependency would never load.

The filter is default-allow with a deny list. A default-deny filter would have
to enumerate everything CPython touches to start, and one omission is a crash
rather than a contained tool.

`socket()` with every address family other than AF_UNIX is denied at creation,
and so are connecting, listening and a message to an address. `socketpair()` and
`socket(AF_UNIX)` stay allowed: asyncio builds its event-loop self-pipe from an
AF_UNIX pair, and a local pair carries no network bytes. `send()` and `recv()`
stay allowed too. The `io_uring_*` calls are denied. On macOS the seatbelt
profile denies every connection of the process itself, local sockets included.

### Connections

The process opens no connection itself. It asks primer for one over its stdin
and stdout, and primer (`network.py`) judges the address with `vet_host`, the
rule for every address that primer's tools go to: public ones, and the internal
ones that an admin allowed. It then hands the open socket over. Local sockets
are out of reach, and so is a loopback or private address that no admin allowed.

The shim puts its own function in place of `socket.create_connection`, which
`urllib`, `http.client` and the other clients of the standard library use. Code
that opens a socket in another way, `asyncio.open_connection` among them, is
refused, and so is a name lookup of its own. A refusal is an `OSError`, for an
address that is not allowed a `PermissionError` that names the setting.

On a host with neither the sandbox profile nor the syscall filter this is a
convention and no barrier: the code can open a socket itself there.

Under the macOS profile and under Landlock no terminal or serial device is
read.

A tool keeps to its own process on both systems. It starts no other process, and
a signal to another process is refused. On Linux so are a priority or a limit of
another process, shared memory, semaphores, message queues and the kernel's keys. From
Landlock ABI 6 on the ruleset is a second barrier for signals. The shim also
gives up root's capabilities, for a server that runs as root.

The filter leaves a file that the tool may only read as it is, because Landlock
judges neither its owner nor its mode and attributes, and a kernel before 6.2
does not judge truncation. A change of mode and a time that is given are
answered as done and have no effect, because `shutil.copy2` and the archive
modules make them. Setting a time to "now" is refused, because `Path.touch`
creates a file only then. An `ioctl` whose number says that it carries data is
answered as not supported, and a tool cannot watch files or folders.

An older libseccomp has no name for the newest calls. The shim then uses the
kernel's number, which is the same on every architecture for these calls.

The values of the toolset's `env` are set after the filter and Landlock are in
force. They come with the request and are never in the environment the process
starts with.

Setup failures fail closed. A host without libseccomp runs best effort (the
tool runs, the runner logs once that the network rule is best effort
there), but on a host that HAS libseccomp a filter that cannot be built or
loaded refuses the call with `RunnerError` instead of running unconfined
under a claim of confinement - the same rule as Landlock. The runner says in the
request (`filter`) that it found the library, so a shim that does not find it
refuses too.

## 7. Testing patterns

The level-detection logic is unit-tested per platform branch. The rules are
tested against a fake libseccomp and a fake C library
(`test_shim_seccomp_rules.py`), one table for every call the filter judges. The
enforcement is tested against the real thing where the host has it
(`test_shim.py`, `test_runner_confinement.py`). CI runs them on Linux and on
macOS.

## 8. Historical decisions

- **`RLIMIT_NPROC` is not used.** Why: it caps processes per real UID rather
  than per process tree, so a value low enough to stop forking would be
  tripped by unrelated primer processes under the same UID. Forking is denied
  by the syscall filter instead, where there is one.
- **The syscall filter is default-allow, not default-deny.** Why: a
  default-deny filter must enumerate everything CPython touches to start, and
  a single omission is a crash rather than a contained tool.
- **The level is reported rather than assumed.** Why: most of the four levels
  enforce materially less than "sandboxed" implies, and an operator choosing
  to run agent-supplied code deserves to know which one they have.

### Landlock and the API process

The shim applies a Landlock ruleset after the rlimits and the seccomp filter, before the tool loads (`_apply_landlock`; seccomp goes first because
loading libseccomp starts `ldconfig`, which the ruleset would refuse). Read-only: the interpreter's prefixes, system library directories, name
resolution and TLS trust files, zone data and `/dev/urandom`; read and write: `/dev/null` and a fresh scratch directory per call (the tool's cwd
and `TMPDIR`, removed after the call); nothing else, no `execute` anywhere and no device files. The API process also marks itself non-dumpable at start
(`primer.common.hardening.make_non_dumpable`), so a same-user child cannot read `/proc/<ppid>/environ`; a side effect is that a same-user debugger
cannot attach to it. Where Landlock is missing the tool still runs, the route says what the host really has, and startup logs a WARNING. If the
kernel reported Landlock but the shim cannot apply it, the call fails with `RunnerError` instead of running unconfined under a false claim.
`os.access(path, W_OK)` is not mediated by Landlock, so a tool sees `True` for a path it still cannot write; the write itself is refused.

### The macOS equivalent

`make_non_dumpable` is Linux-only; on macOS the sandbox profile closes the
matching read path instead, with the same shared constant the workspace
sandbox uses: `MACOS_PROCESS_INFO_RULES` in `primer/common/hardening.py`,
spliced into `_macos_sandbox_profile` right after its own `sysctl-read`
rule. Without it a tool at this level could read any other program's
environment and arguments on the Mac, primer's own included, through
`KERN_PROCARGS2`/`KERN_PROCARGS` and process-info-pidinfo.
