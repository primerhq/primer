"""Workspace-related Pydantic models.

A workspace is one materialised sandbox: a filesystem root, a shell,
a ``.state/`` git repo, a ``.tmp/`` cache directory, a list of
workspace tools, and a registry of :class:`AgentSession`s currently
running on it.

Models exported:

* :class:`WorkspaceTemplate` -- declarative recipe for materialising a
  workspace. Stored as a ``Document`` in a templates ``Collection``.
* :class:`FileMount` + :class:`FileSource` -- file seeding shape.
* :class:`ResourceLimits` -- backend-enforced bounds (CPU / mem / network / disk).
* :class:`WorkspaceTemplateOverrides` -- per-instantiation tweaks, including
  :class:`WorkspaceResourceOverrides` (a per-workspace CPU / memory / disk size).
* :class:`K8sToleration` + :class:`K8sGpu` -- typed Kubernetes placement fields of
  :class:`KubernetesTemplateConfig`.
* :class:`WorkspaceProviderChoice` / :class:`WorkspaceProviderChoices` -- the id, kind
  and label of a provider, which any signed-in user may list (the provider row is admin-only).
* :class:`RemoteWorkspaceConfig` -- a provider backed by a machine running ``primer-runner``,
  and :class:`MachineKind` -- one backend kind as that runner reports it.
* :class:`FileEntry` -- user-facing file listing entry returned from
  :meth:`Workspace.list_files`.
* ``WORKSPACE_ID_PATTERN`` -- the one rule for caller-supplied workspace ids.

See ``docs/superpowers/specs/2026-05-02-workspace-design.md`` for the
full design.
"""

from __future__ import annotations

import logging
import posixpath
import re
from datetime import datetime
from decimal import Decimal, localcontext
from enum import Enum
from typing import Annotated, Any, ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)
from pydantic import ValidationError as PydanticValidationError

from primer.model.access import Owned, Grantable
from primer.model.common import Describeable, Identifiable, ReferenceAwareSecret, reading_a_stored_row
from primer.model.masked_url import MaskedUserinfoUrl
from primer.secret.placeholders import PLACEHOLDER_RE

_log = logging.getLogger(__name__)


DEFAULT_WORKSPACE_ROOT = "/workspace"
KUBERNETES_WORKSPACE_VOLUME_NAME = "ws"


def validate_workspace_root(value: Any) -> str:
    """Return an absolute canonical POSIX workspace root, or raise ``ValueError``.

    Roots are persisted into runtime configuration and later trusted for file
    and exec operations, so validation is lexical and never normalizes a value
    on the caller's behalf.
    """
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError(
            "workspace root must be a non-empty absolute canonical POSIX path without NUL bytes"
        )
    if (
        not posixpath.isabs(value)
        or value == "/"
        or value.startswith("//")
        or posixpath.normpath(value) != value
    ):
        raise ValueError(
            "workspace root must be an absolute canonical POSIX path other than '/' "
            f"(for example {DEFAULT_WORKSPACE_ROOT!r}); got {value!r}"
        )
    return value


# A workspace id names a directory under the local workspace root
# (``LocalWorkspaceBackend`` joins it to the root), a docker container-name
# suffix and a k8s object-name component, and it becomes the durable row id,
# a ``LocalStateRepo`` workspace id and a git trailer value. It is therefore
# ONE DNS-1123 label: lowercase letters, digits and ``-``, starting and
# ending with a letter or digit, at most 63 characters. No slash or dot
# (no traversal, no nesting), no control character. Lowercase only because
# on a case-insensitive filesystem (a macOS dev machine) ``Proj`` and
# ``proj`` would be two rows over ONE directory - and the rule protects
# NEW ids only: a new ``proj`` can still adopt a legacy ``Proj`` directory.
# k8s label VALUES allow uppercase, ``_`` and ``.``; the lowercase
# requirement comes from the Gateway API hostname (RFC 1123) and the k8s
# object names, which - like docker DNS names - also need no ``_`` and an
# alphanumeric end. The rule matches every id the platform generates
# (the bootstrap default ``primer``; the generated ``ws-<hex>``) and the
# generated ids always pass it; existing rows are NOT re-validated - the
# rule bites on create only. Every workspace-create entry (the REST body,
# the ``create_workspace`` tool args, ``WorkspaceRegistry.materialise``)
# enforces it, and the local backend re-asserts the containment it implies
# as defence in depth.
WORKSPACE_ID_PATTERN = r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"


# The image a Docker template runs when it names none (platform revamp 2026-10, design 14.2): the runtime image this release
# publishes. The release tool moves the tag in every release (``version_variables`` in pyproject.toml).
DOCKER_RUNTIME_IMAGE = "ghcr.io/primerhq/primer-runtime:1.0.1"
# The default before the image was published. Nobody publishes this name: the Docker adapter runs it only where the host
# already has it, and never pulls it.
OLD_DOCKER_RUNTIME_IMAGE = "primer/workspace-runtime:1.1"

# The extended resource a Kubernetes template's ``gpu`` requests when it names none (NVIDIA's device plugin). It is the only GPU
# resource name a role=user caller may write: any other name asks the cluster for some other device-plugin resource (a KVM or
# FUSE device, say), which only an admin may do (lead ruling 15 of plan 08; ``primer.workspace.template_privilege``).
DEFAULT_GPU_RESOURCE_NAME = "nvidia.com/gpu"

# The most one workspace may ask for (lead ruling 17 of plan 08, from the review of #782). 1e308 cores, 10**30 bytes and 10**30
# GPUs were accepted by the models and came back as a generic 500 after the create had been rolled back, when the cluster refused
# the manifest; they are a 422 with the field in ``loc`` now. The numbers are sane maxima, not what any cluster has: a node
# cannot schedule 64 TiB, but a deployment with a bigger machine than these would say so by raising them here.
MAX_WORKSPACE_CPU_CORES = 1024
MAX_WORKSPACE_MEMORY_BYTES = 64 * 2**40    # 64 TiB
MAX_WORKSPACE_DISK_BYTES = 64 * 2**40      # 64 TiB
MAX_GPU_COUNT = 64

# Kubernetes name rules for the template fields that become pod labels, selectors, tolerations, an extended resource name and
# a service account. The patterns are the structure only; a label key and a resource name carry a prefix that is ALSO capped
# at 253 characters, which a regular expression cannot say, so the validators below check it too.
_K8S_NAME = r"[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?"
_K8S_SUBDOMAIN = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?)*"
K8S_LABEL_KEY_PATTERN = rf"^(?:{_K8S_SUBDOMAIN}/)?{_K8S_NAME}$"    # the prefix is also capped at 253 characters
K8S_LABEL_VALUE_PATTERN = rf"^(?:{_K8S_NAME})?$"
K8S_RESOURCE_NAME_PATTERN = rf"^{_K8S_SUBDOMAIN}/{_K8S_NAME}$"     # the prefix is also capped at 253 characters
K8S_SERVICE_ACCOUNT_PATTERN = rf"^{_K8S_SUBDOMAIN}$"               # the whole name is also capped at 253 characters
_K8S_PREFIX_MAX = 253


def _is_k8s_label_key(key: str) -> bool:
    return re.fullmatch(K8S_LABEL_KEY_PATTERN, key) is not None and len(key.rpartition("/")[0]) <= _K8S_PREFIX_MAX


def _is_k8s_label_value(value: str) -> bool:
    return re.fullmatch(K8S_LABEL_VALUE_PATTERN, value) is not None


def _is_k8s_resource_name(name: str) -> bool:
    return re.fullmatch(K8S_RESOURCE_NAME_PATTERN, name) is not None and len(name.rpartition("/")[0]) <= _K8S_PREFIX_MAX


def _is_k8s_reserved_resource_name(name: str) -> bool:
    """Whether the API server refuses ``name`` as an extended (device-plugin) resource of a container.

    The same two tests as Kubernetes' own ``IsExtendedResourceName``: a name with ``kubernetes.io/`` in it is in the native
    namespace, and a ``requests.`` prefix is the quota convention. Either is rejected when the pod is created, which used to
    come back as a generic 500 after the create had been rolled back.
    """
    return "kubernetes.io/" in name or name.startswith("requests.")


# A Kubernetes quantity (``resource.Quantity``): a signed decimal number and at most one suffix, with no space: a binary SI unit (``Ki`` to
# ``Ei``), a decimal SI unit (``m``, ``k``, ``M``, ``G``, ``T``, ``P``, ``E``) or a decimal exponent (``e3``, ``E-2``). ASCII digits only
# (``\d`` would take other scripts' digits, which the API server refuses), and an exponent of at most four digits, so a value such as
# ``1e999999`` is refused as written instead of being raised to its power.
_K8S_QUANTITY_RE = re.compile(
    r"(?P<number>[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))(?P<suffix>Ki|Mi|Gi|Ti|Pi|Ei|[eE][+-]?[0-9]{1,4}|[mkMGTPE])?"
)
_K8S_QUANTITY_SCALE: dict[str, Decimal] = {
    "": Decimal(1),
    "m": Decimal("0.001"),
    "k": Decimal(10**3), "M": Decimal(10**6), "G": Decimal(10**9), "T": Decimal(10**12), "P": Decimal(10**15), "E": Decimal(10**18),
    "Ki": Decimal(2**10), "Mi": Decimal(2**20), "Gi": Decimal(2**30), "Ti": Decimal(2**40), "Pi": Decimal(2**50), "Ei": Decimal(2**60),
}


