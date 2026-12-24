"""Which environment variable names a workspace create accepts, refused with a 422 BEFORE any backend runs.

A name must be what Kubernetes accepts (``IsEnvVarName``, deliberately wider than POSIX so ``my-var`` and ``a.b`` work)
and at most :data:`MAX_ENV_NAME_LENGTH`; and it may not be one the platform sets (:data:`RUNTIME_TOKEN_ENV_NAMES`,
:data:`WORKSPACE_ROOT_ENV_NAME`). Messages show names through ``ascii()``, and never a value, which may be a secret.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from primer.model.except_ import ValidationError

if TYPE_CHECKING:
    from primer.model.workspace import WorkspaceTemplate, WorkspaceTemplateOverrides

#: Kubernetes' own name pattern; ``.``, ``..`` and a ``..`` prefix pass it and are refused by :func:`_has_chdir_prefix`.
ENV_NAME_PATTERN = r"^[-._a-zA-Z][-._a-zA-Z0-9]*$"

#: The longest name accepted, in characters.
MAX_ENV_NAME_LENGTH = 256

#: The names the platform sets itself (the per-workspace Secret on Kubernetes, the container env on Docker); see
#: ``primer.workspace.k8s.backend._RUNTIME_TOKEN_ENV_NAMES``, which is this set.
RUNTIME_TOKEN_ENV_NAMES: frozenset[str] = frozenset({"PRIMER_RUNTIME_TOKEN", "RUNTIME_TOKEN"})

#: The runtime path contract. Kept separate from :data:`RUNTIME_TOKEN_ENV_NAMES`
#: because it is not a credential and token-only filters must stay token-only.
WORKSPACE_ROOT_ENV_NAME = "WORKSPACE_ROOT"

#: Every environment name owned by the workspace platform.
RESERVED_WORKSPACE_ENV_NAMES: frozenset[str] = RUNTIME_TOKEN_ENV_NAMES | {WORKSPACE_ROOT_ENV_NAME}

#: How many bad names one refusal lists; the rest are counted.
MAX_LISTED = 10

_INVALID = "invalid_env_name"
_RESERVED = "reserved_env_name"
_SENTENCES = {
    _INVALID: (
        f"An environment variable name is 1 to {MAX_ENV_NAME_LENGTH} characters of ASCII letters, digits, '_', '-' and '.'. "
        "It does not start with a digit or with '..', and it is not '.'. Rename or remove it."
    ),
}
_TOKEN_RESERVED_SENTENCE = "This name is reserved for the workspace runtime's token and cannot be set. Remove it."
_ROOT_RESERVED_SENTENCE = "This name is reserved for the workspace runtime's root and cannot be set. Use backend.workdir instead."
_SHOWN_MAX = 80


def _has_chdir_prefix(name: str) -> bool:
    """Kubernetes' ``hasChDirPrefix``: the name is ``.``, ``..`` or starts with ``..``, which the pattern allows."""
    return name == "." or name.startswith("..")


def _problem(name: str) -> str | None:
    """The error type for ``name``, or ``None`` when it is acceptable. ``fullmatch``: ``$`` alone would let a trailing newline through."""
    if name in RESERVED_WORKSPACE_ENV_NAMES:
        return _RESERVED
    if len(name) > MAX_ENV_NAME_LENGTH or re.fullmatch(ENV_NAME_PATTERN, name) is None or _has_chdir_prefix(name):
        return _INVALID
    return None


def _sentence(name: str, kind: str) -> str:
    if kind != _RESERVED:
        return _SENTENCES[kind]
    if name == WORKSPACE_ROOT_ENV_NAME:
        return _ROOT_RESERVED_SENTENCE
    return _TOKEN_RESERVED_SENTENCE


def _shown(name: str) -> str:
    """A name for a message: ``ascii()``-escaped and cut, so it cannot split a log line or reach a terminal raw."""
    head = ascii(name[:_SHOWN_MAX])
    return head if len(head) <= _SHOWN_MAX else head[: _SHOWN_MAX - 3] + "..."


#: A lone surrogate has no UTF-8 encoding and the problem body is written UTF-8, so it must be escaped.
_SURROGATES = re.compile(r"[\ud800-\udfff]")


def _escaped(name: str) -> str:
    """The name for the problem ``loc``: only lone surrogates are shown as their JSON escape."""
    return _SURROGATES.sub(lambda m: f"\\u{ord(m.group(0)):04x}", name)


class EnvNameRefused(ValidationError):
    """The 422 for a refused name: ``errors`` entries with ``loc`` for request names, only a message for template
    names.
    """

    def __init__(
        self,
        template_id: str,
        request_items: list[tuple[str, str]],
        template_items: list[tuple[str, str]],
    ) -> None:
        self.template_id = template_id
        self.request_items = list(request_items)
        self.template_items = list(template_items)
        listed_request = self.request_items[:MAX_LISTED]
        listed_template = self.template_items[: MAX_LISTED - len(listed_request)]
        self._errors = [
            {"loc": ["body", "overrides", "env", _escaped(name)], "msg": _sentence(name, kind), "type": kind}
            for name, kind in listed_request
        ]
        parts = [f"overrides.env.{_shown(name)}: {_sentence(name, kind)}" for name, kind in listed_request]
        parts += [f"template {template_id!r} sets env.{_shown(name)}: {_sentence(name, kind)}" for name, kind in listed_template]
        hidden = len(self.request_items) + len(self.template_items) - len(listed_request) - len(listed_template)
        if hidden:
            parts.append(f"... and {hidden} more.")
        super().__init__(" ".join(parts))

    @property
    def problem_extensions(self) -> dict[str, Any]:
        return {"errors": [dict(e) for e in self._errors]} if self._errors else {}


def refuse_bad_env_names(template: "WorkspaceTemplate", overrides: "WorkspaceTemplateOverrides | None") -> None:
    """Raise :class:`EnvNameRefused` naming every name of ``overrides.env`` and the template's ``env`` that is not
    acceptable.
    """
    request_items = [(name, kind) for name in (overrides.env if overrides is not None else {}) if (kind := _problem(name))]
    template_items = [(name, kind) for name in template.env if (kind := _problem(name))]
    if request_items or template_items:
        raise EnvNameRefused(template.id, request_items, template_items)


__all__ = [
    "ENV_NAME_PATTERN",
    "MAX_ENV_NAME_LENGTH",
    "MAX_LISTED",
    "RESERVED_WORKSPACE_ENV_NAMES",
    "RUNTIME_TOKEN_ENV_NAMES",
    "WORKSPACE_ROOT_ENV_NAME",
    "EnvNameRefused",
    "refuse_bad_env_names",
]
