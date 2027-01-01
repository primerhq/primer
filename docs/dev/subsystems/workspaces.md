# Workspaces

## 1. Purpose

A workspace is the place an agent works: one materialised sandbox with a filesystem, a shell, a git-backed `.state/` history, a `.tmp/` cache for big tool output, the seven workspace tools and the sessions running on it. It owns the filesystem **and** the execution environment, so agent code never runs on the host outside that boundary. On the local provider every command runs wrapped in the platform sandbox (macOS seatbelt, Linux bwrap) unless an admin marked the template `privileged`; a host that cannot sandbox refuses ([workspace exec isolation](../architecture/workspace-exec-isolation.md)).

## 2. Conceptual model

| Model (`primer/model/workspace.py`) | Is |
|---|---|
| `WorkspaceProvider` | Where workspaces run: kind `local`, `container`, `kubernetes` or `remote`, and only connection settings. |
| `WorkspaceTemplate` | The recipe: a provider, per-kind `backend` settings (image, mounts, resources), `files`, `env`, `init_commands`, `state_path`, `tmp_path`, `strict_write_locking`. |
| `Workspace` (row) | One materialised sandbox: `template_id`, `provider_id`, `overrides`, `template_snapshot`, `phase`, `runtime_meta`, `purpose`, `retention`, `last_used_at`. |
| `Workspace` / `WorkspaceBackend` (`primer/int/workspace.py`) | The live handle and the lifecycle ABC. |

`local` runs host directories; `container` (Docker; Podman and containerd are stubs that raise) and `kubernetes` (a StatefulSet) both drive a `WSSandbox` over one WebSocket to `primer-runtime` inside the sandbox; `remote` is a machine a person joined with `primer-runner` ([remote machine link](../architecture/remote-machine-link.md)).

## 3. Architecture patterns implemented

- **Provider pattern.** `WorkspaceBackendFactory` (`primer/workspace/factory.py`) builds a backend from the provider row ([provider pattern](../architecture/provider-pattern.md)).
- **History in git.** `.state/` is one commit per assistant turn on one trunk with `X-Primer-*` trailers.
- **One persistent runtime connection** for file, exec and watch ops, not a `docker exec` per op.
- **A probe drives `phase`** and ends the sessions of a workspace that stops answering.

## 4. Code layout

| Path | Role |
|---|---|
| `primer/api/routers/workspaces.py` | Providers, templates, workspaces, files, log, diagnostic |
| `primer/api/registries/workspace_registry.py` | Row to live handle: `materialise`, `create`, re-attach, `destroy` |
| `primer/workspace/local/`, `sandbox/` | The two tool implementations, state repo and truncation store |
| `primer/workspace/container/`, `k8s/`, `remote/`, `runtime/` | Backends, `RuntimeClient`, adapters |
| `primer/workspace/probe.py`, `session_reconcile.py`, `row_writes.py` | Health, cleanup, one-field row writes |
| `primer/workspace/template_privilege.py`, `size_overrides.py`, `env_names.py`, `diagnostic.py`, `reserved.py`, `files.py` | The admission rules |
| `runtime/primer_runtime/` | The in-sandbox server (`ghcr.io/primerhq/primer-runtime:<version>`) |

## 5. Data model

**Snapshot.** A workspace stores the whole template it was created from, and re-attach uses only that: editing or deleting a template cannot change or break a workspace. A row without one reads the template once and writes it (`_backfill_template_snapshot`).

**Sizes.** `overrides.resources` (`cpu_cores`, `memory_bytes`, `disk_bytes`) replaces the template's value for one workspace. Kubernetes applies all three (requests = limits, PVC size), Docker CPU and memory (no disk quota), Local none; a `remote` machine judges against its own policy. A size the provider cannot apply is a 422 (`unsupported_by_provider`), never ignored, and it is refused in `materialise` before any backend is built. Caps: 1024 cores, 64 TiB, 64 GPUs; a Docker daemon's own size refusal is also a 422. Writes refuse zero or negative CPU and memory and a bad `pvc_size`; a stored row that holds one still loads, and create refuses it.

**Environment names** must be ones Kubernetes accepts (at most 256 characters) and never `PRIMER_RUNTIME_TOKEN`, `RUNTIME_TOKEN` or `WORKSPACE_ROOT` (`env_names.py`), so a template or override cannot replace the runtime token or move the root; set `backend.workdir` for the root. A refusal names variables, never values.

