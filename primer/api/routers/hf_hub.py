"""``POST /v1/huggingface/_check_models``: can this token pull these models?

Asked before a Hugging Face provider is created (the Register overlay, and ``check_huggingface_models``); stores
nothing. Admin-gated: it spends the deployment's network and the token is a credential.
"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, Field

from primer.api.errors import common_responses
from primer.api.route_tools import route_tool
from primer.common.hf_hub import MAX_MODELS_PER_CHECK, HfModelCheck, check_hf_models

hf_hub_router = APIRouter(tags=["providers"])


class _HfCheckBody(BaseModel):
    models: list[str] = Field(
        ...,
        min_length=1,
        max_length=MAX_MODELS_PER_CHECK,
        description="Model names to look up, as `namespace/name` (or a bare `name`). The answer lists them in this order.",
    )
    token: str | None = Field(
        default=None,
        description="Hugging Face token for the requests. Leave out for public models; a gated or private model needs the token of an account that can read it.",
    )


class _HfCheckAnswer(BaseModel):
    models: list[HfModelCheck] = Field(..., description="One verdict per requested model, in the order requested.")


@hf_hub_router.post(
    "/huggingface/_check_models",
    response_model=_HfCheckAnswer,
    responses=common_responses(422),
    summary=(
        "Check, before registering a Hugging Face provider, that each model exists on the Hub and that the token can pull it. "
        "Stores nothing; a model the Hub refuses is a result in the 200 answer."
    ),
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__check_huggingface_models",))
async def check_huggingface_models_route(body: _HfCheckBody) -> _HfCheckAnswer:
    return _HfCheckAnswer(models=await check_hf_models(body.models, token=body.token))
