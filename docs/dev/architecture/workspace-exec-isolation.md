# Workspace exec isolation

## 1. Purpose

A local workspace's commands run on the server's host. This page states what
confines them, what the confinement is, and what it is not. Container and
Kubernetes workspaces already run their commands inside their own sandbox
(the container is the boundary); this is the boundary the local backend did
not have until the sandboxed-workspace-exec work of 2026-12-09.

The honesty is the point. A local workspace's command either runs unwrapped
with the host's full access (its template is `privileged`), runs wrapped in
the platform sandbox (`sandbox-exec` on macOS, `bwrap` on Linux), or does not
run at all because the host cannot sandbox and the platform refuses to run
it unconfined. There is no fourth case.

## 2. Visual overview

The level is detected at boot, the policy is computed once at boot and
installed process-wide, and the achieved level is reported on the workspace
detail as `exec_isolation` (`GET /v1/workspaces/{id}`).

| Level | Enforced by | Where |
| --- | --- | --- |
| `privileged` | nothing; the template's commands run unwrapped | a local template an admin marked `privileged` |
| `sandbox-exec` | a per-workspace macOS seatbelt profile | macOS with `sandbox-exec` |
| `bwrap` | a per-workspace `bwrap` command line | Linux with `bwrap` and working user namespaces |
| `unavailable` | nothing; the commands are refused with the named fix | a host that cannot sandbox |

`_detect_level` (`primer/workspace/local/confine.py`) reports what the host
achieves rather than assuming it: `sandbox-exec` present on macOS, a `bwrap`
binary plus a canary probe that unshares user and pid namespaces and runs
`true` on Linux, otherwise `unavailable`.

```mermaid
graph TD
    Spawn["a local command spawns (exec tool, init command, terminal)"] --> Stored{"stored template, read at spawn time"}
    Stored -->|"privileged (admin flag)"| Unwrapped["runs unwrapped, host access"]
    Stored -->|"not privileged"| Level{"boot-time policy level"}
    Level -->|"sandbox-exec"| MAC["sandbox-exec + seatbelt profile + per-workspace HOME"]
    Level -->|"bwrap"| Linux["bwrap + per-workspace HOME"]
    Level -->|"unavailable"| Refuse["refused with the named fix, nothing runs"]
```

## 3. Public surface

All of the public surface lives in `primer/workspace/local/confine.py`:

| Name | What it is |
| --- | --- |
| `ExecIsolation` | The `StrEnum` of achieved levels: `privileged`, `sandbox-exec`, `bwrap`, `unavailable`. |
| `ConfinePolicy` | A frozen dataclass of what a non-privileged command may not touch (section 6). |
| `build_policy(config)` | Computes the policy from `AppConfig` at boot. |
| `configure_confine_policy(policy)` | Installs it process-wide (called once from the API lifespan). |
| `current_policy()` | The installed policy; the spawn points confine against this. |
| `confinement_applies(template)` | True when this stored template's commands must run confined. |
| `confine(...)` | The one builder: wraps a command argv for a workspace root under the policy (section 6). |
| `confined_env(env, workspace_root=...)` | The env rewrite that moves `HOME` and `TMPDIR` to the workspace's own folders. |
| `prepare_workspace(root, policy)` | Makes those folders before a command starts. |
| `discard_workspace_temp(root)` | Removes what was made for them outside the root, with the workspace. |
| `ExecUnavailable` | The refusal: the host cannot sandbox and the template is not privileged. |
| `EXEC_UNAVAILABLE_FIX` | The fix text every refusal carries (section 7). |

The workspace detail row exposes the achieved level as `exec_isolation`
(`ExecIsolation | None`; `None` where the platform sandbox does not apply: a
container or Kubernetes workspace, a legacy row with no template snapshot, or
a process with no policy installed). The console shows the level and, when it
is `unavailable`, the fix text a refused command carries.

## 4. How to add a new implementation

