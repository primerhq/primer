"""Who references a secret: the scan behind the console's list and cache invalidation. Any ``${secret:NAME}`` in a
``SecretStr`` field counts, mixed with literal text or not.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, SecretStr

from primer.access.person import Person
from primer.access.policy import visible_predicate
from primer.model.storage import OffsetPage
from primer.secret.placeholders import find_placeholders

#: The row kinds that can carry a reference: (the collection plural the console links, the stored model).
_ROW_KINDS: tuple[tuple[str, Any], ...] = (
    ("llm_providers", "primer.model.provider:LLMProvider"),
    ("embedding_providers", "primer.model.provider:EmbeddingProvider"),
    ("cross_encoder_providers", "primer.model.provider:CrossEncoderProvider"),
    ("semantic_search_providers", "primer.model.provider:SemanticSearchProvider"),
    ("stt_providers", "primer.model.provider:SpeechToTextProvider"),
    ("tts_providers", "primer.model.provider:TextToSpeechProvider"),
    ("toolsets", "primer.model.providers.toolset:Toolset"),
    ("workspace_templates", "primer.model.workspace:WorkspaceTemplate"),
    ("channels", "primer.model.channel:Channel"),
    ("channel_providers", "primer.model.channel:ChannelProvider"),
    ("web_search_providers", "primer.model.web_search:WebSearchProvider"),
    ("web_fetch_providers", "primer.model.web_fetch:WebFetchProvider"),
    ("artifact_storage_providers", "primer.model.providers.artifact:ArtifactStorageProvider"),
    ("oidc_providers", "primer.model.oidc:OidcProvider"),
    ("workspace_providers", "primer.model.workspace:WorkspaceProvider"),
    ("triggers", "primer.model.trigger:Trigger"),
)

#: One storage page; the scan pages until a short page ends the kind.
_PAGE_SIZE = 200


@dataclass(frozen=True)
class SecretUsage:
    """One row field that names a secret: ``kind`` (collection plural), row ``id`` and dotted ``field``."""

    kind: str
    id: str
    field: str


def _secret_fields(value: Any, prefix: str, out: list[tuple[str, str]]) -> None:
    """Collect ``(dotted path, plaintext)`` of every ``SecretStr`` leaf; a python-mode dump keeps them as objects."""
    if isinstance(value, SecretStr):
        out.append((prefix, value.get_secret_value()))
        return
    if isinstance(value, dict):
        for key, sub in value.items():
            _secret_fields(sub, f"{prefix}.{key}" if prefix else str(key), out)
        return
    if isinstance(value, list):
        for index, sub in enumerate(value):
            _secret_fields(sub, f"{prefix}.{index}", out)


def _row_kinds() -> list[tuple[str, type[BaseModel]]]:
    """The section-2 row kinds, with their model classes imported at call time (avoids an import cycle at module load)."""
    import importlib

    out: list[tuple[str, type[BaseModel]]] = []
    for plural, dotted in _ROW_KINDS:
        module_name, _, cls_name = dotted.partition(":")
        out.append((plural, getattr(importlib.import_module(module_name), cls_name)))
    return out


async def rows_referencing(
    name: str,
    *,
    storage_provider: Any,
    person: Person | None,
) -> list[SecretUsage]:
    """The rows whose credential field names ``name``.

    With a ``person``, only rows they may see; ``None`` (invalidation) scans all. For workspaces only ``overrides.env``
    counts.
    """
    predicate = None if person is None else visible_predicate(person)
    usages: list[SecretUsage] = []
    for kind, model in _row_kinds():
        storage = storage_provider.get_storage(model)
        offset = 0
        while True:
            page = await storage.find(
                predicate, OffsetPage(offset=offset, length=_PAGE_SIZE, want_total=False)
            )
            for row in page.items:
                fields: list[tuple[str, str]] = []
                _secret_fields(row.model_dump(mode="python"), "", fields)
                for path, value in fields:
                    if name in find_placeholders(value):
                        usages.append(SecretUsage(kind=kind, id=row.id, field=path))
            if len(page.items) < _PAGE_SIZE:
                break
            offset += _PAGE_SIZE
    # Workspaces are scanned by hand, only ``overrides.env``: the template half is counted as ``workspace_templates``,
    # and the runtime token is a connection coordinate, not a credential field.
    from primer.model.workspace import Workspace

    storage = storage_provider.get_storage(Workspace)
    offset = 0
    while True:
        page = await storage.find(predicate, OffsetPage(offset=offset, length=_PAGE_SIZE, want_total=False))
        for row in page.items:
            if row.overrides is None:
                continue
            for key, value in row.overrides.env.items():
                if name in find_placeholders(value.get_secret_value()):
                    usages.append(SecretUsage(kind="workspaces", id=row.id, field=f"env.{key}"))
        if len(page.items) < _PAGE_SIZE:
            break
        offset += _PAGE_SIZE
    return usages


async def rows_with_referrer(user_id: str, *, storage_provider: Any) -> dict[str, set[str]]:
    """``kind -> {row id}`` of rows recording ``user_id`` as ``secret_referrer``: what to drop when that user loses
    access.
    """
    from primer.model.storage import Op
    from primer.storage.q import Q

    out: dict[str, set[str]] = {}
    for kind, model in _row_kinds():
        storage = storage_provider.get_storage(model)
        offset = 0
        while True:
            page = await storage.find(
                Q(model).where_op("secret_referrer", Op.EQ, user_id).build(),
                OffsetPage(offset=offset, length=_PAGE_SIZE, want_total=False),
            )
            if page.items:
                out.setdefault(kind, set()).update(row.id for row in page.items)
            if len(page.items) < _PAGE_SIZE:
                break
            offset += _PAGE_SIZE
    return out


__all__ = ["SecretUsage", "rows_referencing", "rows_with_referrer"]
