"""ModelProfile CRUD router: ``kind="single"``, or an ordered ``"aggregated"`` chain of two or more other profiles.

A single profile's ``provider_id`` must name an LLMProvider and its ``config.extended`` must fit that provider's
settings catalogue (422 ``invalid_model_setting``, revalidated when the provider changes). An aggregated one needs two
or more distinct ``single`` members, never itself; order is the failover chain, so duplicates are refused, not deduped.

Deleting a profile an Agent or aggregate still names is a 409. The list route adds ``agent_count`` /
``graph_node_count``.
"""

from __future__ import annotations

from collections import Counter

from fastapi import APIRouter, Depends, HTTPException, Request

from primer.access.person import person_from_request
from pydantic import Field

from primer.api.deps import (
    get_agent_storage,
    get_llm_provider_storage,
    get_model_profile_storage,
)
from primer.api.errors import common_responses
from primer.api.pagination import parse_page
from primer.api.routers._crud import make_crud_router
from primer.api.route_tools import CrudToolDeclaration, route_tool
from primer.api.routers._references import ReferenceCheck
from primer.storage.references import MODEL_PROFILE_GRAPH_REFERENCE
from primer.api.routers.providers import _make_invalidator
from primer.common.entity_checks import EntityCheckError
from primer.model.agent import Agent
from primer.model.graph import Graph
from primer.model.model_profile import ModelProfile, ModelProfileChoice
from primer.model.provider import LLMProvider
from primer.model_profile.checks import (
    check_aggregation_valid,
    check_profile_on_update,
    check_profile_settings,
    check_provider_exists,
)
from primer.model_profile.choices import list_model_profile_choices
from primer.model.storage import (
    CursorPageResponse,
    FieldRef,
    Op,
    OffsetPage,
    OffsetPageResponse,
    PageRequest,
    Predicate,
    Value,
)

_REF_COUNT_PAGE_SIZE = 200


class ModelProfileWithUsage(ModelProfile):
    """Response-only shape: a :class:`ModelProfile` plus reference counts.

    Never persisted -- ``agent_count``/``graph_node_count`` are computed
    fresh on every ``GET /model_profiles`` (see ``_enrich_with_usage``
    below), not stored fields, so they carry no MIGRATIONS implication
    (nothing about ModelProfile's own Storage[T] shape changes).

    Distinguishing "bound" from "unbound" is exactly ``agent_count == 0
    and graph_node_count == 0`` -- zero is itself the honest, meaningful
    "unbound" answer, not a placeholder for missing data (unlike a
    provider's probe state, which needs a real tri-state; see #4/#5).
    """

    agent_count: int = Field(
        default=0,
        description=(
            "Number of Agent rows whose model.profile_id names this "
            "profile as their DEFAULT. Does not include graph nodes "
            "that override the profile per-node -- see graph_node_count."
        ),
    )
    graph_node_count: int = Field(
        default=0,
        description=(
            "Number of agent-kind Graph nodes across all graphs whose "
            "own profile_id override names this profile. A node with "
            "no override (profile_id is None) inherits its agent's "
            "default and is counted in agent_count instead, via that "
            "agent, not here."
        ),
    )


async def _enrich_with_usage(
    resp: OffsetPageResponse | CursorPageResponse, request: Request,
) -> OffsetPageResponse | CursorPageResponse:
    """Add agent / graph-node reference counts to one page of profiles: two bounded full-table scans, never one query
    per profile.
    """
    storage_provider = request.app.state.storage_provider
    agent_storage = storage_provider.get_storage(Agent)
    graph_storage = storage_provider.get_storage(Graph)

    agent_counts: Counter[str] = Counter()
    offset = 0
    while True:
        page = await agent_storage.list(
            OffsetPage(offset=offset, length=_REF_COUNT_PAGE_SIZE, want_total=False),
        )
        for agent in page.items:
            agent_counts[agent.model.profile_id] += 1
        if len(page.items) < _REF_COUNT_PAGE_SIZE:
            break
        offset += _REF_COUNT_PAGE_SIZE

    graph_node_counts: Counter[str] = Counter()
    offset = 0
    while True:
        page = await graph_storage.list(
            OffsetPage(offset=offset, length=_REF_COUNT_PAGE_SIZE, want_total=False),
        )
        for graph in page.items:
            for node in graph.nodes:
                profile_id = getattr(node, "profile_id", None)
                if profile_id:
                    graph_node_counts[profile_id] += 1
        if len(page.items) < _REF_COUNT_PAGE_SIZE:
            break
        offset += _REF_COUNT_PAGE_SIZE

    enriched = [
        ModelProfileWithUsage(
            **item.model_dump(),
            agent_count=agent_counts.get(item.id, 0),
            graph_node_count=graph_node_counts.get(item.id, 0),
        )
        for item in resp.items
    ]
    return resp.model_copy(update={"items": enriched})


def _aggregation_error(error: str, field: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"error": error, "field": field, "message": message},
    )


def _as_rest_error(exc: EntityCheckError) -> HTTPException:
    """The exception this router has always raised for the check: a 422 with ``{error, field, message}``."""
    return _aggregation_error(exc.code or "", exc.field or "", exc.message)


