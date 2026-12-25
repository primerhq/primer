"""Shared OpenAI Chat Completions request/response shaping.

Helpers that translate primer's universal Message / Tool / ToolChoice /
response_format / SSE-chunk types into the openai SDK call shape (and back,
for SSE). Pure functions."""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from primer.llm._openai_common import (
    build_sampling_params as _build_sampling_params_impl,
    parse_tool_arguments,
)
from primer.llm.settings_catalogue import RESERVED_BODY_FIELDS, warn_dropped
from primer.model.chat import (
    AudioPart,
    DocumentPart,
    Done,
    Error as ChatError,
    ExtendedEvent,
    ExtendedPart,
    ImagePart,
    Message,
    Part,
    ReasoningDelta,
    RefusalDelta,
    StopReason,
    StreamEvent,
    StreamStart,
    TextDelta,
    TextPart,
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
from primer.model.except_ import ConfigError, UnsupportedContentError


logger = logging.getLogger(__name__)


def _build_sampling_params(
    *,
    temperature: float | None,
    top_p: float | None,
    max_output_tokens: int | None,
    stop: list[str] | None,
) -> dict[str, Any]:
    """Forward sampling knobs to the Chat Completions wire format."""
    return _build_sampling_params_impl(
        temperature=temperature,
        top_p=top_p,
        max_output_tokens=max_output_tokens,
        stop=stop,
        target="chat_completions",
    )


def _merge_body_passthrough(
    extended: dict[str, Any],
    *,
    body_passthrough: bool,
    body: dict[str, Any],
    dropped: list[str],
) -> None:
    """Seed ``body`` from ``extended['body']`` minus RESERVED_BODY_FIELDS.

    A ``body`` on a wire without passthrough, or a non-object one, is dropped
    like any unknown key."""
    if "body" not in extended:
        return
    if not body_passthrough:
        dropped.append("body")
        return
    raw = extended["body"]
    if not isinstance(raw, dict):
        dropped.append("body")
        return
    for inner, inner_value in raw.items():
        if inner in RESERVED_BODY_FIELDS:
            dropped.append(f"body.{inner}")
        else:
            body[inner] = inner_value


def _extract_extended_kwargs(
    extended: dict[str, Any] | None,
    *,
    keys: frozenset[str],
    body_keys: frozenset[str] = frozenset(),
    adapter: str = "OpenChat",
    provider_id: str = "",
    body_passthrough: bool = False,
) -> dict[str, Any]:
    """Project the universal ``extended`` dict onto Chat Completions kwargs.

    ``keys`` is the wire's catalogue: parameters of the openai SDK's ``create()``
    are forwarded as such, the rest travel in the request body through
    ``extra_body`` (the SDK refuses a keyword it does not know). On a wire with
    body passthrough the body starts from ``extended['body']`` minus the reserved
    fields."""
    if not extended:
        return {}

    out: dict[str, Any] = {}
    body: dict[str, Any] = {}
    dropped: list[str] = []
    _merge_body_passthrough(
        extended, body_passthrough=body_passthrough, body=body, dropped=dropped
    )

    for key, value in extended.items():
        if key == "body":
            continue
        if key in keys:
            if key in body_keys:
                body[key] = value
            else:
                out[key] = value
        else:
            dropped.append(key)

    if body:
        out["extra_body"] = body
    if dropped:
        warn_dropped(adapter, provider_id, dropped)
    return out


def _part_to_content(part: Part) -> dict[str, Any]:
    """Translate one universal :class:`Part` into a Chat Completions content dict.

    Raises :class:`UnsupportedContentError` for parts the Chat Completions API
    does not accept."""
    if isinstance(part, TextPart):
        return {"type": "text", "text": part.text}

    if isinstance(part, ImagePart):
        if part.file_id is not None:
            raise UnsupportedContentError(
                "Chat Completions does not accept image input by file_id; "
                "fetch the bytes and pass an ImagePart(data=...) instead"
            )
        if part.data is not None:
            mime = part.mime_type or "application/octet-stream"
            url = f"data:{mime};base64,{base64.b64encode(part.data).decode()}"
        else:
            url = part.url  # type: ignore[assignment]
        image_url: dict[str, Any] = {"url": url}
        if part.detail is not None:
            image_url["detail"] = part.detail
        return {"type": "image_url", "image_url": image_url}

    if isinstance(part, DocumentPart):
        raise UnsupportedContentError(
            "Chat Completions does not accept document input; "
            "extract text from the document and pass a TextPart instead"
        )

    if isinstance(part, ExtendedPart):
        ext = part.extended
        if isinstance(ext, AudioPart):
            raise UnsupportedContentError(
                "Chat Completions does not accept audio input on this adapter"
            )
        if isinstance(ext, VideoPart):
            raise UnsupportedContentError(
                "Chat Completions does not accept video input"
            )
        raise UnsupportedContentError(
            f"Chat Completions does not support extended part type {ext.type!r}"
        )

    raise UnsupportedContentError(  # pragma: no cover
        f"unexpected part type {type(part).__name__}"
    )


def _messages_to_chat(messages: list[Message]) -> list[dict[str, Any]]:
    """Walk a chat history and produce Chat Completions ``messages`` rows.

    ``system`` -> one row, string ``content`` joining all :class:`TextPart` text
    values; ``user`` -> plain string when text-only, the multimodal content array
    when any image part is present; ``assistant`` -> text concatenated into
    ``content`` (or ``None``), with any :class:`ToolCallPart` flattened into
    ``tool_calls``; ``tool`` -> one row per :class:`ToolResultPart`, each with
    ``tool_call_id`` echoing the assistant's call id."""
    rows: list[dict[str, Any]] = []

    for msg in messages:
        if msg.role == "tool":
            for part in msg.parts:
                if not isinstance(part, ToolResultPart):
                    raise UnsupportedContentError(
                        f"tool-role messages must contain only ToolResultPart; "
                        f"got {type(part).__name__}"
                    )
                rows.append(
                    {
                        "role": "tool",
                        "tool_call_id": part.id,
                        "content": part.output,
                    }
                )
            continue

        text_chunks: list[str] = []
        non_text_contents: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []

        for part in msg.parts:
            if isinstance(part, ToolCallPart):
                tool_calls.append(
                    {
                        "id": part.id,
                        "type": "function",
                        "function": {
                            "name": part.name,
                            "arguments": json.dumps(part.arguments),
                        },
                    }
                )
            elif isinstance(part, ToolResultPart):
                raise UnsupportedContentError(
                    "ToolResultPart is only valid inside a tool-role message"
                )
            elif isinstance(part, TextPart):
                text_chunks.append(part.text)
            else:
                non_text_contents.append(_part_to_content(part))

        if non_text_contents:
            content: Any = [
                {"type": "text", "text": "".join(text_chunks)}
            ] if text_chunks else []
            content.extend(non_text_contents)
        elif text_chunks:
            content = "".join(text_chunks)
        else:
            content = None

        row: dict[str, Any] = {"role": msg.role, "content": content}
        if tool_calls:
            row["tool_calls"] = tool_calls
        rows.append(row)

    return rows


def _tool_to_chat(tool: Tool) -> dict[str, Any]:
    """Translate a universal :class:`Tool` into one Chat Completions tool dict.

    The Chat Completions envelope nests the function-spec fields under
    ``function:`` - unlike the Responses envelope which inlines them."""
    return {
        "type": "function",
        "function": {
            "name": tool.id,
            "description": tool.description,
            "parameters": tool.args_schema,
        },
    }


def _tool_choice_to_chat(choice: ToolChoice | None) -> Any:
    """Translate the universal :data:`ToolChoice` to the Chat Completions value."""
    if choice is None:
        return None
    if choice in ("auto", "required", "none"):
        return choice
    return {"type": "function", "function": {"name": choice}}


def _response_format_to_param(
    fmt: type[BaseModel] | dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Translate ``response_format`` into the Chat Completions parameter."""
    if fmt is None:
        return None
    if isinstance(fmt, dict):
        schema = fmt
        name = "schema"
    elif isinstance(fmt, type) and issubclass(fmt, BaseModel):
        schema = fmt.model_json_schema()
        name = fmt.__name__
    else:
        raise ConfigError(
            f"response_format must be a Pydantic class or dict; "
            f"got {type(fmt).__name__}"
        )
    return {
        "type": "json_schema",
        "json_schema": {
            "name": name,
            "schema": schema,
            "strict": True,
        },
    }


@dataclass
class _ToolCallInProgress:
    """Tracked state for one tool call as it streams in."""

    call_id: str
    name: str
    arguments_buffer: str = ""
    index: int = 0


@dataclass
class _StreamState:
    """Per-stream mutable state used by :func:`_translate_chunk`."""

    stream_started: bool = False
    finished: bool = False
    saw_function_call: bool = False
    tool_calls: dict[int, _ToolCallInProgress] = field(default_factory=dict)
    request_id: str | None = None
    model: str = ""
    # A header chunk that names a tool but carries no id still needs a unique
    # correlation id, or the persistence layer's per-raw-id maps collide. The
    # prefix a server never sends keeps the synthesis from shadowing a real id.
    synth_call_count: int = 0


def _build_usage(usage_obj: Any) -> Usage | None:
    """Translate a Chat Completions ``usage`` object to a :class:`Usage` event."""
    if usage_obj is None:
        return None
    prompt = getattr(usage_obj, "prompt_tokens", None)
    completion = getattr(usage_obj, "completion_tokens", None)
    if prompt is None or completion is None:
        return None
    # ``prompt_tokens`` includes the cached tokens and ``prompt_tokens_details.cached_tokens`` is a subset of it (OpenAI
    # spec; local servers mostly follow it, UNVERIFIED for LM Studio): reported when the server sends it.
    details = getattr(usage_obj, "prompt_tokens_details", None)
    cached = getattr(details, "cached_tokens", None) if details is not None else None
    return Usage(
        input_tokens=prompt,
        output_tokens=completion,
        cached_input_tokens=cached if isinstance(cached, int) and 0 <= cached <= prompt else None,
        reasoning_tokens=None,
        cumulative=False,
    )


def _map_finish_reason(reason: str | None, *, saw_function_call: bool = False) -> StopReason:
    """Translate a Chat Completions ``finish_reason`` to a universal ``StopReason``.

    ``saw_function_call`` is whether the stream emitted a tool call: not every
    server ends a tool round with ``"tool_calls"`` (some use ``"stop"``). Only a
    ``"stop"`` is reinterpreted: ``"length"`` with tool calls stays ``max_tokens``,
    ``"content_filter"`` stays itself."""
    if reason == "stop":
        return "tool_use" if saw_function_call else "stop"
    if reason == "length":
        return "max_tokens"
    if reason in ("tool_calls", "function_call"):
        return "tool_use"
    if reason == "content_filter":
        return "content_filter"
    return "other"


def _end_tool_call(in_progress: _ToolCallInProgress) -> ToolCallEnd:
    """The ``ToolCallEnd`` of a call whose arguments have all streamed in (see :func:`parse_tool_arguments`)."""
    return ToolCallEnd(
        id=in_progress.call_id, arguments=parse_tool_arguments(in_progress.arguments_buffer), index=in_progress.index,
    )


def _end_of_stream(state: _StreamState) -> list[StreamEvent]:
    """What a stream that ended owes its consumer. One that started and never sent
    its ``finish_reason`` chunk was cut (EOF, or an early ``[DONE]``): it ends
    with a fatal, retryable ``network_error``."""
    if state.stream_started and not state.finished:
        return [ChatError(fatal=True, code="network_error", message="the stream ended before its finish_reason chunk")]
    return []


def _translate_chunk(  # noqa: C901
    chunk: Any, state: _StreamState
) -> list[StreamEvent]:
    """Translate one Chat Completions streaming chunk into universal events."""
    out: list[StreamEvent] = []
    choices = getattr(chunk, "choices", None) or []

    for choice in choices:
        delta = getattr(choice, "delta", None)
        if delta is not None:
            role = getattr(delta, "role", None)
            if role and not state.stream_started:
                state.stream_started = True
                state.request_id = getattr(chunk, "id", None)
                state.model = getattr(chunk, "model", "") or ""
                out.append(
                    StreamStart(
                        request_id=state.request_id, model=state.model,
                    )
                )

            content = getattr(delta, "content", None)
            if content:
                out.append(TextDelta(text=content, index=0))

            refusal = getattr(delta, "refusal", None)
            if isinstance(refusal, str) and refusal:
                out.append(ExtendedEvent(extended=RefusalDelta(text=refusal, index=0)))

            # Extended-thinking channel used by the DeepSeek/Qwen family
            # and served by vLLM/SGLang/many gateways as
            # ``delta.reasoning_content`` (some proxies abbreviate to
            # ``delta.reasoning``). Real OpenAI never sets either on
            # chat completions, so this is a no-op there.
            thinking = getattr(delta, "reasoning_content", None) \
                or getattr(delta, "reasoning", None)
            if thinking and isinstance(thinking, str):
                out.append(ReasoningDelta(text=thinking, index=0))

            tool_calls = getattr(delta, "tool_calls", None) or []
            for tc in tool_calls:
                tc_index = getattr(tc, "index", 0)
                tc_id = getattr(tc, "id", None)
                fn = getattr(tc, "function", None)
                fn_name = getattr(fn, "name", None) if fn is not None else None
                fn_args = getattr(fn, "arguments", None) if fn is not None else None

                existing = state.tool_calls.get(tc_index)
                if existing is not None and (
                    (tc_id is not None and tc_id != existing.call_id)
                    or (fn_name is not None and fn_name != existing.name)
                ):
                    # A NEW call on an index already in progress: a gateway that numbers every call with the same index
                    # is recognized by a DIFFERENT id, or by a DIFFERENT name when ids are omitted. Ending the call in
                    # progress here keeps it from swallowing the new call's arguments. A chunk that repeats the SAME id
                    # and name is a continuation, not a new call.
                    out.append(_end_tool_call(existing))
                    del state.tool_calls[tc_index]
                    existing = None
                if existing is None and fn_name:
                    if tc_id:
                        call_id = tc_id
                    else:
                        # The header named a tool but no id (see _StreamState.synth_call_count): mint one the
                        # persistence layer can correlate by.
                        state.synth_call_count += 1
                        call_id = f"primer_synth_call_{state.synth_call_count}"
                    in_progress = _ToolCallInProgress(
                        call_id=call_id, name=fn_name, index=tc_index,
                    )
                    if fn_args:
                        in_progress.arguments_buffer = fn_args
                    state.tool_calls[tc_index] = in_progress
                    state.saw_function_call = True
                    out.append(
                        ToolCallStart(
                            id=in_progress.call_id,
                            name=in_progress.name,
                            index=tc_index,
                        )
                    )
                    if fn_args:
                        out.append(
                            ToolCallDelta(
                                id=in_progress.call_id,
                                arguments_delta=fn_args,
                                index=tc_index,
                            )
                        )
                elif existing is not None and fn_args:
                    existing.arguments_buffer += fn_args
                    out.append(
                        ToolCallDelta(
                            id=existing.call_id,
                            arguments_delta=fn_args,
                            index=tc_index,
                        )
                    )

        finish_reason = getattr(choice, "finish_reason", None)
        if finish_reason is not None:
            for tc_index in sorted(state.tool_calls.keys()):
                out.append(_end_tool_call(state.tool_calls[tc_index]))
            state.tool_calls.clear()

            usage_event = _build_usage(getattr(chunk, "usage", None))
            if usage_event is not None:
                out.append(usage_event)

            out.append(
                Done(
                    stop_reason=_map_finish_reason(finish_reason, saw_function_call=state.saw_function_call),
                    raw_reason=finish_reason,
                )
            )
            state.finished = True
            return out

    if not choices:
        usage_event = _build_usage(getattr(chunk, "usage", None))
        if usage_event is not None:
            out.append(usage_event)

    return out
