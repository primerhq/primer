"""System tools that probe a provider before it is registered: the Hugging Face Hub model check and the draft tests of embedding and cross-encoder providers.

Split out of :mod:`primer.toolset.system` like the other ``_system_*`` modules. These tools take no per-build dependency (they read no storage and no registry: they ask
the Hub or the provider's own endpoint and store nothing), so :func:`probe_tools` builds them standalone and ``build_system_toolset`` registers the result.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, ValidationError

from primer.common.hf_hub import MAX_MODELS_PER_CHECK, check_hf_models
from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import ConfigError
from primer.model.yield_ import ToolContext
from primer.toolset._describe import make_tool
from primer.toolset._helpers import err as _err, ok as _ok
from primer.toolset._system_common import SYSTEM_TOOLSET_ID, _err_from_validation
from primer.toolset.internal import ToolHandler


class _CheckHuggingFaceArgs(BaseModel):
    """Arguments of ``check_huggingface_models`` (the body of ``POST /v1/huggingface/_check_models``)."""

    models: list[str] = Field(
        ...,
        min_length=1,
        max_length=MAX_MODELS_PER_CHECK,
        description="Model names to look up on the Hub, as `namespace/name` (or a bare `name`), 1 to 50. The result lists them in this order.",
    )
    token: str | None = Field(
        default=None,
        description="Hugging Face token to check with. Leave out for public models; a gated or private model needs the token of an account that can read it.",
    )


def _check_huggingface_models_tool() -> tuple[str, tuple[Tool, ToolHandler]]:
    async def _handler(arguments: dict) -> ToolCallResult:
        try:
            args = _CheckHuggingFaceArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        results = await check_hf_models(args.models, token=args.token)
        return _ok({"models": [check.model_dump() for check in results]})

    name = "check_huggingface_models"
    return name, (
        make_tool(
            id=name,
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_CheckHuggingFaceArgs.model_json_schema(),
            required_role="admin",
        ),
        _handler,
    )


class _DraftTestArgs(BaseModel):
    """Arguments of ``test_embedding_provider`` and ``test_cross_encoder_provider``: the draft row, every key optional (the body of the ``_test`` routes)."""

    provider: str | None = Field(
        default=None,
        description="The provider kind of the draft. Embedding: `openai`, `gemini` or `huggingface`. Cross encoder: `huggingface` (the default, there is no other).",
    )
    config: dict[str, Any] | None = Field(
        default=None,
        description=(
            "The kind's connection config, as it would be saved: `{url, api_key?}` for `openai`, `{api_key?}` for `gemini`, `{token?}` for `huggingface`. "
            "A missing config is an empty one."
        ),
    )
    models: list[Any] | None = Field(
        default=None,
        description=(
            "The models the provider would carry, as rows: `[{name}]` for an embedding provider, `[{name, max_pair_length?}]` for a cross encoder. "
            "A `huggingface` draft needs at least one (1 to 50): each is looked up on the Hub. `openai` and `gemini` ignore their content."
        ),
    )


def _test_embedding_provider_tool(secret_provider: Any | None = None) -> tuple[str, tuple[Tool, ToolHandler]]:
    async def _handler(arguments: dict[str, Any], *, ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _DraftTestArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # Imported here: the API router imports the registries, and the registries import the toolsets.
        from primer.access.person import person_for_tool
        from primer.api.routers.providers import embedding_draft_test

        # Spec 2.4: a ${secret:NAME} the draft names is resolved as the call's acting person (the REST draft route resolves as its caller) before the probe: the upstream gets the key, and a refused name is the same error the REST path gives (naming the secret) with nothing sent upstream.
        try:
            return _ok(await embedding_draft_test(
                args.model_dump(exclude_none=True),
                identity=person_for_tool(ctx), provider=secret_provider,
            ))
        except ConfigError as exc:
            return _err(exc.message, error_type="unavailable")

    name = "test_embedding_provider"
    return name, (
        make_tool(
            id=name,
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_DraftTestArgs.model_json_schema(),
            required_role="admin",
        ),
        _handler,
    )


def _test_cross_encoder_provider_tool(secret_provider: Any | None = None) -> tuple[str, tuple[Tool, ToolHandler]]:
    async def _handler(arguments: dict[str, Any], *, ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _DraftTestArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        from primer.access.person import person_for_tool
        from primer.api.routers.providers import cross_encoder_draft_test

        try:
            return _ok(await cross_encoder_draft_test(
                args.model_dump(exclude_none=True),
                identity=person_for_tool(ctx), provider=secret_provider,
            ))
        except ConfigError as exc:
            return _err(exc.message, error_type="unavailable")

    name = "test_cross_encoder_provider"
    return name, (
        make_tool(
            id=name,
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_DraftTestArgs.model_json_schema(),
            required_role="admin",
        ),
        _handler,
    )


def probe_tools(secret_provider: Any | None = None) -> dict[str, tuple[Tool, ToolHandler]]:
    """The probe tools, keyed by tool id, ready for ``build_system_toolset`` to register.

    ``secret_provider`` wires the draft configs' ``${secret:NAME}`` resolution (spec 2.4): a draft probed through the tools is resolved as the call's acting person, the same identity the REST draft routes take from their request. ``None`` (standalone/test builders without a secret store) leaves a placeholder unresolved, as the REST route does without a provider.
    """
    return dict(
        [
            _check_huggingface_models_tool(),
            _test_embedding_provider_tool(secret_provider),
            _test_cross_encoder_provider_tool(secret_provider),
        ]
    )