def parse_k8s_quantity(value: str) -> Decimal | None:
    """The amount a Kubernetes quantity names (``10Gi`` is ``10 * 2**30``), or ``None`` when ``value`` is not one (``10 Gi``, ``lots``).

    A known unit is looked up first, so ``Ei`` (exbibytes) is a unit and only ``e3`` / ``E-2`` is an exponent (the review of #869,
    F2: ``Ei`` used to be read as an exponent and raised). The arithmetic is exact: it runs with enough precision for every digit of
    the number, so a value a hair above a cap is not rounded down onto it.
    """
    match = _K8S_QUANTITY_RE.fullmatch(value)
    if match is None:
        return None
    digits = match["number"]
    suffix = match["suffix"] or ""
    with localcontext() as exact:
        exact.prec = len(digits) + 40
        number = Decimal(digits)
        scale = _K8S_QUANTITY_SCALE.get(suffix)
        if scale is not None:
            return number * scale
        return number.scaleb(int(suffix[1:]))       # the regular expression admits no other suffix than an exponent here


def disk_quantity_problem(value: str) -> str | None:
    """What is wrong with ``value`` as a workspace's disk (a Kubernetes PVC request), or ``None`` when nothing is.

    A disk is a Kubernetes quantity of more than zero bytes and at most :data:`MAX_WORKSPACE_DISK_BYTES` (lead ruling 17). The answer is a
    phrase that follows "is" (``pvc_size '10 Gi' is not a Kubernetes quantity ...``), so the model and the create-time check
    (``primer.workspace.size_overrides``) say the same thing.
    """
    try:
        amount = parse_k8s_quantity(value)
    except (ArithmeticError, ValueError):     # never a 500: whatever the parser cannot read is not a quantity
        amount = None
    if amount is None:
        return "not a Kubernetes quantity: write a number and an optional unit with no space, for example 10Gi, 500Mi or 1Ti"
    if amount <= 0:
        return "not more than zero"
    if amount > MAX_WORKSPACE_DISK_BYTES:
        return f"more than the {MAX_WORKSPACE_DISK_BYTES // 2**40} TiB a workspace may have"
    return None


def _positive_unless_stored(value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo) -> Any:
    """Run a size field's own validation, ``gt=0`` included, and let a STORED row's value that fails only ``gt=0`` through.

    A template size of zero or less was accepted until the G5 audit (the backend then made of it what it did: Docker's unlimited, a pod spec
    the API server refuses). A request may no longer write one (a 422 naming the field), but a row stored before still loads
    (:func:`~primer.model.common.reading_a_stored_row`), and the workspace create refuses the size it holds
    (``primer.workspace.size_overrides.refuse_oversized_template_sizes``). A value that fails for any other reason fails as before.
    """
    try:
        return handler(value)
    except PydanticValidationError as exc:
        if reading_a_stored_row(info) and all(error["type"] == "greater_than" for error in exc.errors()):
            return value
        raise


# ===========================================================================
# File mounts (discriminated union over source kinds)
# ===========================================================================


class _InlineSource(BaseModel):
    """File content supplied inline as a string."""

    kind: Literal["inline"] = Field(
        default="inline",
        description="Discriminator tag identifying this as an inline source.",
    )
    content: str = Field(
        ...,
        description="Verbatim file content.",
    )


class _UrlSource(BaseModel):
    """File content fetched from an HTTP(S) URL at materialisation."""

    kind: Literal["url"] = Field(
        default="url",
        description="Discriminator tag identifying this as a URL source.",
    )
    url: MaskedUserinfoUrl = Field(
        ...,
        description=(
            "HTTP(S) URL to fetch the content from. It may carry ``user:password@`` (a private file host): the fetch sends it as Basic auth, and every served copy of the "
            "template (API responses, tool results) shows ``user:**********@`` instead. A PUT of the served body keeps the stored password: for an admin when the scheme, "
            "host, port and user are unchanged, for anyone else only when the whole URL is unchanged (any other change that carries the mask is a 422)."
        ),
    )
    sha256: str | None = Field(
        default=None,
        description="Optional SHA-256 of the expected content for integrity verification.",
    )


class _DocumentSource(BaseModel):
    """File content sourced from a Document in a Collection."""

    kind: Literal["document"] = Field(
        default="document",
        description="Discriminator tag identifying this as a Document source.",
    )
    collection_id: str = Field(
        ...,
        min_length=1,
        description="Collection holding the source Document.",
    )
    document_id: str = Field(
        ...,
        min_length=1,
        description="Document id within the collection.",
    )


class _SecretSource(BaseModel):
    """File content sourced from the host secret store."""

    kind: Literal["secret"] = Field(
        default="secret",
        description="Discriminator tag identifying this as a secret-store reference.",
    )
    name: str = Field(
        ...,
        min_length=1,
        description="Reference into the host secret store.",
    )


FileSource = Annotated[
    _InlineSource | _UrlSource | _DocumentSource | _SecretSource,
    Field(discriminator="kind"),
]
"""Type alias: where a :class:`FileMount`'s content comes from.

Discriminated by the ``kind`` field so Pydantic can parse the source
from an untyped dict (e.g. JSON loaded from a template document)
without ambiguity.
"""


class FileMount(BaseModel):
    """One file to seed into the workspace at materialisation."""

    path: str = Field(
        ...,
        min_length=1,
        description="Destination path inside the workspace (relative to the workspace root).",
    )
    source: FileSource = Field(
        ...,
        description="Where the file content comes from.",
    )
    mode: str | None = Field(
        default=None,
        description="Octal mode string (e.g. '0755'). When None, backends use 0644.",
    )


# ===========================================================================
# Resource limits
# ===========================================================================


class ResourceLimits(BaseModel):
    """Backend-enforced bounds on a workspace.

    None means "no limit" for that dimension; the backend SHOULD
    enforce limits where it can (cgroups / Docker resource flags /
    etc.). Backends that cannot enforce a particular bound MAY emit a
    startup warning but MUST NOT fail to materialise a workspace
    purely because they cannot enforce one.
    """

    cpu_cores: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Maximum CPU cores, more than zero. None = no limit. Kubernetes requests and limits. "
            "Docker reads backend.cpu_cores / backend.memory_bytes; Local ignores it."
        ),
    )
    memory_bytes: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Maximum resident memory in bytes, more than zero. None = no limit. Kubernetes requests and limits. "
            "Docker reads backend.cpu_cores / backend.memory_bytes; Local ignores it."
        ),
    )
    network: Literal["none", "egress", "full"] = Field(
        default="egress",
        description=(
            "Ignored: no backend applies a network mode (the Local backend only logs a warning when it is not "
            "'egress'). Kept so rows written before the 2026-10 revamp load."
        ),
    )
    disk_bytes: int | None = Field(
        default=None,
        description=(
            "Ignored: no backend enforces a disk bound from the template (the Local backend only logs a warning). "
            "A Kubernetes disk size is backend.pvc_size, or overrides.resources.disk_bytes for one workspace. "
            "Kept so rows written before the 2026-10 revamp load."
        ),
    )

    @field_validator("cpu_cores", "memory_bytes", mode="wrap")
    @classmethod
    def _sizes_are_positive(cls, value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo) -> Any:
        return _positive_unless_stored(value, handler, info)


# ===========================================================================
# Volume mounts (used by container/k8s template configs)
# ===========================================================================


class VolumeMount(BaseModel):
    """Extra volume to mount into a sandbox.

    The ``source`` field is backend-interpreted: host path for Container,
    named PVC for K8s, etc.
    """

    source: str = Field(..., min_length=1)
    target: str = Field(..., min_length=1)
    read_only: bool = False


# ===========================================================================
# State-repo shared types (used by ABC + every concrete StateRepo impl)
# ===========================================================================


Op = Literal[
    "attach",
    "message",
    "user_instruction",
    "tool_call",
    "tool_result",
    "memory_write",
    "todo_update",
    "status_change",
    "rename",
]
"""Allowed values of the ``op`` trailer on state-repo commits."""


class CommitFile(BaseModel):
    """One file touched by a state-repo commit, with its line delta.

    Carries counts only, never content: this is what a history LIST needs
    (a row per file with ``+n/-m``). The actual patch comes from
    ``GET /v1/workspaces/{wid}/commit/{sha}``, fetched per commit when a
    reader opens one, so listing 500 commits never means listing 500 diffs.
    """

    model_config = ConfigDict(extra="forbid")

    path: str = Field(..., min_length=1, description="Path relative to the .state/ repo root.")
    additions: int = Field(
        default=0,
        ge=0,
        description="Lines added. Always 0 for a binary file -- see ``binary``.",
    )
    deletions: int = Field(
        default=0,
        ge=0,
        description="Lines removed. Always 0 for a binary file -- see ``binary``.",
    )
    binary: bool = Field(
        default=False,
        description=(
            "True when git reported '-' instead of counts, i.e. a non-text "
            "blob. Distinguishes 'no line changes' from 'lines are not a "
            "meaningful unit here', which a bare 0/0 would conflate."
        ),
    )


class CommitInfo(BaseModel):
    """One commit in the state repo, with trailers parsed.

    Returned from :meth:`primer.int.workspace.Workspace.log` and from
    every concrete ``StateRepo.history`` implementation. Lives in the
    model layer so both the ABC and the concrete impls depend on the
    model rather than on each other.
    """

    sha: str = Field(..., description="Full 40-character commit SHA.")
    subject: str = Field(..., description="Commit message subject line.")
    committed_at: datetime = Field(..., description="Committer timestamp (UTC).")
    workspace_id: str | None = Field(
        default=None,
        description="Value of the X-Primer-Workspace trailer, if present.",
    )
    session_id: str | None = Field(
        default=None,
        description="Value of the X-Primer-Session trailer, if present.",
    )
    agent_id: str | None = Field(
        default=None,
        description="Value of the X-Primer-Agent trailer, if present.",
    )
    op: str | None = Field(
        default=None,
        description="Value of the X-Primer-Op trailer, if present.",
    )
    tool: str | None = Field(
        default=None,
        description="Value of the X-Primer-Tool trailer, if present.",
    )
    call_id: str | None = Field(
        default=None,
        description="Value of the X-Primer-Call trailer, if present.",
    )
    files: list[CommitFile] | None = Field(
        default=None,
        description=(
            "Files touched by this commit, with line deltas. Populated only "
            "when the caller asks for it (``history(with_files=True)`` / "
            "``GET .../log?with_files=1``) AND the backend can supply it. "
            "``None`` means 'not requested, or this backend cannot tell you' "
            "-- which is deliberately distinct from ``[]``, an empty commit "
            "that genuinely touched no files. A consumer that renders a file "
            "count must not read None as zero."
        ),
    )


