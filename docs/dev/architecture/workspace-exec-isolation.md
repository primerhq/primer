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
| `confined_env(env, workspace_root=...)` | The env rewrite that moves `HOME` to the per-workspace home. |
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
  policy=current_policy(), ...)` and apply `confined_env` to the command env
  AFTER any template env merge, so a template env cannot bring the real
  `HOME` back. Read the flag from the stored template at spawn time (the
  workspace row's `template_snapshot`), never from a caller. Map
  `ExecUnavailable` to the user-visible refusal with `EXEC_UNAVAILABLE_FIX`
  in the same words as the other spawn points.
- **A new denied path or port.** Put it on `ConfinePolicy` (computed in
  `build_policy`) and on both wrappers. Order matters on macOS: the profile
  is last-match-wins, so literal denies ride last (section 5).

## 5. Existing implementations

Both wrappers move `HOME` to the per-workspace directory `<root>/.tmp/home`
and let the spawn point create that directory before the command runs.

### macOS: the seatbelt profile (`_macos_profile`)

The profile is ordered for seatbelt's last-match-wins semantics (probed on
this platform 2026-12-09): an earlier allow would leave a workspace root
under the denied home unreadable.

- deny default; allow process-exec/fork, signals to processes of the same
  sandbox (a command stops what it started, nothing else) and sysctl-read; a broad
  `file-read*` (without it the dynamic loader cannot read its own libraries);
  write to `/dev/null` (a shell redirect otherwise dies with EPERM);
  `network-outbound`.
- a per-port `deny network-outbound` for each loopback port (the localhost
  host form, the only per-port deny seatbelt accepts).
- deny read and write of the `user_home` subpath.
- re-allow read-only (read and process-exec) of the `toolchain_roots` over
  the deny: the home-installed toolchains a command resolves at runtime,
  past their executable's PATH dir - uv-managed pythons (every primer venv
  symlinks into one; its sibling `lib/` carries libpython and the
  `lib-dynload` modules the interpreter loads at startup), pyenv builds,
  rustup toolchains (the `~/.cargo/bin` shims exec into them), and for each
  `~/.local/bin` symlink into the home the tool's own install directory
  (pipx: its venv under `~/.local/pipx/venvs/<name>`, never all of pipx).
  Nothing is writable there; `~/.cargo` (which can carry credentials),
  `~/.ssh`, the primer home and the config are never roots.
- only then allow read and write of the workspace root and its per-workspace
  home, read of the toolchain dirs, and read and write of the system temp
  dir.
- deny read and write of the literal `config_path` and `db_file`, riding last
  so nothing re-allows them (a config or database outside the home would
  otherwise be readable under the broad read).

### Linux: the bwrap command line (`_bwrap_argv`)

bwrap cannot deny; it can only choose what to mount (allow-by-mount).

- `--unshare-user` (unprivileged hosts need it for the rest) and
  `--unshare-pid` with `--die-with-parent` (`ps` sees only the command's own
  tree, and the exec timeout's group kill takes the whole tree down with the
  parent).
- `--ro-bind / /` with a fresh `--proc /proc` and a minimal `--dev /dev`
  (the ro-bind alone carries the host's submounts); a tmpfs over the
  `user_home`; read-only binds of the toolchains and of the home-installed
  toolchain roots (the same runtime-resolved trees the macOS profile
  re-allows); read-write binds of the workspace root and the temp dir.

### Stated limits

- Linux: loopback (the server's port included) stays reachable, and a remote
  database's port does; with the database file, the config and the process
  list unreadable, a command has no credential to use them. The database and
  config denies are literal-file rules on macOS only: bwrap cannot hide a
  single file without a parent-level mount, so a `config_path` or `db_file`
  outside the user's home stays readable there.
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
  network policy. An egress policy is a different mechanism.

## 6. Wiring

### The policy, once at boot

`build_policy(config)` runs once at boot (the API lifespan
`primer/api/_app_lifespan.py` calls it and installs the result with
`configure_confine_policy`). It holds what a non-privileged command may not
touch:

- `user_home` - the server's user home (`Path.home()`).
- `primer_home` - the configured primer home (`AppConfig.home_dir`).
- `config_path` - `~/.primer/config.yaml` when that file exists (the CLI
  auto-loads it whatever the home dir is).
- `db_file` - the database file: the configured path when the storage is
  SQLite, the default `<home>/db/data.sqlite` otherwise; `None` when the
  storage is Postgres (a loopback database's port joins `loopback_ports`;
  a remote one's port is not a loopback deny).
- `loopback_ports` - the server port when it binds loopback or wildcard,
  plus the loopback database port when present.
- `toolchain_dirs` - the resolved `PATH` directories (toolchains under the
  home included; they are re-allowed over the home deny).
- `toolchain_roots` - the read-only roots under the home whose trees are
  resolved at runtime, past their executable's PATH dir: the existing ones
  of `~/.local/share/uv`, `~/.pyenv/versions` and `~/.rustup`, the running
  interpreter's `sys.base_prefix`, and for each `~/.local/bin` symlink into
  the home the tool's own install directory (pipx: its venv under
  `~/.local/pipx/venvs/<name>`). Without them the command dies past its
  executable (EPERM on exec, SIGABRT in the loader). Never writable; never
  `~/.cargo` (which can carry credentials), `~/.ssh`, the primer home or
  the config.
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
