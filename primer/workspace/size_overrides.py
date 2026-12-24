"""Which provider can honour which per-workspace size, and the 422 for one it cannot.

Kubernetes takes CPU, memory and disk; Docker CPU and memory (no disk quota); Local none. A size the provider cannot
honour is REFUSED, never ignored, before anything is built (:func:`refuse_unsupported_resource_overrides`). The caps are
in ``primer.model.workspace``; a stored template row may predate them, so :func:`refuse_oversized_template_sizes` checks
the size the workspace will really get. A size the runtime itself refuses is a :class:`ProviderSizeRefused`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from primer.model.except_ import ConfigError, ValidationError
from primer.model.workspace import (
    MAX_GPU_COUNT,
    MAX_WORKSPACE_CPU_CORES,
    MAX_WORKSPACE_DISK_BYTES,
    MAX_WORKSPACE_MEMORY_BYTES,
    ContainerTemplateConfig,
    KubernetesTemplateConfig,
    WorkspaceResourceOverrides,
    disk_quantity_problem,
)

if TYPE_CHECKING:
    from primer.model.workspace import WorkspaceTemplate, WorkspaceTemplateOverrides

#: The size fields of ``overrides.resources``, in the model's order (a refusal lists its fields in this order).
SIZE_FIELDS: tuple[str, ...] = tuple(WorkspaceResourceOverrides.model_fields)

#: Size fields each provider kind cannot honour; a kind without a row fails loudly when a size is asked of it. "remote"
#: is never looked up (``materialise`` passes the TEMPLATE's kind), so its row refuses everything.
UNSUPPORTED_RESOURCE_OVERRIDES: dict[str, frozenset[str]] = {
    "local": frozenset({"cpu_cores", "memory_bytes", "disk_bytes"}),
    "container": frozenset({"disk_bytes"}),
    "kubernetes": frozenset(),
    "remote": frozenset({"cpu_cores", "memory_bytes", "disk_bytes"}),
}

#: The sentence each refusing kind gives for every field it refuses (shown to a person, so it says what to do).
_SENTENCES: dict[str, str] = {
    "local": "A Local workspace runs on the server itself and cannot be sized. Remove this override.",
    "container": "Docker cannot limit a workspace's disk. Remove this override.",
}


class ResourceOverrideRefused(ValidationError):
    """The 422 for a size override the provider cannot honour; one ``errors`` entry per refused field."""

    def __init__(self, provider_kind: str, fields: list[str]) -> None:
        self.provider_kind = provider_kind
        self.fields = list(fields)
        self._sentence = _SENTENCES.get(
            provider_kind, f"A {provider_kind} workspace cannot take this size. Remove this override.",
        )
        names = ", ".join(f"overrides.resources.{field}" for field in self.fields)
        super().__init__(f"{names}: {self._sentence}")

    @property
    def problem_extensions(self) -> dict[str, Any]:
        return {
            "errors": [
                {
                    "loc": ["body", "overrides", "resources", field],
                    "msg": self._sentence,
                    "type": "unsupported_by_provider",
                }
                for field in self.fields
            ],
        }


def asks_for_a_size(overrides: "WorkspaceTemplateOverrides | None") -> bool:
    """Whether ``overrides`` sets at least one size (``resources`` absent, null or ``{}`` sets none)."""
    resources = overrides.resources if overrides is not None else None
    return resources is not None and any(getattr(resources, field) is not None for field in SIZE_FIELDS)


def refuse_unsupported_resource_overrides(provider_kind: str, overrides: "WorkspaceTemplateOverrides | None") -> None:
    """Raise :class:`ResourceOverrideRefused` for every size in ``overrides`` that ``provider_kind`` cannot honour.

    A kind with no rule raises :class:`ConfigError` when a size is asked of it.
    """
    if not asks_for_a_size(overrides):
        return
    unsupported = UNSUPPORTED_RESOURCE_OVERRIDES.get(provider_kind)
    if unsupported is None:
        raise ConfigError(
            f"no size-override rule for workspace provider kind {provider_kind!r}; "
            "add it to primer.workspace.size_overrides.UNSUPPORTED_RESOURCE_OVERRIDES"
        )
    assert overrides is not None and overrides.resources is not None
    refused = [
        field for field in SIZE_FIELDS
        if field in unsupported and getattr(overrides.resources, field) is not None
    ]
    if refused:
        raise ResourceOverrideRefused(provider_kind, refused)


_TIB = 2**40


class TemplateSizeRefused(ValidationError):
    """The 422 for a size the TEMPLATE sets that no workspace may have and no override replaces (no ``loc``: it is
    stored).

    ``refused`` holds ``(field, value, why)``.
    """

    def __init__(self, template_id: str, refused: list[tuple[str, Any, str]]) -> None:
        self.template_id = template_id
        self.fields = [field for field, _value, _why in refused]
        sets = " and ".join(f"{field} to {value!r} ({why})" for field, value, why in refused)
        super().__init__(f"template {template_id!r} sets {sets}. Edit the template.")

    @property
    def problem_extensions(self) -> dict[str, Any]:
        return {}


class ProviderSizeRefused(ValidationError):
    """The 422 for a size the provider's runtime refused (``reason``: its words), inside the caps.

    :meth:`located` names each field by where the size came from: the override (with ``loc``) or the template.
    """

    def __init__(
        self,
        provider_kind: str,
        fields: list[str],
        reason: str,
        *,
        override_fields: frozenset[str] = frozenset(),
        template_id: str | None = None,
    ) -> None:
        self.provider_kind = provider_kind
        self.fields = [field for field in SIZE_FIELDS if field in fields]
        self.reason = reason
        self.template_id = template_id
        self.override_fields = [field for field in self.fields if field in override_fields]
        runtime = _RUNTIME_NAMES.get(provider_kind, f"The {provider_kind} runtime")
        self._sentence = f"{runtime} refused this size: {reason.rstrip('. ')}."
        names = [
            f"overrides.resources.{field}" if field in override_fields else f"backend.{field}" for field in self.fields
        ]
        message = f"{', '.join(names)}: {self._sentence}"
        from_template = [f"backend.{field}" for field in self.fields if field not in override_fields]
        if template_id is not None and from_template:
            message += (
                f" Template {template_id!r} sets {' and '.join(from_template)}: edit the template, or give this workspace its own "
                "size in overrides.resources."
            )
        super().__init__(message)

    def located(self, *, override_fields: frozenset[str], template_id: str) -> "ProviderSizeRefused":
        """The same refusal, with each field named where the workspace's size came from."""
        return ProviderSizeRefused(
            self.provider_kind, self.fields, self.reason, override_fields=override_fields, template_id=template_id,
        )

    @property
    def problem_extensions(self) -> dict[str, Any]:
        if not self.override_fields:
            return {}
        return {
            "errors": [
                {"loc": ["body", "overrides", "resources", field], "msg": self._sentence, "type": "refused_by_provider"}
                for field in self.override_fields
            ],
        }