**Ids.** A caller-supplied workspace id is one DNS-1123 label (`WORKSPACE_ID_PATTERN`), checked at every create door and again in the local backend, which also refuses an id that is a link. An existing id is a 409.

**File sources** are `inline`, `url`, `document` or `secret`.

## 6. Lifecycle

**Create.** Every door (REST, the `create_workspace` tool, the default-workspace seed) goes through `WorkspaceRegistry`: build (`materialise`: admission checks, files, `init_commands`, start the image, mint a per-workspace bearer token), then write the row last, `pending`. A failure or cancel tears down what was made (`roll_back_shielded`, waited at most 10 s). Creates of one explicit id run one at a time; a lost race is never rolled back, because a local backend adopts the existing directory. A Kubernetes pod gets the runtime command unless the template sets `entrypoint`; the connect is retried for 60 s while the runtime starts (a Docker container is waited on for its ready marker, 30 s).

**Phase** is `pending`, `running`, `failed` or `terminating`. `WorkspaceProbeTask` (every `workspace_probe_interval_seconds`, 30 s; at most 8 pings at once) promotes `pending` on one good ping, fails a `pending` or `running` one after three misses, and recovers a `failed` one after three hits. The open sessions of a failed workspace end `workspace_lost` only when its container or StatefulSet is gone; while it just does not answer they stay, and a running turn waits for it ([sessions](sessions.md), "An outage"). Every verdict is a `patch_if` of the probe's own fields fenced on the row it judged, and every other writer changes only its own field (`write_workspace_fields`), so nothing writes back a stale row. Nothing gates a start on `pending` versus `running`.

**Destroy** marks `terminating` first (the probe skips it, new sessions and reply bindings are refused), then tears down, then ends sessions, deletes its [stored files](stored-files.md) and last the row. If the backend could not even be built, the earlier phase is put back. If the teardown or row delete failed, the row reads `failed` with a reason and its sessions are ended. A mark older than 15 minutes (the process died) is failed by the probe, and asking again finishes the delete. A write racing a delete fails; a steer that loses the race answers 404.

The session reconcile (`reconcile_sessions_to_workspace_lost`) reads every open session first, then ends each with one patch guarded on "not ended", so an end another path wrote stands. It is best effort: a failed read leaves those sessions open and only a log line says so.

