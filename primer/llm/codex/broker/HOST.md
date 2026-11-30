# Host trust for the Codex model broker

Primer connects a bound Codex provider to a separately provisioned Linux broker.
The broker performs Sign-in-with-ChatGPT Responses inference. The host operator
provisions the service, dedicated identities, credentials, policy and socket.

## Trust contract

The embedding host must provide an absolute trust-directory path. Every path
component is opened relative to a verified descriptor with O_NOFOLLOW; each must
be root-owned and not writable by group or others. `host.json` and `policy.json`
are bounded regular single-link root-owned files, also not group/other writable.
No environment, HOME, model request, config selector or personal auth is consulted.
This establishes OS-root provenance only. It cannot establish that the root
administrator's authority inventory accurately includes every enterprise policy.
That authenticated provisioning is still an external prerequisite.

The closed host manifest has these fields:

- `audience`: signed-policy audience.
- `broker_uid`, `primer_uid`: distinct, nonzero integer Linux UIDs.
- `account`: 64-character subject/client binding from verified dedicated identity.
- `store`: absolute path to an existing broker-owned 0700 credential directory,
  with exclusively root-owned non-writable ancestors.
- `socket`: absolute model socket path in a root-owned non-writable directory.
  The socket itself must be broker-owned 0660; the administrator provisions its
  group membership and listener. The code never relaxes permissions.
- `authorities`: complete map from authority ID to base64 Ed25519 public `key`
  and canonical decimal `minimum_revision` (1 through 19 digits, no leading zero).
  Different authorities must have distinct decoded keys; aliases of one key refuse.

Root must supply the actual account binding after dedicated identity verification;
this is not an invitation to fill in an invented value. Authenticating a new
account and management approval remain a separate, unexposed flow. Policy/key,
account, UID or path changes require process stop and explicit reprovisioning.
Changing `host.json` in place refuses subsequent grants/connections. Replace
`policy.json` atomically inside the same trust directory; replacing the directory
itself is not a hot-reload mechanism because the process pins its descriptor.

`host_broker` checks the actual effective UID, securely opens/locks the store,
loads the policy ledger and verifies an account grant BEFORE constructing HTTP
or SignIn. It yields a BrokerServer pinned to the root-selected Primer UID and
account. It does not bind or serve a socket automatically. All existing model
operation and event policy checks use this same ledger-backed SignedPolicy.

The client-side connection checks the actual Primer UID, socket path owner/mode,
and Linux SO_PEERCRED broker UID before returning a nonblocking connected socket.
No request bytes are sent during verification. The server already checks the
opposite peer UID. Same-UID code remains trusted. This is not executable identity
attestation: compromised broker-UID code can impersonate the broker. A separately
reviewed supervisor must pin the code/package, dependency environment and service
identity before deployment. No arbitrary command or executable path is accepted.

## Binding a Primer provider to the broker

