"""The docs for the ``workspaces`` toolset: the tools that manage workspace backends, recipes,
workspaces, sessions and files (batch 1).

Every doc is written from the handlers in ``primer/toolset/workspaces.py``: the
returns are what the handler returns, and the errors are the ``type`` stamps the
handler answers (the shared CRUD handlers stamp not-found, conflict, forbidden and
storage-error; the access guard answers not-found for a workspace the caller's person
holds no level on and forbidden below the level a tool needs; the session tools stamp
the peer-message refusals of ``primer/session/peer_messages.py``). The three tools the
provider-notes pin tests pin against the 2000-char guard cap (``create_workspace``,
``create_workspace_template``, ``update_workspace_template``) pin the per-provider
notes (which field a provider reads, who may set it, the caps) from the constants
the server enforces, so their texts f-string those constants, and the guard gives
them the 3000-char cap of the style guide's cap rule. Example args validate
against the live args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.model.workspace import (
    DEFAULT_GPU_RESOURCE_NAME,
    DOCKER_RUNTIME_IMAGE,
    MAX_GPU_COUNT,
    MAX_WORKSPACE_CPU_CORES,
    MAX_WORKSPACE_DISK_BYTES,
    MAX_WORKSPACE_MEMORY_BYTES,
)
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc
from primer.workspace.env_names import (
    ENV_NAME_PATTERN,
    MAX_ENV_NAME_LENGTH,
    RUNTIME_TOKEN_ENV_NAMES,
    WORKSPACE_ROOT_ENV_NAME,
)

#: The sentence every tool that names a workspace adds to its ``when``: what the
#: caller's access decides (``primer/session/peer_messages.py``).
_ACCESS = (
    " A workspace you hold no access to answers type=not-found, as an unknown id does; "
    "a level below the one the tool needs answers type=forbidden."
)

_TIB = 2**40
_RUNTIME_TOKEN_NAMES = " and ".join(f"``{name}``" for name in sorted(RUNTIME_TOKEN_ENV_NAMES))

#: The environment variable name rule (lead ruling 17 of plan 08, final):
#: Kubernetes' own pattern, 256 characters, the runtime token's names reserved.
_ENV_NAME_RULE = (
    f"An environment variable name follows Kubernetes' own rule: ``{ENV_NAME_PATTERN}``, at most {MAX_ENV_NAME_LENGTH} characters, and never "
    f"``.``, ``..`` or a name that starts with ``..``; {_RUNTIME_TOKEN_NAMES} are reserved for the runtime's own token, and "
    f"``{WORKSPACE_ROOT_ENV_NAME}`` is reserved for its canonical root (use ``backend.workdir`` instead). "
    "A bad name is ``type=validation-error`` and the message names it (never its value)."
)

#: Where a workspace lives: the three template kinds and the fourth provider kind.
#: A remote machine runs the template's own kind when its report offers it, so
#: the four words stay together in one place (tests pin them in every text).
_KINDS_NOTE = (
    "A workspace lives on Local, Docker, Kubernetes or a remote machine; there the template's kind "
    "must be one the machine offers. "
)

#: Which template field a provider reads, who may set it, and the limits
#: (platform revamp 2026-10, plan 08 task 8): appended to the ``when`` of both
#: template tools. The numbers and names are f-stringed from the constants the
#: server enforces, so a limit that moves moves the text with it.
_PROVIDER_NOTES = (
    _KINDS_NOTE +
    "``backend.kind`` must match the provider's kind (``list_workspace_provider_choices``); Local: no image, no size. "
    "``backend.privileged`` (local, admin-only) runs exec, init and terminal unwrapped; off (default) under the platform sandbox. "
    "Docker: ``backend.image`` runs; ``backend.cpu_cores`` and ``backend.memory_bytes`` size it; no disk setting. "
    f"A custom image must contain the runtime (FROM ``{DOCKER_RUNTIME_IMAGE}``); a runtime silent for 30 seconds fails the create "
    "(REST 503, ``type=backend-error``); the message names the image. "
    "Kubernetes: ``backend.image`` required; ``backend.entrypoint`` optional: with none the pod starts "
    '``["python", "-m", "primer_runtime.server"]``; explicit entrypoint wins, ``backend.args`` is appended. '
    "``resources.cpu_cores`` and ``resources.memory_bytes`` are the pod's requests and limits (old ``cpu_request`` ignored); "
    "``backend.pvc_size`` is the disk. "
    f"The ``gpu`` shape is ``{{count, resource_name}}`` (count 1 to {MAX_GPU_COUNT}). "
    f"The admin-only fields (a non-admin gets ``type=forbidden``; same for updating or deleting a template that holds one) "
    f"are ``backend.privileged``, ``tolerations``, ``service_account_name``, a ``gpu.resource_name`` other than ``{DEFAULT_GPU_RESOURCE_NAME}``, "
    "``extra_mounts``, ``extra_volumes``, ``extra_volume_mounts``, ``pod_overrides``, ``container_security_context_overrides``, a "
    "``secret`` file source. "
    "Kubernetes volume name ``ws`` is platform-owned (the workspace PVC) and cannot appear in ``backend.extra_volumes`` or "
    "``backend.extra_volume_mounts``. "
    "``node_selector``, a ``gpu`` count with the default resource name and ``image_pull_policy`` are open to every user. "
)

#: The template body's validation refusals (the rules the write-time guards and the
#: create-time size checks enforce), shared by both template tools' validation-error
#: error (the caps and names are f-stringed from the constants the server enforces).
_TEMPLATE_VALIDATION = (
    f"a body that is not a valid template (zero or less CPU or memory, a bad ``pvc_size``, a GPU name under ``kubernetes.io/`` or "
    f"``requests.`` refused for everyone, an ``env`` name outside ``{ENV_NAME_PATTERN}``, or above "
    f"{MAX_WORKSPACE_CPU_CORES} cores or {MAX_WORKSPACE_MEMORY_BYTES // _TIB} TiB at create)"
)

DOCS: dict[str, ToolDoc] = {
    "list_workspace_providers": ToolDoc(
        purpose="List the configured WorkspaceProviders with pagination.",
        when=(
            "Use when you need to enumerate the configured workspace backends; not "
            "for fetching one by id (use ``get_workspace_provider``). Admins only."
        ),
        returns=(
            "``items``, ``length``, ``total`` (offset mode) or ``next_cursor`` "
            "(cursor mode) of WorkspaceProvider rows with their discriminated config."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments, a secret field in order_by, or a bad cursor"),
            ToolErrorDoc(type="bad-request", meaning="an unparseable order_by entry"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while listing"),
        ),
        examples=(
            ToolExample(args={"limit": 50, "order_by": ["id:asc"]}, returns="page of WorkspaceProvider rows"),
            ToolExample(args={"order_by": ["id:up"]}, returns="error bad-request: invalid order_by direction 'up' in 'id:up'"),
        ),
    ),
    "get_workspace_provider": ToolDoc(
        purpose="Fetch one WorkspaceProvider by id.",
        when=(
            "Use when you have a provider id and want its full config; not for "
            "listing all of them (use ``list_workspace_providers``). Admins only."
        ),
        returns="the provider row with its discriminated config.",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the id argument is missing or empty"),
            ToolErrorDoc(type="not-found", meaning="no provider with that id"),
        ),
        examples=(
            ToolExample(args={"id": "local-1"}, returns="the WorkspaceProvider row"),
            ToolExample(args={"id": "nope"}, returns="error not-found: WorkspaceProvider 'nope' does not exist"),
        ),
    ),
    "get_remote_machine": ToolDoc(
        purpose="Read whether a remote workspace machine is online and what it reports.",
        when=(
            "Use when a workspace on a remote machine does not answer, or before you make one there; not for a "
            "provider of another kind (use ``get_workspace_provider``) and not for a join token, which an admin "
            "makes in the console. Admins only."
        ),
        returns=(
            "{status, machine_name, last_seen_at, report}. ``status`` is ``never_joined``, ``online`` or ``offline``. "
            "``report`` holds the runner's version, the OS, the kinds of workspace the machine can run (each with the "
            "reason when it cannot) and the ids of its workspaces. A machine that never joined has only ``status`` and "
            "``machine_name``."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the id argument is missing or empty"),
            ToolErrorDoc(type="forbidden", meaning="you are not an admin"),
            ToolErrorDoc(type="not-found", meaning="no provider with that id, or it is not a remote machine"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading"),
        ),
        examples=(
            ToolExample(
                args={"id": "office-pc"},
                returns=(
                    '{"status": "online", "machine_name": "office-pc", '
                    '"last_seen_at": "2026-12-23T09:00:00+00:00", "report": {...}}'
                ),
            ),
            ToolExample(
                args={"id": "local"},
                returns="error not-found: workspace provider 'local' is not a remote machine",
            ),
        ),
    ),
    "create_workspace_provider": ToolDoc(
        purpose="Create a new WorkspaceProvider.",
        when=(
            "Use when registering a new workspace backend; not for changing an "
            "existing provider's config (use ``workspace_providers__update``). A "
            "new provider is private; its use grant is set through the access "
            "tools. Admins only."
        ),
        returns=(
            "the stored provider row. The body is the full WorkspaceProvider schema "
            "with the ``provider`` discriminator and the matching ``config``."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the body is not a valid WorkspaceProvider"),
            ToolErrorDoc(type="conflict", meaning="the id is reserved (the built-in providers)"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while creating"),
        ),
        examples=(
            ToolExample(
                args={"entity": {"id": "local-1", "provider": "local", "config": {"kind": "local"}}},
                returns="the stored provider row",
            ),
            ToolExample(
                args={"entity": {"id": "local", "provider": "local", "config": {"kind": "local"}}},
                returns="error conflict: id 'local' is reserved and cannot be created",
            ),
        ),
    ),
    "delete_workspace_provider": ToolDoc(
        purpose="Delete a WorkspaceProvider by id, dropping its cached backend instance.",
        when=(
            "Use when retiring a configured backend; not for tearing down a "
            "materialised workspace (use ``delete_workspace``). A provider a "
            "template or a workspace still references is refused. Admins only."
        ),
        returns="{deleted: true, id: ...}",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the id argument is missing or empty"),
            ToolErrorDoc(type="forbidden", meaning="the id is reserved (the built-in providers)"),
            ToolErrorDoc(type="not-found", meaning="no provider with that id"),
            ToolErrorDoc(type="conflict", meaning="a template or workspace still references the provider"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while deleting"),
        ),
        examples=(
            ToolExample(args={"id": "local-1"}, returns="{deleted: true, id: 'local-1'}"),
            ToolExample(args={"id": "docker-1"}, returns="error conflict: a template still references this provider"),
        ),
    ),
    "list_workspace_provider_choices": ToolDoc(
        purpose="List the workspace providers you may use, by id, kind and label.",
        when=(
            "Use when you are not an admin and need the id to put in a template's "
            "``provider_id`` (``create_workspace_template``), or to see which kinds "
            "of workspace this deployment offers: ``list_workspace_providers`` is "
            "admin-only because a provider row holds its connection. Not for reading "
            "a provider's configuration (an admin uses ``get_workspace_provider``). "
            "Takes no arguments."
        ),
        returns=(
            "``items`` of ``{id, kind, label, default_image}``, sorted by id. ``kind`` "
            "is ``local``, ``container``, ``kubernetes`` or ``remote``; ``label`` is Local, Docker, "
            "Podman, containerd, Kubernetes or Remote machine; ``default_image`` is the image a "
            "container provider runs when a template names none, null for the other "
            "kinds. A ``remote`` choice also carries ``online`` and ``machine_kinds`` "
            "(its runner's report: which kinds the machine offers right now, and why it "
            "would not offer one that is off); a machine that never joined reads "
            "``machine_kinds=null, online=false``. Never returns a provider's configuration."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="unexpected arguments were sent"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while listing"),
        ),
        examples=(
            ToolExample(
                args={},
                returns=f'{{"items": [{{"id": "docker-1", "kind": "container", "label": "Docker", "default_image": "{DOCKER_RUNTIME_IMAGE}"}}]}}',
            ),
            ToolExample(args={}, returns="error storage-error: the provider store is unavailable"),
        ),
    ),
    "list_workspace_templates": ToolDoc(
        purpose="List the WorkspaceTemplates you may read, with pagination.",
        when=(
            "Use when enumerating available materialisation recipes; not for "
            "fetching one by id (use ``get_workspace_template``)."
        ),
        returns=(
            "``items``, ``length``, ``total`` (offset mode) or ``next_cursor`` "
            "(cursor mode) of WorkspaceTemplate rows."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments, a secret field in order_by, or a bad cursor"),
            ToolErrorDoc(type="bad-request", meaning="an unparseable order_by entry"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while listing"),
        ),
        examples=(
            ToolExample(args={"limit": 10}, returns="page of WorkspaceTemplate rows"),
            ToolExample(args={"order_by": ["created_at:down"]}, returns="error bad-request: invalid order_by direction 'down' in 'created_at:down'"),
        ),
    ),
    "get_workspace_template": ToolDoc(
        purpose="Fetch one WorkspaceTemplate by id.",
        when=(
            "Use when you have a template id and want its recipe; not for listing "
            "all of them (use ``list_workspace_templates``). A template you hold no "
            "access to answers as a missing one."
        ),
        returns="the template row (file-source passwords and env values served masked).",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the id argument is missing or empty"),
            ToolErrorDoc(type="not-found", meaning="no such template, or you hold no access to it"),
        ),
        examples=(
            ToolExample(args={"id": "py-base"}, returns="the WorkspaceTemplate row"),
            ToolExample(args={"id": "nope"}, returns="error not-found: WorkspaceTemplate 'nope' does not exist"),
        ),
    ),
    "delete_workspace_template": ToolDoc(
        purpose="Delete a WorkspaceTemplate by id.",
        when=(
            "Use when retiring a recipe; not for destroying a materialised workspace "
            "(use ``delete_workspace``). Existing workspaces keep their create-time "
            "template snapshot and are unaffected. Needs owner access; a template "
            "that holds admin-only settings is refused to a non-admin, and a "
            "built-in template is never deletable." + _ACCESS
        ),
        returns="{deleted: true, id: ...}",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the id argument is missing or empty"),
            ToolErrorDoc(type="forbidden", meaning="you hold below owner, it holds admin-only settings, or it is a built-in template"),
            ToolErrorDoc(type="not-found", meaning="no such template, or you hold no level on it"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while deleting"),
        ),
        examples=(
            ToolExample(args={"id": "py-base"}, returns="{deleted: true, id: 'py-base'}"),
            ToolExample(args={"id": "local-default"}, returns="error forbidden: id 'local-default' is a reserved workspace_template and cannot be deleted"),
        ),
    ),
    "list_workspaces": ToolDoc(
        purpose="List the persisted Workspace rows you may read, with pagination.",
        when=(
            "Use when enumerating materialised workspaces, or to find the default "
            "workspace (the row with ``is_default: true``; never by its name, which "
            "any workspace may carry); not for fetching one by id (use "
            "``get_workspace``). ``retention`` keeps only ``kept`` or ``throwaway`` "
            "rows; ``q`` is a case-insensitive substring match over ``name`` and "
            "``purpose`` (metacharacters match literally)."
        ),
        returns=(
            "``items``, ``length``, ``total`` (offset mode) or ``next_cursor`` "
            "(cursor mode); each row carries ``is_default``: true for the default "
            "workspace (prime), and ``exec_isolation``: the level a command in it "
            "achieves (null where the platform sandbox does not apply)."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments, a secret field in order_by, or a bad cursor"),
            ToolErrorDoc(type="bad-request", meaning="an unparseable order_by entry"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while listing"),
        ),
        examples=(
            ToolExample(args={"limit": 20}, returns="page of Workspace rows"),
            ToolExample(args={"retention": "kept", "q": "research"}, returns="page of Workspace rows"),
            ToolExample(args={"order_by": ["id:up"]}, returns="error bad-request: invalid order_by direction 'up' in 'id:up'"),
        ),
    ),
    "get_workspace": ToolDoc(
        purpose="Fetch one Workspace row by id.",
        when=(
            "Use when you have a workspace id and want its persisted record; not "
            "for listing all of them (use ``list_workspaces``)." + _ACCESS
        ),
        returns="the Workspace row, with ``is_default``: true for the default workspace (prime), and ``exec_isolation``: the level a command in it achieves (``privileged``, ``sandbox-exec``, ``bwrap``, ``unavailable``; null where the platform sandbox does not apply).",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the id argument is missing or empty"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or you hold no access to it"),
        ),
        examples=(
            ToolExample(args={"id": "ws-1"}, returns="the Workspace row"),
            ToolExample(args={"id": "nope"}, returns="error not-found: Workspace 'nope' does not exist"),
        ),
    ),
    "update_workspace": ToolDoc(
        purpose="Set a Workspace's name, purpose and/or retention (kept or throwaway).",
        when=(
            "Use when labelling a workspace for later reuse, or clearing a label back to null (send it as an "
            "empty string or null). Only the fields you send change; omit a field to leave it as it is. "
            "``retention`` is ``kept`` (a reusable component you curate) or ``throwaway`` (one-off work): a label "
            "for search and judgement, nothing is cleaned up by it. Not for changing anything else on the row: a "
            "workspace's contents move through the files and sessions surfaces. Needs full access on the "
            "workspace." + _ACCESS
        ),
        returns="the updated Workspace row, with ``is_default`` and ``exec_isolation`` as ``get_workspace`` serves them.",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments, or purpose over 500 characters"),
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or you hold no access to it"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the row"),
        ),
        examples=(
            ToolExample(
                args={"id": "ws-1", "purpose": "Investing research", "retention": "kept"},
                returns="the updated Workspace row",
            ),
            ToolExample(args={"id": "nope", "name": "x"}, returns="error not-found: Workspace 'nope' does not exist"),
        ),
    ),
    "delete_workspace": ToolDoc(
        purpose="Destroy a Workspace, freeing both backend resources AND the persisted row.",
        when=(
            "Use when tearing down a live workspace; not for retiring its template "
            "(use ``delete_workspace_template``). Needs owner access. ``type=not-found`` "
            "when the id is unknown; ``type=forbidden`` for the default workspace "
            "(prime), which cannot be deleted." + _ACCESS + " Prime too is another "
            "workspace there, so it answers type=not-found from outside it. While the "
            "delete runs the workspace reads ``phase=terminating``. "
            "``type=backend-error`` when the teardown fails part way (a backend that "
            "is down during it included): the workspace then reads ``phase=failed`` "
            "with a ``failure_reason`` that says the delete did not finish, its open "
            "sessions are ended ``workspace_lost``, and you delete it again to finish. "
            "Only when its backend cannot be resolved at all, or its machine is offline, "
            "is nothing torn down; the phase it had is then put back. An offline machine "
            "answers ``type=backend-error`` naming it, and ``forget: true`` then drops the "
            "workspace and leaves the files on the machine."
        ),
        returns="{deleted: true, id: ...}",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the id argument is missing or empty"),
            ToolErrorDoc(type="forbidden", meaning="you hold below owner, or it is the default workspace (prime)"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or you hold no level on it"),
            ToolErrorDoc(type="backend-error", meaning="the teardown failed part way (phase=failed), or the machine is offline (nothing changed)"),
        ),
        examples=(
            ToolExample(args={"id": "ws-1"}, returns="{deleted: true, id: 'ws-1'}"),
            ToolExample(args={"id": "nope"}, returns="error not-found: the workspace does not exist"),
        ),
    ),
    "create_workspace_session": ToolDoc(
        purpose="Start a session that runs an agent or graph inside a workspace.",
        when=(
            "Use when you need to execute an agent or graph headlessly; poll it with "
            "``get_workspace_session`` and read outputs with ``read_workspace_file``; "
            "stop it with ``cancel_workspace_session``. Give the session a ``name`` that "
            "says its task in a few words, never an id. An agent binding's ``profile_id`` "
            "runs it on another model. ``report_back`` true ends your wait: the new "
            "session messages you when it ends, with its end reason and final answer "
            "(to ``parent_session_id`` when given, else to this session). Needs full "
            "access on the workspace." + _ACCESS
        ),
        returns=(
            "the created session, e.g. {id, status: \"running\"}. ``binding`` is the "
            "agent or graph to run; ``graph_input`` is the graph's input; "
            "``auto_start`` false stores the session without starting it."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments, or the binding/inputs are invalid for the backend"),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "report_back true has no target: no parent_session_id and the "
                    "call is not made from a session"
                ),
            ),
            ToolErrorDoc(type="unavailable", meaning="the session engine is not wired in this deployment"),
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the workspace"),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such workspace, the named agent or graph is missing, or the "
                    "profile is missing or unusable by you"
                ),
            ),
            ToolErrorDoc(type="conflict", meaning="the session could not be created in the current state"),
            ToolErrorDoc(type="backend-error", meaning="the workspace backend failed to start the session"),
        ),
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "binding": {"kind": "agent", "agent_id": "code-reviewer", "profile_id": "prof-fast"},
                    "name": "Summarise the README",
                    "initial_instructions": "Summarise README.md",
                    "auto_start": True,
                },
                returns="the session, on prof-fast, e.g. {id, status: \"running\"}",
            ),
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "binding": {"kind": "agent", "agent_id": "primer"},
                    "base_runbook": "runbooks/plan-a-large-task",
                    "name": "Plan the release cut",
                    "initial_instructions": "Plan the release cut.",
                    "auto_start": True,
                },
                returns="the created session, seeded with the runbook page stored at the head of its base prompt and recorded as its base_runbook",
            ),
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "binding": {"kind": "agent", "agent_id": "code-reviewer"},
                    "name": "Summarise the README",
                    "initial_instructions": "Summarise README.md",
                    "auto_start": True,
                    "report_back": True,
                },
                returns=(
                    "the session; when it ends, this session gets a message naming its end "
                    "reason and its final answer (the new session's row records this session "
                    "as its parent)"
                ),
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "binding": {"kind": "agent"}},
                returns="error validation-error: a binding of kind agent needs its agent_id",
            ),
        ),
    ),
    "cancel_workspace_session": ToolDoc(
        purpose="Hard-cancel a session; it transitions to ended with reason cancelled.",
        when=(
            "Use when you need to stop a run; a created or paused session ends "
            "immediately, a running one is preempted at the next safe point. Not for "
            "a temporary halt (use ``pause_workspace_session``). Needs full access on "
            "the workspace." + _ACCESS
        ),
        returns='the session, now {status: "ended", ended_reason: "cancelled"}.',
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the workspace or session id is missing"),
            ToolErrorDoc(type="unavailable", meaning="the session engine is not wired in this deployment"),
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace or session"),
            ToolErrorDoc(type="conflict", meaning="the session cannot be cancelled in its current state"),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "ses-1"},
                returns='the session, now {status: "ended", ended_reason: "cancelled"}',
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "nope"},
                returns="error not-found: the session does not exist on the workspace",
            ),
        ),
    ),
    "interrupt_workspace_session": ToolDoc(
        purpose="Stop (interrupt) the turn a session is running without ending the session.",
        when=(
            "Use when a running turn should stop but the session should stay alive; "
            "not for ending a session (use ``cancel_workspace_session``: a parent "
            "waiting for a stopped child to END waits on, because the child is still "
            "alive). The answer is the session row, and a success answer alone is NOT "
            "a Stop: ``interrupt_requested: true`` means a Stop was recorded, "
            "``interrupt_requested: false`` means nothing was running and nothing was "
            "recorded (the session was idle, paused or not started). "
            "``type=conflict`` when the session has ended or is parked waiting on an "
            "approval, an answer or a timer (cancel it instead); a session waiting on "
            "tool calls that run as jobs takes the Stop, also when paused, and its "
            "jobs are ended. A session may stop "
            "itself; an autonomous session that does waits until something wakes it, "
            "and a graph session stops between graph events, not at the next model "
            "call. Needs full access on the workspace." + _ACCESS
        ),
        returns="the session row, with ``interrupt_requested`` set to whether a Stop was recorded.",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the workspace or session id is missing"),
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace or session"),
            ToolErrorDoc(type="conflict", meaning="the session has ended or is parked waiting on a gate"),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "ses-1"},
                returns="the session, with {interrupt_requested: true} when a turn was running and the Stop is recorded",
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "nope"},
                returns="error not-found: the session does not exist on the workspace",
            ),
        ),
    ),
    "list_workspace_sessions": ToolDoc(
        purpose="List the sessions on a workspace, paginated.",
        when=(
            "Use when enumerating the agent sessions on a workspace; not for one "
            "session's state (use ``get_workspace_session``). Needs read access on "
            "the workspace." + _ACCESS
        ),
        returns=(
            "``items`` of SessionInfo objects (their lifecycle fields come from the "
            "durable session row), with ``offset``, ``length`` and ``total`` (the "
            "full count)."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or it is not available"),
        ),
        examples=(
            ToolExample(args={"workspace_id": "ws-1"}, returns="page of SessionInfo objects"),
            ToolExample(args={"workspace_id": "nope"}, returns="error not-found: the workspace does not exist"),
        ),
    ),
    "find_sessions": ToolDoc(
        purpose=(
            "Find sessions across the workspaces you can read, by workspace, agent, "
            "state, initiator or the window in which they ended."
        ),
        when=(
            "Use when you manage sessions in OTHER workspaces, as the operator does; "
            "not for listing one workspace's sessions (use "
            "``list_workspace_sessions``). It finds sessions only in the workspaces "
            "your person can read, wherever your session runs; a ``workspace_id`` you "
            "cannot read answers type=not-found. ``ended_after`` (ISO 8601, inclusive) "
            "and ``ended_before`` (ISO 8601, exclusive) read the sessions that ended "
            "inside a window, in newest-first order by end time then id: a stable "
            "order, so two sessions that ended at the same instant are neither "
            "skipped nor repeated across pages, and ``offset`` pages past the first "
            "200. A session with no end time is outside every window; with no time "
            "filter the rows keep their created-time order."
        ),
        returns=(
            "a page of session rows (the full rows, with ``session_state`` and "
            "``parked_event_key``), newest first (by end time when a window is "
            "given)."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments, including a time that is not ISO 8601"),
            ToolErrorDoc(type="not-found", meaning="the named workspace is unknown or you hold no level on it"),
            ToolErrorDoc(type="forbidden", meaning="a level below read is held on the named workspace"),
        ),
        examples=(
            ToolExample(args={"agent_id": "code-reviewer", "limit": 5}, returns="the matching session rows, newest first"),
            ToolExample(args={
                "ended_after": "2026-12-01T00:00:00Z",
                "ended_before": "2026-12-07T00:00:00Z",
                "limit": 100,
            }, returns="the sessions that ended inside the window, newest end time first"),
            ToolExample(args={
                "ended_after": "2026-12-01T00:00:00Z",
                "limit": 200, "offset": 200,
            }, returns="the rows beyond the first 200 of the same window"),
            ToolExample(args={"workspace_id": "nope", "state": "running"}, returns="error not-found: the workspace does not exist"),
        ),
    ),
    "get_workspace_session": ToolDoc(
        purpose="Get one session's state on a workspace.",
        when=(
            "Use when inspecting one session on a workspace; not for listing all of "
            "them (use ``list_workspace_sessions``). Returns ``{info, status}`` where "
            "``info`` is the SessionInfo and ``status`` is the current lifecycle state "
            "(running / waiting / paused / ended); the lifecycle fields "
            "(``status``, ``ended_reason``, ``ended_detail``, ``ended_at``) are the "
            "durable session row's. The answer has no ``session_state`` and no "
            "``parked_event_key``: read them from ``find_sessions`` (the full session "
            "row, any workspace you may read) or, for your own workspace, "
            "``list_my_sessions`` (``state`` and ``parked_on``). Needs read access on "
            "the workspace." + _ACCESS
        ),
        returns="``{info, status}``.",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the workspace or session id is missing"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace or session on it"),
        ),
        examples=(
            ToolExample(args={"workspace_id": "ws-1", "session_id": "sess-1"}, returns="{info, status}"),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "nope"},
                returns="error not-found: Session 'nope' does not exist on workspace 'ws-1'",
            ),
        ),
    ),
    "read_workspace_session_messages": ToolDoc(
        purpose="Read a session's recorded transcript (the messages log).",
        when=(
            "Use when you need what a session said or did, e.g. to poll for its "
            "reply with ``after_seq``; not for its lifecycle state (use "
            "``get_workspace_session``). Never read the session's message log "
            "with ``read_workspace_file``: raw ``.state`` reads are refused unless the "
            "caller is an admin. Needs read access on the workspace." + _ACCESS
        ),
        returns=(
            "``{items, total, offset, limit}``, each item a record ``{seq, kind, "
            "payload, created_at}`` (user_input, assistant_token, tool_call, "
            "tool_result, done, error, ...). ``tail`` returns the most recent records "
            "instead of the oldest."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace or session, or the workspace is not available"),
            ToolErrorDoc(type="unavailable", meaning="the workspace could not serve the log"),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-1", "after_seq": 4},
                returns="{items: [records with seq > 4], total, offset, limit}",
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "nope"},
                returns="error not-found: Session 'nope' does not exist on workspace 'ws-1'",
            ),
        ),
    ),
    "pause_workspace_session": ToolDoc(
        purpose="Pause a session: a running one finishes its current turn and starts no other until resumed; an idle or not yet started one is paused at once.",
        when=(
            "Use when you want to halt a session without ending it; not to resume it "
            "(use ``resume_workspace_session``) and not to stop the turn it is running "
            "(use ``interrupt_workspace_session``). The pause is recorded on the "
            "session row, so the worker running the session sees it whichever process "
            "it is in. The answer is the session row: ``status: \"paused\"`` when it "
            "paused at once; ``pause_requested: true`` on a running one, which then "
            "never runs a turn that has not started and lets a turn in flight finish "
            "(or a Stop cut it short), after which it rests ``paused`` with "
            "``pause_requested: true`` (an autonomous session whose turn ends it still "
            "ends), its messages from triggers, agents and other sessions held until "
            "it is resumed or a person messages it. ``type=conflict`` when the session "
            "has ended, or when its status changed under the call twice (try again). "
            "Needs full access on the workspace." + _ACCESS
        ),
        returns="the session row.",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the workspace or session id is missing"),
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace or session"),
            ToolErrorDoc(type="conflict", meaning="the session has ended, or its status changed under the call twice"),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-1"},
                returns='the session, {status: "paused"} or {status: "running", pause_requested: true}',
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "nope"},
                returns="error not-found: the session does not exist on the workspace",
            ),
        ),
    ),
    "resume_workspace_session": ToolDoc(
        purpose="Start or resume a session: a paused, waiting or never started one goes running and is queued for its next turn.",
        when=(
            "Use when a paused session should go on, or to start one created with "
            "``auto_start: false``; not to pause it (use ``pause_workspace_session``) "
            "and not to send it a message (use ``steer_workspace_session``). The "
            "answer is the session row; a session already running is answered as it "
            "is, with nothing changed. ``type=conflict`` when the session has ended, "
            "or when its status changed under the call twice (try again). Needs full "
            "access on the workspace." + _ACCESS
        ),
        returns="the session row.",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the workspace or session id is missing"),
            ToolErrorDoc(type="unavailable", meaning="the session engine is not wired in this deployment"),
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace or session"),
            ToolErrorDoc(type="conflict", meaning="the session has ended, or its status changed under the call twice"),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-1"},
                returns='the session, now {status: "running"}',
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "nope"},
                returns="error not-found: the session does not exist on the workspace",
            ),
        ),
    ),
    "steer_workspace_session": ToolDoc(
        purpose="Send a user instruction to a session.",
        when=(
            "Use when you want to redirect a session; not to pause or resume it (use "
            "``pause_workspace_session`` / ``resume_workspace_session``) and not to "
            "answer its ask_user unless you are its owner (your "
            "steer to a non-graph session parked on ``ask_user`` answers it; any "
            "other steer queues and never answers). An idle or "
            "ended session starts its next turn with the instruction; a busy one "
            "reads it after its current tool call, not after the turn; a parked or "
            "paused one reads it at its next turn boundary. Returns the session row "
            "plus delivery: woken or queued. From inside a workspace session it is a "
            "message from that session: the target sees a user message that starts "
            "with [from session <your session id> (agent <your agent id>)], and the "
            "limits of message_session apply (see the errors below). With no calling "
            "session the caller must hold full access to the workspace." + _ACCESS
        ),
        returns='the session row plus {delivery: "woken"} or {delivery: "queued"}.',
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the instruction is missing"),
            ToolErrorDoc(type="unavailable", meaning="the session engine is not wired in this deployment"),
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the named or the target's workspace"),
            ToolErrorDoc(type="not-found", meaning="no such session on the workspace, or you hold no access to the target's workspace"),
            ToolErrorDoc(type="hop-limit", meaning="the peer-message chain reached the hop limit (8 by default, PRIMER_MAX_INVOCATION_DEPTH)"),
            ToolErrorDoc(type="rate-limited", meaning="the session already sent 20 messages in the last 10 minutes; the answer carries the retry time"),
            ToolErrorDoc(type="conflict", meaning="an ended session cannot take a message, or the operator cancelled it"),
        ),
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-1",
                    "instruction": "Focus on the failing test first.",
                },
                returns='the session row plus {delivery: "woken"}',
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "nope", "instruction": "Focus on the failing test first."},
                returns="error not-found: the session does not exist on the workspace",
            ),
        ),
    ),
    "restart_workspace_session": ToolDoc(
        purpose=(
            "Re-open an ended session and re-invoke it on the same workspace. Works "
            "for completed and failed sessions (ended_reason set); a cancelled one is "
            "refused by the tools (type=conflict), from a session and with no calling "
            "session alike: only a person's Restart over REST or a person's message "
            "reopens it. Appends an 'invocation N' divider to the same stream and "
            "returns the re-armed session. A session whose last model call failed on a "
            "transport error is NOT ended: it rests (status waiting, last_turn_error "
            "set) and is continued with a new instruction, not restarted."
        ),
        when=(
            "Use when you want to run an ended session again (optionally with new "
            "input) without creating a new one; not to steer a live session or to "
            "continue one that rested after a failed model call (use "
            "``steer_workspace_session``). From inside a workspace session the "
            "restart is a message from that session: input is required, the target "
            "sees the ``message_session`` prefix, and that tool's refusals apply. "
            "With no calling session the caller must hold full access to the "
            "workspace (type=forbidden)."
        ),
        returns="the re-armed session.",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="the ids are missing"),
            ToolErrorDoc(type="unavailable", meaning="the session engine is not wired in this deployment"),
            ToolErrorDoc(type="bad-request", meaning="a restart from a session with no input"),
            ToolErrorDoc(type="forbidden", meaning="you hold below full access to the workspace, or to the target's workspace"),
            ToolErrorDoc(type="not-found", meaning="no such session, or you hold no access to the target's workspace"),
            ToolErrorDoc(type="conflict", meaning="a cancelled session, or one that cannot be re-opened"),
        ),
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-1",
                    "input": "run again with the new config",
                },
                returns='the re-armed session {status: "running"}',
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "nope", "input": "run again"},
                returns="error not-found: the session does not exist on the workspace",
            ),
        ),
    ),
    "list_my_sessions": ToolDoc(
        purpose="List the sessions in your own workspace with their state, so you can pick one to message.",
        when=(
            "Use when you need the ids, agents and states of the other sessions in "
            "your workspace, for example before ``message_session``; not for another "
            "workspace (use ``list_workspace_sessions``) and not for one session's "
            "transcript (use ``read_workspace_session_messages``). Each item says what "
            "a parked session waits on (``parked_on``) and marks your own session "
            "with ``self: true``. Works only inside a workspace session."
        ),
        returns=(
            "{workspace_id, items: [{id, title, agent_id, graph_id, status, state, "
            "turn_status, parked_on, created_by, parent_session_id, last_activity_at, "
            "self}], total}."
        ),
        errors=(
            ToolErrorDoc(type="unsupported-surface", meaning="there is no calling workspace session"),
            ToolErrorDoc(type="validation-error", meaning="a bad state or limit argument"),
            ToolErrorDoc(type="not-found", meaning="your person lost read access to its own workspace since the session started"),
        ),
        examples=(
            ToolExample(
                args={},
                returns="{workspace_id, items: [{id, title, agent_id, graph_id, status, state, turn_status, parked_on, created_by, parent_session_id, last_activity_at, self}], total}",
            ),
            ToolExample(
                args={"state": "running", "limit": 10},
                returns='{workspace_id, items: [{id, title, agent_id, status, state: "running", parked_on, self}], total: 2}',
            ),
            ToolExample(
                args={"state": "bogus", "limit": 10},
                returns="error validation-error: state must be waiting, running, parked or ended",
            ),
        ),
    ),
    "message_session": ToolDoc(
        purpose="Send a message to another session: an idle session starts its next turn with it, a busy one reads it after its current tool call, not after the turn.",
        when=(
            "Use when another session's agent should act on something or learn a "
            "result; not for large outputs (write a file and send its path) and not to "
            "answer a session's ask_user (a message is never an answer). The target "
            "sees a user message that starts with [from session <your session id> "
            "(agent <your agent id>)]. A graph session gets the raw text and restarts "
            "its graph: the message is recorded in its transcript, but the graph never "
            "reads it (a run's input comes only from the stored graph_input). Works "
            "only inside a workspace session."
        ),
        returns=(
            "{message_id, session_id, workspace_id, delivery: \"woken\" or "
            "\"queued\", hops, target_state, target_parked_on, restarts_graph, note}."
        ),
        errors=(
            ToolErrorDoc(type="unsupported-surface", meaning="there is no calling workspace session"),
            ToolErrorDoc(type="unavailable", meaning="the session engine is not wired in this deployment"),
            ToolErrorDoc(type="validation-error", meaning="the text is missing or over 32,000 characters"),
            ToolErrorDoc(type="bad-request", meaning="messaging yourself"),
            ToolErrorDoc(type="not-found", meaning="no such session, or you hold no access to its workspace"),
            ToolErrorDoc(type="forbidden", meaning="you hold less than full access to the target's workspace"),
            ToolErrorDoc(type="hop-limit", meaning="the peer-message chain reached the hop limit (8 by default, PRIMER_MAX_INVOCATION_DEPTH)"),
            ToolErrorDoc(type="rate-limited", meaning="the session already sent 20 messages in the last 10 minutes; the answer carries the retry time"),
            ToolErrorDoc(type="conflict", meaning="mode if_idle and the session is busy, or an ended session that cannot reopen"),
        ),
        examples=(
            ToolExample(
                args={"session_id": "ses-2", "text": "The API spec is in docs/api.md; build the client against it."},
                returns='{message_id, session_id, workspace_id, delivery: "woken", hops: 1, target_state, target_parked_on, restarts_graph, note}',
            ),
            ToolExample(
                args={"session_id": "ses-9", "text": "ping"},
                returns="error not-found: session 'ses-9' does not exist (or you hold no access to its workspace)",
            ),
        ),
    ),
    "list_workspace_files": ToolDoc(
        purpose="List the files in a workspace at a path, with pagination.",
        when=(
            "Use when browsing a workspace's filesystem; not for one entry's metadata "
            "(use ``get_workspace_file_info``) or its bytes (use "
            "``read_workspace_file``). ``recursive: true`` walks the whole tree; on a "
            "very large tree the walk itself is capped for cost - the response then "
            "carries ``truncated: true`` and a ``note``, and ``total`` is a lower "
            "bound, not necessarily the tree's true size. A non-admin's walk never "
            "enters the runtime's ``.state`` / ``.tmp`` trees. Needs read access." + _ACCESS
        ),
        returns=(
            "``items`` of FileEntry objects (path, kind, size_bytes, modified_at), "
            "with ``offset``, ``length``, ``total`` and the requested ``path``."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access, or the path is in a reserved tree and you are not an admin"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or the path does not exist"),
            ToolErrorDoc(type="bad-request", meaning="the path escapes the workspace"),
        ),
        examples=(
            ToolExample(args={"workspace_id": "ws-1", "path": "src", "recursive": True}, returns="the FileEntry objects under src"),
            ToolExample(
                args={"workspace_id": "ws-1", "path": ".state"},
                returns="error forbidden: '.state' is inside the workspace runtime's reserved '.state' tree; only an admin may read it",
            ),
        ),
    ),
    "get_workspace_file_info": ToolDoc(
        purpose="Fetch the FileEntry for a single path (file, dir or symlink).",
        when=(
            "Use when you need one path's metadata (kind, size, mtime); not for "
            "listing a directory (use ``list_workspace_files``) or reading bytes (use "
            "``read_workspace_file``). A path in a reserved tree is refused to "
            "non-admins. Needs read access." + _ACCESS
        ),
        returns="the FileEntry.",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access, or the path is in a reserved tree and you are not an admin"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or the path does not exist"),
            ToolErrorDoc(type="bad-request", meaning="the path escapes the workspace"),
        ),
        examples=(
            ToolExample(args={"workspace_id": "ws-1", "path": "src/main.py"}, returns="the FileEntry"),
            ToolExample(
                args={"workspace_id": "ws-1", "path": "../outside"},
                returns="error bad-request: the path resolves outside the workspace",
            ),
        ),
    ),
    "read_workspace_file": ToolDoc(
        purpose="Read a workspace file's bytes.",
        when=(
            "Use when you need a file's bytes; not for its metadata (use "
            "``get_workspace_file_info``) or to write it (use ``write_workspace_file``). "
            "``encoding=text`` returns UTF-8 decoded content; ``encoding=base64`` "
            "returns the raw bytes as base64 (use this for binaries). A path in a "
            "reserved tree is refused to non-admins. Needs read access." + _ACCESS
        ),
        returns="``{path, encoding, content, size_bytes}``.",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments"),
            ToolErrorDoc(type="bad-request", meaning="an unknown encoding, a file that is not valid UTF-8 in text mode, or a path escape"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access, or the path is in a reserved tree and you are not an admin"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or the file does not exist"),
        ),
        examples=(
            ToolExample(args={"workspace_id": "ws-1", "path": "README.md"}, returns="{path, encoding, content, size_bytes}"),
            ToolExample(
                args={"workspace_id": "ws-1", "path": "logo.png", "encoding": "base64"},
                returns="{path, encoding: \"base64\", content: \"iVBORw...\", size_bytes}",
                note="use base64 for binary files",
            ),
            ToolExample(args={"workspace_id": "ws-1", "path": "nope"}, returns="error not-found: the file does not exist"),
        ),
    ),
    "delete_workspace_file": ToolDoc(
        purpose="Delete a file or empty directory in a workspace.",
        when=(
            "Use when removing one path from a workspace; not for destroying the "
            "whole workspace (use ``delete_workspace``). Refuses to delete the "
            "workspace root or paths inside ``.state`` / ``.tmp`` with "
            "``type=bad-request``. Needs full access." + _ACCESS
        ),
        returns="{deleted: true, path: ...}",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments"),
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or the path does not exist"),
            ToolErrorDoc(type="bad-request", meaning="the path is the workspace root, inside a reserved tree, or escapes the workspace"),
        ),
        examples=(
            ToolExample(args={"workspace_id": "ws-1", "path": "tmp/scratch.txt"}, returns="{deleted: true, path: 'tmp/scratch.txt'}"),
            ToolExample(
                args={"workspace_id": "ws-1", "path": "nope"},
                returns="error not-found: the path does not exist",
            ),
        ),
    ),
    "write_workspace_file": ToolDoc(
        purpose="Replace (or create) a workspace file.",
        when=(
            "Use when creating or overwriting file content; not for reading it (use "
            "``read_workspace_file``). ``encoding=text`` UTF-8 encodes the content; "
            "``encoding=base64`` decodes the content first (invalid base64 is a bad "
            "request). Creates parent directories as needed. Refuses to overwrite a "
            "directory or write inside reserved ``.state`` / ``.tmp`` trees. Needs "
            "full access." + _ACCESS
        ),
        returns="{path, size_bytes}",
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments"),
            ToolErrorDoc(type="bad-request", meaning="an unknown or invalid base64 encoding, overwriting a directory, or a reserved-tree path"),
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace"),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "path": "notes.txt", "content": "hello world"},
                returns="{path: 'notes.txt', size_bytes: 11}",
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "path": ".state/scratch", "content": "x"},
                returns="error bad-request: the reserved .state tree is not writable",
            ),
        ),
    ),
    "get_workspace_log": ToolDoc(
        purpose="Fetch recent commits from the workspace's ``.state`` git repo, newest first.",
        when=(
            "Use when you need the workspace's state-repo history; not for a "
            "session's lifecycle state (use ``get_workspace_session``). Needs read "
            "access." + _ACCESS
        ),
        returns=(
            "``{commits: [CommitInfo, ...]}``: up to ``limit`` recent commits, each "
            "carrying the parsed ``X-Primer-*`` trailers (workspace, session, agent, "
            "op, tool, call) for structured rendering."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or it is not available"),
            ToolErrorDoc(type="backend-error", meaning="the backend could not read the state repo"),
        ),
        examples=(
            ToolExample(args={"workspace_id": "ws-1", "limit": 10}, returns="{commits: [CommitInfo, ...]}"),
            ToolExample(args={"workspace_id": "nope"}, returns="error not-found: the workspace does not exist"),
        ),
    ),
    "workspace_tap": ToolDoc(
        purpose="Drain a workspace's tap events for its in-scope sessions since the last cursor, then advance it.",
        when=(
            "Use when polling a workspace's activity from outside an agent loop (the "
            "request/response analogue of the SSE tap stream). Page with "
            "``next_cursor``; an empty ``events`` with the same ``next_cursor`` means "
            "nothing new. Not for one session's lifecycle state (use "
            "``get_workspace_session``). Needs read access." + _ACCESS
        ),
        returns=(
            "``{events: [TapEvent...], next_cursor}``. Events are user input, "
            "assistant tokens, tool calls and results, and lifecycle events. Resume "
            "the next drain by passing ``next_cursor`` back as ``cursor`` - the "
            "per-event ``cursor`` field is a placeholder, NOT the resume token. "
            "``wait_seconds`` enables a bounded long-poll (at most 30 s) when the "
            "drain would otherwise be empty. A workspace-wide drain that ``limit`` "
            "does not cut stamps a watermark into ``next_cursor``; a later drain skips "
            "ENDED sessions that ended at or before it. Scoped drains (a "
            "``sessions`` filter) never set or rely on it."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="bad arguments"),
            ToolErrorDoc(type="bad-request", meaning="a malformed selector, a LIKE pattern over the cap, or the selector's match budget ran out"),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access on the workspace"),
            ToolErrorDoc(type="not-found", meaning="no such workspace, or it is not available"),
        ),
        examples=(
            ToolExample(args={"workspace_id": "ws-1"}, returns='{events: [...], next_cursor: "<token>"}'),
            ToolExample(
                args={"workspace_id": "ws-1", "selector": {"events": "not a predicate"}},
                returns="error bad-request: invalid selector (the events predicate is not a predicate object)",
            ),
        ),
    ),
    "create_workspace": ToolDoc(
        purpose=(
            "Materialise a new Workspace from a template: the backend builds the live instance and the row is persisted."
        ),
        when=(
            "Use when you need a live sandbox from an existing template; not for defining the recipe (use "
            "``create_workspace_template``). " + _KINDS_NOTE + "The row starts ``phase=pending`` and is usable at once; the health probe turns it "
            "``running`` at its first good probe and ``failed`` after three missed. Needs read access on the "
            "template; you become its owner. ``overrides`` layer env vars / files / init commands on top of the "
            "template. ``overrides.resources`` sizes THIS workspace instead of the template: ``cpu_cores`` and ``memory_bytes`` on "
            f"Kubernetes and Docker, ``disk_bytes`` on Kubernetes only; a Local workspace takes none and Docker refuses "
            "``disk_bytes``: the refusal answers ``type=validation-error``, naming ``overrides.resources.<field>``, and nothing is "
            f"created. A size is positive: at most {MAX_WORKSPACE_CPU_CORES} CPU cores, {MAX_WORKSPACE_MEMORY_BYTES // _TIB} "
            f"TiB of memory and {MAX_WORKSPACE_DISK_BYTES // _TIB} TiB of disk. On Kubernetes ``overrides.env`` reaches the pod itself. "
            + _ENV_NAME_RULE
            + f" Docker runs the template's ``backend.image`` (``{DOCKER_RUNTIME_IMAGE}`` when the template names none); if the runtime "
            "does not answer within 30 seconds the create fails (``type=backend-error``, REST 503) with a message that names the "
            "image, and nothing is left behind. A custom image must contain the runtime: build it "
            f"FROM ``{DOCKER_RUNTIME_IMAGE}``. A template on a Kubernetes provider with ``variant: agent_sandbox`` is "
            "refused (``type=not-implemented``, REST 501); nothing is created."
        ),
        returns="the stored Workspace row (``phase=pending`` at first).",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="bad arguments, a served mask in ``overrides.env``, or a size the backend refuses",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="an unknown template, a template you hold no access to, or its provider gone while materialising",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="an admin-only override field from a non-admin, or below read on the template",
            ),
            ToolErrorDoc(type="conflict", meaning="a workspace with the given ``id`` already exists"),
            ToolErrorDoc(type="not-implemented", meaning="a Kubernetes template with ``variant: agent_sandbox`` (no backend builds it yet)"),
            ToolErrorDoc(
                type="backend-error",
                meaning="the backend refuses the workspace, or its runtime does not answer in time",
            ),
        ),
        examples=(
            ToolExample(args={"template_id": "py-base"}, returns="the stored Workspace row"),
            ToolExample(
                args={
                    "template_id": "k8s-python",
                    "overrides": {"resources": {"cpu_cores": 4, "memory_bytes": 8589934592, "disk_bytes": 21474836480}},
                },
                returns="the stored Workspace row",
                note="sizes this one Kubernetes workspace; on Docker leave out disk_bytes",
            ),
            ToolExample(
                args={"template_id": "no-such-template"},
                returns="error not-found: WorkspaceTemplate 'no-such-template' does not exist",
            ),
        ),
    ),
    "create_workspace_template": ToolDoc(
        purpose="Create a new WorkspaceTemplate: the recipe a workspace is materialised from.",
        when="Use when defining a new recipe to materialise workspaces from; not for materialising one (use ``create_workspace``). "
        + _PROVIDER_NOTES,
        returns="the stored template row (you become its owner)",
        errors=(
            ToolErrorDoc(type="validation-error", meaning=_TEMPLATE_VALIDATION + ", or a served mask sent back"),
            ToolErrorDoc(type="forbidden", meaning="a non-admin who sets an admin-only field"),
            ToolErrorDoc(
                type="not-found", meaning="an unknown or unusable ``provider_id``, an unreadable ``document`` source"
            ),
            ToolErrorDoc(type="conflict", meaning="the id already exists or is a built-in reserved one"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "k8s-gpu",
                        "description": "GPU workspace",
                        "provider_id": "k3s",
                        "backend": {
                            "kind": "kubernetes",
                            "image": DOCKER_RUNTIME_IMAGE,
                            "entrypoint": ["python", "-m", "primer_runtime.server"],
                            "node_selector": {"accelerator": "nvidia"},
                            "gpu": {"count": 1},
                            "image_pull_policy": "IfNotPresent",
                        },
                    }
                },
                returns="the stored template row",
            ),
            ToolExample(
                args={"entity": {"id": "py-base", "provider_id": "local-1", "backend": {"kind": "local"}}},
                returns="error validation-error: the body needs a description",
            ),
        ),
    ),
    "update_workspace_template": ToolDoc(
        purpose="Replace a WorkspaceTemplate row in full: the body is the new recipe.",
        when=(
            "Use when editing a recipe in place; only future creates see it. Secrets are returned masked: send the body you "
            "read back. " + _PROVIDER_NOTES
        ),
        returns="the updated row (``id`` must match the path; sharing kept)",
        errors=(
            ToolErrorDoc(type="validation-error", meaning=_TEMPLATE_VALIDATION + ", or an unrestorable masked value"),
            ToolErrorDoc(type="conflict", meaning="the body ``id`` differs from the path ``id``, or the sharing changed"),
            ToolErrorDoc(
                type="forbidden", meaning="a reserved id, a non-admin on an admin-only field, below full access"
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="an unknown or inaccessible template, an unusable ``provider_id``, an unreadable source",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "k8s-gpu",
                    "entity": {
                        "id": "k8s-gpu",
                        "description": "GPU workspace",
                        "provider_id": "k3s",
                        "backend": {
                            "kind": "kubernetes",
                            "image": DOCKER_RUNTIME_IMAGE,
                            "entrypoint": ["python", "-m", "primer_runtime.server"],
                            "node_selector": {"accelerator": "nvidia"},
                            "gpu": {"count": 1},
                            "image_pull_policy": "IfNotPresent",
                        },
                    },
                },
                returns="the updated row",
            ),
            ToolExample(
                args={"id": "nope", "entity": {"id": "nope", "backend": {"kind": "local"}}},
                returns="error validation-error: the body needs a description and a provider_id",
            ),
        ),
    ),
}
