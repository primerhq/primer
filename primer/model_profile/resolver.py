"""Resolve a model profile to the concrete facts a call needs: the single seam every executor-build path goes through,
taking ids rather than an
:class:`~primer.model.agent.Agent` so the precedence rule lives in one place. Two entry points: :func:`resolve_model`
(facts only, no adapter) and
:func:`resolve_llm` (the (LLM, ResolvedModel) pair every execution path needs).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from primer.access.person import Person
from primer.access.policy import level_of
from primer.int.storage_provider import StorageProvider
from primer.model.except_ import ConfigError, NotFoundError
from primer.model.model_profile import ModelProfile, ModelProfileConfig
from primer.model.providers.llm import LLMProvider

if TYPE_CHECKING:
    from primer.api.registries.provider_registry import ProviderRegistry
    from primer.int.llm import LLM


@dataclass(frozen=True)
class ResolvedModel:
    """Everything a turn needs to make a call, flattened from a profile. Frozen because it is threaded through executor
    construction. For an aggregated profile ``provider_id`` and ``model_name`` are ``None`` (fabricating one would
    misrepresent which member served a call); ``context_length`` is always concrete: for "single" the profile's own
    value, for "aggregated" the MIN over the resolved members' context lengths.
    """

    profile_id: str
    provider_id: str | None
    model_name: str | None
    context_length: int
    config: ModelProfileConfig


async def _flatten(storage, row: ModelProfile) -> ResolvedModel:
    if row.kind == "single":
        return ResolvedModel(
            profile_id=row.id,
            provider_id=row.provider_id,
            model_name=row.model_name,
            context_length=row.context_length,
            config=row.config,
        )
    # aggregated: no single provider/model to report (see ResolvedModel's
    # docstring); context_length is the MIN over members so a caller
    # never overpromises the window.
    assert row.members is not None
    member_lengths: list[int] = []
    for member_id in row.members:
        member = await storage.get(member_id)
        if member is None:
            raise NotFoundError(
                f"ModelProfile {row.id!r} member {member_id!r} does not exist"
            )
        if member.kind != "single" or member.context_length is None:
            # CRUD-time validation on the model_profiles router rejects a
            # non-single member eagerly (v1: no nested aggregation), so
            # this should be unreachable in normal operation. Raising
            # rather than recursing keeps that invariant enforced here
            # too instead of silently computing a wrong number if it is
            # ever violated (e.g. by a future write path that forgets
            # the check).
            raise ConfigError(
                f"ModelProfile {row.id!r} member {member_id!r} is not a "
                f"single-kind profile; nested aggregation should have "
                f"been rejected when {row.id!r} was written"
            )
        member_lengths.append(member.context_length)
    return ResolvedModel(
        profile_id=row.id,
        provider_id=None,
        model_name=None,
        context_length=min(member_lengths),
        config=row.config,
    )


async def resolve_model(
    storage_provider: StorageProvider,
    *,
    default_profile_id: str,
    override_profile_id: str | None = None,
) -> ResolvedModel:
    """Resolve the profile a turn should run under, facts only. ``override_profile_id`` wins when set; an override
    naming a profile that does not exist is an error rather than a silent fallback. Raises
    :class:`~primer.model.except_.NotFoundError` when the resolved profile (or any aggregated member) is absent.
    """
    profile_id = override_profile_id or default_profile_id
    storage = storage_provider.get_storage(ModelProfile)
    row = await storage.get(profile_id)
    if row is None:
        raise NotFoundError(f"ModelProfile {profile_id!r} does not exist")
    return await _flatten(storage, row)


async def require_profile_use(storage_provider: StorageProvider, person: Person, row: ModelProfile) -> None:
    """Raise :class:`~primer.authz.ProfileUnusable` unless ``person`` may use ``row`` AND every LLM provider it resolves
    to. The use grant is on the profile the run names: a grant on an aggregate covers its members; a grant on a member
    never covers the aggregate (plan Decision 6).
    """
    from primer.authz import ProfileUnusable

    if level_of(person, row.access) is None:
        raise ProfileUnusable(row.id)
    storage = storage_provider.get_storage(ModelProfile)
    provider_ids: list[str] = []
    if row.kind == "single":
        provider_ids.append(row.provider_id)
    else:
        for member_id in row.members or []:
            member = await storage.get(member_id)
            if member is not None and member.provider_id:
                provider_ids.append(member.provider_id)
    for provider_id in dict.fromkeys(provider_ids):
        provider = await storage_provider.get_storage(LLMProvider).get(provider_id)
        # (A row with no access block, a test double, is unrestricted.)
        access = getattr(provider, "access", None)
        if access is not None and level_of(person, access) is None:
            raise ProfileUnusable(row.id)


async def require_named_profile(
    storage_provider: StorageProvider, person: Person, profile_id: str,
) -> None:
    """The session create/switch gate: ``profile_id`` must name a stored ModelProfile ``person`` may use.

    An unreadable profile answers the same missing-row 404 as a missing one, so the answer never leaks that the row
    exists. Mirrors the agent and graph checks (access-control P4 Task 4).
    """
    from primer.authz import ProfileUnusable

    row = await storage_provider.get_storage(ModelProfile).get(profile_id)
    if row is not None:
        try:
            await require_profile_use(storage_provider, person, row)
        except ProfileUnusable:
            row = None
    if row is None:
        raise NotFoundError(f"ModelProfile {profile_id!r} does not exist")


async def resolve_llm(
    storage_provider: StorageProvider,
    provider_registry: "ProviderRegistry",
    *,
    default_profile_id: str,
    override_profile_id: str | None = None,
    person: Person | None = None,
) -> tuple["LLM", ResolvedModel]:
    """Resolve both the adapter and the model facts for one turn. ``person`` makes the call a USE: the profile it names
    and the LLM providers behind it must be usable by them (:func:`require_profile_use`), else ``ProfileUnusable``.
    ``kind == "single"`` delegates to ``provider_registry.get_llm``; ``kind == "aggregated"`` delegates to
    ``get_aggregated_llm``, which returns the SAME :class:`~primer.llm.aggregated.AggregatedLLM` instance for a given
    profile id: a fresh instance every call would reset ``AggregatedLLM._cursor`` to 0, so ROUND_ROBIN routing would
    never rotate past member[0].
    :func:`resolve_member` recurses by member PROFILE id through this function.
    """
    profile_id = override_profile_id or default_profile_id
    storage = storage_provider.get_storage(ModelProfile)
    row = await storage.get(profile_id)
    if row is None:
        raise NotFoundError(f"ModelProfile {profile_id!r} does not exist")
    if person is not None:
        await require_profile_use(storage_provider, person, row)
    resolved = await _flatten(storage, row)
    if row.kind == "single":
        llm = await provider_registry.get_llm(row.provider_id)
        return llm, resolved

    async def _resolve_member(member_id: str) -> tuple["LLM", ResolvedModel]:
        return await resolve_llm(
            storage_provider, provider_registry, default_profile_id=member_id,
        )

    llm = await provider_registry.get_aggregated_llm(
        profile_id, resolve_member=_resolve_member,
    )
    return llm, resolved


__all__ = ["ResolvedModel", "require_named_profile", "require_profile_use", "resolve_llm", "resolve_model"]
