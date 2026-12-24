"""Classifies "the prompt does not fit the context window": raised, yielded, or re-raised by the summariser.

Deliberately conservative: a false positive rewrites history into a summary and the replay hits the same 400 every
turn. So a provider error code is preferred, only INPUT phrases match, a bare ``max_tokens`` never does, and an
output-cap "too large" counts only when its own numbers show the cap fits the window.
"""

from __future__ import annotations

import re

from primer.model.chat import Error, TurnStreamFailure
from primer.model.except_ import BadRequestError, ServerError

# Codes that mean exactly "does not fit"; Anthropic has none and is matched by its message.
OVERFLOW_CODES: frozenset[str] = frozenset({"context_length_exceeded"})

# The code every adapter's classifier gives a 4xx it could not name better,
# and the only generic code a YIELDED overflow is accepted under.
_BAD_REQUEST = "bad_request"

# Phrases only ever about the INPUT not fitting (the OpenAI, Anthropic, Bedrock, Gemini, llama.cpp, xAI, Groq and
# vLLM wordings); one is enough.
_INPUT_PHRASES: tuple[str, ...] = (
    "context length",
    "context_length",
    "context window",
    "context limit",
    "context size",
    "maximum context",
    "prompt is too long",
    "input is too long",
    "maximum prompt length",
    "maximum model length",
    "input token count",
    "reduce the length of the messages",
)

# Budget phrases that name no side: they count only when the message does not mention OUTPUT tokens.
_BUDGET_PHRASES: tuple[str, ...] = ("token limit", "tokens exceeds", "too many tokens")

# vLLM words the decoder and the ENCODER check alike; the encoder's limit is the multimodal cache, which compacting
# the text history cannot shrink.
_ENCODER_PROMPT = "encoder prompt"
_OUTPUT_WORDS: tuple[str, ...] = (
    "output token",
    "completion token",
    "max_output_tokens",
    "maxoutputtokens",
    "max_completion_tokens",
)


# "<param> is too large" is about the output cap. Anchored to that form: the OpenAI SDK embeds the body in the text,
# where 'param': 'max_tokens' can sit next to an unrelated "too large".
_OUTPUT_PARAM_TOO_LARGE = re.compile(
    r"(?:max_tokens|max_completion_tokens|max_output_tokens|maxoutputtokens)['\"]?\s+is too large"
)

# vLLM states both numbers when input plus max_tokens overflows, so it is ARITHMETIC: a cap that alone fills the window
# cannot be helped by compaction, otherwise the history must shrink (primer always sends a cap, so this is vLLM's normal
# overflow). OpenAI's "max_tokens is too large" names no window: an output-cap error. Numbers carry thousands commas.
_NUM = r"\d{1,3}(?:,\d{3})+|\d+"  # a comma belongs to the number only before exactly three digits
_VLLM_TRAILER = re.compile(rf"\(({_NUM})\s*>\s*({_NUM})\s*-\s*({_NUM})\)")
_TOO_LARGE_CAP = re.compile(rf"is too large:\s*({_NUM})")
_MAX_CONTEXT = re.compile(rf"maximum context length is\s*({_NUM})")
_REQUESTED_OUTPUT = re.compile(rf"you requested\s*({_NUM})\s*output tokens")


def _int(digits: str) -> int:
    return int(digits.replace(",", ""))


def _cap_and_context(text: str) -> tuple[int, int] | None:
    """The (output cap, context length) a message states, or None when it states no context length."""
    trailer = _VLLM_TRAILER.search(text)
    if trailer:
        return _int(trailer.group(1)), _int(trailer.group(2))
    cap, context = _TOO_LARGE_CAP.search(text), _MAX_CONTEXT.search(text)
    if cap and context:
        return _int(cap.group(1)), _int(context.group(1))
    return None


def _message_says_overflow(message: str | None) -> bool:
    text = (message or "").lower()
    if _ENCODER_PROMPT in text:
        return False
    if _OUTPUT_PARAM_TOO_LARGE.search(text):
        numbers = _cap_and_context(text)
        if numbers is None or numbers[0] >= numbers[1]:
            return False  # no context number, or the cap alone does not fit: an output-cap error
        # The cap fits and the request still does not: fall through, the history is what is too big.
    requested, context = _REQUESTED_OUTPUT.search(text), _MAX_CONTEXT.search(text)
    if requested and context and _int(requested.group(1)) >= _int(context.group(1)):
        return False  # the requested output alone fills the window: no history can fit beside it
    if any(phrase in text for phrase in _INPUT_PHRASES):
        return True
    if any(phrase in text for phrase in _BUDGET_PHRASES):
        return not any(word in text for word in _OUTPUT_WORDS)
    return False


def _yielded_says_overflow(code: str | None, message: str | None) -> bool:
    """A yielded (or summariser-wrapped) failure must already carry a 400-or-overflow code, whatever its text says."""
    if code in OVERFLOW_CODES:
        return True
    return code == _BAD_REQUEST and _message_says_overflow(message)


def output_cap_never_fits(max_output_tokens: int | None, context_length: int | None) -> bool:
    """Whether the output cap alone is not below the window, so no history fits beside it and compaction cannot help.

    An unset cap or unknown window proves nothing.
    """
    return bool(max_output_tokens and context_length and max_output_tokens >= context_length)


def output_cap_warning(max_output_tokens: int | None, context_length: int | None) -> str | None:
    """A warning for a cap that fills the window, or None.

    Not a refusal: some servers clamp an oversized cap, and :func:`output_cap_never_fits` still decides a rejection.
    """
    if not output_cap_never_fits(max_output_tokens, context_length):
        return None
    return (
        f"max_output_tokens ({max_output_tokens}) is not below the model's context window ({context_length}): "
        f"no prompt, however short, fits beside that cap, so a provider that checks it rejects every request; "
        f"lower max_output_tokens or use a model with a larger window"
    )


def is_context_overflow_error(error: Error) -> bool:
    """True when a terminal ``Error`` event, as an adapter yielded it, is a context overflow."""
    return error.fatal and _yielded_says_overflow(error.code, error.message)


def is_context_overflow(exc: BaseException) -> bool:
    """True when ``exc`` is the provider saying the prompt does not fit the context window."""
    if isinstance(exc, BadRequestError):
        return exc.code in OVERFLOW_CODES or _message_says_overflow(exc.message)
    if isinstance(exc, TurnStreamFailure):
        return is_context_overflow_error(exc.error)
    if isinstance(exc, ServerError):
        return _yielded_says_overflow(exc.code, exc.message)
    return False


__all__ = ["OVERFLOW_CODES", "is_context_overflow", "is_context_overflow_error", "output_cap_never_fits"]
