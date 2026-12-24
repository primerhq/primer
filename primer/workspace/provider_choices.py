"""The workspace providers a signed-in user may see: id, kind and label, never how to reach them (platform revamp 2026-10, plan 08 task 7).

``GET /v1/workspace_providers`` is admin-only, because a provider row carries its connection: a kubeconfig path, a service-account
token and cluster address, a remote runtime's TLS key, a local root folder. A non-admin still has to name a provider when they write a
template (``provider_id``), and the console's template form shows a "Runs on" menu of them, so ``GET /v1/workspace_providers/_choices``
and the ``workspaces::list_workspace_provider_choices`` tool answer from here with the least that needs: a
:class:`~primer.model.workspace.WorkspaceProviderChoice` per provider, ``id``, ``kind``, ``label`` and ``default_image``, sorted by id.
Both read the rows through :func:`list_provider_choices`, so the route and the tool cannot disagree on what a user sees.

``default_image`` exists for the Docker form: a container provider runs :data:`~primer.model.workspace.DOCKER_RUNTIME_IMAGE` when a
template names no image, and the form pre-fills it (design 20 Q6). Local and Kubernetes have no image to pre-fill, so theirs is ``None``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from primer.access.person import Person
from primer.access.policy import visible_predicate
from primer.model.runner import RunnerMachine
from primer.model.storage import CursorPage, OrderBy
from primer.model.workspace import (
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
    """The choice a provider row is listed as: its id, its backend kind, what a person calls it, and the image it pre-fills.

    ``machine`` is the row's matching :class:`~primer.model.runner.RunnerMachine` (spec 5.1), read by whichever
    caller loaded it; ``None`` (a remote machine that has never joined, or a caller that has not looked one up
    yet) answers ``machine_kinds=None, online=False`` rather than raising. Ignored for every kind but ``remote``.
    """
    kind = row.provider.value
    if kind == "container":
        runtime = row.config.runtime
        return WorkspaceProviderChoice(
            id=row.id, kind="container", label=_CONTAINER_LABELS.get(runtime, runtime), default_image=DOCKER_RUNTIME_IMAGE,
        )
    if kind == "kubernetes":
        return WorkspaceProviderChoice(id=row.id, kind="kubernetes", label="Kubernetes")
    if kind == "remote":
        machine_kinds = list(machine.report.kinds) if machine is not None and machine.report is not None else None
        online = machine.online(now or datetime.now(timezone.utc)) if machine is not None else False
        return WorkspaceProviderChoice(
            id=row.id, kind="remote", label="Remote machine", machine_kinds=machine_kinds, online=online,
        )
    return WorkspaceProviderChoice(id=row.id, kind="local", label="Local")


async def list_provider_choices(
    storage: Any, person: Person | None = None, *, machine_storage: Any = None,
) -> WorkspaceProviderChoices:
    """Every provider in ``storage`` as a choice, sorted by id.

    The rows are read a page at a time by cursor, so a provider deleted between two pages cannot move another across the boundary
    (an offset walk would skip it), and sorted here as well, so the order does not depend on the backend's collation. A ``person`` is offered
    the providers they may use (a use grant, or public; admins all), filtered in the storage query.

    ``machine_storage`` is the ``Storage[RunnerMachine]`` handle (from the same ``StorageProvider``), read in ONE
    query for all remote providers (not per provider), so a remote choice carries the machine's real online state
    and kinds: a non-admin sees whether the machine they were granted is online and which kinds it offers before
    they pick it. ``None`` (a caller that has not looked one up) answers ``machine_kinds=None, online=False``.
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