Give the API process that handles discovery and every worker that runs model
steps the same provider-ID binding. For a provider row with ID
`codex-team`, the YAML supplied to `primer api --config` or `primer worker --config`
has this shape (replace the placeholder with
the provisioned ledger's 64-character lowercase hex identity):

```yaml
codex_brokers:
  codex-team:
    trust_directory: /etc/primer/codex/team
    manifest_sha256: "<canonical manifest identity from the provisioned ledger>"
```

The separate `PRIMER_CONFIG_PATH` environment setting selects a TOML file via
`AppConfig`; it is not the CLI `--config` YAML argument. CLI YAML values override
environment values, which override that TOML source.

Use the versioned `manifest_identity(host.json)` described below. Hashing the
file bytes produces a different digest. The row uses `provider = "codex"`
and an empty `config` object. A missing binding, manifest mismatch or wrong
Primer UID refuses adapter construction. CLI, home, environment and catalogue
overrides in the provider row also refuse construction. The client repeats the
host check and authenticates the socket peer before sending a request.

The optional `transport` field in each operator binding defaults to
`model_only_responses`. Set it to `maintained_codex_cli` to select the maintained
CLI protocol for that provider ID. Discovery, generation and delivery authorization
then use `cli/models/list`, `cli/step/start` and `cli/step/authorize` respectively.
A Responses-only peer refuses these requests. Saved model discovery returns the
transport that supplied the catalogue in its `transport` field.

In **Providers > Agent runtimes**, register **Codex** with the bound ID
and `config: {}`. Reopen the saved row and choose **Import more models**.
The console calls `GET /v1/llm_providers/{id}/discovered_models` to list the
bound account's visible models allowed by signed policy. Discovery requires
a saved provider. Select a returned model and enter its supported context length
in tokens. The broker catalogue supplies names and display names only.
Creating or updating a single-model profile checks that the model is still
on that account's list. Each inference step checks current access again.

The broker returns normalized events with ephemeral terminal receipts. The client
buffers terminal calls until `done`, clean EOF and socket cleanup. Each subsequent
caller advancement performs a new peer-verified `step/authorize` operation before
yielding one terminal event, even after the model connection has closed. The
broker compares the original signed policy and credential generation with the
current registration, then admits that account/model. A receipt binds a fresh
client step nonce, the exact request, aliases and event, expires within the original step deadline, and is
invalid after broker restart. It is not a credential or an offline grant. No
per-step server session remains when a consumer abandons a receipt.

Authorization linearizes at the broker's fresh check during that advancement;
it does not promise retroactive recall of an event already authorized/delivered.
The client cannot fall back to an older broker that omits receipts. A refusal,
changed policy, stale registration or truncated batch fails the step. Primer
still owns execution-time tool authorization. The broker must
already be running under its provisioned identity. This transport does not
launch the installed Codex CLI.

## Rollback and uncertain persistence

An administrator must pre-provision `policy_ledger.json` in the private store as
0600, with exactly `identity`, `revisions` and an empty `conflicts` list. Identity
uses `manifest_identity`: SHA256 of UTF-8 `primer-codex-host-v1` followed by a
newline and JSON with recursively sorted keys, compact separators, no ASCII
escaping and no nonfinite numbers. Both initial and live manifests undergo the
same strict schema validation. Harmless object-key reorder keeps this identity;
a numeric UID replaced by a boolean or float refuses. Revisions map each authority
to its initial signed payload's `revision` and hex `sha256`. Missing records or
identity mismatch refuse; there is no automatic migration of older candidates.

Every bundle authenticates ALL authorities and the audience before any ledger
write. After complete authentication, every higher revision is recorded, even
when another authority supplies an older revision. The mixed bundle is still
refused. Thus a newly observed signed denial survives a different authority's
rollback in either iteration order. Same-revision differing signed payloads
record a durable conflict and refuse subsequent grants until trusted recovery.
Unauthenticated sets never advance the ledger. All policy handles reread the
same exclusively held store, including unchanged-revision authorization.

A second mandatory 0600 record, `policy_session.json`, contains exactly the same
`identity` and `state: "ready"`. Before observing any policy, the broker durably
replaces ready with active, including file AND directory fsync. It never clears
active automatically, including on graceful close. The same open store may have
several ledger handles; a reopened store or new process refuses an active marker.
This intentionally trades automatic restart availability for explicit recovery.
A failed initial marker write observes no policy and authorizes nothing. A failed
later ledger write is preceded by the already durable active marker. In addition,
a write exception fences the store device/inode for the entire interpreter
lifetime, including after all handles close and are reconstructed. No reset API
or enrollment option clears that uncertainty.

Before a new broker process can start after ANY store close, the administrator
must stop all owners, reconcile with every authority's current authenticated
monotonic decision (including restrictions), resolve conflicts/unknown write
outcomes, and durably checkpoint the ledger and a ready session record. Restore
from an old backup alone is not recovery. Do not mark ready unless the current
high-water decisions are established; otherwise leave the broker unavailable.
After an in-process uncertainty, recovery also requires a new interpreter. This
slice supplies no automated recovery/provisioning command, and no claim that root
ownership establishes enterprise inventory completeness. Deployment remains gated
on an actual reviewed supervisor and administrative recovery procedure.

Open trust/store handles are mandatory for every authorization/read/write and
socket operation. Both handles belong to their constructing process and thread;
construction accepts only the actual Linux process leader (native TID equals PID)
registered as main, or an exact standard `threading.Thread`. The kernel identity
check prevents a cold import on an unmanaged thread from claiming main ownership.
Non-leader unmanaged native threads (including persistent dummy-thread wrappers)
and custom Thread subclasses refuse before opening files. A newly forked process
leader promoted to Python's main object may construct fresh handles irrespective
of its pre-fork Thread subclass; the kernel leader lifetime is its authority.
Inherited parent handles remain forbidden for authorization. Within supported managed lifetimes,
thread object identity prevents recycled numeric thread IDs from acquiring access.
Foreign-thread use and close refuse; the public APIs are deliberately not a
cross-thread ledger service. Sibling ledgers share the same single owner thread,
so their complete synchronous transitions serialize without a partial-vector race.
Forked children may only close their inherited descriptor copies, without an
explicit flock unlock; they cannot read, write, authorize, or connect. The parent's
lock and handles remain usable. A supervisor must construct handles in the final
broker process/thread, never preconstruct and transfer them across fork.
The composed ledger checks both owner lifetimes before private-store IO; closing
only HostTrust or only PrivateStore refuses retained policy grants before reads. Private
record and lock acquisition is nonblocking followed by regular-file validation,
so a misprovisioned FIFO cannot hang initialization. Closing the store releases
its lock, and retained policies cease authorizing.

These controls defend against policy-file replay, not hostile root/kernel,
trusted broker-UID code or rollback of all host storage. Filesystem fsync semantics,
policy expiry and clock trust remain assumptions. A crash before the initial
active-marker fsync has not observed new policy; a crash after successful fsync
requires the explicit recovery above. Authenticated malformed newer payloads may
advance the fence and deny access. Authority/key rotation and backup restore need
stopped administrative reprovisioning. No production activation is supplied.

## Evidence and remaining gates

Offline tests use real signatures, actual temporary descriptors/modes/symlinks,
real SO_PEERCRED and local sockets with no network inference. Where root owner or
alternate UID is simulated, tests say so. They do not attest actual separate OS
users, production socket ACLs or complete enterprise policy inventory.

The official [accounts and sessions contract](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)
requires separate account registrations and protected token storage. Refreshed
2026-11-21. The root-manifest, ledger and Linux peer checks are Primer's controls,
not an OpenAI-admin-policy API or OpenAI attestation. Original sign-in, token and
Responses endpoint citations remain in README.md. There is no API-key fallback.

Deployment verification requires real administrator provisioning and authenticated
policy inventory, distinct OS users, supervised package identity, and a managed
loopback consent flow. Verify dedicated sign-in, model access, and a complete
Primer tool call and result replay on that deployment. The stock CLI has a
separate [transport qualification and end-to-end requirement](../README.md#installed-cli-qualification-for-01710).

Disposal revokes descriptor fields before calling the OS. A late close error
cannot leave authority live or cause a retry against a recycled descriptor number.
Store lock and directory release are independently attempted once; composed host
cleanup attempts trust disposal even if server/store cleanup failed, and surfaces
all cleanup errors. OS release after an error is not assumed successful; no retry
or automatic session-ledger recovery is authorized by disposal.

Descriptor acquisition obeys the same transfer rule: directory walking tracks the
new child before releasing the previous descriptor. Policy stores and sockets
remain locally owned until verified-parent disposal completes; a parent close
error disposes the unreturned resource. Independent cleanup failures are retained
without retrying an uncertain descriptor number. If the OS reports an error
before releasing a descriptor, its actual state is unknown to production code;
this boundary deliberately does not retry it or claim guaranteed kernel release.

## Maintained CLI host command

The pinned Codex source patch and the hosted contract workflow build a separate
Linux executable, `primer-codex-host`. It uses Codex's ChatGPT auth manager and
the local and cloud managed configuration loaders. The `models` operation lists
visible model IDs from a fresh provider response, intersected with the signed
grant. `preflight MODEL` checks that model again and constructs ephemeral,
zero-tool startup options. It submits no turn. The CLI binding requires a supervisor
that serves the three CLI socket methods using the persistent private host.
Supervisor integration and live verification are pending.

Provision an exclusive CLI host as follows:

- Run the executable as the non-root broker UID in `/etc/primer/codex-cli/host.json`.
  Provision `host.json`, `policy.json`, the ledger and its ready marker there
  and in the private store according to the trust contract above. Allocate a
  separate store if a Responses broker also runs. The store has one lock owner.
- Place root-owned `cli.json` next to `host.json`, using the same file protections.
  Its three string fields are `manifest_sha256`, `workspace` and `membership`.
  Verify that the dedicated ChatGPT login's workspace/account ID and account-user
  membership belong to the principal authorized by the signed account grant.
  Record those opaque identifiers and the canonical `manifest_identity(host.json)`.
  A login without a verifiable membership cannot use this mapping.
- The broker UID owns the real `codex-home` directory directly below the private
  store, with mode 0700. Provision the authorized subscription in this dedicated
  home through Codex's supported login procedure. The command accepts neither
  model credentials nor overrides for the home, endpoint or tool ceiling.
- Install a root-owned Python interpreter with this Primer package and its
  dependencies at `/usr/libexec/primer/codex-grant-python`. The executable
  must be a regular single-link file. Its ancestors, interpreter, import path
  and dependencies must be under administrator control. The CLI invokes only
  the packaged grant module with Python isolated mode.
- Launch the host under its dedicated UID with a clean environment, for example
  `env -i HOME=/var/empty PATH=/usr/bin:/bin /usr/libexec/primer/primer-codex-host serve`.
  Use private supervisor-owned stdin/stdout pipes and send one JSON frame per
  line. The array commands accept up to 2,048 bytes including the newline.
  `["models"]` returns an array of model IDs. `["preflight","MODEL_FROM_DISCOVERY"]`
  returns an object containing `prepared_model`.

For replay preflight, send an object with `request` from Primer's
`ModelRequest.wire()` and `aliases` as an array of `[alias, tool_id]` pairs.
The frame limit is 1 MiB including the newline. The host checks the ordered
history and call/result pairing. Every current declaration must match one
binding by the digest of its tool ID. A call in the history can refer to a
retired tool. After checking the live model and confirming the grant, the host
returns a summary with `prepared_model`, `history_items`, `declared_tools`,
`tool_choice` (`auto`, `required`, `none` or `named`), `reasoning_effort`
(nullable) and `structured_output` (boolean). This operation ends at preflight,
before thread creation or turn submission. A refused operation may return
`{"error":"refused"}`. Treat lost confirmation, premature EOF or nonzero exit
as failure.

Keep one `serve` process for the provisioned lifetime. It holds one ledger
and checks the signed policy and root binding for every result. The one-shot
`models` and `preflight MODEL` variants also end their ledger lifetime.
After the ledger has been opened, even a clean exit leaves the durable active
marker in place. Follow the administrative reconciliation procedure above before
starting a new owner. The hosted unprovisioned command check uses no credentials.