- **A new platform wrapper.** Add its profile or argv builder next to
  `_macos_profile` / `_bwrap_argv`, extend `_detect_level` with the
  capability probe (`shutil.which` plus a canary that proves the mechanism
  works on this host, not just that the binary exists), and add a level to
  `ExecIsolation`. The builder takes the workspace root and the policy and
  returns the wrapped command; `confine` dispatches on the level.
- **A new spawn point.** Wrap the spawn in `confine(command, workspace_root=...,
  policy=current_policy(), ...)`, call `prepare_workspace`, and apply
  `confined_env` to the command env AFTER any template env merge, so a template env cannot bring the real
  `HOME` back. Read the flag from the stored template at spawn time (the
  workspace row's `template_snapshot`), never from a caller. Map
  `ExecUnavailable` to the user-visible refusal with `EXEC_UNAVAILABLE_FIX`
  in the same words as the other spawn points.
- **A new denied path or port.** Put it on `ConfinePolicy` (computed in
  `build_policy`) and on both wrappers. Order matters on macOS: the profile
  is last-match-wins, so literal denies ride last (section 5).

## 5. Existing implementations

Both wrappers move `HOME` to the per-workspace directory `<root>/.tmp/home`
and `TMPDIR` to a temp folder of the workspace's own, and let the spawn point
make both before the command runs (`prepare_workspace`).

### macOS: the seatbelt profile (`_macos_profile`)

The profile is ordered for seatbelt's last-match-wins semantics (probed on
this platform 2026-12-09): an earlier allow would leave a workspace root
under the denied home unreadable.

- deny default; allow process-exec/fork, signals to processes of the same
  sandbox (a command stops what it started, nothing else) and sysctl-read; a broad
  `file-read*` (without it the dynamic loader cannot read its own libraries);
  write to `/dev/null` (a shell redirect otherwise dies with EPERM);
  `network-outbound`.
- a command keeps to its own terminal: no other terminal or serial device is
  read (`MACOS_OWN_TERMINAL_RULE`, `primer/common/hardening.py`, shared with
  the python tool profile).
- a per-port `deny network-outbound` for each loopback port (the localhost
  host form, the only per-port deny seatbelt accepts).
- deny outbound connections to Unix sockets, then allow them for the workspace
  root and for the system's name lookup (`/private/var/run/mDNSResponder`)
  only, and allow binding one under the workspace root. A command reaches the
  sockets it and its own programs make, not the services of the host.
- allow read and write of the system temp dir, before the home rules: a
  closed home that lies inside that folder stays closed. A temp dir that lies
  inside a closed home is closed with it (a command has its own `TMPDIR`).
- deny read and write of each closed home (section 6).
- re-allow read-only (read and process-exec) of the `toolchain_roots` over
  the deny: the home-installed toolchains a command resolves at runtime,
  past their executable's PATH dir - uv-managed pythons (every primer venv
  symlinks into one; its sibling `lib/` carries libpython and the
  `lib-dynload` modules the interpreter loads at startup), pyenv builds,
  rustup toolchains (the `~/.cargo/bin` shims exec into them), and what a
  `~/.local/bin` symlink into a closed home names (section 6 says how much).
  Nothing is writable there; `~/.cargo` (which can carry credentials),
  `~/.ssh`, a closed home and the server's own files are never roots.
- only then allow read and write of the workspace root and its per-workspace
  home, and read of the toolchain dirs.
- each folder above the workspace, above a toolchain dir and above a toolchain
  root, where it lies in a closed home, can be looked up (`file-read-metadata`
  on that folder alone), so that `cd` and `git init` work there and a framework
  build of Python (python.org's, Homebrew's) starts: it looks up the folder it
  is run from. Such a folder can be seen, not listed.
- the workspace folder and the state folder are not renamed or removed, and
  the state repo's `.git` is not changed (see the state repo below).