# ===========================================================================
# Per-backend template configs (discriminated by ``kind``)
# ===========================================================================


class LocalTemplateConfig(BaseModel):
    """Local-backend template config."""

    kind: Literal["local"] = "local"
    privileged: bool = Field(
        default=False,
        description=(
            "Admin-only (spec 2026-12-09-sandboxed-workspace-exec, 5.3): when true the workspace's exec, init and "
            "terminal commands run unwrapped, exactly as before the sandbox; when false (default) they run under the "
            "platform sandbox (spec section 5.2). A non-admin cannot set it, and a template that holds it is "
            "admin-only to update and delete (primer.workspace.template_privilege)."
        ),
    )


class ContainerMount(BaseModel):
    """Host → container mount declaration (template-owned)."""

    model_config = ConfigDict(extra="forbid")
    host: str = Field(..., description="Path on the host (provider's runtime).")
    container: str = Field(..., description="Mount point inside the container.")
    readonly: bool = Field(default=False, description="Mount read-only.")


class ContainerNetworkConfig(BaseModel):
    """Container network policy.

    Ignored: no backend applies it (the Docker adapter never read it). It is kept on the
    model so rows written before the 2026-10 revamp load, and ``ContainerTemplateConfig.network``
    says so. ``egress`` was meant to toggle whether the workspace can reach outside the
    provider's network.
    """

    model_config = ConfigDict(extra="forbid")
    egress: Literal["allow_all", "deny_all"] | None = Field(
        default=None,
        description=(
            "allow_all → default bridge (internet reachable); "
            "deny_all → docker --internal network (workspace-internal only); "
            "null → runtime default."
        ),
    )


class ContainerTemplateConfig(BaseModel):
    """Container template variant: owns image, cpu/mem and mounts.

    Image is expected to derive from a primer-runtime base; the platform
    reaches the runtime via WSSandbox + RuntimeClient (Phase 5/6 work).
    When a template names no image it is :data:`DOCKER_RUNTIME_IMAGE`.
    """

    model_config = ConfigDict(extra="forbid")
    kind: Literal["container"] = Field(
        default="container",
        description="Discriminator tag identifying this as container-template config.",
    )
    image: str = Field(
        default=DOCKER_RUNTIME_IMAGE,
        description=(
            "OCI image; must contain the primer workspace runtime (build a custom one FROM the default image). "
            "Defaults to the primer-runtime image published for this release."
        ),
    )
    entrypoint: list[str] | None = Field(
        default=None,
        description=(
            "Ignored: the Docker adapter always starts the runtime image's own server. "
            "Kept so rows written before the 2026-10 revamp load."
        ),
    )
    user: str | None = Field(
        default=None,
        description="uid:gid override; null = image default.",
    )
    workdir: str = Field(
        default=DEFAULT_WORKSPACE_ROOT,
        description="Absolute canonical POSIX workspace root inside the container; cannot be '/'.",
    )
    cpu_cores: float | None = Field(
        default=None,
        gt=0,
        description=(
            "docker --cpus value, more than zero; null = unlimited. overrides.resources.cpu_cores replaces it for one workspace."
        ),
    )
    memory_bytes: int | None = Field(
        default=None,
        gt=0,
        description=(
            "docker --memory value in bytes, more than zero; null = unlimited. overrides.resources.memory_bytes replaces it "
            "for one workspace."
        ),
    )
    extra_mounts: list[ContainerMount] = Field(
        default_factory=list,
        description="Optional additional host mounts (operator opt-in). Admin only.",
    )
    network: ContainerNetworkConfig | None = Field(
        default=None,
        description=(
            "Ignored: the container backend never applied a network policy. "
            "Kept so rows written before the 2026-10 revamp load."
        ),
    )

    @field_validator("cpu_cores", "memory_bytes", mode="wrap")
    @classmethod
    def _sizes_are_positive(cls, value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo) -> Any:
        return _positive_unless_stored(value, handler, info)

    @field_validator("workdir", mode="before")
    @classmethod
    def _workdir_is_a_workspace_root(cls, value: Any, info: ValidationInfo) -> Any:
        if reading_a_stored_row(info):
            return value
        return validate_workspace_root(value)


class K8sVolume(BaseModel):
    """K8s Volume spec; passthrough to k8s. Forbidden 'name' must be present;
    other fields (configMap/secret/emptyDir/etc.) are validated by k8s itself."""
    model_config = ConfigDict(extra="allow")
    name: str = Field(
        description="Volume name. The name 'ws' is reserved for the platform workspace PVC.",
    )


class K8sVolumeMount(BaseModel):
    """K8s VolumeMount spec; passthrough. `name` + `mountPath` required."""
    model_config = ConfigDict(extra="allow")
    name: str = Field(
        description="Volume name to mount. The name 'ws' is reserved for the platform workspace PVC.",
    )
    mountPath: str
    readOnly: bool | None = None


def validate_kubernetes_workspace_volume_identity(
    extra_volumes: list[K8sVolume],
    extra_volume_mounts: list[K8sVolumeMount],
) -> None:
    """Refuse extras that reuse the platform-owned workspace PVC identity."""
    fields = []
    if any(volume.name == KUBERNETES_WORKSPACE_VOLUME_NAME for volume in extra_volumes):
        fields.append("extra_volumes")
    if any(mount.name == KUBERNETES_WORKSPACE_VOLUME_NAME for mount in extra_volume_mounts):
        fields.append("extra_volume_mounts")
    if fields:
        locations = " and ".join(f"backend.{field}" for field in fields)
        raise ValueError(
            f"Kubernetes volume name {KUBERNETES_WORKSPACE_VOLUME_NAME!r} is reserved for the platform workspace PVC; "
            f"remove entries named {KUBERNETES_WORKSPACE_VOLUME_NAME!r} from {locations}"
        )


class K8sToleration(BaseModel):
    """One pod toleration (platform revamp 2026-10), written to ``spec.tolerations`` by the manifest builder.

    The two rules Kubernetes itself enforces: ``Exists`` takes no value, and a toleration with no key must use
    ``Exists`` (it then matches every taint). ``key`` and ``value`` are label-shaped.
    """

    model_config = ConfigDict(extra="forbid")
    key: str | None = Field(
        default=None,
        description="Taint key to tolerate; null (with operator Exists) tolerates every taint.",
    )
    operator: Literal["Equal", "Exists"] = Field(
        default="Equal",
        description="Equal compares the value; Exists matches any value, so no value may be set.",
    )
    value: str | None = Field(
        default=None,
        description="Taint value to match with the Equal operator; must be empty with Exists.",
    )
    effect: Literal["NoSchedule", "PreferNoSchedule", "NoExecute"] | None = Field(
        default=None,
        description="Taint effect to tolerate; null tolerates every effect.",
    )

    @field_validator("key")
    @classmethod
    def _key_is_a_label_key(cls, value: str | None) -> str | None:
        if value is not None and not _is_k8s_label_key(value):
            raise ValueError(
                f"toleration key {value!r} is not a valid Kubernetes label key: use an optional lowercase DNS "
                "prefix and '/', then a name of letters, digits, '-', '_' or '.' (at most 63, starting and "
                "ending with a letter or digit); leave the key out to tolerate every taint"
            )
        return value

    @field_validator("value")
    @classmethod
    def _value_is_a_label_value(cls, value: str | None) -> str | None:
        if value is not None and not _is_k8s_label_value(value):
            raise ValueError(
                f"toleration value {value!r} is not a valid Kubernetes label value: use letters, digits, "
                "'-', '_' or '.' (at most 63, starting and ending with a letter or digit), or leave it empty"
            )
        return value

    @model_validator(mode="after")
    def _operator_rules(self) -> "K8sToleration":
        if self.operator == "Exists" and self.value:
            raise ValueError("a toleration with the Exists operator takes no value")
        if not self.key and self.operator != "Exists":
            raise ValueError("a toleration without a key must use the Exists operator")
        return self


class K8sGpu(BaseModel):
    """GPUs for the workspace container (platform revamp 2026-10).

    The manifest builder adds ``{resource_name: str(count)}`` to the container's resource requests and limits (an
    extended resource has to be requested and limited at the same value).
    """

    model_config = ConfigDict(extra="forbid")
    count: int = Field(
        ..., ge=1, le=MAX_GPU_COUNT, description=f"How many GPUs to request (at least 1, at most {MAX_GPU_COUNT}).",
    )
    resource_name: str = Field(
        default=DEFAULT_GPU_RESOURCE_NAME,
        pattern=K8S_RESOURCE_NAME_PATTERN,
        description=(
            "The extended resource name the cluster's device plugin advertises, for example amd.com/gpu. Admin only unless "
            f"it is the default, {DEFAULT_GPU_RESOURCE_NAME}: any other name asks the cluster for some other device-plugin "
            "resource. Names under kubernetes.io/ and names that start with requests. are refused, as the API server refuses them."
        ),
    )

    @field_validator("resource_name", mode="before")
    @classmethod
    def _resource_name_is_domain_and_name(cls, value: Any) -> Any:
        # Runs before the pattern check so the message says what the name is, not the regular expression; it also
        # caps the domain at 253 characters, which the pattern cannot.
        if isinstance(value, str) and not _is_k8s_resource_name(value):
            raise ValueError(
                f"GPU resource name {value!r} is not a valid Kubernetes extended resource name: "
                f"use <domain>/<name>, for example {DEFAULT_GPU_RESOURCE_NAME} (the domain at most 253 characters)"
            )
        if isinstance(value, str) and _is_k8s_reserved_resource_name(value):
            raise ValueError(
                f"GPU resource name {value!r} is reserved by Kubernetes: a container cannot request a name under kubernetes.io/ "
                "or one that starts with requests. (the API server refuses it); use the device plugin's own domain, "
                f"for example {DEFAULT_GPU_RESOURCE_NAME}"
            )
        return value


