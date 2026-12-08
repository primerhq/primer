"""Who references a secret: the rows that name it in a credential field.

The shared scan behind the console's per-secret "rows that reference it" list and the
invalidation caller (which needs the same scan to know what to drop). A match is any
``${secret:NAME}`` placeholder in a row's ``SecretStr`` credential fields - whole-value or
mixed (spec 5.5 serves a whole-value reference as itself, but a field that mixes a literal
with a reference still names the secret and must be counted, so the scan keys off
:func:`~primer.secret.placeholders.find_placeholders`, not the whole-value check).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, SecretStr

from primer.access.person import Person
from primer.access.policy import visible_predicate
from primer.model.storage import OffsetPage
from primer.secret.placeholders import find_placeholders

#: The row kinds of spec section 2 that can carry a secret reference, as
#: (the collection's plural, the stored model). The plural is what the
#: console deep-links; the model is what ``get_storage`` wants.
_ROW_KINDS: tuple[tuple[str, Any], ...] = (
    ("llm_providers", "primer.model.provider:LLMProvider"),
    ("embedding_providers", "primer.model.provider:EmbeddingProvider"),
    ("cross_encoder_providers", "primer.model.provider:CrossEncoderProvider"),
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
    """One row field that names a secret.

    ``kind`` is the row kind's collection plural (what the console links), ``id``
    the row's own id, and ``field`` the dotted path the placeholder sits in
    (``config.api_key``, ``config.headers.Authorization``).
    """

    kind: str
    id: str
    field: str


def _secret_fields(value: Any, prefix: str, out: list[tuple[str, str]]) -> None:
    """Collect ``(dotted path, plaintext)`` of every ``SecretStr`` leaf under a ``model_dump(mode="python")`` tree.

    A ``model_dump(mode="python")`` of a row is a plain dict/list/scalar tree except
    that ``SecretStr`` fields keep their object (the JSON serializers only run in
    ``json`` mode), so walking it finds every credential field at its dotted path.
    """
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
    """Every section-2 row whose credential field names ``name``.

    With a ``person`` the scan is scoped to the rows that person may see (the same
    visibility the row's own list serves: an admin sees everything, a user sees their
    own, the shared and the public); with ``None`` (the invalidation caller) it scans
    every row. A match is any ``${secret:NAME}`` occurrence in a ``SecretStr`` field,
    whole-value or mixed. The Workspace row kind is an exception to the whole-row walk:
    only its ``overrides.env`` values are checked (the template half is the
    ``workspace_templates`` kind's, the runtime token is a connection coordinate).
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
    # The Workspace row kind carries its references only in the override env,
    # so it is scanned by hand instead of by the whole-row walk: a whole-row
    # walk would double-count the template_snapshot (the workspace_templates
    # kind already covers it) and drag in the runtime token, which is a
    # connection coordinate, not a spec section 2 credential field.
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
    """``kind -> {row id}`` of every section-2 row that recorded ``user_id`` as its ``secret_referrer``.

    The invalidation caller's twin of :func:`rows_referencing` (spec 5.3): a referrer who is disabled,
    deleted or demoted must drop the builds that resolved as them, and the scan is the stored stamp
    itself, so it is exact and needs no walk of the credential fields.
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
