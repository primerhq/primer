"""Gemini LLM adapter — wraps the google-genai SDK.

Subclasses :class:`primer.int.LLM` and translates the universal chat
interface (:mod:`primer.model.chat`) onto the Gemini Generate Content
streaming API. Targets the Gemini API (Google AI Studio) — single
api_key auth. Vertex AI is out of scope for this adapter.

See the design spec at
``docs/superpowers/specs/2026-04-26-gemini-llm-design.md`` for the
per-Part input mapping, per-chunk stream translation, and stop-reason
mapping details.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import httpx
from google import genai
from google.genai import types as gtypes
from pydantic import BaseModel

from primer.common.google_errors import classify_google_exception
from primer.int.llm import LLM
from primer.llm._failure import describe_failure
from primer.llm._reasoning import gemini_extended
from primer.llm._timeout import GenerationBudgetExceeded, _iter_with_timeout, _open_lazy_with_connect_timeout
from primer.llm._tokenizer.gemini import count_tokens_gemini_detailed
from primer.llm.settings_catalogue import Catalogue, catalogue_for, warn_dropped, wire_of
from primer.model.except_ import (
    ConfigError,
    UnsupportedContentError,
)
from primer.model.chat import (
    AudioPart,
    Citation,
    DocumentPart,
    Done,
    Error as ChatError,
    ExtendedEvent,
    ExtendedPart,
    ImagePart,
    Logprobs,
    MediaDelta,
    Message,
    Part,
    ReasoningDelta,
    SafetyRatings,
    ServerToolCallDelta,
    ServerToolCallEnd,
    ServerToolCallStart,
    StopReason,
    StreamEvent,
    StreamStart,
    TextDelta,
    TextPart,
    TokenLogprob,
    Tool,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallPart,
    ToolCallStart,
    ToolChoice,
    ToolResultPart,
    Usage,
    VideoPart,
)
from primer.int.coordinator import RateLimiter
from primer.model.model_profile import ModelProfileConfig
from primer.model.provider import (
    GoogleConfig,
    LLMProvider,
    LLMProviderType,
)
from primer.model.token_count import TokenCount
from primer.observability import tracing as _tracing
import primer.observability.metrics as _metrics


# One value drives both endpoints: the model list reads
# ``GEMINI_BASE_URL`` and the genai clients are pinned to
# ``GEMINI_API_VERSION`` (google-genai 3.x defaults the Developer API to
# ``v1``, which does not serve the ``-latest`` aliases and preview models
# the list offers - a picked model would 404 at generation time).
GEMINI_API_VERSION = "v1beta"
GEMINI_BASE_URL = f"https://generativelanguage.googleapis.com/{GEMINI_API_VERSION}"


async def _discover_gemini_models(
    draft_config: GoogleConfig,
    *,
    method: str = "generateContent",
) -> list[dict[str, Any]]:
    """Probe Gemini's ``GET /v1beta/models`` with the draft credentials.

    Used by the discovery REST routes powering the UI's *Fetch models*
    button: the operator types an API key into the new-provider form,
    the route calls this helper, and the response populates the model
    picker. Unlike the configured ModelProfile rows (which are the
    stored row's static list), this is a live probe.

    ``method`` is the ``supportedGenerationMethods`` entry a model must
    carry to be kept: ``generateContent`` (the default) for the LLM
    provider form, ``embedContent`` for the embedding provider form. The
    two forms read the same catalogue.

    Returns a list of dicts (one per upstream model) with:

    - ``name``: the bare model id with the upstream ``models/`` prefix
      stripped (e.g. ``gemini-2.5-flash``).
    - ``display_name``: human-readable name; defaults to ``name`` if
      upstream omits.
    - ``context_length``: the model's ``inputTokenLimit`` when upstream
      reports one; omitted otherwise so the route can seed a default.

    Only models whose ``supportedGenerationMethods`` includes ``method``
    are kept. With the default that drops embedders and
    token-counter-only models, which cannot back a chat provider; with
    ``embedContent`` it keeps the embedders and nothing else.

    Gemini's ListModels paginates via ``nextPageToken`` (passed back as
    ``pageToken``); this helper follows the cursor until the catalogue
    is exhausted. Uses a plain :class:`httpx.AsyncClient` to mirror
    :func:`primer.llm.anthropic._discover_anthropic_models` and
    :func:`primer.llm.openrouter._discover_openrouter_models`. Raises
    :class:`httpx.HTTPStatusError` on an auth/HTTP failure (e.g. a bad
    key -> 401/403); the REST route wraps it into a 4xx response.
    """
    api_key = (
        draft_config.api_key.get_secret_value()
        if draft_config.api_key is not None
        else ""
    )

    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    params: dict[str, Any] = {"pageSize": 1000}
    # The key travels in the x-goog-api-key header, never the query
    # string: httpx logs every request URL at INFO (SEC-06).
    async with httpx.AsyncClient(
        base_url=GEMINI_BASE_URL, timeout=30.0,
        headers={"x-goog-api-key": api_key},
    ) as client:
        while True:
            response = await client.get("/models", params=params)
            response.raise_for_status()
            payload = response.json()

            for entry in payload.get("models") or []:
                if not isinstance(entry, dict):
                    continue
                methods = entry.get("supportedGenerationMethods") or []
                if method not in methods:
                    continue
                raw_name = entry.get("name")
                if not raw_name:
                    continue
                # Strip the upstream "models/" prefix to get the bare id.
                model_id = (
                    raw_name[len("models/"):]
                    if raw_name.startswith("models/")
                    else raw_name
                )
                if not model_id or model_id in seen_ids:
                    continue
                seen_ids.add(model_id)
                record: dict[str, Any] = {
                    "name": model_id,
                    "display_name": entry.get("displayName") or model_id,
                }
                context_length = entry.get("inputTokenLimit")
                if isinstance(context_length, int) and context_length > 0:
                    record["context_length"] = context_length
                out.append(record)

            next_token = payload.get("nextPageToken")
            if not next_token:
                break
            params["pageToken"] = next_token

    return out



logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Input mapping: primer.model.chat.Part -> google.genai.types.Part            #
# --------------------------------------------------------------------------- #


def _part_to_gemini(part: Part, name_lookup: dict[str, str]) -> gtypes.Part:
    """Translate one universal :class:`Part` into one Gemini ``Part``.

    Pure function, no I/O. ``name_lookup`` maps ToolCallPart ids to
    names so :class:`ToolResultPart` (which only carries an id) can
    populate the ``FunctionResponse.name`` field Gemini requires.

    The first primer adapter that accepts every universal Part type
    natively — Gemini handles text, image, document, audio, and video.
    """
    if isinstance(part, TextPart):
        return gtypes.Part(text=part.text)

    if isinstance(part, ImagePart):
        if part.data is not None:
            return gtypes.Part(
                inline_data=gtypes.Blob(
                    mime_type=part.mime_type or "image/png",
                    data=part.data,
                )
            )
        if part.url is not None:
            return gtypes.Part(
                file_data=gtypes.FileData(
                    file_uri=part.url,
                    mime_type=part.mime_type,
                )
            )
        # file_id (validator guarantees one of the three is present)
        return gtypes.Part(
            file_data=gtypes.FileData(
                file_uri=part.file_id,
                mime_type=part.mime_type,
            )
        )

    if isinstance(part, DocumentPart):
        if part.data is not None:
            return gtypes.Part(
                inline_data=gtypes.Blob(
                    mime_type=part.mime_type or "application/pdf",
                    data=part.data,
                )
            )
        if part.url is not None:
            return gtypes.Part(
                file_data=gtypes.FileData(
                    file_uri=part.url,
                    mime_type=part.mime_type,
                )
            )
        return gtypes.Part(
            file_data=gtypes.FileData(
                file_uri=part.file_id,
                mime_type=part.mime_type,
            )
        )

    if isinstance(part, ToolCallPart):
        return gtypes.Part(
            function_call=gtypes.FunctionCall(
                id=part.id,
                name=part.name,
                args=part.arguments,
            ),
            thought_signature=(
                base64.b64decode(part.thought_signature) if part.thought_signature is not None else None
            ),
        )

    if isinstance(part, ToolResultPart):
        if part.id not in name_lookup:
            raise UnsupportedContentError(
                f"ToolResultPart id={part.id!r} has no matching ToolCallPart"
            )
        return gtypes.Part(
            function_response=gtypes.FunctionResponse(
                id=part.id,
                name=name_lookup[part.id],
                response={"result": part.output},
            )
        )

    if isinstance(part, ExtendedPart):
        ext = part.extended
        if isinstance(ext, AudioPart):
            if ext.data is not None:
                return gtypes.Part(
                    inline_data=gtypes.Blob(
                        mime_type=ext.mime_type or "audio/mpeg",
                        data=ext.data,
                    )
                )
            uri = ext.url if ext.url is not None else ext.file_id
            return gtypes.Part(
                file_data=gtypes.FileData(
                    file_uri=uri,
                    mime_type=ext.mime_type,
                )
            )
        if isinstance(ext, VideoPart):
            if ext.data is not None:
                return gtypes.Part(
                    inline_data=gtypes.Blob(
                        mime_type=ext.mime_type or "video/mp4",
                        data=ext.data,
                    )
                )
            uri = ext.url if ext.url is not None else ext.file_id
            video_meta: gtypes.VideoMetadata | None = None
            if (
                ext.start_offset is not None
                or ext.end_offset is not None
                or ext.fps is not None
            ):
                video_meta = gtypes.VideoMetadata(
                    start_offset=ext.start_offset,
                    end_offset=ext.end_offset,
                    fps=ext.fps,
                )
            return gtypes.Part(
                file_data=gtypes.FileData(
                    file_uri=uri,
                    mime_type=ext.mime_type,
                ),
                video_metadata=video_meta,
            )
        raise UnsupportedContentError(  # pragma: no cover
            f"Gemini does not support extended part type {ext.type!r}"
        )

    raise UnsupportedContentError(  # pragma: no cover
        f"unexpected part type {type(part).__name__}"
    )


def _messages_to_gemini(
    messages: list[Message],
) -> tuple[str | None, list[gtypes.Content]]:
    """Walk a chat history and produce ``(system_instruction, contents)``.

    System messages are concatenated with ``"\\n\\n"`` and lifted to
    the top-level ``system_instruction`` parameter (Gemini accepts one
    string). Assistant messages are renamed to ``role="model"``. Tool
    messages are flattened into a synthesised ``role="user"`` Content
    carrying ``Part(function_response=...)`` per ToolResultPart.

    The walker maintains a running ``id -> name`` map populated when
    ToolCallParts are seen, so subsequent ToolResultParts can look up
    the name Gemini's FunctionResponse requires.
    """
    system_parts: list[str] = []
    contents: list[gtypes.Content] = []
    name_lookup: dict[str, str] = {}

    for msg in messages:
        if msg.role == "system":
            for part in msg.parts:
                if isinstance(part, TextPart):
                    system_parts.append(part.text)
                else:
                    raise UnsupportedContentError(
                        f"system messages must contain only TextPart; "
                        f"got {type(part).__name__}"
                    )
            continue

        if msg.role == "tool":
            tool_parts: list[gtypes.Part] = []
            for part in msg.parts:
                if not isinstance(part, ToolResultPart):
                    raise UnsupportedContentError(
                        f"tool-role messages must contain only ToolResultPart; "
                        f"got {type(part).__name__}"
                    )
                tool_parts.append(_part_to_gemini(part, name_lookup))
            contents.append(gtypes.Content(role="user", parts=tool_parts))
            continue

        # Pre-pass: register any ToolCallParts in this message so
        # later ToolResultParts (in subsequent messages) can look up names.
        for part in msg.parts:
            if isinstance(part, ToolCallPart):
                name_lookup[part.id] = part.name

        gemini_parts = [_part_to_gemini(part, name_lookup) for part in msg.parts]
        gemini_role = "model" if msg.role == "assistant" else "user"
        contents.append(gtypes.Content(role=gemini_role, parts=gemini_parts))

    system_instruction = "\n\n".join(system_parts) if system_parts else None
    return system_instruction, contents


# --------------------------------------------------------------------------- #
# Tool / tool-choice / response-format translators                            #
# --------------------------------------------------------------------------- #


def _tools_to_gemini(tools: list[Tool] | None) -> list[gtypes.Tool]:
    """Translate universal :class:`Tool`s into Gemini's wrapper.

    All universal tools fold into ONE ``Tool(function_declarations=[...])``
    rather than N separate Tool wrappers — Gemini accepts multiple
    declarations per wrapper, and one wrapper is cleaner.
    ``tool.toolset_id`` is caller-side correlation only and is NOT
    transmitted.
    """
    if not tools:
        return []
    return [
        gtypes.Tool(
            function_declarations=[
                gtypes.FunctionDeclaration(
                    name=t.id,
                    description=t.description,
                    parameters_json_schema=t.args_schema,
                )
                for t in tools
            ]
        )
    ]


def _tool_choice_to_gemini(choice: ToolChoice | None) -> gtypes.ToolConfig | None:
    """Translate the universal :data:`ToolChoice` into a Gemini ``ToolConfig``.

    Returns ``None`` to signal "do not include in the request"; the
    caller drops the key from the payload.

    Mapping:

    * ``None`` → omit (Gemini default is AUTO)
    * ``"auto"`` → ``mode=AUTO``
    * ``"required"`` → ``mode=ANY``
    * ``"none"`` → ``mode=NONE``
    * specific tool name → ``mode=ANY, allowed_function_names=[name]``
    """
    if choice is None:
        return None
    fcc_kwargs: dict[str, Any] = {}
    if choice == "auto":
        fcc_kwargs["mode"] = gtypes.FunctionCallingConfigMode.AUTO
    elif choice == "required":
        fcc_kwargs["mode"] = gtypes.FunctionCallingConfigMode.ANY
    elif choice == "none":
        fcc_kwargs["mode"] = gtypes.FunctionCallingConfigMode.NONE
    else:
        fcc_kwargs["mode"] = gtypes.FunctionCallingConfigMode.ANY
        fcc_kwargs["allowed_function_names"] = [choice]
    return gtypes.ToolConfig(
        function_calling_config=gtypes.FunctionCallingConfig(**fcc_kwargs)
    )


def _response_format_to_gemini(
    fmt: type[BaseModel] | dict[str, Any] | None,
) -> dict[str, Any]:
    """Translate ``response_format`` into Gemini ``GenerateContentConfig`` kwargs.

    Returns a dict so the caller can ``**``-spread into the config
    constructor. Empty dict means "no structured output".
    """
    if fmt is None:
        return {}
    if isinstance(fmt, dict):
        schema = fmt
    elif isinstance(fmt, type) and issubclass(fmt, BaseModel):
        schema = fmt.model_json_schema()
    else:
        raise ConfigError(
            f"response_format must be a Pydantic class or dict; "
            f"got {type(fmt).__name__}"
        )
    return {
        "response_mime_type": "application/json",
        "response_schema": schema,
    }


# --------------------------------------------------------------------------- #
# Sampling and extended-kwarg extraction                                       #
# --------------------------------------------------------------------------- #


def _build_sampling_kwargs(
    *,
    temperature: float | None,
    top_p: float | None,
    max_output_tokens: int | None,
    stop: list[str] | None,
) -> dict[str, Any]:
    """Forward universal sampling knobs to Gemini ``GenerateContentConfig`` fields.

    Gemini supports ``stop_sequences`` natively (unlike OpenAI Responses
    which has no native equivalent and silently drops it).
    """
    out: dict[str, Any] = {}
    if temperature is not None:
        out["temperature"] = temperature
    if top_p is not None:
        out["top_p"] = top_p
    if max_output_tokens is not None:
        out["max_output_tokens"] = max_output_tokens
    if stop is not None:
        out["stop_sequences"] = stop
    return out


def _extract_extended_kwargs(
    extended: dict[str, Any] | None,
    *,
    catalogue: Catalogue,
    provider_id: str,
) -> dict[str, Any]:
    """Project the universal ``extended`` dict onto Gemini config kwargs.

    The wire's catalogue (Task 1) names the accepted keys. ``thinking_budget``
    (Gemini 2.5), ``thinking_level`` (Gemini 3 and later) and
    ``include_thoughts`` fold into a single ``thinking_config`` dict; the rest
    reach ``GenerateContentConfig`` directly (including ``media_resolution``
    and ``service_tier``). A model takes a budget or a level, never both: with
    both present the level is kept and the budget dropped. Dropped keys go
    through ``warn_dropped``.
    """
    if not extended:
        return {}

    out: dict[str, Any] = {}
    thinking_kwargs: dict[str, Any] = {}
    dropped: list[str] = []
    keys = catalogue.keys()

    for key, value in extended.items():
        if key == "thinking_budget":
            if "thinking_level" in extended:
                dropped.append(key)
            else:
                thinking_kwargs["thinking_budget"] = value
        elif key == "thinking_level":
            thinking_kwargs["thinking_level"] = value
        elif key == "include_thoughts":
            thinking_kwargs["include_thoughts"] = value
        elif key in keys:
            out[key] = value
        else:
            dropped.append(key)

    if thinking_kwargs:
        out["thinking_config"] = gtypes.ThinkingConfig(**thinking_kwargs)
    if dropped:
        warn_dropped("Gemini", provider_id, dropped)
    return out


# --------------------------------------------------------------------------- #
# Stream event translation                                                     #
# --------------------------------------------------------------------------- #


@dataclass
class _StreamState:
    """Per-stream mutable state used by :func:`_translate_chunk`."""

    next_index: int = 0
    saw_function_call: bool = False
    last_usage_metadata: Any = None
    emitted_stream_start: bool = False
    last_text_index: int = 0
    # (thought?, index) of the text part still open: consecutive text chunks of one kind continue it (AG-L8).
    open_text: tuple[bool, int] | None = None
    server_tool_index: dict[str, int] = field(default_factory=dict)


def _next_index(state: _StreamState) -> int:
    """Allocate and return the next flat block index (a new block closes the open text part)."""
    idx = state.next_index
    state.next_index += 1
    state.open_text = None
    return idx


def _map_finish_reason(reason: str, state: _StreamState) -> StopReason:
    """Translate a Gemini ``FinishReason`` (string) to a universal ``StopReason``."""
    if reason == "STOP":
        return "tool_use" if state.saw_function_call else "stop"
    if reason == "MAX_TOKENS":
        return "max_tokens"
    if reason == "STOP_SEQUENCE":
        return "stop_sequence"
    if reason in {
        "SAFETY",
        "RECITATION",
        "PROHIBITED_CONTENT",
        "SPII",
        "IMAGE_SAFETY",
        "BLOCKLIST",
    }:
        return "content_filter"
    if reason == "MALFORMED_FUNCTION_CALL":
        return "error"
    return "other"


def _build_usage(usage_obj: Any) -> Usage | None:
    """Translate a Gemini ``usage_metadata`` object to a universal :class:`Usage`."""
    if usage_obj is None:
        return None
    input_tokens = getattr(usage_obj, "prompt_token_count", None)
    output_tokens = getattr(usage_obj, "candidates_token_count", None)
    if input_tokens is None or output_tokens is None:
        return None
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=getattr(usage_obj, "cached_content_token_count", None),
        reasoning_tokens=getattr(usage_obj, "thoughts_token_count", None),
        cumulative=True,
    )


def _part_to_events(
    part: Any, state: _StreamState
) -> list[StreamEvent]:
    """Translate one Gemini response ``Part`` (from a chunk) into stream events."""
    out: list[StreamEvent] = []

    text = getattr(part, "text", None)
    if text:
        thought = bool(getattr(part, "thought", None))
        if state.open_text is not None and state.open_text[0] == thought:
            idx = state.open_text[1]
        else:
            idx = _next_index(state)
            state.open_text = (thought, idx)
        state.last_text_index = idx
        if thought:
            out.append(ReasoningDelta(text=text, index=idx))
        else:
            out.append(TextDelta(text=text, index=idx))
        return out

    fc = getattr(part, "function_call", None)
    if fc is not None:
        state.saw_function_call = True
        idx = _next_index(state)
        call_id = getattr(fc, "id", None) or f"call_{idx}"
        name = getattr(fc, "name", "") or ""
        args = getattr(fc, "args", None) or {}
        out.append(ToolCallStart(id=call_id, name=name, index=idx))
        out.append(
            ToolCallDelta(id=call_id, arguments_delta=json.dumps(args), index=idx)
        )
        signature = getattr(part, "thought_signature", None)
        out.append(ToolCallEnd(
            id=call_id, arguments=args, index=idx,
            thought_signature=base64.b64encode(signature).decode("ascii") if isinstance(signature, bytes) else None,
        ))
        return out

    inline = getattr(part, "inline_data", None)
    if inline is not None:
        mime = getattr(inline, "mime_type", "") or ""
        data = getattr(inline, "data", b"")
        idx = _next_index(state)
        if mime.startswith("audio/"):
            out.append(MediaDelta(kind="audio", data=data, mime_type=mime, index=idx))
        elif mime.startswith("image/"):
            out.append(MediaDelta(kind="image", data=data, mime_type=mime, index=idx))
        return out

    ec = getattr(part, "executable_code", None)
    if ec is not None:
        idx = _next_index(state)
        synth_id = f"code_exec_{idx}"
        state.server_tool_index[synth_id] = idx
        out.append(
            ExtendedEvent(
                extended=ServerToolCallStart(
                    id=synth_id, tool_name="code_execution", index=idx
                )
            )
        )
        code_text = getattr(ec, "code", "") or ""
        out.append(
            ExtendedEvent(
                extended=ServerToolCallDelta(id=synth_id, text=code_text, index=idx)
            )
        )
        return out

    cer = getattr(part, "code_execution_result", None)
    if cer is not None:
        # Match to the most recent code_exec id.
        if state.server_tool_index:
            synth_id, idx = next(reversed(state.server_tool_index.items()))
        else:  # pragma: no cover  (defensive — shouldn't happen if SDK emits ec first)
            idx = _next_index(state)
            synth_id = f"code_exec_{idx}"
        out.append(
            ExtendedEvent(
                extended=ServerToolCallEnd(
                    id=synth_id,
                    result={
                        "outcome": getattr(cer, "outcome", None),
                        "output": getattr(cer, "output", None),
                    },
                    index=idx,
                )
            )
        )
        return out

    # Unknown part type — DEBUG and skip.
    logger.debug("Gemini adapter ignoring unknown Part: %r", part)
    return out


def _grounding_to_citations(
    grounding_metadata: Any, state: _StreamState
) -> list[StreamEvent]:
    """Extract grounding chunks as Citation extended events."""
    if grounding_metadata is None:
        return []
    chunks = getattr(grounding_metadata, "grounding_chunks", None) or []
    out: list[StreamEvent] = []
    for ch in chunks:
        web = getattr(ch, "web", None)
        rc = getattr(ch, "retrieved_context", None)
        out.append(
            ExtendedEvent(
                extended=Citation(
                    source_url=getattr(web, "uri", None) if web else None,
                    source_title=getattr(web, "title", None) if web else None,
                    source_id=getattr(rc, "uri", None) if rc else None,
                    quoted_text=None,
                    start_index=None,
                    end_index=None,
                    index=state.last_text_index,
                )
            )
        )
    return out


def _safety_ratings_to_event(
    safety_ratings: Any,
) -> list[StreamEvent]:
    """Translate a list of SafetyRating objects to a SafetyRatings extended event."""
    if not safety_ratings:
        return []
    ratings = {
        getattr(r, "category", "UNKNOWN"): getattr(r, "probability", "UNKNOWN")
        for r in safety_ratings
    }
    return [ExtendedEvent(extended=SafetyRatings(ratings=ratings, index=None))]


def _logprobs_to_event(
    logprobs_result: Any, state: _StreamState
) -> list[StreamEvent]:
    """Translate logprobs_result into a Logprobs extended event."""
    if logprobs_result is None:
        return []
    chosen = getattr(logprobs_result, "chosen_candidates", None) or []
    if not chosen:
        return []
    tokens = [
        TokenLogprob(
            token=getattr(c, "token", "") or "",
            logprob=getattr(c, "log_probability", 0.0),
            top_alternatives=None,
        )
        for c in chosen
    ]
    return [ExtendedEvent(extended=Logprobs(tokens=tokens, index=state.last_text_index))]


def _translate_chunk(
    chunk: Any, state: _StreamState, model_name: str
) -> list[StreamEvent]:
    """Translate one Gemini ``GenerateContentResponse`` chunk into stream events.

    Pure function (mutates ``state``). Emits StreamStart on first chunk,
    walks parts, walks per-chunk metadata (grounding / safety / logprobs),
    and on the final chunk (finish_reason set) emits cumulative Usage +
    Done.
    """
    out: list[StreamEvent] = []

    if not state.emitted_stream_start:
        state.emitted_stream_start = True
        out.append(
            StreamStart(
                request_id=getattr(chunk, "response_id", None),
                model=model_name,
            )
        )

    candidates = getattr(chunk, "candidates", None) or []
    candidate = candidates[0] if candidates else None

    if candidate is not None:
        content = getattr(candidate, "content", None)
        parts = getattr(content, "parts", None) or [] if content else []
        for part in parts:
            out.extend(_part_to_events(part, state))

        out.extend(_grounding_to_citations(
            getattr(candidate, "grounding_metadata", None), state
        ))
        out.extend(_safety_ratings_to_event(
            getattr(candidate, "safety_ratings", None)
        ))
        out.extend(_logprobs_to_event(
            getattr(candidate, "logprobs_result", None), state
        ))

    usage_metadata = getattr(chunk, "usage_metadata", None)
    if usage_metadata is not None:
        state.last_usage_metadata = usage_metadata

    block_reason = getattr(getattr(chunk, "prompt_feedback", None), "block_reason", None)
    if candidate is None and block_reason is not None:
        # The prompt itself was blocked: no candidate will ever come, so end the turn as a content filter.
        usage_event = _build_usage(state.last_usage_metadata)
        prompt_tokens = getattr(state.last_usage_metadata, "prompt_token_count", None)
        if usage_event is None and prompt_tokens is not None:
            usage_event = Usage(input_tokens=prompt_tokens, output_tokens=0, cumulative=True)
        if usage_event is not None:
            out.append(usage_event)
        reason_str = getattr(block_reason, "name", None) or str(block_reason)
        out.append(Done(stop_reason="content_filter", raw_reason=f"prompt_blocked:{reason_str}"))
        return out

    finish_reason = getattr(candidate, "finish_reason", None) if candidate else None
    if finish_reason is not None:
        # Final chunk: emit cumulative Usage + Done.
        usage_event = _build_usage(state.last_usage_metadata)
        if usage_event is not None:
            out.append(usage_event)
        # finish_reason may be an enum or string; coerce to its name.
        reason_str = getattr(finish_reason, "name", None) or str(finish_reason)
        out.append(
            Done(
                stop_reason=_map_finish_reason(reason_str, state),
                raw_reason=reason_str,
            )
        )

    return out


from primer.llm._trace import _serialize_messages  # noqa: E402


class GeminiLLM(LLM):
    """Streaming LLM adapter for the Gemini API."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        rate_limiter: RateLimiter | None = None,
        trace_llm_io: bool = False,
    ) -> None:
        if provider.provider != LLMProviderType.GEMINI:
            raise ConfigError(
                f"GeminiLLM requires provider type GEMINI; "
                f"got {provider.provider}"
            )
        if not isinstance(provider.config, GoogleConfig):
            raise ConfigError(
                "GeminiLLM requires GoogleConfig in provider.config"
            )
        # api_key is optional on the config so operators can register
        # endpoints fronted by an auth-injecting proxy; the real
        # Gemini API will surface 401 at call time if the key is
        # actually required.

        self._provider = provider
        self._config: GoogleConfig = provider.config
        self._catalogue = catalogue_for(wire_of(provider.provider.value, None))
        self._client: genai.Client | None = None
        if rate_limiter is None:
            from primer.coordinator.in_memory import InMemoryRateLimiter
            rate_limiter = InMemoryRateLimiter()
        self._rate_limiter = rate_limiter
        self._rate_limit_key = f"llm:{provider.id}"
        self._max_concurrency = provider.limits.max_concurrency
        self._request_timeout_seconds = provider.limits.request_timeout_seconds
        self._total_timeout_seconds = provider.limits.total_timeout_seconds
        self._connect_timeout_seconds = provider.limits.connect_timeout_seconds
        self._trace_llm_io = trace_llm_io

        logger.info(
            "Gemini adapter initialized",
            extra={
                "provider_id": provider.id,
                "max_concurrency": provider.limits.max_concurrency,
                "request_timeout_seconds": provider.limits.request_timeout_seconds,
            },
        )


    async def count_tokens(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[Tool] | None = None,
    ) -> int:
        return (
            await self.count_tokens_detailed(
                model=model, messages=messages, tools=tools,
            )
        ).total

    async def count_tokens_detailed(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[Tool] | None = None,
    ) -> TokenCount:
        """Gemini's count endpoint over the contents only; it raises.

        The Developer-API client rejects ``system_instruction``/``tools`` on a
        count, so system text, tool schemas and media are estimated and reported
        as estimated components. See ``_tokenizer/gemini.py``.
        """
        return await count_tokens_gemini_detailed(
            client=self._get_client(), model=model, messages=messages, tools=tools,
            messages_to_contents=_messages_to_gemini,
        )

    def _get_client(self) -> genai.Client:
        """Construct the genai.Client lazily on first use."""
        if self._client is None:
            key = (
                self._config.api_key.get_secret_value()
                if self._config.api_key is not None
                else ""
            )
            self._client = genai.Client(
                api_key=key,
                http_options=gtypes.HttpOptions(api_version=GEMINI_API_VERSION),
            )
        return self._client

    async def aclose(self) -> None:
        """Close the genai SDK client (releases the underlying transport).

        The stream uses ``client.aio`` (the async client), so its pool is the
        one that must be released with an await (finding 2.11); the sync
        ``close`` is idempotent, safe to call twice."""
        if self._client is not None:
            await self._client.aio.aclose()
            self._client.close()
            self._client = None

    def profile_extended(
        self, config: ModelProfileConfig, *, model: str | None = None,
    ) -> dict[str, Any]:
        """A thinking budget within the model's range (Gemini 2.5), or a
        thinking level (Gemini 3 and later)."""
        return gemini_extended(config, model=model)

    async def stream(  # type: ignore[override]
        self,
        *,
        model: str,
        messages: list[Message],
        temperature: float | None = None,
        top_p: float | None = None,
        max_output_tokens: int | None = None,
        stop: list[str] | None = None,
        response_format: type[BaseModel] | dict[str, Any] | None = None,
        tools: list[Tool] | None = None,
        tool_choice: ToolChoice | None = None,
        extended: dict[str, Any] | None = None,
    ):

        system_instruction, contents = _messages_to_gemini(messages)
        gemini_tools = _tools_to_gemini(tools)
        tool_config = _tool_choice_to_gemini(tool_choice)
        sampling_kwargs = _build_sampling_kwargs(
            temperature=temperature,
            top_p=top_p,
            max_output_tokens=max_output_tokens,
            stop=stop,
        )
        format_kwargs = _response_format_to_gemini(response_format)
        ext_kwargs = _extract_extended_kwargs(
            extended, catalogue=self._catalogue, provider_id=self._provider.id
        )

        config_kwargs: dict[str, Any] = {}
        if system_instruction is not None:
            config_kwargs["system_instruction"] = system_instruction
        if gemini_tools:
            config_kwargs["tools"] = gemini_tools
        if tool_config is not None:
            config_kwargs["tool_config"] = tool_config
        config_kwargs.update(sampling_kwargs)
        config_kwargs.update(format_kwargs)
        config_kwargs.update(ext_kwargs)

        config = gtypes.GenerateContentConfig(**config_kwargs)

        logger.info(
            "Gemini stream starting",
            extra={
                "provider_id": self._provider.id,
                "model": model,
                "message_count": len(messages),
                "tool_count": len(tools) if tools else 0,
            },
        )

        import time
        _provider_kind = self._provider.provider.value
        _tracer = _tracing.get_tracer("primer.llm")
        _t0 = time.monotonic()
        with _tracing.span(_tracer, "llm.stream") as _span:
            _span.set_attribute("llm.provider", _provider_kind)
            _span.set_attribute("llm.model", model)
            if max_output_tokens is not None:
                _span.set_attribute("llm.request.max_tokens", max_output_tokens)
            if self._trace_llm_io:
                _span.set_attribute(
                    "llm.request.messages",
                    json.dumps(_serialize_messages(messages)),
                )
            try:
                async with await self._rate_limiter.acquire(
                    self._rate_limit_key, max_concurrency=self._max_concurrency,
                ):
                    client = self._get_client()
                    from primer.model.except_ import ProviderTimeoutError
                    try:
                        sdk_stream = await _open_lazy_with_connect_timeout(
                            lambda: client.aio.models.generate_content_stream(
                                model=model,
                                contents=contents,
                                config=config,
                            ),
                            self._connect_timeout_seconds,
                            provider_id=self._provider.id,
                            model=model,
                        )
                    except ProviderTimeoutError:
                        raise
                    except Exception as exc:
                        err = describe_failure(classify_google_exception(exc), exc, self._provider)
                        logger.error(
                            "Gemini request failed before stream opened",
                            extra={
                                "provider_id": self._provider.id,
                                "model": model,
                                "exception": type(exc).__name__,
                            },
                        )
                        raise err from exc

                    tokens_in = 0
                    tokens_out = 0
                    state = _StreamState()
                    try:
                        async for chunk in _iter_with_timeout(
                            sdk_stream,
                            self._request_timeout_seconds,
                            self._total_timeout_seconds,
                        ):
                            for ev in _translate_chunk(chunk, state, model_name=model):
                                if isinstance(ev, Usage):
                                    tokens_in = ev.input_tokens
                                    tokens_out = ev.output_tokens
                                yield ev
                    except TimeoutError as exc:
                        from primer.model.except_ import ProviderTimeoutError
                        if isinstance(exc, GenerationBudgetExceeded):
                            total_val = self._total_timeout_seconds
                            logger.error(
                                "Gemini generation exceeded its total budget (%.1f s)",
                                total_val,
                                extra={
                                    "provider_id": self._provider.id,
                                    "model": model,
                                },
                            )
                            raise ProviderTimeoutError(
                                f"Gemini generation exceeded its total budget of "
                                f"{total_val} s (provider_id={self._provider.id!r}, "
                                f"model={model!r})",
                                code="generation_timeout",
                            ) from exc
                        timeout_val = self._request_timeout_seconds
                        logger.error(
                            "Gemini stream timed out (no event in %.1f s)",
                            timeout_val,
                            extra={
                                "provider_id": self._provider.id,
                                "model": model,
                            },
                        )
                        raise ProviderTimeoutError(
                            f"Gemini stream stalled: no event received within "
                            f"{timeout_val} s (provider_id={self._provider.id!r}, "
                            f"model={model!r})",
                            code="stream_timeout",
                        ) from exc
                    except Exception as exc:
                        err = describe_failure(classify_google_exception(exc), exc, self._provider)
                        logger.error(
                            "Gemini stream aborted",
                            extra={
                                "provider_id": self._provider.id,
                                "model": model,
                                "exception": type(exc).__name__,
                            },
                        )
                        yield ChatError(
                            fatal=True,
                            code=err.code,
                            message=err.message,
                        )
                        return
                    _span.set_attribute("llm.usage.tokens_in", tokens_in)
                    _span.set_attribute("llm.usage.tokens_out", tokens_out)
                    _metrics.llm_tokens_total.labels(_provider_kind, "in").inc(tokens_in)
                    _metrics.llm_tokens_total.labels(_provider_kind, "out").inc(tokens_out)
            except Exception as _exc:
                _metrics.llm_failure_total.labels(_provider_kind, type(_exc).__name__).inc()
                raise
            finally:
                _metrics.llm_duration_seconds.labels(_provider_kind).observe(time.monotonic() - _t0)