# The three checks below are shared with the system tools (primer/model_profile/checks.py).


async def _check_provider_exists(entity: ModelProfile, request: Request) -> None:
    """422 when ``provider_id`` names an LLMProvider that does not exist (single profiles only)."""
    try:
        await check_provider_exists(entity, storage_provider=request.app.state.storage_provider)
    except EntityCheckError as exc:
        raise _as_rest_error(exc) from exc


async def _check_aggregation_valid(entity: ModelProfile, request: Request) -> None:
    """422 when an aggregated profile's ``members`` violate the aggregation invariants (see the module docstring's second bullet
    for the full list). No-op for ``kind="single"``."""
    try:
        await check_aggregation_valid(entity, storage_provider=request.app.state.storage_provider)
    except EntityCheckError as exc:
        raise _as_rest_error(exc) from exc


async def _check_profile_settings(entity: ModelProfile, request: Request) -> None:
    """422 when a single profile's ``config.extended`` names a key or value its provider's wire does not take (no-op for aggregated profiles,
    which carry no config)."""
    try:
        await check_profile_settings(entity, storage_provider=request.app.state.storage_provider)
    except EntityCheckError as exc:
        raise _as_rest_error(exc) from exc


async def _on_pre_create(entity: ModelProfile, request: Request) -> None:
    await _check_provider_exists(entity, request)
    await _check_aggregation_valid(entity, request)
    await _check_profile_settings(entity, request)


async def _on_pre_update(
    entity: ModelProfile, existing: ModelProfile, request: Request
) -> None:
    try:
        await check_profile_on_update(entity, existing, storage_provider=request.app.state.storage_provider)
    except EntityCheckError as exc:
        raise _as_rest_error(exc) from exc


def _agent_storage_from_request(request: Request):
    """Adapt the ``Storage[Agent]`` handle to the ReferenceCheck contract."""
    return request.app.state.storage_provider.get_storage(Agent)


def _model_profile_storage_from_request(request: Request):
    """The ReferenceCheck child is ModelProfile itself: a profile can be a member of another."""
    return request.app.state.storage_provider.get_storage(ModelProfile)


# Drops the cached AggregatedLLM so the next resolve_llm() rebuilds from the row; a no-op for a single profile, so it is
# wired unconditionally.
_invalidate_aggregated_llm = _make_invalidator("invalidate_aggregated_llm")


model_profile_router = make_crud_router(
    model_cls=ModelProfile,
    grantable=True,
    storage_dep=get_model_profile_storage,
    plural="model_profiles",
    tool_declaration=CrudToolDeclaration(
        resource_id="model_profiles",
        generated_operations=frozenset({"find"}),
        curated_tool_ids={
            "create": ("system__create_model_profile",),
            "get": ("system__get_model_profile",),
            "list": ("system__list_model_profiles",),
            "update": ("system__update_model_profile",),
            "delete": ("system__delete_model_profile",),
        },
    ),
    tag="model-profiles",
    search_fields=["id", "description", "model_name"],
    on_pre_create=_on_pre_create,
    on_pre_update=_on_pre_update,
    on_update=_invalidate_aggregated_llm,
    on_delete=_invalidate_aggregated_llm,
    references=[
        ReferenceCheck(
            child_kind="agent",
            child_storage=_agent_storage_from_request,
            child_field="model.profile_id",
            error_code="in_use_by",
        ),
        ReferenceCheck(
            child_kind="model_profile (aggregate member)",
            child_storage=_model_profile_storage_from_request,
            child_field="members",
            op=Op.CONTAINS,
            error_code="in_use_by",
        ),
        ReferenceCheck.from_spec(MODEL_PROFILE_GRAPH_REFERENCE),
    ],
    enrich_list=_enrich_with_usage,
)


# ``model_profile_router`` is admin-only, but any signed-in user's agent names a profile, so this serves id,
# description, kind and context length only.
# Mounted BEFORE it (``_app_routes.py``): ``/model_profiles/choices`` would otherwise read as a profile id.
model_profile_choices_router = APIRouter(tags=["model-profiles"])


@model_profile_choices_router.get(
    "/model_profiles/choices",
    response_model=OffsetPageResponse[ModelProfileChoice] | CursorPageResponse[ModelProfileChoice],
    summary="List model profiles by id, description, kind and context length (any signed-in user)",
    responses=common_responses(400, 422, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__list_model_profile_choices",))
async def list_model_profile_choices_route(
    request: Request,
    page: PageRequest = Depends(parse_page),
    storage=Depends(get_model_profile_storage),
) -> OffsetPageResponse[ModelProfileChoice] | CursorPageResponse[ModelProfileChoice]:
    """One page of model profiles, sorted by id, each as ``{id, description, kind, context_length}``.

    Paged like ``GET /v1/model_profiles``: ``limit`` (1-200, default 20) with ``offset`` or ``cursor``. ``kind`` is ``single`` or
    ``aggregated``; ``context_length`` is the stored window, null for an aggregated profile. The provider, the model name, the
    members and the ``config`` are never part of the answer.
    """
    return await list_model_profile_choices(storage, page, person_from_request(request))


__all__ = ["ModelProfileWithUsage", "model_profile_choices_router", "model_profile_router"]
