"""The workspace providers a signed-in user may see: id, kind, label and default image, never how to reach them.

``GET /v1/workspace_providers`` is admin-only (a row holds kubeconfig paths, tokens, TLS keys and folders); the
``_choices`` route and ``list_workspace_provider_choices`` both read through :func:`list_provider_choices`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from primer.access.person import Person
from primer.access.policy import visible_predicate
from primer.model.runner import RunnerMachine
from primer.model.storage import CursorPage, OrderBy
from primer.model.workspace import (
    BROWSER_RUNTIME_IMAGE,
    DOCKER_RUNTIME_IMAGE,
    WorkspaceProvider,
    WorkspaceProviderChoice,
    WorkspaceProviderChoices,
)

# A walk over every provider asks for full pages of this many rows (the storage layer caps a page at 200).
_PAGE = 200

# What a person calls each kind of container runtime. ``containerd`` is spelled the way its project spells it.
_CONTAINER_LABELS = {"docker": "Docker", "podman": "Podman", "containerd": "containerd"}


def provider_choice(
    row: WorkspaceProvider, machine: "RunnerMachine | None" = None, *, now: datetime | None = None,
) -> WorkspaceProviderChoice:
    """The choice a provider row is listed as; ``machine`` (remote only) gives ``machine_kinds`` and ``online``."""
    kind = row.provider.value
    if kind == "container":
        runtime = row.config.runtime
        return WorkspaceProviderChoice(
            id=row.id, kind="container", label=_CONTAINER_LABELS.get(runtime, runtime), default_image=DOCKER_RUNTIME_IMAGE,
            browser_image=BROWSER_RUNTIME_IMAGE,
        )
    if kind == "kubernetes":
        return WorkspaceProviderChoice(
            id=row.id, kind="kubernetes", label="Kubernetes", browser_image=BROWSER_RUNTIME_IMAGE,
        )
    if kind == "remote":
        machine_kinds = list(machine.report.kinds) if machine is not None and machine.report is not None else None
        online = machine.online(now or datetime.now(timezone.utc)) if machine is not None else False
        return WorkspaceProviderChoice(
            id=row.id, kind="remote", label="Remote machine", browser_image=BROWSER_RUNTIME_IMAGE,
            machine_kinds=machine_kinds, online=online,
        )
    return WorkspaceProviderChoice(id=row.id, kind="local", label="Local")


async def list_provider_choices(
    storage: Any, person: Person | None = None, *, machine_storage: Any = None,
) -> WorkspaceProviderChoices:
    """Every provider as a choice, sorted by id (paged by cursor), only those ``person`` may use (admins all).

    ``machine_storage`` is read in ONE query for all remote providers; without it a remote choice reads as offline.
    """
    visible = visible_predicate(person) if person is not None else None
    rows: list[WorkspaceProvider] = []
    cursor: str | None = None
    while True:
        request = CursorPage(cursor=cursor, length=_PAGE)
        order = [OrderBy(field="id", direction="asc")]
        page = await storage.list(request, order_by=order) if visible is None else await storage.find(visible, request, order_by=order)
        rows.extend(page.items)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    machines = await machines_by_provider(machine_storage, [row.id for row in rows if row.provider.value == "remote"])
    now = datetime.now(timezone.utc)
    return WorkspaceProviderChoices(
        items=sorted(
            (provider_choice(row, machines.get(row.id), now=now) for row in rows),
            key=lambda choice: choice.id,
        )
    )


async def machines_by_provider(machine_storage: Any, provider_ids: list[str]) -> dict[str, RunnerMachine]:
    """The ``RunnerMachine`` rows of the given providers, in one query for all of them (never per provider)."""
    if not provider_ids or machine_storage is None:
        return {}
    from primer.model.storage import FieldRef, Op, Predicate, Value

    predicate = Predicate(left=FieldRef(name="id"), op=Op.IN, right=Value(value=list(provider_ids)))
    out: dict[str, RunnerMachine] = {}
    cursor: str | None = None
    while True:
        page = await machine_storage.find(
            predicate, CursorPage(cursor=cursor, length=_PAGE), order_by=[OrderBy(field="id", direction="asc")]
        )
        out.update({row.id: row for row in page.items})
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    return out


__all__ = ["list_provider_choices", "machines_by_provider", "provider_choice"]