**The default workspaces cannot be deleted** (the install default and every user's own): `destroy` refuses first, REST 403 `reserved_workspace`, tool `forbidden`. Rows carry `is_default`.

**Handles.** `aclose` releases a handle and ends nothing (it runs at every shutdown); only `destroy` ends sessions, so parked sessions survive a restart. A session created in one process is rebuilt in another from `.state/`, and a workspace handle is rebuilt from `runtime_meta`, with the token recovered from the container environment or the k8s Secret. Re-attach proves the root first (the env, the working directory and the mount agree) and fails with `ConfigError` rather than connect when they do not. A stopped container is started on the next `get`, behind the handle that is held (its client asks for the new host port and connects again); an absent one is evicted. A container or pod that is there but cannot be used now raises `WorkspaceUnreachableError` (503), never "not found". A new connection that loses the cache race or fails is closed, and closes wait at most 3 s.

**Pause and resume** routes are deprecated and answer 501.

**Local workspaces are single-process**: their locks live in one process. With `local_workspaces.refuse_when_distributed` on (default off), a deployment where API and worker are separate or the scheduler is Postgres refuses them at `get_backend` (`single_process: true` asserts otherwise; `/v1/health` shows both). A refusal is not a loss: the probe counts neither hit nor miss, a turn pauses the session with `workspace_refusal`, and `DELETE` drops the row without building the backend.

## 7. Persistence

`.state/sessions/<sid>/` holds `session.json`, `agent.json`, `messages.jsonl`, `waiting.json` (only while waiting) and `turns.jsonl`; `graphs/<gsid>/` holds graph state. Commits are serialised by a workspace-wide lock. Turn logs bypass git.

- **Commit text** from callers (names, ids, trailers) has control characters and line separators replaced (`commit_text`): two parsers split log output on them.
- **Primer's git runs hardened:** hooks, fsmonitor and commit signing off on the command line and a curated environment without the process's credentials (`LocalStateRepo`).
- **Subprocess bound:** every git and init-command process, and a default `exec`, is killed at `subprocess_timeout_seconds` (120; `PRIMER_SUBPROCESS_TIMEOUT_SECONDS`), passed into containers and pods.
- **Truncation cache:** output past 2,000 lines or 50 KiB goes to `.tmp/<session>/`, swept hourly after 7 days and removed when the session ends.

## 8. Public surfaces

- `/v1/workspace_providers` (admin) and `/v1/workspace_templates` (CRUD; `local` is reserved, 409). `GET /v1/workspace_providers/_choices` gives every user the providers they may use as id, kind, label, default image, image with a browser (and, for a remote one, its machine kinds and whether it is online), never `config`; the tool is `workspaces__list_workspace_provider_choices`.
- `/v1/workspaces`: list (`q` over name and purpose, `retention`), get, create, `PATCH` (`name`, `purpose`, `retention`; only the fields sent), delete. `retention` is a label, not cleanup.
- Per workspace: sessions, files (tree, list, info, read, download, write, delete), `todos`, `log` and `commit/{sha}`, `diagnostic`, `terminal_access` (owner or admin; a non-admin reaches the terminal only when it is on), events and reply binding.
- The `workspaces` toolset mirrors these and asks the call's person for the same levels: read to read, full to write and drive sessions, owner to delete; an unreadable workspace answers as missing. The rule table is in [sessions](sessions.md), section 9; levels in [access control](../architecture/access-control.md); trigger targets in [triggers](triggers.md).
- A creator needs read on the template and use of its provider (`materialise`).

**Diagnostic** runs one program from `echo`, `pwd`, `whoami`, `uname`, `ls`, `printenv <NAME>`, never through a shell, and refuses shell syntax (`diagnostic.py`); every backend applies the parser again.

## 9. Internal contracts

### Who may write what

- **Admin-only template fields** (`template_privilege.py`): local `privileged`; container `extra_mounts`; Kubernetes `extra_volumes`, `extra_volume_mounts`, `pod_overrides`, `container_security_context_overrides`, `service_account_name`, `tolerations`, a non-default `gpu.resource_name`; a `secret` file source. A non-admin cannot set or clear one, cannot update or delete a template that holds one, and cannot send a `secret` file in a create override. REST and the tools share the rule.
- That stops rewriting, not instantiation: a user's workspace from such a template runs the user's own commands with what it mounts. So admins must not put host-privileged mounts, secrets or a service account with real permissions in a template that ordinary users may instantiate.
- `init_commands` are user-tier, like `exec`.
- **Kubernetes overlays are an allowlist, for admins too** (`_validate_template_overrides`): only `emptyDir` and `configMap` volumes, a fixed set of pod fields and security-context values no weaker than the Pod Security baseline; service account, node selection and tolerations are typed fields. It runs at template write (422) and at create, so a stored template off the list cannot be updated until fixed.
- **Pod and container defaults:** every capability dropped, no privilege escalation, `RuntimeDefault` seccomp, no service-account token unless one is named; no egress restriction unless the provider sets `default_deny_egress` (one namespace policy, never deleted by primer). Docker drops all capabilities and refuses `network: none` (the runtime is reached over TCP).
- **A remote Docker over TLS** (`runtime/docker_tls.py`): with `tls_ca`, `tls_cert` or `tls_key` set, a `tcp://`, `http://` or `https://` endpoint is reached over TLS, and Docker's certificate and host name are checked against `tls_ca` (else the system's CAs). A client certificate goes with its key: half a pair is refused at save, and a stored row that has one fails when it connects. The key is in a 0700 temporary folder only while OpenSSL loads it. A refused handshake is a `ConfigError` that names the host and never the PEM.
- **Without certificate fields** `https://` is checked against the system's CAs, `ssh://` against the known hosts, and `tcp://` is plaintext. The client library still obeys `DOCKER_TLS_VERIFY` for such a `tcp://` endpoint, which `GET /v1/setup/protection` does not see.
- **`url` file sources** are fetched by the platform through the SSRF guard (`primer/common/ssrf.py`): non-public destinations are refused at every hop, in 60 s, without echoing the resolved address. `workspace_allow_private_url_sources` allows private and loopback ones (never link-local or metadata) and is for trusted template authors only. A password in the URL is stored, served masked and never queryable.