class KubernetesTemplateConfig(BaseModel):
    """K8s template variant — system variant. agent_sandbox variant is reserved.

    Image is expected to derive from a primer-runtime base; runtime
    reachability is configured on the workspace *provider*, not the
    template (see KubernetesWorkspaceConfig.reachability).

    The size is ``WorkspaceTemplate.resources`` (requests = limits) and ``pvc_size``. The five placement fields
    (``node_selector``, ``tolerations``, ``gpu``, ``service_account_name``, ``image_pull_policy``) are typed here and
    written by the manifest builder; ``pod_overrides`` still cannot set them. ``tolerations`` and
    ``service_account_name`` are admin-only, and so is a ``gpu.resource_name`` other than the default
    (``primer.workspace.template_privilege``). The CPU and memory request and
    limit strings, ``network_policy_name`` and ``container_security_context_overrides`` are not applied; they stay so
    that rows written before the 2026-10 revamp load.
    """
    model_config = ConfigDict(extra="forbid")
    kind: Literal["kubernetes"] = Field(
        default="kubernetes",
        description="Discriminator tag identifying this as k8s-template config.",
    )
    image: str = Field(
        ...,
        description="OCI image; primer-runtime derivative.",
    )
    entrypoint: list[str] | None = Field(default=None)
    args: list[str] | None = Field(default=None)
    workdir: str = Field(
        default=DEFAULT_WORKSPACE_ROOT,
        description="Absolute canonical POSIX workspace root inside the pod; cannot be '/'.",
    )

    cpu_request: str | None = Field(
        default=None,
        description=(
            "Ignored: the pod's CPU comes from the template's resources.cpu_cores (requests = limits). "
            "Kept so rows written before the 2026-10 revamp load."
        ),
    )
    cpu_limit: str | None = Field(
        default=None,
        description=(
            "Ignored: the pod's CPU comes from the template's resources.cpu_cores (requests = limits). "
            "Kept so rows written before the 2026-10 revamp load."
        ),
    )
    memory_request: str | None = Field(
        default=None,
        description=(
            "Ignored: the pod's memory comes from the template's resources.memory_bytes (requests = limits). "
            "Kept so rows written before the 2026-10 revamp load."
        ),
    )
    memory_limit: str | None = Field(
        default=None,
        description=(
            "Ignored: the pod's memory comes from the template's resources.memory_bytes (requests = limits). "
            "Kept so rows written before the 2026-10 revamp load."
        ),
    )

    pvc_size: str = Field(
        default="10Gi",
        description=(
            "The workspace's disk: the PVC size declared on the StatefulSet's volumeClaimTemplates. A Kubernetes quantity "
            "with no space (10Gi, 500Mi, 1Ti), more than zero and at most 64 TiB. overrides.resources.disk_bytes replaces it "
            "for one workspace."
        ),
    )
    pvc_access_modes: list[Literal["ReadWriteOnce", "ReadWriteMany"]] = Field(
        default_factory=lambda: ["ReadWriteOnce"],
    )
    storage_class: str | None = Field(
        default=None,
        description="StorageClass name; null = cluster default.",
    )

    extra_volumes: list[K8sVolume] = Field(
        default_factory=list,
        description="Additional pod volumes. The name 'ws' is reserved for the platform workspace PVC.",
    )
    extra_volume_mounts: list[K8sVolumeMount] = Field(
        default_factory=list,
        description="Additional workspace-container volume mounts. The name 'ws' is reserved for the platform workspace PVC.",
    )

    network_policy_name: str | None = Field(
        default=None,
        description=(
            "Ignored: the manifest never applied it. Kept so rows written before the 2026-10 revamp load."
        ),
    )

    pod_overrides: dict | None = Field(
        default=None,
        description="Deep-merged into PodSpec at manifest build time.",
    )
    container_security_context_overrides: dict | None = Field(
        default=None,
        description="Not applied; any non-empty value is refused.",
    )

    node_selector: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Kubernetes only: the pod's nodeSelector, label key to label value. Any user may set it. "
            "Every key and value must be a valid Kubernetes label key and value."
        ),
    )
    tolerations: list[K8sToleration] = Field(
        default_factory=list,
        description=(
            "Kubernetes only: the pod's tolerations. Admin only: a toleration lets the pod run on tainted "
            "nodes, which the cluster keeps for its own workloads."
        ),
    )
    gpu: K8sGpu | None = Field(
        default=None,
        description=(
            "Kubernetes only: GPUs for the container, requested and limited as <resource_name>: <count>. "
            f"Any user may set the count with the default resource name ({DEFAULT_GPU_RESOURCE_NAME}); naming another "
            "resource is admin-only (see resource_name). null = no GPU."
        ),
    )
    service_account_name: str | None = Field(
        default=None,
        pattern=K8S_SERVICE_ACCOUNT_PATTERN,
        max_length=253,
        description=(
            "Kubernetes only: the pod's serviceAccountName. Admin only: the account's token and permissions "
            "reach the workspace. null = the namespace's default account."
        ),
    )
    image_pull_policy: Literal["Always", "IfNotPresent", "Never"] | None = Field(
        default=None,
        description=(
            "Kubernetes only: the container's imagePullPolicy. Any user may set it. "
            "null = the cluster's default for the image tag."
        ),
    )

    @field_validator("service_account_name", mode="before")
    @classmethod
    def _service_account_is_a_dns_name(cls, value: Any) -> Any:
        # Runs before the pattern check so the message says what the name is, not the regular expression.
        if isinstance(value, str) and (len(value) > 253 or re.fullmatch(K8S_SERVICE_ACCOUNT_PATTERN, value) is None):
            raise ValueError(
                f"service account name {value!r} is not valid: use lowercase letters, digits, '-' and '.', "
                "starting and ending with a letter or digit (at most 253 characters)"
            )
        return value

    @field_validator("workdir", mode="before")
    @classmethod
    def _workdir_is_a_workspace_root(cls, value: Any, info: ValidationInfo) -> Any:
        if reading_a_stored_row(info):
            return value
        return validate_workspace_root(value)

    @model_validator(mode="after")
    def _workspace_volume_identity_is_reserved(self, info: ValidationInfo) -> "KubernetesTemplateConfig":
        if not reading_a_stored_row(info):
            validate_kubernetes_workspace_volume_identity(
                self.extra_volumes,
                self.extra_volume_mounts,
            )
        return self

    @field_validator("pvc_size")
    @classmethod
    def _pvc_size_is_a_disk_quantity(cls, value: str, info: ValidationInfo) -> str:
        # Free text until the G5 audit: '10 Gi', 'lots', '-5Gi' and '1000Pi' were stored and reached the cluster, which refused them
        # late (a generic 500 after the rollback) or never bound the claim. A row stored before still loads (read path tolerant); the
        # workspace create refuses its disk (primer.workspace.size_overrides.refuse_oversized_template_sizes).
        if reading_a_stored_row(info):
            return value
        problem = disk_quantity_problem(value)
        if problem is not None:
            raise ValueError(f"pvc_size {value!r} is {problem}")
        return value

    @field_validator("node_selector")
    @classmethod
    def _node_selector_is_label_shaped(cls, value: dict[str, str]) -> dict[str, str]:
        for key, label in value.items():
            if not _is_k8s_label_key(key):
                raise ValueError(
                    f"node_selector key {key!r} is not a valid Kubernetes label key: use an optional lowercase "
                    "DNS prefix and '/', then a name of letters, digits, '-', '_' or '.' (at most 63, "
                    "starting and ending with a letter or digit)"
                )
            if not _is_k8s_label_value(label):
                raise ValueError(
                    f"node_selector value {label!r} for key {key!r} is not a valid Kubernetes label value: use "
                    "letters, digits, '-', '_' or '.' (at most 63, starting and ending with a letter or "
                    "digit), or leave it empty"
                )
        return value


WorkspaceTemplateBackendConfig = Annotated[
    LocalTemplateConfig | ContainerTemplateConfig | KubernetesTemplateConfig,
    Field(discriminator="kind"),
]


# ===========================================================================
# Workspace template
# ===========================================================================


