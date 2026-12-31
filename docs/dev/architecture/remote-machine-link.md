# Remote machine link

## 1. Purpose

A person installs `primer-runner` on another machine, joins it to primer with a
one-time token, and primer creates local, Docker and Kubernetes workspaces on it
that behave like the ones primer makes itself. This page states who dials whom, the one control
connection and the per-workspace streams, what the machine's own settings allow,
what happens when the machine is away, and what is logged.

The runner dials OUT to primer and keeps one control connection. Primer never
dials the machine; it answers on the connection the runner already holds. So a
machine behind a home router or a corporate firewall joins with no inbound port
and no address of its own.

## 2. Visual overview

```mermaid
flowchart LR
    subgraph primer["primer (control plane)"]
        owner["owner process\n(MachineHub)"]
        worker["other API / worker process"]
    end
    subgraph machine["the joined machine (primer-runner)"]
        control["control loop\n(run_control)"]
        ws["MachineWorkspaces\n(local, Docker, Kubernetes)"]
    end
    control -- "1. dials, keeps one control connection" --> owner
    owner -- "challenge / hello / welcome / call / alive" --> control
    worker -- "2. reaches the owner over HTTP + a signed ticket" --> owner
    owner -- "3. asks the runner to open a stream" --> control
    control -- "4. one stream per open workspace" --> ws
    worker -- "5. RuntimeClient over that stream" --> owner
```

The runner is the only side that makes an outbound connection. The owner process
is the one that holds the machine's live connection; every other primer process
reaches the machine through the owner, over HTTP and a signed internal ticket.

## 3. Public surface

On primer's side (`primer/api/routers/runners.py`, none of these takes a login
cookie or an API token):

| Route | Who | What |
| --- | --- | --- |
| `POST /v1/runners/join` | the machine, once | trades the one-time token for its key being known |
| `POST /v1/runners/key` | the machine, once | trades an Ed25519 key for an ML-DSA-65 one |
| `WS /v1/runners/connect` | the machine | the control connection: challenge, hello, welcome |
| `WS /v1/runners/streams` | the machine | the machine dials it when primer asks it to open a stream, with a stream ticket; the owner adopts it, a primer process that is not the owner passes it on to the owner |
| `POST /v1/internal/runners/{id}/calls` | primer's other processes | one call, with an internal ticket |
| `WS /v1/internal/runners/{id}/workspaces/{ws}/stream` | primer's other processes | one workspace stream, with an internal ticket |
| `POST /v1/workspace_providers/{id}/join_token` | an admin | a new one-time token; drops the live connection |
| `GET /v1/workspace_providers/{id}/machine` | an admin | status, report, leftovers |
| `DELETE /v1/workspace_providers/{id}/machine` | an admin | removes the key |

On the machine's side (`primer/runner/cli.py`): `primer-runner join <url>`,
`primer-runner start`, `primer-runner status`. The join token is asked for at a
hidden prompt or read from standard input; it is never a command argument,
because every user of the machine can see command arguments.

The workspace-facing surface is the usual one: a `remote` `WorkspaceProvider`
row, a `WorkspaceTemplate` whose backend kind the machine offers, and the
`Workspace` row and sessions above it. Nothing above `RemoteWorkspaceBackend`
knows the machine is remote.

## 4. How to add a new implementation

To add a kind the machine can run (a second sandbox runtime, say):

1. Add the kind to `MachineKind` reporting in `primer/runner/workspaces.py`
   (`kinds()`), with a plain reason when it is not available.
2. Add the policy for it in `primer/runner/settings.py` and
   `primer/runner/policy.py`, and list every field of its template config as
   checked or free in `FIELD_RULES` (a test compares that list with the model).
3. Serve the kind's create/destroy/runtime through `MachineWorkspaces`, keeping
   the durable-record and foreign-object rules.
4. On primer's side give `RemoteWorkspaceBackend` a way to reach it; the backend
   itself is kind-agnostic and asks the machine first.