- what other programs keep in that temp dir stays there: a command may not
  rename, move or remove a socket, a folder or a link in it, whatever its name. A
  command's own temporary files go to its `TMPDIR`; `mktemp` does too, since
  the system's temp folder lookup is refused inside the sandbox.
- deny read and write of each of the server's own files by name (section 6),
  riding last so nothing re-allows them (a file outside the closed homes would
  otherwise be readable under the broad read).

### Linux: the bwrap command line (`_bwrap_argv`)

bwrap cannot deny; it can only choose what to mount (allow-by-mount).

- `--unshare-user` (unprivileged hosts need it for the rest) and
  `--unshare-pid` with `--die-with-parent` (`ps` sees only the command's own
  tree, and the exec timeout's group kill takes the whole tree down with the
  parent).
- `--ro-bind / /` with a fresh `--proc /proc` and a minimal `--dev /dev`
  (the ro-bind alone carries the host's submounts, and `--dev` gives the
  command terminals of its own: one made outside is not there); a tmpfs over
  `/run`, where the host's services keep their sockets (the resolver's file is
  bound back read-only when `/etc/resolv.conf` points into it); the workspace's
  own temp folder as `/tmp`, in place of the shared one; a tmpfs over each
  closed home that exists; read-only binds of the toolchains and of the home-installed
  toolchain roots (the same runtime-resolved trees the macOS profile
  re-allows); and a read-write bind of the workspace root.
- the state folder, and each folder between it and the root, bound onto
  itself, so that it cannot be renamed or removed, and the state repo's `.git`
  bound read-only.
- `/dev/null` mounted over each of the server's own files that is outside the
  closed homes, `/tmp` and `/run`, or in a place mounted again inside one or
  inside those folders.