class WorkspaceTemplate(Owned, Describeable):
    """Declarative recipe for materialising a workspace.

    Stored in a ``workspace_templates`` :class:`Collection`. One
    template can provision many workspaces; each instantiation MAY
    override individual fields (env additions, extra files) at create
    time via :class:`WorkspaceTemplateOverrides`.

    Templates do NOT carry backend-specific connection details (image
    reference, root path, etc.). Instead they reference a configured
    :class:`WorkspaceProvider` by id; the provider supplies the
    backend-specific configuration, the template supplies the
    declarative materialisation recipe.
    """

    _id_prefix: ClassVar[str] = "workspace-template"

    provider_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Identifier of the WorkspaceProvider that should materialise "
            "this template. Resolved at workspace-creation time; not "
            "validated here -- the runtime is responsible for matching "
            "the template against a configured provider."
        ),
    )
    backend: WorkspaceTemplateBackendConfig = Field(
        default_factory=lambda: LocalTemplateConfig(),
        description=(
            "Per-backend recipe fields. Must match the provider type "
            "the template targets."
        ),
    )
    files: list[FileMount] = Field(
        default_factory=list,
        description="Files to seed into the workspace at materialisation time.",
    )
    env: dict[str, ReferenceAwareSecret] = Field(
        default_factory=dict,
        description=(
            "Environment variables injected for every shell session. PRIMER_RUNTIME_TOKEN and RUNTIME_TOKEN are reserved "
            "for the runtime token; WORKSPACE_ROOT is reserved for the runtime root. Set backend.workdir to control the root."
        ),
    )
    init_commands: list[str] = Field(
        default_factory=list,
        description=(
            "Shell commands run once after files land. "
            "Failure of any command is fatal to workspace materialisation."
        ),
    )
    state_path: str = Field(
        default=".state",
        min_length=1,
        description="Path inside the workspace root where the state repo lives.",
    )
    tmp_path: str = Field(
        default=".tmp",
        min_length=1,
        description="Path inside the workspace root where the truncation cache lives.",
    )
    strict_write_locking: bool = Field(
        default=False,
        description=(
            "When true, exec and tool write-locks scope to the whole "
            "workspace root instead of the per-workdir subtree, closing the "
            "cross-workdir absolute-path overlap gap at the cost of "
            "parallelism. Default false (workdir-scoped)."
        ),
    )
    resources: ResourceLimits = Field(
        default_factory=ResourceLimits,
        description="CPU / memory / network bounds the backend SHOULD enforce.",
    )
    secret_referrer: str | None = Field(
        default=None,
        description=(
            "The user id of the person who last wrote a ${secret:NAME} reference into this row (spec 5.3). "
            "Server-set by the write hook when a new or changed reference is written (a request body cannot "
            "choose it); shown on read. The row's references resolve as this person's live account, loaded at "
            "every build; None on rows written before this change: they resolve as nobody."
        ),
    )

    @field_validator("state_path", "tmp_path")
    @classmethod
    def _validate_workspace_relative_path(cls, value: str) -> str:
        # state_path and tmp_path MUST land INSIDE the workspace root.
        # Reject absolute paths (pathlib's `root / "/etc/foo"` returns
        # `/etc/foo`, escaping the root) and any `..` segments (would
        # walk up out of the workspace root). Templates may be authored
        # on one OS and materialised on another, so we reject both
        # POSIX and Windows absolute shapes regardless of platform.
        from pathlib import PurePosixPath, PureWindowsPath
        if (
            PurePosixPath(value).is_absolute()
            or PureWindowsPath(value).is_absolute()
        ):
            raise ValueError(
                f"workspace path {value!r} must be relative to the "
                f"workspace root, not absolute"
            )
        # Normalise separators then split so `foo\..\bar` is rejected
        # alongside `foo/../bar`.
        parts = value.replace("\\", "/").split("/")
        if any(p == ".." for p in parts):
            raise ValueError(
                f"workspace path {value!r} must not contain '..' "
                f"segments (would escape the workspace root)"
            )
        return value

    @model_validator(mode="before")
    @classmethod
    def _default_backend_for_legacy(cls, data: Any) -> Any:
        """Templates serialised before this change lack ``backend``; default
        to the local recipe so old configs keep parsing."""
        if isinstance(data, dict) and "backend" not in data:
            data = {**data, "backend": {"kind": "local"}}
        return data

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_packages(cls, data: Any) -> Any:
        """Silently drop the legacy ``packages`` field with a WARNING log.

        Pre-redesign rows in storage may carry ``packages: [...]``; this
        validator strips it before Pydantic field validation so the row
        loads cleanly and operators see one warning per legacy row.
        """
        if isinstance(data, dict) and "packages" in data:
            removed = data.pop("packages")
            _log.warning(
                "Dropping legacy 'packages' field from WorkspaceTemplate id=%s: %r — "
                "redesign §6.1 removes runtime package install in favour of image-as-BOM.",
                data.get("id"), removed,
            )
        return data


class WorkspaceResourceOverrides(BaseModel):
    """A per-workspace size, chosen at create (platform revamp 2026-10, design 14.3).

    Every field is a positive number or ``None`` ("the template's value"), and at most a sane maximum
    (:data:`MAX_WORKSPACE_CPU_CORES`, :data:`MAX_WORKSPACE_MEMORY_BYTES`, :data:`MAX_WORKSPACE_DISK_BYTES`; lead ruling 17).
    There is no provider cap below that: a size a cluster cannot schedule fails at the pod wait as a template's would. The
    names are the ones the backends read: Kubernetes ``resources.cpu_cores`` / ``resources.memory_bytes`` (requests = limits)
    and the PVC request, Docker ``backend.cpu_cores`` / ``backend.memory_bytes``.
    """

    model_config = ConfigDict(extra="forbid")
    cpu_cores: float | None = Field(
        default=None,
        gt=0,
        le=MAX_WORKSPACE_CPU_CORES,
        allow_inf_nan=False,
        description=f"CPU cores for this workspace, at most {MAX_WORKSPACE_CPU_CORES}. null = the template's value.",
    )
    memory_bytes: int | None = Field(
        default=None,
        gt=0,
        le=MAX_WORKSPACE_MEMORY_BYTES,
        description="Memory in bytes for this workspace, at most 64 TiB. null = the template's value.",
    )
    disk_bytes: int | None = Field(
        default=None,
        gt=0,
        le=MAX_WORKSPACE_DISK_BYTES,
        description=(
            "Disk (the Kubernetes PVC request) in bytes for this workspace, at most 64 TiB. null = the template's value."
        ),
    )


class WorkspaceTemplateOverrides(BaseModel):
    """Per-instantiation tweaks layered on top of a :class:`WorkspaceTemplate`.

    Override semantics are merge-then-extend:

    * ``env`` -- caller's keys overlay the template's keys (caller wins
      on conflict).
    * ``files`` -- caller's list extends the template's list (both
      apply; later mounts win on path conflict).
    * ``init_commands`` -- caller's list extends the template's list
      (template's commands run first, then caller's).
    * ``resources`` -- the workspace's own size; a field that is set
      replaces the template's value (applied at create; which provider
      takes which field is decided in
      ``primer/workspace/size_overrides.py``).
    """

    env: dict[str, ReferenceAwareSecret] = Field(
        default_factory=dict,
        description=(
            "Environment variables overlaid on the template for this workspace. PRIMER_RUNTIME_TOKEN and RUNTIME_TOKEN are "
            "reserved for the runtime token; WORKSPACE_ROOT is reserved for the runtime root. Set backend.workdir on the "
            "template to control the root."
        ),
    )
    files: list[FileMount] = Field(default_factory=list)
    init_commands: list[str] = Field(default_factory=list)
    resources: WorkspaceResourceOverrides | None = Field(
        default=None,
        description=(
            "Per-workspace size. Kubernetes takes cpu_cores, memory_bytes and disk_bytes. Docker takes cpu_cores and "
            "memory_bytes and refuses disk_bytes (it has no disk quota); Local takes none and refuses all three. A size "
            "the provider cannot take is a 422 naming overrides.resources.<field>."
        ),
    )


# ===========================================================================
# File entry (user-facing listing)
# ===========================================================================


class FileEntry(BaseModel):
    """User-facing file listing entry.

    Returned from :meth:`Workspace.list_files`. Distinct from the agent-
    facing ``ls`` tool's output -- this is for the user (a UI / CLI),
    not for the agent.
    """

    path: str = Field(
        ...,
        min_length=1,
        description="Path relative to the workspace root.",
    )
    kind: Literal["file", "dir", "symlink"] = Field(
        ...,
        description="Filesystem entry kind.",
    )
    size_bytes: int = Field(
        ...,
        ge=0,
        description="Size in bytes (0 for directories).",
    )
    modified_at: datetime = Field(
        ...,
        description="UTC instant of the last modification.",
    )
    origin: Literal["collection"] | None = Field(
        default=None,
        description="Set to 'collection' on a directory that is a mounted collection root.",
    )


# ===========================================================================
# Workspace status (universal across backends)
# ===========================================================================


class WorkspaceDiagnosticResult(BaseModel):
    """Result of one :meth:`primer.int.workspace.Workspace.diagnostic_exec` call.

    Used by the diagnostic endpoint
    (``POST /v1/workspaces/{id}/diagnostic``) to confirm a workspace is
    reachable end-to-end ("hello-world" smoke). Mirrors the shape of
    :class:`primer.int.sandbox.ExecResult` but lives in the model
    package so the API surface doesn't pull in the sandbox ABC.
    """

    stdout: str = Field(default="", description="UTF-8 decoded stdout.")
    stderr: str = Field(default="", description="UTF-8 decoded stderr.")
    exit_code: int = Field(
        ...,
        description="Process exit code (-1 if killed by timeout).",
    )
    duration_seconds: float = Field(
        default=0.0,
        ge=0.0,
        description="Wall-clock time the command took, in seconds.",
    )


class WorkspaceStatus(BaseModel):
    """Backend-agnostic workspace health snapshot.

    Returned from :meth:`primer.int.workspace.Workspace.status`. The
    ``state`` field is the universal vocabulary; ``detail`` carries
    backend-specific extras (container id, pod phase, etc.) the caller
    can render verbatim.
    """

    state: Literal[
        "ready", "starting", "stopped", "unreachable", "destroyed"
    ] = Field(..., description="Universal workspace state.")
    backend: Literal["local", "container", "kubernetes"] = Field(
        ...,
        description="Which backend this workspace is materialised on.",
    )
    detail: dict[str, Any] = Field(
        default_factory=dict,
        description="Backend-specific extras (image id, pod phase, ...).",
    )


