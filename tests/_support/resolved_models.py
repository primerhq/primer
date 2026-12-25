"""Resolved models that tests give to an agent loop."""

from __future__ import annotations

from primer.model.model_profile import ModelProfileConfig
from primer.model_profile import ResolvedModel


def resolved_model() -> ResolvedModel:
    return ResolvedModel(profile_id="test-profile", provider_id="test-provider", model_name="m", context_length=128_000, config=ModelProfileConfig())


def small_window_model() -> ResolvedModel:
    return ResolvedModel(
        profile_id="test-profile", provider_id="test-provider",
        model_name="m", context_length=4096, config=ModelProfileConfig(),
    )


def numbered_model() -> ResolvedModel:
    return ResolvedModel(
        profile_id="prof-1",
        provider_id="prov-1",
        model_name="m-1",
        context_length=1000,
        config=ModelProfileConfig(),
    )