### Files and the reserved trees

- **The server follows no link a command could have left** (`primer/workspace/local/rooted.py`), and no link at all below `.state` or `.tmp`.
- **Writes to the reserved trees are refused** on the normalised path (400); only `write_state_file` skips it. The session's `write` and `edit` also refuse the state repo's git internals.
- **Non-admins cannot read them through the API or the `workspaces` toolset** (403 or `forbidden`; listings drop them; commit diffs are hidden). Unknown callers are not admins (`_caller_is_admin`). A tool call with no `ToolContext` is ranked by `mcp.server.current_actor`, which only the MCP gate sets; a spawned task inherits it, so pass a context.
- The session's own tools are not guarded: the sandbox is the boundary.
- **Big files** go through `read_file_stream` and `write_file_stream`, 1 MiB at a time. A write puts the pieces in a new file next to the target and renames it, so the file appears whole or not at all. A read refuses `.state` and `.tmp`, also behind a link, since it is for copies out of the workspace. In a container or pod, commands in the workspace (`sh`, `cat`, `mv`) add the pieces, and a runtime without ranged reads sends a file whole. A file that changes while it is read can come out as a mix of old and new.
- The runtime's `.runtime.ready` marker is hidden at the root. Tree listings cap at 5,000 entries with `truncated`.

### To-do lists

`workspace.todo` at the root is the list every session shares; `todos/<session id>.todo` is one session's own list (`primer/workspace/todos.py`). The agent writes them with its file tools. `GET /v1/workspaces/{id}/todos?session_id=` reads both for the console (read access; a list over 256 KiB comes without its text; for a non-admin, one that leads into a reserved tree reads as absent). Deleting a session deletes its list, best effort.

### Workspace tools