The temp folder is `<root>/.tmp/tmp` on macOS. Programs such as Python's
`multiprocessing` put a socket below `TMPDIR`, and a socket path holds 103
bytes, so where `<root>/.tmp/tmp` is too long `TMPDIR` is a short link to it in
`/private/tmp/primer-<uid>/`, which commands cannot change. On Linux `TMPDIR`
is `/tmp`, and the folder behind it lives outside the workspace root (a private
`primer-<uid>/` folder in the server's temp dir). Both are removed with the workspace.

### A machine that runs workspaces for others

Two policy options, both off by default, and one argument of `confine`. With
none of them set the profile and the command line are what they are without
them (`tests/workspace/local/test_confine_unchanged.py`).

- `hidden_dirs`: folders neither read nor written, wherever they are. A
  workspace inside one keeps its own folder.
- `private_tmp`: the shared temp folders are closed too; a command has its own.
- `ServiceAccess(port, read_roots)`, for the program that serves a workspace:
  one loopback port (macOS; Linux shares the network), terminals of its own,
  and read access to its interpreter and packages (`own_python_roots()`). A
  read root that holds the user's home or a closed folder is refused; one
  inside a hidden folder opens that part of the folder again, and nothing
  around it (the folders above it are seen, not listed). On macOS the port is
  allowed on every local address, so the program binds loopback itself. It may
  signal the processes of its own sandbox, so it stops the commands it started,
  and no others.

### What the server starts

- The sandbox program is named by its full path, never looked up along the
  command's `PATH`.
- Settings in the command's env that the loader or the C library read as a
  program starts (`LD_*` and the like) are kept off the sandbox program; on
  Linux the command gets them inside the sandbox.
- A diagnostic command of a non-privileged workspace runs in the same sandbox
  as its commands.

### The state repo and the workspace folder

The server runs git in the workspace's state repo (`.state/.git`) after each
turn, outside any sandbox, so what that repo says is the server's alone.

- A confined command reads it and may not change it, nor rename or remove the
  state folder or the workspace folder. The rest of the state folder stays
  writable.
- The repo is made before the template's init commands run.
- The server's git uses that repo and no other, takes no settings from the
  server user's own git config, and gives a repo it finds on disk settings of
  its own when it opens it (`_reset_repo`): links and the files that bring in
  settings are removed and the config is written afresh. A state folder or a
  `.git` that is not a real folder is refused.
- The file API and the file tools refuse the reserved trees by any name that
  reaches them on disk, not only by the configured spelling.
- A workspace folder that is a link (an operator may move a large workspace to
  another disk and leave one) is followed once, when the workspace is opened;
  commands are confined to the folder it led to then. A folder that holds a
  closed home or primer's own folder runs no confined command.

### Stated limits

- Linux: loopback (the server's port included) stays reachable, and a remote
  database's port does; with the database file, the config and the process
  list unreadable, a command has no credential to use them.
- Linux: a server file is covered only if it exists when the command starts.
- A system folder given as a home is left open (section 6).
- Linux: sockets in `/run`, `/tmp` and the closed homes are out of reach; one
  elsewhere in the file system is not, because bubblewrap can hide folders but
  cannot refuse a connection. Sockets that live in the network namespace rather
  than the file system (abstract names) are not covered either, since the
  sandbox shares the host's network. A program on `PATH` that lives under
  `/run` is not visible.
- Both platforms: a command can still read ordinary files outside the closed
  homes that the server's user may read (shared folders, other volumes,
  on macOS the user's cache folder beside the temp folder).
- macOS: the server's temp folder stays readable and writable for ordinary
  files. A command that names that folder itself cannot remove or rename a
  folder, a socket or a link in it, its own included.
- macOS: the per-port deny covers loopback ports. `ps` itself cannot exec at
  all inside the sandbox (unrelated to the rules below; it fails the same
  way today). The two rules in `MACOS_PROCESS_INFO_RULES`
  (`primer/common/hardening.py`) block the read paths that would otherwise
  hand a confined command another program's environment variables and
  arguments (`KERN_PROCARGS2`/`KERN_PROCARGS` and process-info-pidinfo),
  including primer's own secrets and any other program on the Mac, such as
  Node or a plain Python process; the same-sandbox allow keeps that lookup
  working for a command's own children, which `lsof` needs. A command can
  still learn that another program is running, by its name, just not read
  its data.
- Outbound network in general is NOT denied on either platform (decision 4
  of the design spec): the sandbox is a file and host boundary, not a
  network policy. An egress policy is a different mechanism. Local services
  reached over Unix sockets are part of the host boundary, as above.
- A workspace on a joined machine: as its runtime stops (the workspace is
  destroyed, or the runner stops or dies) it ends the process groups of its
  commands and terminals, with what a finished command left running. A program
  that left its group (`setsid`, a daemon, a job an interactive shell put in a
  group of its own and was gone before the stop) is not reached, nor is
  anything when the runtime itself is killed outright; on macOS such a program
  keeps running. A sandboxed one keeps
  that workspace's sandbox: it writes only in the workspace folder and its temp
  folder, and can make that folder again after a destroy. One of a privileged
  template keeps everything the runner's user can do. On Linux a sandboxed
  runtime's process namespace ends with it, so nothing sandboxed survives there.

## 6. Wiring

### The policy, once at boot

`build_policy(config)` runs once at boot (the API lifespan
`primer/api/_app_lifespan.py` calls it and installs the result with
`configure_confine_policy`). It holds what a non-privileged command may not
touch:

- `user_home` - the server process's `HOME` (`Path.home()`).
- `primer_home` - the configured primer home (`AppConfig.home_dir`).
- `other_homes` - the home the password database gives the server's user (it
  differs when an instance has a `HOME` of its own) and the resolved
  `primer_home`.
- The closed homes are `user_home` and `other_homes`, treated alike: each is
  denied (macOS) or covered by an empty tmpfs (Linux), and the toolchains and
  the workspace are opened again after it. A home that is, or holds, a folder
  programs run from (`/`, `/usr/bin`, `/var/empty` and the like, as some
  service accounts have) is left open. A home that does not exist is no
  refusal, and a user id with no account entry has only the other two. A
  `HOME` that is a link loop stops the server at start.
- Whether a folder is a closed home, lies in one or holds one is asked of the
  disk too, not only of the spelling: a file system may take a name in any
  letter case.
- `config_path` - `~/.primer/config.yaml` when that file exists (the CLI
  auto-loads it whatever the home dir is).
- `config_files` - the file named with `--config` (or the default one) and the
  one `PRIMER_CONFIG_PATH` names, as resolved when the config was loaded.
- `db_file` - the database file: the configured path when the storage is
  SQLite, the default `<home>/db/data.sqlite` otherwise; `None` when the
  storage is Postgres (a loopback database's port joins `loopback_ports`;
  a remote one's port is not a loopback deny). The journals SQLite keeps
  beside it are treated like it.
- `loopback_ports` - the server port when it binds loopback or wildcard,
  plus the loopback database port when present.
- `toolchain_dirs` - the resolved `PATH` directories (toolchains under a
  home included; they are re-allowed over the home deny). One that is a closed
  home, or holds one, is left out.
- `toolchain_roots` - the read-only roots under a home whose trees are
  resolved at runtime, past their executable's PATH dir: the existing ones
  of `~/.local/share/uv`, `~/.pyenv/versions` and `~/.rustup` in `HOME` and in
  the account's home, the running interpreter's `sys.base_prefix`, and what
  the `~/.local/bin` symlinks there into a closed home name (below). Without
  them the command dies past its executable (EPERM on exec, SIGABRT in the
  loader). Never writable; never `~/.cargo` (which can carry credentials),
  `~/.ssh`, a closed home or the server's own files.
- What a `~/.local/bin` symlink opens: for pipx, the tool's venv under
  `~/.local/pipx/venvs/<name>`, never all of pipx (uv tools lie under
  `~/.local/share/uv`, already a root). Anything else must be a program, a
  file the server's user may execute. Its folder is opened where folders hold
  programs, which may start the files beside them: a folder named `bin`, or a
  tool's own folder below `~/.local`, such as `~/.local/share/<tool>`, that
  holds no closed home. Anywhere else the program is opened alone.
- A venv below a closed home with only its `bin` on `PATH` runs its
  interpreter, without the venv's packages.
- `level` - the detected isolation level.

A process without an installed policy confines nothing:
`confinement_applies` reads False (the policy is boot wiring, and its
absence keeps the pre-sandbox behaviour rather than failing every command),
while `current_policy` raises `RuntimeError`.

### The three spawn points

The `workspace__exec` tool (`primer/workspace/local/tools/exec_.py`), a
template's `init_commands` (`primer/workspace/local/backend.py`), and the
integrated terminal (`primer/workspace/local/pty_host.py`) each wrap their
spawn in the one builder `confine(command, workspace_root=...,
policy=current_policy(), shell=...)`. All three:

- read the flag from the STORED template at spawn time, never from a cache
  or a caller. Create materialises the workspace with the create-time
  template and writes the row's `template_snapshot`; re-attach after a
  process bounce reads that snapshot (deliberately not a template row that
  may since have changed or been deleted). A template edit after a workspace
  exists therefore cannot change that workspace's confinement.
- run a `privileged` template unwrapped, exactly as before.
- treat a template they cannot name as non-privileged (`confinement_applies`
  is true for a `None` template and for a non-local backend): a caller that
  cannot prove privilege gets the sandbox, not an exception. Container and
  Kubernetes workspaces do not use these spawn points at all.

## 7. Failing closed and the privileged escape

A host that cannot sandbox never runs a non-privileged command unconfined.
`confine` raises `ExecUnavailable` carrying `EXEC_UNAVAILABLE_FIX` (install
bubblewrap with user namespaces enabled, or have an admin mark the template
privileged), and each spawn point surfaces it in the same words:

- the exec tool maps it to a `BadRequestError` before any subprocess exists;
- the terminal raises it from `start()` before `pty.openpty()`, so a
  refused shell leaks no file descriptor;
- creating a workspace from a non-privileged template that has
  `init_commands` fails up front, before anything is materialised (the init
  commands would be refused at materialisation anyway); a template without
  init commands creates normally, and its exec and terminal are refused
  later, with the same message.

`LocalTemplateConfig.privileged` (default `False`) is the only escape, and
it is admin-only through the template privilege rules
(`primer/workspace/template_privilege.py`, `backend.privileged` in
`_gated_values`): a non-admin cannot set it, edit a template that holds it,
or delete one. The console's template form shows it as a switch, admins
only, and warns when a public template is switched on. The reserved
`local-default` template stays non-privileged, so the default prime
workspace is sandboxed on every upgrade; an admin who needs host access
marks a template privileged.

## 8. Testing patterns

- `tests/workspace/test_confine.py` - the builder per platform: the argv and
  profile shape from a given root and policy, the HOME rewrite.
- `tests/workspace/test_confined_spawns.py` - the wiring: each spawn point
  confines a non-privileged template (the stored template, at spawn time)
  and leaves a privileged one unwrapped, the `unavailable` refusals (exec,
  terminal, the up-front create, the create without init commands), a legacy
  template without the field is sandboxed, and `exec_isolation` reports the
  achieved level.
- `tests/workspace/local/test_confine_sockets.py` - the socket rules, the
  Linux argv and the temp folder, on any host.
- `tests/workspace/local/test_confine_sockets_live.py` - the real sandbox:
  which sockets a command reaches, each with its unsandboxed control, and what
  must keep working (name lookup and https, `multiprocessing`, a server in the
  workspace, the terminal, init commands).
- `tests/workspace/local/test_confine_state_live.py` - the real sandbox: the
  workspace folder and the state repo stay as the server made them, each case
  with its unsandboxed control. `test_state_repo_open.py` covers a repo found
  on disk, and `test_reserved_spellings.py` the file API and tools.
- `tests/workspace/local/test_confine_env_live.py` - the real sandbox: what
  the server starts is its own choice, whatever the template env says.
- `tests/workspace/test_sandbox_live.py` - the real sandbox (skipped where
  the platform cannot run it): a confined command writes its workspace, runs
  `git` and `python`, reaches a loopback server it started, and cannot read
  the config, the database, `~/.ssh` or another workspace; a privileged
  command reads those; on macOS the server port refuses connections,
  `ps` fails, a made-up marker in another program's environment is
  unreadable while `lsof` still works on the command's own shell; on Linux
  the same environment-read attempt through `/proc` finds nothing, and the
  exec timeout kills the whole sandboxed tree.
- `tests/workspace/test_sandbox_live_real_home.py` - the real home's
  toolchain layout (each probe skipped where the host lacks the toolchain):
  a uv-managed python and a pyenv build run `import sqlite3` confined (the
  dylib class the home deny used to kill with SIGABRT when the toolchain's
  `bin/` was allowed but its sibling `lib/` was not), uv runs through its
  `~/.local/bin` symlink, cargo and node run where present, and `~/.ssh`
  and the config stay denied in the same run.
- `tests/e2e/test_sandboxed_exec_journey.py` - over the live API: a
  non-privileged local workspace's `cat` on the configured home's database
  file is refused while `git` on its own state repo works; an admin-made
  privileged template's workspace reads the file.

## 9. Historical decisions

- **A local workspace's commands are wrapped in a per-workspace platform
  sandbox (spec 2026-12-09-sandboxed-workspace-exec).** Why: the local
  backend was the one substrate where a workspace owns the filesystem but
  the command ran unwrapped with the host's full access, the hole the
  container backends already close. The one builder `confine` (the seatbelt
  profile on macOS, the bwrap line on Linux) wraps the exec tool, the init
  commands and the terminal; a host that cannot sandbox is refused with a
  named fix rather than run unconfined; and the escape is admin-only
  (`privileged`), so the default local template stays sandboxed on every
  upgrade.