#: How a refusal names the runtime that refused (per ``WorkspaceProviderType`` value).
_RUNTIME_NAMES: dict[str, str] = {"container": "Docker"}


def refuse_oversized_template_sizes(template: "WorkspaceTemplate", overrides: "WorkspaceTemplateOverrides | None") -> None:
    """Raise :class:`TemplateSizeRefused` when a size this workspace takes from its TEMPLATE is one no workspace may
    have.

    An override replaces the template's field. CPU and memory above the cap (``nan`` included) or not above zero are
    refused, and a disk that is not a quantity up to 64 TiB. A size the backend ignores is refused only at zero or less,
    which the snapshot's model would refuse.
    """
    backend = template.backend
    overriding = overrides.resources if overrides is not None else None
    replaced = {field for field in SIZE_FIELDS if overriding is not None and getattr(overriding, field) is not None}
    refused: list[tuple[str, Any, str]] = []

    def check(name: str, value: Any, field: str, *, cap: float | None, limit: str = "") -> None:
        if value is None or (cap is not None and field in replaced):
            return
        if cap is not None and not value <= cap:     # written so that nan, which compares false with everything, is refused
            refused.append((name, value, f"more than the {limit} a workspace may have"))
        elif not value > 0:
            refused.append((name, value, "not more than zero"))

    cpu_limit = f"{MAX_WORKSPACE_CPU_CORES} CPU cores"
    memory_limit = f"{MAX_WORKSPACE_MEMORY_BYTES // _TIB} TiB of memory"
    if isinstance(backend, KubernetesTemplateConfig):
        check("resources.cpu_cores", template.resources.cpu_cores, "cpu_cores", cap=MAX_WORKSPACE_CPU_CORES, limit=cpu_limit)
        check("resources.memory_bytes", template.resources.memory_bytes, "memory_bytes", cap=MAX_WORKSPACE_MEMORY_BYTES, limit=memory_limit)
        if "disk_bytes" not in replaced:
            problem = disk_quantity_problem(backend.pvc_size)
            if problem is not None:
                refused.append(("backend.pvc_size", backend.pvc_size, problem))
    else:
        if isinstance(backend, ContainerTemplateConfig):
            check("backend.cpu_cores", backend.cpu_cores, "cpu_cores", cap=MAX_WORKSPACE_CPU_CORES, limit=cpu_limit)
            check("backend.memory_bytes", backend.memory_bytes, "memory_bytes", cap=MAX_WORKSPACE_MEMORY_BYTES, limit=memory_limit)
        # Not what runs on Docker or Local, but part of the snapshot the workspace keeps.
        check("resources.cpu_cores", template.resources.cpu_cores, "cpu_cores", cap=None)
        check("resources.memory_bytes", template.resources.memory_bytes, "memory_bytes", cap=None)
    if refused:
        raise TemplateSizeRefused(template.id, refused)


__all__ = [
    "MAX_GPU_COUNT",
    "MAX_WORKSPACE_CPU_CORES",
    "MAX_WORKSPACE_DISK_BYTES",
    "MAX_WORKSPACE_MEMORY_BYTES",
    "SIZE_FIELDS",
    "UNSUPPORTED_RESOURCE_OVERRIDES",
    "ProviderSizeRefused",
    "ResourceOverrideRefused",
    "TemplateSizeRefused",
    "asks_for_a_size",
    "refuse_oversized_template_sizes",
    "refuse_unsupported_resource_overrides",
]