The wire contract (`primer/model/runner.py`) is versioned by `PROTOCOL`; a
runner whose protocol number differs is closed with `4426`, so a new kind that
needs a new message is a protocol bump, not a silent change. The close codes are
`4400` (bad message), `4401` (unknown machine or key), `4409` (superseded by
another connection with this key), `4410` (this machine's key was removed),
`4426` (protocol mismatch); a workspace stream uses `4404` (the machine does not
have the workspace), `4424` (the kind is unavailable now) and `4503` (no stream
to this one now).

## 5. Existing implementations

| Piece | File | What it is |
| --- | --- | --- |
| Wire models, close codes | `primer/model/runner.py` | the challenge/hello/welcome/call/result/report/alive messages, `PROTOCOL`, `RunnerMachine`, `CreateParams` |
| Pieces | `primer/workspace/remote/pieces.py` | cut a message into 1 MiB pieces, join them back, `PieceSocket` |
| Proofs and tickets | `primer/workspace/remote/proof.py` | join-token hash, the machine key's signatures, stream and internal tickets |
| The hub | `primer/workspace/remote/hub.py` | the owner process's live connections, calls, streams |
| The link | `primer/workspace/remote/link.py` | how any primer process reaches the owner (`MachineLink`) |
| The backend | `primer/workspace/remote/backend.py` | `RemoteWorkspaceBackend`, a plain `WorkspaceBackend` |
| Coming back | `primer/workspace/remote/resume.py` | sessions that resume when a machine returns |
| The runner's shell | `primer/runner/cli.py`, `control.py`, `settings.py`, `policy.py` | join, start, status; the control loop; the machine's settings; the policy |
| The machine's key | `primer/runner/keys.py` | the key file, and the step from an older key to a new one |
| The runner's workspaces | `primer/runner/workspaces.py`, `streams.py` | the durable record and the order of the steps; carrying a stream |
| The three kinds | `primer/runner/kinds/` (`base.py` is the contract), `policy*.py`, `local_runtime.py` | one driver and one policy check per kind: Docker, local, Kubernetes |

## 6. Wiring

The join. `POST /v1/runners/join` takes `{token, public_key}`. The write is one
`patch_if` fenced on the token's SHA-256 hash, so a token used twice at the same
moment works once. Wrong, used and expired tokens all answer the same 401 text.
The token is 256 random bits and lives an hour; only its hash is stored.

The control connection. The owner sends a `challenge` (a 32-byte nonce). The
runner answers a `hello` signed with its machine key over
`primer-runner-v1\n<provider_id>\n<nonce>`; the owner verifies it against the
stored public key and sends a `welcome` with a fresh `connection_id`. The runner
then sends `alive` every 10 s. The owner writes `last_seen_at` every 15 s when a
frame arrived in the last 30 s, fenced on `connection_id` and `public_key`, so a
changed address heals itself and a refused write closes the connection.

The machine's key. It is ML-DSA-65, whose signature a quantum computer cannot
forge. It is stored and sent as `ml-dsa-65:<base64>`; a text without that name is
an Ed25519 key of a machine that joined before. Such a machine trades its key by
itself, before it connects: `POST /v1/runners/key` takes
`{provider_id, public_key, signature}`, signed with the OLD key over
`primer-runner-key-v1\n<provider_id>\n<new public key>`, and the write is fenced on
the old key. The runner writes `key-next.pem` first, asks, and then makes it
`key.pem`. After a crash or a lost answer it asks again with the same key, and
primer says yes to a key it already has. With no answer the runner asks again before
it connects. While it still has the older key it takes `4401` as final only ten
minutes after the first one: primer may have the new key already, and the answer to
the next try may come from a process that was not updated yet.

An older primer answers 404 to that route and 422 to a join with the new kind of key.
The runner then uses Ed25519, and trades it once primer is updated. An older process
closes a connection that uses the new key with `4400`, which is never final. An older
primer or an older runner cannot use the new key: after going back, the machine joins
again.

One connection per open workspace. A call to `open_stream` asks the runner to
dial a stream back to primer; the runner carries the workspace's runtime over
it, whole on the runtime side and in pieces on primer's side. A stream is a
connection of its own: it goes on when the control connection is lost or
replaced. The runtime's hello answer names its folder. Primer uses it for a local
workspace, whose folder only the machine knows, so a restarted primer finds it again
with nothing stored; it checks the path first, and for the other kinds the template's
`workdir` counts. The owner adopts it with a stream ticket; another primer process
reaches it over `owner_url` with an internal ticket.

The owner and the other processes. The process that holds a machine's connection
is its owner. Every other primer process reaches the machine through the owner:
`MachineLink` posts a call to `owner_url` with an internal ticket, or dials a
stream there. When the machine's `owner_url` is this process's own advertised
address, the link uses this machine's loopback address instead, because a server
on `0.0.0.0` cannot always be reached from its own machine on its own address.

HTTPS between processes. With `tls_cert_file` and `tls_key_file` primer serves
HTTPS itself, its derived address starts with `https://`, and the session cookie
is `Secure`. The caller checks the certificate of every `https://` owner, for the
name in its `advertise_url`; `tls_ca_file` adds a private authority to the
system's. An `http://` `advertise_url` stops the start of a process that serves
HTTPS. A single process with remote machines also dials itself, over loopback, and
looks for its advertised name. So a certificate that carries a name always needs
`PRIMER_ADVERTISE_URL` with that name: the derived address is an IP address. The
files are read at start, and the key must have no passphrase. The key file found
then is closed to workspace commands, like the config files, so restart primer
after every renewal, also when only a link moved. The process that is reached
notes whether another machine came over HTTPS (`MachineHub.note_peer`) and logs
one warning when it did not; machines trust a private authority with `--ca-file`.

## 7. Testing patterns

The runner's tests drive a real local WebSocket server (`tests/runner/_primer.py`
stands in for primer's side) and a fake Docker adapter, so they need no Docker
and no network. `tests/workspace/remote` drives the backend over a real pair of
`PieceSocket`s and a `RuntimeClient` with a `dial`, and the sandbox-contract
suite runs a remote entry through the same runtime server the other backends
use. The pieces, proof, hub, link, backend and resume tests are in
`tests/workspace/remote`; the runner's join, connect, policy, workspaces and
streams tests are in `tests/runner`. The whole-path tests (a real runner process
against a real API process, several processes, and the end-to-end journey) are
in `tests/integration`, `tests/distributed` and `tests/e2e`.

## 8. Historical decisions

The runner dials out, not in. A machine on a home network or behind a firewall
has no inbound port and no stable address, so the only connection that always
works is the one the machine makes. Primer answers on it.

The machine's policy wins. `runner.yaml` is the machine owner's contract with
primer, in a file primer cannot change. Everything in it is refused with one
`ValueError` naming the file and the key, never a validation dump. The machine
reports which kinds it can run and why; primer offers only those. A size chosen
at create travels with the request, and the machine takes the smaller of it and
its own cap. A `pvc_size` it cannot read while `kubernetes.max_disk_gb` is set
is refused, never let through. `allowed_images` allows any image when the key is
absent, and none when the list is empty.

A refused or interrupted delete leaves the workspace as it was. `check_reachable`
runs before the row is marked, so an offline machine never costs a session: the
phase goes back and the sessions stay open. "Forget" works only while the machine
is offline; online, the same request is a normal delete.

Sessions pause and come back. A turn that starts while the machine is offline
pauses its session with a `MachineOfflineError` (a `workspace_refusal` on the
row), never `workspace_lost`: the workspace is intact on the machine. When the
machine reconnects, the owner resumes each paused session that holds a refusal,
unless a person also asked for it to pause.

A link that drops in the middle of a turn is waited for. The turn's records are
written through the worker's IO shim, which asks again every second for up to
20 s when the machine was seen within the last 45 s. The runner redials
after 1, 2, 4 and 8 s and then every 15 s, each spread randomly between half and
one and a half times that. Only a running turn waits; an API request is answered
at once. Back in time, the turn goes on and its agent sees the error of whatever was
running. Not back, the turn waits at the write that failed until the machine is there
([sessions](../subsystems/sessions.md), "An outage"); it does not fail.

A request on a workspace handle that a process already holds waits for the
client's reconnect for the same 20 s, then fails with `ConnectionLost`, saying it
was not sent. Both waits are counted once per outage, not once per request: the
steps of a failed turn's exit meet the same outage one after another. A process
that is stopped in the middle of such a turn can therefore take up to 40 s more. A file watch
or event stream that fails this way is started again by its manager, and a
terminal that could not open is opened again by hand. Docker and Kubernetes
workspaces wait as long as it takes, as before.

Pieces bound the memory. A runtime message is cut into 1 MiB pieces with a marker
byte (last-piece bit, text bit), joined back by a `Joiner` capped at 256 MiB, and
an unfinished piece is closed after 60 s. So a 40 MiB file over a slow link
holds a bounded amount of memory and does not get its connection cut as dead.

Known limit: all requests for one open workspace share one stream, and a message
is sent whole before the next one starts. A large file over a slow link therefore
holds up a terminal and other requests on the same workspace until it is through
(40 MiB at 2 MB/s is close to 30 s). Nothing is lost, and other workspaces have
streams of their own. Letting pieces of two messages mix needs a message id in
the piece header, which is a new link protocol number.

Offline is a 503, not a 409. `MachineOfflineError` is a `WorkspaceRefusedError`
too, but it needs its own error-map entry and answers 503, so a client can tell
"retry later" from "move this workspace to another provider". A probe never
counts this refusal as a miss: `WorkspaceRefusedError` (the base of
`MachineOfflineError`) is caught in `_probe_one`, and the misses counted before
it are forgotten, so the row stays as it is and misses from before and after an
outage never add up. The workspace fails only after three ordinary misses
(`_FAILS_BEFORE_FAILED`).

Known limit on macOS: a program that detaches itself from the command that started
it outlives the workspace. macOS has no process namespace, so stopping a local
workspace ends the runtime's process group and the groups of its commands, and a
program in a session of its own is in neither. It stays in the sandbox, but it keeps
the network and can make the deleted folder again. Searching for such programs was
rejected, because a process number can belong to somebody else by then. On Linux the
sandbox's own process namespace ends everything.

On macOS and Linux a kubeconfig stays where local workspaces cannot read it. The
sandbox closes the home folder and the runner's folder, not the rest of the disk, so
with both kinds switched on the runner refuses a `kubernetes.kubeconfig` that lies
outside those two. Windows has no sandbox: a local workspace there reads every file the
machine program's user can read, a kubeconfig and the machine's own key included.

What is logged and what never is. No join token, private key, stream ticket,
internal ticket, runtime token or template environment value reaches a log line
or an error message, on either side; a test checks the log output for each. The
hub and the runner log the machine's id, the connection's shape and the protocol
number, never a secret.