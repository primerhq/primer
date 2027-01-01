# Python tool isolation

## 1. Purpose

A python tool runs code an operator, or an agent, supplied. This page states
what each deployment actually enforces, and what it does not.

The honesty is the point. Every level below is a real, different guarantee,
and the weakest of them is one most deployments will land on. A single
"sandboxed" badge over all five would be a lie in most of them.

## 2. Visual overview

The level is computed at startup, reported on
`GET /v1/toolsets/{id}/runtime`, and shown in the console.

| Level | Enforced by | Where |
| --- | --- | --- |
| `container` | namespaces and cgroups, via the workspace `Sandbox` | container / k8s backends |
| `landlock` | Landlock file confinement (read-only on the interpreter, TLS and DNS files; read-write on the call's scratch dir; nothing else), plus the seccomp filter and rlimits where libseccomp exists | Linux 5.13+ with Landlock enabled |
| `seccomp` | syscall filter via libseccomp, plus rlimits | Linux with libseccomp, no Landlock |
| `sandbox-exec` | macOS sandbox profile, plus rlimits | macOS with sandbox-exec |
| `rlimit-only` | resource limits only | anywhere else |

```mermaid
graph TD
    Start["tool invocation"] --> Detect{"isolation available?"}
    Detect -->|"workspace sandbox"| Container["container: namespaces + cgroups"]
    Detect -->|"linux + landlock"| Landlock["landlock: file confinement + seccomp + rlimits"]
    Detect -->|"linux + libseccomp"| Seccomp["seccomp: syscall filter + rlimits"]
    Detect -->|"macos + sandbox-exec"| MacOS["sandbox-exec: profile + rlimits"]
    Detect -->|"none of the above"| Rlimit["rlimit-only: resource limits"]
    Container --> Shim["python -I -S shim"]
    Landlock --> Shim
    Seccomp --> Shim
    MacOS --> Shim
    Rlimit --> Shim
    Shim --> Run["compile + run the user module"]
```

## 3. Public surface

`GET /v1/toolsets/{id}/runtime` reports the level this deployment resolved,
and the console renders it by name. A caller deciding whether to trust a
python toolset reads that field; there is no other supported way to ask.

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

The console labels this level explicitly rather than showing a generic
"sandboxed" badge, because that badge would be untrue here.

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

A tool can read what the server's user can read: the profile limits writes and
the network, not reads. Linux with Landlock is stricter.

### What holds at every level

Primer's own packages are never importable from a tool. The local runner
executes `python -I -S` with no `PYTHONPATH`, so `sys.path` carries the
standard library and nothing else. This matters more than the resource limits:
a tool that could `import primer.storage` would reach the database with
ambient credentials, and no rlimit or syscall filter touches that.

Resource limits are set by the shim itself, before it compiles the user
module, with soft equal to hard. A soft-only limit is decorative, because the
tool could raise it straight back to the hard value.

A tool can ask primer over its own stdin and stdout, and this needs no
network, no address and no password. It can do no more than the person the
tool runs for.

## 6. Wiring

### Notes on the syscall filter

It is driven through `ctypes` against the system libseccomp rather than a
Python seccomp package. It has to be: the shim runs under `-I -S`, so no
site-package is importable there, and a pip dependency would never load.

The filter is default-allow with a deny list. A default-deny filter would have
to enumerate everything CPython touches to start, and one omission is a crash
rather than a contained tool.

`socket()` with every address family other than AF_UNIX is denied at creation
when network is denied (round 1 of 2026-11-23 replaced the first version's
allow-list of AF_INET/AF_INET6, which left AF_NETLINK, AF_PACKET and AF_VSOCK
creatable): `read()`/`write()` on an existing fd cannot be judged
by family, so the network fd is closed at the door instead, which also covers
TCP fast open through `sendmmsg`. `socketpair()` and `socket(AF_UNIX)` stay
allowed: asyncio builds its event-loop self-pipe from an AF_UNIX pair, and a
local pair carries no network bytes. `connect`, `bind`, `listen`, `accept`,
the send/recv family, `sendmmsg` and `recvmmsg` are denied as well (the review
2026-11-23 named bypasses, 5.10). The `io_uring_*` calls are denied in every
case.

`allow_network` allows the network, not the host's local services. With it on,
`socket(AF_UNIX)` is refused, and `socketpair()` gives stream and seqpacket
pairs only. On macOS the seatbelt profile denies all network access, local
sockets included, whatever `allow_network` says.

Under the macOS profile and under Landlock a tool also keeps to its own
terminal: no other terminal or serial device is read.

Setup failures fail closed. A host without libseccomp runs best effort (the
tool runs, the local runner logs once that the network deny is best effort
there), but on a host that HAS libseccomp a filter that cannot be built or
loaded refuses the call with `RunnerError` instead of running unconfined
under a claim of confinement - the same rule as Landlock.

## 7. Testing patterns

The level-detection logic is unit-tested per platform branch; the enforcement
itself is not, because asserting that a syscall is blocked requires the
platform that blocks it. What CI can assert, and does, is the invariant that
holds everywhere: a tool cannot import primer's own packages.

## 8. Historical decisions

- **`RLIMIT_NPROC` is not used.** Why: it caps processes per real UID rather
  than per process tree, so a value low enough to stop forking would be
  tripped by unrelated primer processes under the same UID. Forking is denied
  by the syscall filter and by container process limits instead.
- **The syscall filter is default-allow, not default-deny.** Why: a
  default-deny filter must enumerate everything CPython touches to start, and
  a single omission is a crash rather than a contained tool.
- **The level is reported rather than assumed.** Why: most of the five levels
  enforce materially less than "sandboxed" implies, and an operator choosing
  to run agent-supplied code deserves to know which one they have.

### Landlock and the API process (GS-2, ruling D17)

The shim applies a Landlock ruleset after the rlimits and the seccomp filter, before the tool loads (`_apply_landlock`; seccomp goes first because
loading libseccomp starts `ldconfig`, which the ruleset would refuse). Read-only: the interpreter's prefixes, system library directories, name
resolution and TLS trust files, zone data and `/dev/urandom`; read and write: `/dev/null` and a fresh scratch directory per call (the tool's cwd
and `TMPDIR`, removed after the call); nothing else, and no `execute` anywhere. The API process also marks itself non-dumpable at start
(`primer.common.hardening.make_non_dumpable`), so a same-user child cannot read `/proc/<ppid>/environ`; a side effect is that a same-user debugger
cannot attach to it. Where Landlock is missing the tool still runs, the badge says what the host really has, and startup logs a WARNING. If the
kernel reported Landlock but the shim cannot apply it, the call fails with `RunnerError` instead of running unconfined under a false claim.
`os.access(path, W_OK)` is not mediated by Landlock, so a tool sees `True` for a path it still cannot write; the write itself is refused.

### The macOS equivalent

`make_non_dumpable` is Linux-only; on macOS the sandbox profile closes the
matching read path instead, with the same shared constant the workspace
sandbox uses: `MACOS_PROCESS_INFO_RULES` in `primer/common/hardening.py`,
spliced into `_macos_sandbox_profile` right after its own `sysctl-read`
rule. Without it a tool at this level could read any other program's
environment and arguments on the Mac, primer's own included, through
`KERN_PROCARGS2`/`KERN_PROCARGS` and process-info-pidinfo; the same-sandbox
allow in that constant keeps process introspection working for the tool's
own children.