# ===========================================================================
# Workspace provider configuration
# ===========================================================================


class WorkspaceProviderType(str, Enum):
    """Supported workspace backends.

    The string value is what gets serialised in configuration so it
    must remain stable across releases.
    """

    LOCAL = "local"
    CONTAINER = "container"
    KUBERNETES = "kubernetes"
    REMOTE = "remote"


class LocalWorkspaceConfig(BaseModel):
    """Local provider — host-filesystem workspaces under a single root.

    Workdir / exec timeouts / package management etc. moved off this
    config; local templates own materialisation. The only thing the
    provider needs to know is where to put workspace directories.
    """

    model_config = ConfigDict(extra="forbid")
    kind: Literal["local"] = Field(
        default="local",
        description="Discriminator tag identifying this as local-workspace config.",
    )
    root_path: str = Field(
        default="~/.primer/workspaces",
        description="Root directory under which each workspace gets its own subdirectory. Tilde-expanded.",
    )


# ---- Container runtime configs (discriminated by ``kind``) ----------------


class DockerRuntimeConfig(BaseModel):
    kind: Literal["docker"] = "docker"
    socket: str | None = Field(
        default=None,
        description=(
            "Override Docker socket path/URL. None = $DOCKER_HOST else "
            "/var/run/docker.sock."
        ),
    )
    api_version: str | None = Field(
        default=None,
        description="Override Docker API version. None = client default.",
    )


class PodmanRuntimeConfig(BaseModel):
    kind: Literal["podman"] = "podman"
    socket: str | None = Field(
        default=None,
        description=(
            "Override Podman socket path. None = $XDG_RUNTIME_DIR/podman/"
            "podman.sock else /run/user/$UID/podman/podman.sock."
        ),
    )


class ContainerdRuntimeConfig(BaseModel):
    kind: Literal["containerd"] = "containerd"
    socket: str = Field(
        default="/run/containerd/containerd.sock",
        description="Containerd CRI socket path.",
    )
    namespace: str = Field(
        default="default",
        description="Containerd namespace (NOT Kubernetes namespace).",
    )


ContainerRuntimeConfig = Annotated[
    DockerRuntimeConfig | PodmanRuntimeConfig | ContainerdRuntimeConfig,
    Field(discriminator="kind"),
]


class ContainerConnectionSocket(BaseModel):
    kind: Literal["socket"] = "socket"
    socket_path: str = Field(..., description="Unix socket to the container runtime.")


class ContainerConnectionRemote(BaseModel):
    kind: Literal["remote"] = "remote"
    url: str = Field(..., description="Remote runtime endpoint, e.g. tcp://docker:2375.")
    tls_ca: str | None = Field(default=None, description="PEM CA cert for mTLS.")
    tls_cert: str | None = Field(default=None, description="PEM client cert for mTLS.")
    tls_key: ReferenceAwareSecret | None = Field(default=None, description="PEM client key for mTLS.")


ContainerConnectionConfig = Annotated[
    ContainerConnectionSocket | ContainerConnectionRemote,
    Field(discriminator="kind"),
]


class ContainerReachabilityHostPort(BaseModel):
    kind: Literal["host_port"] = "host_port"
    bind_host: str = Field(
        default="127.0.0.1",
        description="Host interface the container port maps to. 127.0.0.1 keeps it loopback-only.",
    )


class ContainerReachabilityBridge(BaseModel):
    kind: Literal["bridge_network"] = "bridge_network"
    network_name: str = Field(
        ...,
        description=(
            "Docker network shared by the platform container and workspace containers. "
            "Workspaces are reached via the container hostname; no port mapping is needed."
        ),
    )


ContainerReachabilityConfig = Annotated[
    ContainerReachabilityHostPort | ContainerReachabilityBridge,
    Field(discriminator="kind"),
]


class ContainerWorkspaceConfig(BaseModel):
    """Container provider — connection to the runtime + reachability mode only.

    Image, entrypoint, mounts, resource limits, etc. moved to the template
    in this redesign (see ContainerTemplateConfig)."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["container"] = "container"
    runtime: Literal["docker", "podman", "containerd"] = Field(
        ..., description="Container runtime to use.",
    )
    connection: ContainerConnectionConfig = Field(
        ..., description="How the platform reaches the runtime API.",
    )
    reachability: ContainerReachabilityConfig = Field(
        ..., description="How the platform reaches primer-runtime inside each workspace.",
    )
    image_pull_secrets: list[str] = Field(
        default_factory=list,
        description="Optional list of registry-auth secret refs.",
    )


class K8sConnectionInCluster(BaseModel):
    """In-cluster service-account auth — no extra fields needed."""

    kind: Literal["in_cluster"] = Field(
        default="in_cluster",
        description="Discriminator tag identifying this as in-cluster auth.",
    )


class K8sConnectionKubeconfig(BaseModel):
    """Kubeconfig-based auth — path + optional context."""

    kind: Literal["kubeconfig"] = Field(
        default="kubeconfig",
        description="Discriminator tag identifying this as kubeconfig auth.",
    )
    path: str = Field(..., description="Path to the kubeconfig file (tilde-expanded).")
    context: str | None = Field(
        default=None,
        description="Named context to select; null uses the file's current-context.",
    )


class K8sConnectionServiceAccountToken(BaseModel):
    """Direct service-account-token auth for out-of-cluster setups."""

    kind: Literal["service_account_token"] = Field(
        default="service_account_token",
        description="Discriminator tag identifying this as service-account-token auth.",
    )
    apiserver_url: str = Field(..., description="https://<host>:<port> apiserver URL.")
    ca_data: str = Field(..., description="PEM cluster CA cert (multi-line string).")
    token: ReferenceAwareSecret = Field(..., description="Bearer token for the service account.")
    namespace: str = Field(
        default="default",
        description="Namespace claimed by the token; informational.",
    )


K8sConnectionConfig = Annotated[
    K8sConnectionInCluster | K8sConnectionKubeconfig | K8sConnectionServiceAccountToken,
    Field(discriminator="kind"),
]


class K8sReachabilityInCluster(BaseModel):
    """Platform IS in the same cluster — use headless-service DNS."""

    kind: Literal["in_cluster"] = Field(
        default="in_cluster",
        description="Discriminator tag identifying this as in-cluster reachability.",
    )


class K8sReachabilityIngress(BaseModel):
    """Platform OUT of cluster — operator-supplied ingress URL pattern."""

    kind: Literal["ingress"] = Field(
        default="ingress",
        description="Discriminator tag identifying this as ingress reachability.",
    )
    url_template: str = Field(
        ...,
        description=(
            "wss:// URL template with {workspace_id} placeholder. "
            "The platform substitutes the id at attach-time."
        ),
    )


class K8sGatewayParentRef(BaseModel):
    """Reference to a pre-created Gateway the per-workspace HTTPRoute attaches to."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., description="Gateway resource name.")
    namespace: str | None = Field(
        default=None,
        description="Gateway namespace; null means the workspace namespace.",
    )
    section_name: str | None = Field(
        default=None,
        description="Optional listener (sectionName) on the Gateway to bind to.",
    )


class K8sGatewayRoutingHostname(BaseModel):
    """Route by per-workspace hostname (Host header). Needs wildcard DNS."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["hostname"] = Field(
        default="hostname",
        description="Discriminator: per-workspace hostname routing.",
    )
    hostname_template: str = Field(
        ...,
        description="Hostname with {workspace_id}, e.g. '{workspace_id}.ws.local'.",
    )


class K8sGatewayRoutingPath(BaseModel):
    """Route by shared hostname + path prefix, rewritten to '/'."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["path_prefix"] = Field(
        default="path_prefix",
        description="Discriminator: shared-host path-prefix routing.",
    )
    hostname: str = Field(..., description="Shared host, e.g. 'ws.local'.")
    path_template: str = Field(
        default="/ws/{workspace_id}",
        description="Path prefix with {workspace_id}; stripped to '/' via URLRewrite.",
    )


K8sGatewayRouting = Annotated[
    K8sGatewayRoutingHostname | K8sGatewayRoutingPath,
    Field(discriminator="kind"),
]


