"""Shared provider pieces: ``Limits`` and the HTTP api-key config."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field, PlainSerializer, PositiveInt, SecretStr, ValidationInfo, model_validator

from primer.model.common import SERVING_NON_ADMIN, reading_a_stored_row
from primer.model.masked_url import MaskedUserinfoUrl
from primer.secret.placeholders import placeholder_name


def _mask_with_tail(secret: SecretStr) -> str:
    """Mask an api key but show its last 4 characters (4 or fewer stay masked; a ``${secret:NAME}`` reference is a name,
    served as is).
    """
    value = secret.get_secret_value()
    if placeholder_name(value) is not None:
        return value
    if len(value) <= 4 or SERVING_NON_ADMIN.get():  # a non-admin reading a global setting sees no tail
        return "**********"
    return "**********" + value[-4:]


# For LLM and embedding api-key fields only; passwords, DSNs and other secrets keep the full mask. JSON mode only:
# probes need the real value in a python-mode dump.
ApiKeySecret = Annotated[
    SecretStr,
    PlainSerializer(_mask_with_tail, return_type=str, when_used="json"),
]


class _HttpApiKeyConfig(BaseModel):
    """Shared shape for HTTP providers authenticated by an API key.

    Not intended to be used directly; subclass it for each concrete provider
    so that type checkers can keep the providers distinct even when their
    connection fields are identical.

    ``api_key`` is optional at the schema level so operators can register
    self-hosted endpoints (LM Studio, vLLM, llama.cpp server, a sidecar
    proxy that injects auth) that don't require a bearer token. Adapters
    that talk to providers which *do* require auth surface a 401 from
    the upstream provider at call time, which is the natural place for
    that error to manifest.
    """

    url: MaskedUserinfoUrl = Field(
        ...,
        description="Base URL of the provider's HTTP endpoint.",
    )
    api_key: ApiKeySecret | None = Field(
        default=None,
        description=(
            "Optional API key forwarded as the Authorization bearer. "
            "Leave unset for unauthenticated endpoints (LM Studio, "
            "self-hosted vLLM, etc.); the upstream provider will return "
            "401 at call time if it actually requires authentication."
        ),
    )


class Limits(BaseModel):
    """Rate-limit settings the client must respect for a provider."""

    max_concurrency: PositiveInt = Field(
        ...,
        description="Maximum number of in-flight requests allowed at once.",
    )
    request_timeout_seconds: float | None = Field(
        default=300.0,
        ge=0.0,
        description=(
            "Per-event inactivity timeout in seconds for LLM streaming calls. "
            "If no event arrives from the provider within this window the stream "
            "is aborted and the turn fails cleanly, releasing the concurrency "
            "slot. This is a stall timeout (no new event received) -- not a "
            "total-generation cap, so long but progressing responses are not "
            "interrupted. Set to None to disable. "
            "LM Studio note: LM Studio can stall mid-generation on large models "
            "or low-memory hardware; the default 300 s covers most real runs. "
            "Lower it (e.g. 60) if you want faster failure detection at the "
            "cost of killing slower generations. This is the per-event STALL "
            "timeout during streaming; it is distinct from "
            "``connect_timeout_seconds`` below, which bounds opening the stream."
        ),
    )
    connect_timeout_seconds: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "Timeout in seconds for ESTABLISHING the provider response after a "
            "concurrency slot has been acquired -- i.e. opening the stream / "
            "receiving the first bytes, which on a just-in-time backend includes "
            "a COLD MODEL LOAD. ``None`` (the default) means no connect bound: a "
            "slow cold load is never aborted, it waits as long as the upstream "
            "needs. Set a value to fail fast when a held slot's upstream never "
            "begins responding (e.g. a dead endpoint). Distinct from "
            "``request_timeout_seconds`` (the per-event stall timeout during "
            "streaming). Honoured by LLM and embedding adapters that open a "
            "network request; not applicable to local (in-process) backends."
        ),
    )
    total_timeout_seconds: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "Wall-clock ceiling in seconds for ONE full streamed generation, "
            "measured from the first wait after the stream opens. ``None`` "
            "(the default) means no ceiling. This is the RUNAWAY-GENERATION "
            "backstop: a model that keeps emitting tokens forever (e.g. a "
            "small local model free-running on a structured-output request) "
            "never trips the per-event stall timeout because events keep "
            "arriving -- this cap aborts such a generation cleanly, failing "
            "the turn and releasing the concurrency slot. Set it comfortably "
            "above your slowest legitimate generation. The three timeouts "
            "compose: ``connect_timeout_seconds`` bounds opening the stream "
            "(incl. cold model load), ``request_timeout_seconds`` bounds each "
            "gap between events, and this bounds the whole generation."
        ),
    )
    max_retries: int = Field(
        default=3,
        ge=0,
        description=(
            "How many times to replay a stream that failed at the TRANSPORT "
            "level (connection dropped, timeout, upstream 5xx, or a 429). "
            "With the default of 3, a call makes 4 attempts in all: the "
            "initial attempt plus 3 retries. A request the API explicitly "
            "rejected -- bad request, unsupported content, unknown model, "
            "bad credentials -- is never retried, because replaying it "
            "reproduces the same rejection and only delays the error. "
            "Retries stop at the first streamed event: once output has "
            "reached the consumer, re-running the call would duplicate "
            "tokens a user may already be reading. In an agent's turn these "
            "are only the quick first attempts: the turn then keeps asking, "
            "at most a minute apart, and goes on from the text it has. Set "
            "to 0 to disable both for this provider. The input alias "
            "``connection_attempts`` (attempts in total, minimum 1) is "
            "accepted on write and stored as ``max_retries = "
            "connection_attempts - 1``; it is not a field of its own."
        ),
    )
    retry_backoff_seconds: float = Field(
        default=1.0,
        ge=0.0,
        description=(
            "Base delay for the exponential retry backoff. The wait for "
            "retry n is drawn from "
            "[0.5 * ceiling, ceiling] where "
            "``ceiling = min(base * 2^(n-1), retry_backoff_max_seconds)`` "
            "(equal jitter, ``primer/llm/_retry.py``): the lower half of "
            "the range is guaranteed, so a retry never fires in a few "
            "milliseconds during an upstream restart, while the jitter "
            "still keeps in-flight turns out of lockstep when a provider "
            "rate-limits them at the same instant."
        ),
    )
    retry_backoff_max_seconds: float = Field(
        default=16.0,
        ge=0.0,
        description=(
            "Ceiling for one retry backoff wait: it caps the ceiling the "
            "equal-jitter draw [0.5 * ceiling, ceiling] is taken from, so "
            "no single wait ever exceeds it and no wait is ever shorter "
            "than half of it."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _accept_connection_attempts_alias(cls, data: object) -> object:
        # ``connection_attempts: N`` is a write-only alias of ``max_retries``, erased before validation so the stored
        # model keeps its fields.
        if not isinstance(data, dict):
            return data
        if "connection_attempts" not in data or data["connection_attempts"] is None:
            return data
        attempts = data["connection_attempts"]
        if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
            raise ValueError("connection_attempts must be an integer >= 1")
        d = dict(data)
        d.pop("connection_attempts")
        if d.get("max_retries") is None:
            d["max_retries"] = attempts - 1
        elif d["max_retries"] != attempts - 1:
            raise ValueError(
                "connection_attempts and max_retries disagree "
                "(connection_attempts must equal max_retries + 1)"
            )
        return d

    @model_validator(mode="after")
    def _a_generation_deadline_is_set(self, info: ValidationInfo) -> Limits:
        # Read tolerant, write strict: an older row with both deadlines off stays readable.
        if (
            not reading_a_stored_row(info)
            and self.request_timeout_seconds is None
            and self.total_timeout_seconds is None
        ):
            raise ValueError(
                "at least one generation deadline must be set: "
                "request_timeout_seconds (the per-event stall window) or "
                "total_timeout_seconds (the whole-generation ceiling); with "
                "both None a generation has no bound at all"
            )
        return self