`ls`, `read`, `write`, `edit`, `glob`, `grep`, `exec` are composed onto the agent at session start, not a `ToolsetProvider`. `write` requires a prior `read` (the session's log answers for another process); `edit` fails on a missing or ambiguous `old_string`; `exec` has no background mode. Results are bounded on both sides (50 KiB, pages read in windows), and `grep` runs user patterns under `regex` with a 10 s budget and 2 s per line. The sandbox `edit` writes by compare-and-swap, and its `glob` and `grep` are one capped runtime call; its caps are stated in the result.

### Write safety and locking

Two tiers of `asyncio.Lock` in `WorkspaceLockTable` (copied in `runtime/primer_runtime/locks.py`, which must not import `primer`), with a fixed order (scope before path, targets sorted):

- **Tier A, per path:** `write`, `edit` and the API mutators write atomically (temp file and rename).
- **Tier B, per scope:** `exec` holds one lock for the whole command; `writes` locks those paths instead; `access="read"` takes none.

A scope key is the parent directory or the exec's workdir, the same for both tiers; `strict_write_locking` collapses it to the root (`PRIMER_STRICT_WRITE_LOCKING` in containers) but an explicit `writes` still wins. No lock blocks the event loop; filesystem calls made under one run in a thread. **Limits:** writers in different directories do not serialise unless strict; an exec's real writes are unknowable; local locks do not cross processes; the lock map never shrinks.

### Stopping a command

A timeout or cancel stops the command's whole process group (local: `SIGKILL`; runtime: `SIGTERM`, 5 s, `SIGKILL`), and the write lock is released after the stop. A process that left its group is not reached; see the stated limits in [workspace exec isolation](../architecture/workspace-exec-isolation.md). Zombies are not counted as alive, so the image runs under `tini` and a pod shares its process namespace. A Kubernetes Deployment of the primer image must set `args:`, not `command:`, or `tini` is lost.

The runtime protocol is 1.10 (`primer/workspace/runtime/protocol.py` and the runtime's copy). New ops are gated on the version the server reported: `exec_cancel` from 1.4 (without it a cancel does not reach the runtime), `state_show_commit` from 1.6, `walk`, `search`, `write_file_cas` and ranged `read_file` from 1.8, the `browser_*` ops and `exec`'s `browser_session` and `browser_state` from 1.9, `exec_stdin` and `exec`'s `stdin_open` from 1.10. `stat` also says where a path leads when nothing is there (`resolved`), so that a link to nothing cannot take a write into a reserved tree; an older runtime leaves that out. Older images work at the old cost, and need rebuilding to gain them. A lost connection raises `ConnectionLost` (503); a change may still have been made. A program starting the runtime may hand the token on stdin (`PRIMER_RUNTIME_PARENT_PIPE`); the runtime then stops when that input ends.

**On Windows** (a joined machine) commands run in Git for Windows' `sh` with the machine user's rights, in job objects; there is no terminal (`terminal_unsupported`) and no grace period on stop; background programs end with the runtime; names Windows treats specially are refused; a junction is a link.

### Live browser

An agent in a privileged local workspace, or in a container or pod that has the tool, drives a browser with `agent-browser` from `exec`, and the console shows that browser and lets a person take it over (`primer/workspace/browser.py`, `primer/api/routers/browser.py`).

- **Variables.** A command of a privileged local template on a POSIX host gets, after the template's own, `AGENT_BROWSER_SESSION` (the session id, so one browser per session), `AGENT_BROWSER_STATE` (the sign-in file) and `AGENT_BROWSER_SOCKET_DIR` (the template's value, else `/tmp/primer-browser-<uid>`, 0700). A command that names another `--session` is not shown. In a container or pod (also on a joined machine) the runtime adds them to every command, under the command's own. A confined local command and a folder on a joined machine get none.
- **Files.** `<socket dir>/<session id>.stream` holds the port of the tool's connection on 127.0.0.1 and `<session id>.pid` its process; a missing file, a dead process or a refused connection is no browser, and looking starts nothing. `.tmp/browser/sign-ins.json` (0600, a `.gitignore` of `*` beside it) holds cookies and page storage. Primer saves it when a person who did something in the page stops controlling it, a new browser in the workspace starts from it (the last save wins), and Clear sign-ins closes the browser and empties it.
- **Connection.** `WS /v1/sessions/{id}/browser/live` carries pictures, tabs and the state out and a fixed list of actions in; the rest is dropped. The tool sends the next picture when the viewer has drawn the last one, and only `http` and `https` addresses pass. No picture, key or typed text is stored or logged. `GET .../browser` and `POST .../browser/take_control` are for the console only.
- **Containers and pods.** The console does not reach a port in there, so the runtime (from protocol 1.9) reads the same files and passes the connection on over its own WebSocket (`runtime/primer_runtime/browser_op.py`); an older one shows no browser. `browser_files.py` beside it is a copy of the functions in `primer/workspace/browser.py`, and a test compares them. A look asks only a handle that this process holds and that is connected, so it never starts a stopped container. The default image has no browser. `primer-runtime-browser`, the last but one stage of `runtime/Dockerfile`, adds Chromium and a pinned `agent-browser`; Chromium's own sandbox is off in it, because the container is the wall.
- **Control and access.** Input passes only while the session is at rest ([sessions](sessions.md), section 8). Who may watch and who may control is in [access control](../architecture/access-control.md).
- **Not covered.** A running graph can only be watched. System drop-down lists, file windows, passkeys and sound are not shown. Control is not a wall against the agent: its workspace can still reach the browser and the sign-ins.

### `agents.md`: a workspace is a trust boundary

The file at the root (`agents.md`, else `AGENTS.md`) is prompt text for every agent running there ([agents](agents.md) has the loading contract). Any session with full access can write it, and so can a template file or a cloned repository, which steers later agents, including a more privileged user's. It grants no tool or role. People who must not steer each other's agents must not share a workspace at full access. Prime's shipped file is written only when absent ([bootstrap](bootstrap-primer.md)).

## 10. Testing patterns

`FakeSandbox` (`tests/_support/fake_sandbox.py`) is the seam for sandbox tests. `tests/workspace/` holds the backends and tools; the Docker and live-cluster tests skip without a daemon, the `docker` extra or a kubeconfig.

## 11. Historical decisions

- **One `Sandbox` implementation over a runtime in the image**, not one per container engine: a new engine is only a lifecycle problem.
- **The image is the bill of materials**: a template's legacy `packages` list is stripped.
- **The provider row carries connection only**, the template everything else.
- **A per-workspace bearer token** for the runtime hop, not mTLS; the runtime drops it from its own environment.
- **The row is bookkeeping**: there is no whole-row update; contents change through files and sessions.