class K8sReachabilityGateway(BaseModel):
    """Platform OUT of cluster -- backend creates a Gateway API HTTPRoute per
    workspace pod. The operator pre-creates the Gateway (and GatewayClass);
    this config references it."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["gateway_httproute"] = Field(
        default="gateway_httproute",
        description="Discriminator tag identifying this as gateway-httproute reachability.",
    )
    gateway: K8sGatewayParentRef = Field(
        ..., description="The Gateway the per-workspace HTTPRoute attaches to.",
    )
    routing: K8sGatewayRouting = Field(
        ..., description="Routing strategy: hostname or path_prefix.",
    )
    scheme: Literal["ws", "wss"] = Field(
        default="ws", description="WebSocket scheme the platform dials.",
    )
    external_port: int = Field(
        ..., ge=1, le=65535, description="Port the platform dials (Gateway/entrypoint reachable port).",
    )
    backend_port: int = Field(
        default=5959, ge=1, le=65535, description="Workspace Service port the HTTPRoute targets.",
    )


class K8sReachabilityPortForward(BaseModel):
    """Platform OUT of cluster -- reach a pod through ``kubectl port-forward``.

    The platform runs ``kubectl --kubeconfig PATH [-n NS] port-forward pod/POD :5959`` on the machine it runs on and
    dials the loopback port kubectl reports. Needs a ``kubeconfig`` connection: with an in-cluster or
    service-account-token connection kubectl would need the token in a file or an argument, so the backend refuses
    this form with a sentence naming the setting. If the platform process is killed outright (SIGKILL) its kubectl
    processes keep running until their pod goes away or someone ends them, but they give nobody access, because the
    runtime still asks for the token.
    """

    model_config = ConfigDict(extra="forbid")
    kind: Literal["port_forward"] = Field(
        default="port_forward",
        description="Discriminator tag identifying this as kubectl port-forward reachability.",
    )
    kubectl: str = Field(
        default="kubectl",
        description="The kubectl executable the platform runs (name on PATH or a path).",
    )


K8sReachabilityConfig = Annotated[
    K8sReachabilityInCluster | K8sReachabilityIngress | K8sReachabilityGateway | K8sReachabilityPortForward,
    Field(discriminator="kind"),
]


class KubernetesWorkspaceConfig(BaseModel):
    """Kubernetes provider — connection + reachability + variant slot.

    The ``variant`` field reserves space for an ``agent_sandbox`` variant that
    materialises workspaces as Sandbox CRDs instead of StatefulSets.
    Only ``system`` (StatefulSet+PVC+Headless Service+Secret) is implemented
    in v1; ``agent_sandbox`` is accepted on provider create but workspace
    create returns 501.

    Image, resources, storage class, security context, network policies,
    pod overrides etc. moved to the template (see :class:`KubernetesTemplateConfig`).
    """

    model_config = ConfigDict(extra="forbid")
    kind: Literal["kubernetes"] = Field(
        default="kubernetes",
        description="Substrate discriminator (matches WorkspaceProviderConfig union).",
    )
    variant: Literal["system", "agent_sandbox"] = Field(
        default="system",
        description=(
            "Which k8s materialisation strategy to use. `system` creates a "
            "StatefulSet+PVC; `agent_sandbox` (reserved) will create a Sandbox CRD."
        ),
    )
    connection: K8sConnectionConfig = Field(
        ..., description="How the platform reaches the kube apiserver.",
    )
    namespace: str = Field(
        ..., description="Namespace where workspaces are created.",
    )
    reachability: K8sReachabilityConfig = Field(
        ..., description="How the platform reaches primer-runtime inside workspace pods.",
    )
    image_pull_secrets: list[str] = Field(
        default_factory=list,
        description="Names of pre-created imagePullSecrets in the namespace.",
    )
    default_deny_egress: bool = Field(
        default=False,
        description=(
            "Apply the default-deny egress NetworkPolicy to the workspace "
            "pods at backend start (idempotent create, the operator owns "
            "the policy's lifecycle): it selects the workspace pods (label "
            "app.kubernetes.io/managed-by=primer) and allows NO egress - "
            "the pods cannot reach the internet, other namespaces or "
            "cluster services (DNS included) until the operator adds allow "
            "rules. Off by default. What the pods may reach stays as the "
            "policy allows - DNS and the runtime port are not carved out "
            "here; the operator's allow rules decide. The platform's own "
            "reach to the pods is inbound (headless service, ingress or "
            "the per-workspace Gateway HTTPRoute) and is not affected."
        ),
    )


class RemoteWorkspaceConfig(BaseModel):
    """Remote provider -- a machine running ``primer-runner`` (spec 2026-12-22-remote-workspace-provider-design, 5.1).

    Nothing secret and nothing about the connection: the join token, the runner's public key and the live
    connection state live on the separate :class:`~primer.model.runner.RunnerMachine` row instead, so saving this
    provider's form (name, grants) can never wipe the machine's credentials.
    """

    model_config = ConfigDict(extra="forbid")
    kind: Literal["remote"] = Field(
        default="remote",
        description="Discriminator tag identifying this as remote-machine config.",
    )
    machine_name: str = Field(
        ...,
        min_length=1,
        max_length=80,
        description="What a person calls this machine, shown in the console and in MachineOfflineError.",
    )


class MachineKind(BaseModel):
    """One backend kind as a remote machine's own runner reports it (spec 5.1, part of ``RunnerReport.kinds``).

    Untrusted input: the runner is a separate process on someone else's machine, so every field is validated and
    ``reason`` is capped rather than shown verbatim without a bound.
    """

    model_config = ConfigDict(extra="forbid")
    kind: Literal["local", "container", "kubernetes"] = Field(
        ..., description="Which of the three workspace kinds this is, matching WorkspaceProviderType's non-remote values.",
    )
    available: bool = Field(..., description="Whether the machine's policy and host let this kind run right now.")
    reason: str | None = Field(
        default=None,
        max_length=300,
        description="Why this kind is unavailable, or what an available one is limited to; null otherwise.",
    )


WorkspaceProviderConfig = Annotated[
    LocalWorkspaceConfig | ContainerWorkspaceConfig | KubernetesWorkspaceConfig | RemoteWorkspaceConfig,
    Field(discriminator="kind"),
]


class WorkspaceProvider(Grantable, Identifiable):
    """A configured workspace backend.

    Mirrors the ``LLMProvider`` / ``StorageProviderConfig`` /
    ``VectorStoreProviderConfig`` pattern: an identifiable handle plus
    a discriminated provider enum and a backend-specific ``config``
    sub-model.

    The id is a user-chosen handle; :class:`WorkspaceTemplate` carries
    a ``provider_id`` referencing this entry by id.
    """

    _id_prefix: ClassVar[str] = "workspace-provider"

    provider: WorkspaceProviderType = Field(
        ...,
        description="Which workspace backend this entry targets.",
    )
    config: WorkspaceProviderConfig = Field(
        ...,
        description="Backend-specific connection settings; must match ``provider``.",
    )
    secret_referrer: str | None = Field(
        default=None,
        description=(
            "The user id of the person who last wrote a ${secret:NAME} reference into this row (spec 5.3). "
            "Server-set by the write hook when a new or changed reference is written (a request body cannot "
            "choose it); shown on read. The row's references resolve as this person's live account, loaded at "
            "every build; None on rows written before this change: they resolve as nobody."
        ),
    )

    @model_validator(mode="after")
    def _config_matches_provider(self) -> "WorkspaceProvider":
        expected_kind = {
            WorkspaceProviderType.LOCAL: "local",
            WorkspaceProviderType.CONTAINER: "container",
            WorkspaceProviderType.KUBERNETES: "kubernetes",
            WorkspaceProviderType.REMOTE: "remote",
        }[self.provider]
        if self.config.kind != expected_kind:
            raise ValueError(
                f"provider={self.provider.value!r} requires "
                f"config.kind={expected_kind!r}, got {self.config.kind!r}"
            )
        return self


class WorkspaceProviderChoice(BaseModel):
    """One workspace provider as ANY signed-in user may see it: enough to name it in a template, nothing of how to reach it.

    ``GET /v1/workspace_providers`` is admin-only because a provider row carries its connection (a kubeconfig path, a
    service-account token, a remote runtime's TLS key). A non-admin still has to pick a provider for a template, so
    ``GET /v1/workspace_providers/_choices`` and the ``list_workspace_provider_choices`` tool answer with this and no
    other field of the row (platform revamp 2026-10, plan 08 task 7, design 14.2).
    """

    id: str = Field(..., description="The provider's id: what a template's ``provider_id`` holds.")
    kind: Literal["local", "container", "kubernetes", "remote"] = Field(
        ..., description="The provider's backend kind, the value of ``WorkspaceProvider.provider``.",
    )
    label: str = Field(
        ...,
        description=(
            "What a person calls it: ``Local``, ``Docker``, ``Podman``, ``containerd`` (a container provider by its runtime), "
            "``Kubernetes`` or ``Remote machine``."
        ),
    )
    default_image: str | None = Field(
        default=None,
        description=(
            "The image a container provider's template runs when it names none (the primer workspace runtime image); "
            "``null`` for a provider kind that has no image to pre-fill."
        ),
    )
    machine_kinds: list[MachineKind] | None = Field(
        default=None,
        description=(
            "Remote provider only: the kinds its runner currently offers, from its latest report, each with its "
            "reason when unavailable. ``null`` for every other kind, and for a remote machine that has never joined."
        ),
    )
    online: bool | None = Field(
        default=None,
        description=(
            "Remote provider only: whether the machine is online right now (RunnerMachine.online). ``null`` for "
            "every other kind."
        ),
    )


class WorkspaceProviderChoices(BaseModel):
    """Every workspace provider as a :class:`WorkspaceProviderChoice`, sorted by id."""

    items: list[WorkspaceProviderChoice] = Field(..., description="Every provider, sorted by id.")


# ===========================================================================
# Persisted Workspace record
# ===========================================================================


class WorkspaceRuntimeMeta(BaseModel):
    """Per-workspace runtime connection metadata.

    Carries the WS URL + bearer token + (optional) discovered fields the
    platform needs to reach the workspace's primer-runtime instance.

    Persisted alongside the Workspace row; secret-redacted on GET.
    """
    model_config = ConfigDict(extra="forbid")
    url: str = Field(..., description="ws[s]:// URL the platform connects to.")
    token: SecretStr = Field(..., description="Bearer for RuntimeClient.")
    mapped_host_port: int | None = Field(
        default=None,
        description="Container/host_port reachability only: host port mapped to container's 5959.",
    )
    k8s_object_name: str | None = Field(
        default=None,
        description="K8s only: hashed-if-needed object name used for service/sts/secret.",
    )


class WorkspaceChannelLink(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel_id: str = Field(..., description="The room-Channel this workspace forwards gates to.")
    anchor: str | None = Field(
        default=None,
        description=(
            "Optional thread in the channel (a Slack thread ts, a Discord "
            "thread id) that every post of the workspace's sessions goes "
            "into. None: each session opens its own thread (Slack, Discord) "
            "or posts into the room (Telegram, which ignores an anchor)."
        ),
    )


class WorkspaceEventsConfig(BaseModel):
    """Opt-in workspace lifecycle events on the platform event log.

    When ``enabled``, the WorkspaceEventBridge holds one runtime
    EVENTS_SUBSCRIBE stream for this workspace and emits
    ``workspace.file_changed`` / ``workspace.exec_started`` /
    ``workspace.exec_exited`` scoped to it. Default None on the row =
    no stream, no events (a busy build tree floods nothing unasked).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    kinds: list[Literal[
        "file_changed", "exec_started", "exec_exited",
    ]] = Field(
        default_factory=lambda: [
            "file_changed", "exec_started", "exec_exited",
        ],
    )
    path_prefixes: list[str] | None = Field(
        default=None,
        description=(
            "Workspace-relative prefixes file events are limited to; "
            "None watches the whole workspace root."
        ),
    )


class Workspace(Owned, Identifiable):
    """Persisted record of a materialised workspace.

    The actual workspace contents (filesystem, ``.state`` repo, live
    sessions) live inside the configured :class:`WorkspaceProvider`'s
    backend; this row is the API-layer book-keeping that lets us
    enumerate workspaces, find which provider/template each one was
    materialised against, and re-attach across process restarts.

    Created by ``POST /v1/workspaces`` and removed by
    ``DELETE /v1/workspaces/{id}``. There is no ``Update`` — workspace
    contents are mutated through the files / sessions sub-APIs, not by
    re-PUTing the row.
    """

    name: str | None = Field(
        default=None,
        description=(
            "Optional human-readable label for the workspace. Operator-"
            "facing only; the id remains the stable handle used by every "
            "API. Set at create time or via the rename route; the console "
            "shows it in place of the id where present."
        ),
    )
    template_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Id of the WorkspaceTemplate this workspace was materialised "
            "from. Kept as provenance; re-attachment uses template_snapshot."
        ),
    )
    template_snapshot: WorkspaceTemplate | None = Field(
        default=None,
        description=(
            "The complete template document captured when this workspace was "
            "created. Re-attachment uses this copy, so later template edits or "
            "deletion cannot change or break the workspace. None is accepted "
            "only for legacy rows awaiting the storage migration."
        ),
    )
    provider_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Id of the WorkspaceProvider that owns the backend storing "
            "this workspace. Used by the API to look up the correct "
            "backend on every per-workspace operation."
        ),
    )
    overrides: WorkspaceTemplateOverrides | None = Field(
        default=None,
        description=(
            "Optional per-instantiation overrides applied at "
            "materialisation time. Recorded so the original create-time "
            "intent stays inspectable; not consulted on subsequent operations. "
            "Environment overrides cannot set PRIMER_RUNTIME_TOKEN, RUNTIME_TOKEN, or WORKSPACE_ROOT; the template's "
            "backend.workdir controls the runtime root."
        ),
    )
    created_at: datetime = Field(
        ...,
        description="UTC instant the workspace was materialised.",
    )
    phase: Literal["pending", "running", "failed", "terminating"] = Field(
        default="pending",
        description="Lifecycle state driven by the probe task in primer/workspace/probe.py.",
    )
    last_probe_at: datetime | None = Field(default=None)
    last_probe_ok: bool = Field(default=False)
    failure_reason: str | None = Field(
        default=None,
        description="Populated when phase=failed; one-line cause.",
    )
    terminating_since: datetime | None = Field(
        default=None,
        description=(
            "UTC instant a destroy marked the row terminating. The probe fails "
            "a mark that has stood far longer than any teardown takes (a "
            "destroy whose process died) so the delete can be asked again."
        ),
    )
    runtime_meta: WorkspaceRuntimeMeta = Field(
        ...,
        description="Connection coordinates for the runtime inside this workspace.",
    )
    reply_binding: WorkspaceChannelLink | None = Field(
        default=None,
        description=(
            "Channel this workspace's session traffic (gates / inform / "
            "lifecycle / final result) replies to. The standing form of the "
            "unified reply binding. Mutable post-create."
        ),
    )
    events: WorkspaceEventsConfig | None = Field(
        default=None,
        description=(
            "Opt-in workspace lifecycle event streaming; None = off."
        ),
    )
    terminal_user_access: bool = Field(
        default=False,
        description=(
            "Non-admin access to the workspace's integrated terminal "
            "(``WS /workspaces/{id}/terminal``). The terminal is admin-only "
            "by default; flipping this on admits callers holding at least "
            "the ``user`` role too (``restricted`` never gets a shell). Set "
            "via ``PUT /workspaces/{id}/terminal_access``. Backward-"
            "compatible default for existing rows."
        ),
    )
    secret_referrer: str | None = Field(
        default=None,
        description=(
            "The user id of the person who last wrote a ${secret:NAME} reference into this row (spec 5.3). "
            "Server-set by the write hook when a new or changed reference is written (a request body cannot "
            "choose it); shown on read. The row's references resolve as this person's live account, loaded at "
            "every build; None on rows written before this change: they resolve as nobody."
        ),
    )
    purpose: str | None = Field(
        default=None,
        max_length=500,
        description=(
            "What the workspace is for, in one or two sentences, so a later task can recognise it "
            "(workspaces-as-pets design). Set at create time or via PATCH; None on rows written before this change."
        ),
    )
    retention: Literal["kept", "throwaway"] = Field(
        default="throwaway",
        description=(
            "'kept': a reusable component Primer curates and reuses across tasks. 'throwaway': one-off work. "
            "Default 'throwaway' so an existing or unlabelled workspace is never presented as curated. A label for "
            "search and judgement only: no cleanup acts on it."
        ),
    )
    last_used_at: datetime | None = Field(
        default=None,
        description=(
            "UTC instant a session in this workspace last started a turn. Stamped best-effort by the session "
            "turn start; None when never stamped (a workspace with no turn yet, or one written before this change)."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _alias_channel_association(cls, data: Any) -> Any:
        """Back-compat: stored rows may carry the old ``channel_association``
        field. Move it to ``reply_binding`` when the new field is absent."""
        if (
            isinstance(data, dict)
            and "channel_association" in data
            and "reply_binding" not in data
        ):
            data = {**data}
            data["reply_binding"] = data.pop("channel_association")
        return data


def env_uses_secret(row: Workspace) -> bool:
    """Whether the workspace's own env names a secret (spec 2.4): a ``${secret:NAME}`` placeholder in the template snapshot's env or the row's override env.

    The response-only flag the REST rows and the tool rows both serve (one derivation for both doors), because a literal env value is served
    masked and a mixed literal-plus-placeholder value is indistinguishable from a literal; only a whole-value reference is shown as itself."""
    envs: list[dict[str, SecretStr]] = []
    if row.template_snapshot is not None:
        envs.append(row.template_snapshot.env)
    if row.overrides is not None:
        envs.append(row.overrides.env)
    return any(PLACEHOLDER_RE.search(value.get_secret_value()) for env in envs for value in env.values())


# ===========================================================================
# Re-exports
# ===========================================================================


__all__ = [
    "CommitFile",
    "CommitInfo",
    "ContainerConnectionConfig",
    "ContainerConnectionRemote",
    "ContainerConnectionSocket",
    "ContainerdRuntimeConfig",
    "ContainerMount",
    "ContainerNetworkConfig",
    "ContainerReachabilityBridge",
    "ContainerReachabilityConfig",
    "ContainerReachabilityHostPort",
    "ContainerRuntimeConfig",
    "ContainerTemplateConfig",
    "ContainerWorkspaceConfig",
    "DEFAULT_WORKSPACE_ROOT",
    "DEFAULT_GPU_RESOURCE_NAME",
    "DOCKER_RUNTIME_IMAGE",
    "OLD_DOCKER_RUNTIME_IMAGE",
    "DockerRuntimeConfig",
    "FileEntry",
    "FileMount",
    "FileSource",
    "K8S_LABEL_KEY_PATTERN",
    "K8S_LABEL_VALUE_PATTERN",
    "K8S_RESOURCE_NAME_PATTERN",
    "K8S_SERVICE_ACCOUNT_PATTERN",
    "KUBERNETES_WORKSPACE_VOLUME_NAME",
    "K8sConnectionConfig",
    "K8sConnectionInCluster",
    "K8sConnectionKubeconfig",
    "K8sConnectionServiceAccountToken",
    "K8sGatewayParentRef",
    "K8sGatewayRouting",
    "K8sGatewayRoutingHostname",
    "K8sGatewayRoutingPath",
    "K8sGpu",
    "K8sReachabilityConfig",
    "K8sReachabilityGateway",
    "K8sReachabilityIngress",
    "K8sReachabilityInCluster",
    "K8sReachabilityPortForward",
    "K8sToleration",
    "K8sVolume",
    "K8sVolumeMount",
    "KubernetesTemplateConfig",
    "KubernetesWorkspaceConfig",
    "LocalTemplateConfig",
    "LocalWorkspaceConfig",
    "MAX_GPU_COUNT",
    "MAX_WORKSPACE_CPU_CORES",
    "MAX_WORKSPACE_DISK_BYTES",
    "MAX_WORKSPACE_MEMORY_BYTES",
    "MachineKind",
    "Op",
    "PodmanRuntimeConfig",
    "RemoteWorkspaceConfig",
    "ResourceLimits",
    "VolumeMount",
    "Workspace",
    "WorkspaceChannelLink",
    "WorkspaceDiagnosticResult",
    "WorkspaceProvider",
    "WorkspaceProviderChoice",
    "WorkspaceProviderChoices",
    "WorkspaceProviderConfig",
    "WorkspaceProviderType",
    "WorkspaceResourceOverrides",
    "WorkspaceRuntimeMeta",
    "WorkspaceStatus",
    "WorkspaceTemplate",
    "WorkspaceTemplateBackendConfig",
    "WorkspaceTemplateOverrides",
    "env_uses_secret",
    "validate_kubernetes_workspace_volume_identity",
    "validate_workspace_root",
]
