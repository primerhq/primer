"""Map the vendor-neutral :class:`ReasoningLevel` onto each vendor's wire.

No two vendors expose the same reasoning control, so the profile carries a
universal level and translation happens here, at the SDK boundary. This is
the same shape the codebase already uses for stop reasons.

Where a vendor has no true "off", the closest available setting is used and
the approximation is stated rather than hidden. Where a vendor or model has
NO working control at all, the mapping returns nothing and says so, once per
process at DEBUG: the call goes ahead without the setting rather than
failing, and the record is there for an operator who wonders why the
setting did nothing.

Every model call made under a profile (an agent turn, a compaction, a graph
agent node) applies the profile's config in two steps. :func:`profile_extended`
asks the adapter to translate it for its own wire AND the model the call names
(:meth:`primer.int.llm.LLM.profile_extended`, which calls the mapping for its
kind here): the right shape is a property of the model, not only of the
provider. :func:`profile_stream` then sends the result as
``stream(extended=...)``, and a provider that refuses those settings at stream
open gets the call once more without them. A profile setting must never turn a
call that works into one that fails. A call with no config, or a config that
asks for nothing, is made exactly as before.
"""

from __future__ import annotations

import json
import logging
import re
import weakref
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from primer.model.chat import Error as ChatError
from primer.model.except_ import BadRequestError
from primer.llm.settings_catalogue import catalogue_for, wire_of
from primer.model.model_profile import CustomReasoning, ModelProfileConfig, ReasoningLevel

logger = logging.getLogger(__name__)


# OpenAI, a model the table does not know: no true off, "minimal" the floor.
# xhigh and max are not verified on this wire: both send what high sends
# (spec section 4: presets clamp; a custom value is the unverified path).
_OPENAI_EFFORT: dict[ReasoningLevel, str] = {
    ReasoningLevel.OFF: "minimal",
    ReasoningLevel.MINIMAL: "minimal",
    ReasoningLevel.LOW: "low",
    ReasoningLevel.MEDIUM: "medium",
    ReasoningLevel.HIGH: "high",
    ReasoningLevel.XHIGH: "high",
    ReasoningLevel.MAX: "high",
}

# OpenAI effort values are the model's: o-series and the codex models start
# at "low", gpt-5 at "minimal", gpt-5.1 to 5.x have a true "none" (and no
# "minimal"), GPT-6 and later start at "low" again (gpt-6-astra has no
# "none", gpt-6.1-sol neither "none" nor "minimal"), gpt-5-pro takes only
# "high".
_LOW_FLOOR = {
    ReasoningLevel.OFF: "low", ReasoningLevel.MINIMAL: "low",
    ReasoningLevel.LOW: "low", ReasoningLevel.MEDIUM: "medium",
    ReasoningLevel.HIGH: "high",
    ReasoningLevel.XHIGH: "high", ReasoningLevel.MAX: "high",
}
_OPENAI_EFFORT_BY_FAMILY: dict[str, dict[ReasoningLevel, str]] = {
    "o-series": _LOW_FLOOR,
    "codex": _LOW_FLOOR,
    "gpt-5": _OPENAI_EFFORT,
    "gpt-5.1+": {**_LOW_FLOOR, ReasoningLevel.OFF: "none"},
    "gpt-6+": _LOW_FLOOR,
    "pro": dict.fromkeys(ReasoningLevel, "high"),
}

_OPENAI_GPT = re.compile(r"gpt-(\d+)(?:\.(\d+))?")


def openai_family(model: str | None) -> str | None:
    """The effort family of an OpenAI model id: ``"no-reasoning"`` (a model
    that does not reason), ``"no-effort"`` (o1-mini and o1-preview, which
    reason but predate ``reasoning_effort`` and take none), an effort family
    of :data:`_OPENAI_EFFORT_BY_FAMILY`, or None when the table does not know
    it (a deployment name, a self-hosted model)."""
    name = (model or "").lower()
    if name.startswith("ft:"):
        name = name[3:]
    name = name.rsplit("/", 1)[-1]
    if name.startswith(("gpt-4", "gpt-3.5", "chatgpt-")) or "-chat" in name:
        return "no-reasoning"
    if re.match(r"o\d", name):
        if name.startswith(("o1-mini", "o1-preview")):
            return "no-effort"
        return "o-series"
    match = _OPENAI_GPT.match(name)
    if match and int(match.group(1)) >= 5:
        if "-pro" in name:
            return "pro"
        if "codex" in name:
            return "codex"
        if int(match.group(1)) >= 6:
            return "gpt-6+"
        if (int(match.group(1)), int(match.group(2) or 0)) == (5, 0):
            return "gpt-5"
        return "gpt-5.1+"
    return None


def openai_reasons(model: str | None) -> bool | None:
    """Whether ``model`` is an OpenAI reasoning model: True for every family
    but ``"no-reasoning"`` (o1-mini and o1-preview included, although they
    take no ``reasoning_effort``), False for a model that does not reason,
    None when the table does not know it.

    Separate from whether the model takes an effort (:func:`_openai_effort`):
    a reasoning model refuses the request settings of one
    (:func:`primer.llm._openai_common.fit_openai_reasoning_request`) whether
    or not it takes the parameter.
    """
    family = openai_family(model)
    if family is None:
        return None
    return family != "no-reasoning"


def openai_has_none(model: str | None) -> bool:
    """Whether ``model`` has a true ``none`` effort, the one effort at which an
    OpenAI reasoning model takes ``temperature`` and ``top_p``: only gpt-5.1
    to 5.x do, the one family of :data:`_OPENAI_EFFORT_BY_FAMILY` whose
    efforts include it. Every other family starts at ``minimal`` or ``low``
    (or takes only ``high``), so a ``none`` that reaches it from a profile's
    ``extended`` is not an effort it has. False for a model the table does
    not know.
    """
    efforts = _OPENAI_EFFORT_BY_FAMILY.get(openai_family(model) or "")
    return efforts is not None and "none" in efforts.values()


def _openai_effort(config: ModelProfileConfig, model: str | None) -> dict[str, Any]:
    """``reasoning_effort`` for an OpenAI model, with the value the model takes.

    A model that does not reason (gpt-4o, gpt-4.1, the chat models), and a
    reasoning model that predates the parameter (o1-mini, o1-preview), refuse
    it, so none is sent, logged once at DEBUG. A model the table does not know
    gets the generic value; the stream-open guard retries once without it if
    the model refuses.
    """
    level = config.reasoning
    assert level is not None
    family = openai_family(model)
    if family in ("no-reasoning", "no-effort"):
        debug_once(
            ("openai-no-reasoning", str(model)),
            "OpenAI model %s %s; the profile's reasoning level (%s) is not sent",
            model,
            "does not reason" if family == "no-reasoning" else "takes no reasoning effort",
            level.value,
        )
        out = dict(config.extended or {})
        out.pop("reasoning_effort", None)
        return out
    efforts = _OPENAI_EFFORT_BY_FAMILY.get(family or "", _OPENAI_EFFORT)
    return _merge(config, {"reasoning_effort": efforts[level]})

# Gemini 2.5 takes a token budget; 0 turns thinking off where the model allows.
# xhigh and max ask for the model's top budget (the range clamp at the call
# site gives each model its own top).
_GEMINI_BUDGET: dict[ReasoningLevel, int] = {
    ReasoningLevel.OFF: 0,
    ReasoningLevel.MINIMAL: 512,
    ReasoningLevel.LOW: 2048,
    ReasoningLevel.MEDIUM: 8192,
    ReasoningLevel.HIGH: 24576,
    ReasoningLevel.XHIGH: 32768,
    ReasoningLevel.MAX: 32768,
}

# Gemini 2.5 budget range per model: (lowest budget, highest, can turn off).
_GEMINI_25_RANGE: dict[str, tuple[int, int, bool]] = {
    "pro": (128, 32768, False),
    "flash": (1, 24576, True),
    "flash-lite": (512, 24576, True),
}

# Gemini 3 and later take a thinking level instead of a budget, from a set
# each model documents: a level the model lacks is clamped to the nearest one
# it has (a tie goes to the higher), so OFF and MINIMAL get its lowest.
_GEMINI_LEVELS: tuple[str, ...] = ("minimal", "low", "medium", "high")
_GEMINI_WANTED: dict[ReasoningLevel, str] = {
    ReasoningLevel.OFF: "minimal",
    ReasoningLevel.MINIMAL: "minimal",
    ReasoningLevel.LOW: "low",
    ReasoningLevel.MEDIUM: "medium",
    ReasoningLevel.HIGH: "high",
    # xhigh and max ask for the model's top level; the clamp in
    # _gemini_level gives each model its own top (its highest documented).
    ReasoningLevel.XHIGH: "high",
    ReasoningLevel.MAX: "high",
}
_ALL_LEVELS = frozenset(_GEMINI_LEVELS)
_NO_MINIMAL = frozenset({"low", "medium", "high"})

# Each model's documented levels (Gemini API thinking docs), by id prefix;
# the longest matching prefix wins.
_GEMINI_LEVEL_SETS: dict[str, frozenset[str]] = {
    "gemini-4-argon": _NO_MINIMAL,
    "gemini-3.8-flash": _NO_MINIMAL,
    "gemini-3.7-flash": _NO_MINIMAL,
    "gemini-3.6-flash": _ALL_LEVELS,
    "gemini-3.5-flash-lite": _ALL_LEVELS,
    "gemini-3.1-pro": _NO_MINIMAL,
    "gemini-3.1-flash-lite-image": frozenset({"minimal", "high"}),
    "gemini-3-flash": _ALL_LEVELS,
    "gemini-3-pro-image": frozenset({"high"}),
    "gemini-3-pro": frozenset({"low", "high"}),
}

_GEMINI_ID = re.compile(r"gemini-(\d+)(?:\.(\d+))?-([a-z0-9][a-z0-9.-]*)")

# Anthropic, Claude 4.5 and earlier: a thinking block with a token budget.
# xhigh and max ask for the high budget (the model's top).
_ANTHROPIC_BUDGET: dict[ReasoningLevel, int | None] = {
    ReasoningLevel.OFF: None,
    ReasoningLevel.MINIMAL: 1024,
    ReasoningLevel.LOW: 4096,
    ReasoningLevel.MEDIUM: 16384,
    ReasoningLevel.HIGH: 32768,
    ReasoningLevel.XHIGH: 32768,
    ReasoningLevel.MAX: 32768,
}

# Anthropic, Claude 4.6 and later: adaptive thinking, its depth set by effort.
_ANTHROPIC_EFFORT: dict[ReasoningLevel, str] = {
    ReasoningLevel.MINIMAL: "low",
    ReasoningLevel.LOW: "low",
    ReasoningLevel.MEDIUM: "medium",
    ReasoningLevel.HIGH: "high",
}


@dataclass(frozen=True)
class ClaudeTraits:
    """What one Claude model takes, from the Messages API's per-model table.

    ``thinking``: ``"budget"`` (``{type: enabled, budget_tokens}``, Claude 4.5
    and earlier), ``"adaptive"`` (``{type: adaptive}`` with
    ``output_config.effort``, Claude 4.6 and later) or ``"none"`` (no
    thinking control, Claude 3.5 and earlier). ``off``: what OFF sends:
    ``"omit"`` (thinking is off when the parameter is absent), ``"disabled"``,
    ``"between_tools"`` (Claude Sonnet 5.5, which refuses ``disabled``) or
    ``"low_effort"`` (thinking cannot be turned off: omit it and ask for low
    effort). ``sampling``: whether ``temperature``, ``top_p`` and ``top_k``
    are taken at all (Claude Opus 4.7 and later, Sonnet 5 and later, Haiku
    5.5, Fable and Mythos refuse them, or any but the default value).
    """

    thinking: str
    off: str
    sampling: bool


_BUDGET = ClaudeTraits(thinking="budget", off="disabled", sampling=True)
_ADAPTIVE_OFF_BY_DEFAULT = ClaudeTraits(thinking="adaptive", off="omit", sampling=True)
_ADAPTIVE_DISABLE = ClaudeTraits(thinking="adaptive", off="disabled", sampling=False)
_ADAPTIVE_BETWEEN_TOOLS = ClaudeTraits(thinking="adaptive", off="between_tools", sampling=False)
_ALWAYS_THINKING = ClaudeTraits(thinking="adaptive", off="low_effort", sampling=False)
_NO_THINKING = ClaudeTraits(thinking="none", off="omit", sampling=True)

# (family, major, minor) -> traits. A model the table does not name is
# unknown, and gets no reasoning parameter at all.
_CLAUDE_TABLE: dict[tuple[str, int, int], ClaudeTraits] = {
    ("opus", 4, 0): _BUDGET,
    ("opus", 4, 1): _BUDGET,
    ("opus", 4, 5): _BUDGET,
    ("sonnet", 3, 7): _BUDGET,
    ("sonnet", 4, 0): _BUDGET,
    ("sonnet", 4, 5): _BUDGET,
    ("haiku", 4, 5): _BUDGET,
    ("opus", 4, 6): _ADAPTIVE_OFF_BY_DEFAULT,
    ("sonnet", 4, 6): _ADAPTIVE_OFF_BY_DEFAULT,
    ("opus", 4, 7): _ADAPTIVE_DISABLE,
    ("opus", 4, 8): _ADAPTIVE_DISABLE,
    ("opus", 5, 0): _ADAPTIVE_DISABLE,
    ("sonnet", 5, 0): _ADAPTIVE_DISABLE,
    ("haiku", 5, 5): _ADAPTIVE_DISABLE,
    ("sonnet", 5, 5): _ADAPTIVE_BETWEEN_TOOLS,
    ("opus", 5, 5): _ALWAYS_THINKING,
}

# The tops an adaptive model's output_config.effort records beyond high, per
# model (spec section 4): opus 4.6 records max, opus 4.7 and later record
# both, every other model records neither -- its xhigh and max both send
# high, and a custom value is the unverified path.
_CLAUDE_TOP_EFFORT: dict[tuple[str, int, int], frozenset[str]] = {
    ("opus", 4, 6): frozenset({"max"}),
    ("opus", 4, 7): frozenset({"xhigh", "max"}),
    ("opus", 4, 8): frozenset({"xhigh", "max"}),
    ("opus", 5, 0): frozenset({"xhigh", "max"}),
    ("opus", 5, 5): frozenset({"xhigh", "max"}),
}


def _claude_key(model: str | None) -> tuple[str, int, int] | None:
    """The (family, major, minor) a Claude model id names, or None."""
    name = (model or "").lower()
    match = _CLAUDE_ID.search(name)
    if match:
        return (match.group(1), int(match.group(2)), int(match.group(3) or 0))
    old = _CLAUDE_OLD_ID.search(name)
    if old:
        return (old.group(3), int(old.group(1)), int(old.group(2) or 0))
    return None


def _claude_top_effort(model: str | None) -> frozenset[str]:
    """The tops :data:`_CLAUDE_TOP_EFFORT` records for ``model`` (empty when it records none)."""
    return _CLAUDE_TOP_EFFORT.get(_claude_key(model) or ("", 0, 0), frozenset())

# claude-<family>-<major>[-<minor>] (a date or "@date" suffix may follow), and
# the older claude-<major>[-<minor>]-<family>.
_CLAUDE_ID = re.compile(r"claude-(opus|sonnet|haiku)-(\d+)(?:-(\d{1,2}))?(?!\d)")
_CLAUDE_OLD_ID = re.compile(r"claude-(\d+)(?:-(\d))?-(opus|sonnet|haiku)")


def claude_traits(model: str | None) -> ClaudeTraits | None:
    """The traits of the Claude model ``model`` names, or None when the table does not know it."""
    name = (model or "").lower()
    if "claude-fable" in name or "claude-mythos" in name:
        return _ALWAYS_THINKING
    key = _claude_key(model)
    if key is None:
        return None
    if key in _CLAUDE_TABLE:
        return _CLAUDE_TABLE[key]
    # An older claude-<major>[-<minor>]-<family> id the table does not name:
    # 3.x and earlier have no thinking control.
    old = _CLAUDE_OLD_ID.search(name)
    if old is not None and int(old.group(1)) <= 3:
        return _NO_THINKING
    return None


def _adaptive_effort(level: ReasoningLevel, model: str | None) -> str:
    """The ``output_config.effort`` an adaptive model sends for a preset.

    xhigh and max go to the model's recorded top (:data:`_CLAUDE_TOP_EFFORT`)
    where the table records it, and to high where it does not (spec section 4).
    """
    if level is ReasoningLevel.XHIGH:
        return "xhigh" if "xhigh" in _claude_top_effort(model) else "high"
    if level is ReasoningLevel.MAX:
        return "max" if "max" in _claude_top_effort(model) else "high"
    return _ANTHROPIC_EFFORT[level]

# OpenRouter normalises reasoning across its upstreams with one ``reasoning``
# object; "none" is its documented off switch (a model whose reasoning is
# mandatory refuses it, so OFF stays a request there too).
_OPENROUTER_EFFORT: dict[ReasoningLevel, str] = {
    ReasoningLevel.OFF: "none",
    ReasoningLevel.MINIMAL: "minimal",
    ReasoningLevel.LOW: "low",
    ReasoningLevel.MEDIUM: "medium",
    ReasoningLevel.HIGH: "high",
    ReasoningLevel.XHIGH: "xhigh",
    ReasoningLevel.MAX: "max",
}

# Keys :func:`debug_once` has logged in this process.
_LOGGED_ONCE: set[tuple[str, ...]] = set()


# The claude CLI's --effort takes low/medium/high/xhigh/max; OFF, MINIMAL and
# LOW all send "low" (the CLI has no off switch: low is its floor).
_CLAUDE_CODE_EFFORT: dict[ReasoningLevel, str] = {
    ReasoningLevel.OFF: "low",
    ReasoningLevel.MINIMAL: "low",
    ReasoningLevel.LOW: "low",
    ReasoningLevel.MEDIUM: "medium",
    ReasoningLevel.HIGH: "high",
    ReasoningLevel.XHIGH: "xhigh",
    ReasoningLevel.MAX: "max",
}


def claude_code_extended(config: ModelProfileConfig) -> dict[str, Any]:
    """Reasoning knobs for the claude_code runtime: the CLI's ``--effort`` level.

    The adapter reads ``effort`` from ``extended`` and passes it to
    ``build_argv``; a profile without a reasoning level sends none, and the
    CLI's default applies. A custom value is sent verbatim.
    """
    level = config.reasoning
    if level is None:
        return dict(config.extended or {})
    if isinstance(level, CustomReasoning):
        return _custom_knobs(config, level, "claude_code")
    return _merge(config, {"effort": _CLAUDE_CODE_EFFORT[level]})


# The codex wire's reasoning effort: "none" is a true off, every level has a
# name of its own, and MAX has no higher verified effort, so it sends xhigh.
_CODEX_EFFORT: dict[ReasoningLevel, str] = {
    ReasoningLevel.OFF: "none",
    ReasoningLevel.MINIMAL: "minimal",
    ReasoningLevel.LOW: "low",
    ReasoningLevel.MEDIUM: "medium",
    ReasoningLevel.HIGH: "high",
    ReasoningLevel.XHIGH: "xhigh",
    ReasoningLevel.MAX: "xhigh",
}


def codex_extended(config: ModelProfileConfig) -> dict[str, Any]:
    """Reasoning knobs for the codex runtime: the turn's reasoning ``effort``.

    The adapter reads ``effort`` from ``extended``; a profile without a
    reasoning level sends none and codex's default applies. A custom value
    is sent verbatim.
    """
    level = config.reasoning
    if level is None:
        return dict(config.extended or {})
    if isinstance(level, CustomReasoning):
        return _custom_knobs(config, level, "codex")
    return _merge(config, {"effort": _CODEX_EFFORT[level]})


# The antigravity (agy) CLI's --effort takes low/medium/high/xhigh/max; OFF
# omits the flag so the CLI's default applies (an effort the profile's
# passthrough already set survives), and MINIMAL and LOW both send "low"
# (the CLI has no lower verified effort).
_ANTIGRAVITY_EFFORT: dict[ReasoningLevel, str | None] = {
    ReasoningLevel.OFF: None,
    ReasoningLevel.MINIMAL: "low",
    ReasoningLevel.LOW: "low",
    ReasoningLevel.MEDIUM: "medium",
    ReasoningLevel.HIGH: "high",
    ReasoningLevel.XHIGH: "xhigh",
    ReasoningLevel.MAX: "max",
}


def antigravity_extended(config: ModelProfileConfig, *, model: str | None = None) -> dict[str, Any]:
    """Reasoning knobs for the antigravity runtime: the CLI's ``--effort`` level.

    The adapter reads ``effort`` from ``extended`` and passes it to the
    ``agy`` child; a profile without a reasoning level sends none, and the
    CLI's default applies. OFF sends none too (the CLI's default applies),
    MINIMAL and LOW both send "low", and every level above has a name of its
    own. A custom value is sent verbatim.
    """
    level = config.reasoning
    if level is None:
        return dict(config.extended or {})
    if isinstance(level, CustomReasoning):
        return _custom_knobs(config, level, "antigravity")
    effort = _ANTIGRAVITY_EFFORT[level]
    if effort is None:
        return dict(config.extended or {})
    return _merge(config, {"effort": effort})


def debug_once(
    key: tuple[str, ...],
    message: str,
    *args: Any,
    log: logging.Logger | None = None,
) -> None:
    """Log ``message`` at DEBUG the first time ``key`` is seen in this process.

    For a setting a call cannot honour: the call still runs, and the reason is
    on record once rather than on every call of every turn.
    """
    if key in _LOGGED_ONCE:
        return
    _LOGGED_ONCE.add(key)
    (log or logger).debug(message, *args)


def _level_label(level: ReasoningLevel | CustomReasoning) -> str:
    """What the DEBUG logs print for a level: ``custom:<value>`` for a custom one."""
    return f"custom:{level.custom}" if isinstance(level, CustomReasoning) else level.value


def _at_path(dotted: str, value: Any) -> dict[str, Any]:
    """``value`` at a dotted ``extended`` path: ``output_config.effort`` becomes
    ``{"output_config": {"effort": value}}``."""
    node: Any = value
    for part in reversed(dotted.split(".")):
        node = {part: node}
    return node


def _custom_knobs(config: ModelProfileConfig, custom: CustomReasoning, wire: str) -> dict[str, Any]:
    """The mapped knobs for a custom value on ``wire``.

    Its value at the wire's ``custom_reasoning_key`` (the catalogue is the
    single source of the target), deep-merged over the passthrough.
    """
    target = catalogue_for(wire).custom_reasoning_key
    return _merge(config, _at_path(target, custom.custom))


def _merge(config: ModelProfileConfig, mapped: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge the mapped reasoning knobs into the profile's passthrough.

    The level wins only on the leaf it sets (``chat_template_kwargs.enable_
    thinking``, ``reasoning.effort``, ``output_config.effort``,
    ``thinking.type`` and ``thinking.budget_tokens``): sibling keys in the
    same object stay, and a key the level sets that the passthrough also
    sets goes out with the level's value.
    """
    return _merge_dicts(dict(config.extended or {}), mapped)


def _merge_dicts(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """``overlay`` over ``base``; dicts merge one level down, everything else in ``overlay`` replaces."""
    out = dict(base)
    for key, value in overlay.items():
        if key in out and isinstance(out[key], dict) and isinstance(value, dict):
            out[key] = _merge_dicts(out[key], value)
        else:
            out[key] = value
    return out


def openresponses_extended(
    config: ModelProfileConfig, *, flavor: str | None = None, model: str | None = None,
) -> dict[str, Any]:
    """Reasoning knobs for the OpenAI Responses wire.

    vLLM is the exception and it is a hard one: its Responses endpoint
    ACCEPTS ``reasoning.effort``, ``chat_template_kwargs``,
    ``extra_body.chat_template_kwargs`` and a top-level ``enable_thinking``,
    and honours none of them (verified against a live server). There is no
    knob to map, so this emits none and says so once per process at DEBUG,
    rather than a knob that does nothing (or a warning on every call). An
    operator who needs reasoning control against vLLM must use the
    ``openchat`` provider type, where ``chat_template_kwargs`` does work.
    """
    level = config.reasoning
    if level is None:
        return dict(config.extended or {})
    if flavor == "vllm":
        debug_once(
            ("vllm-responses-reasoning",),
            "reasoning control is not supported on vLLM's Responses API; a "
            "profile's reasoning setting (%s) has no effect there. Use the "
            "'openchat' provider type for a vLLM server if you need it.",
            _level_label(level),
        )
        return dict(config.extended or {})
    if isinstance(level, CustomReasoning):
        return _custom_knobs(config, level, wire_of("openresponses", flavor))
    if flavor == "strata":
        # Strata's own levels (spec section 8): none is a true off, so the
        # OpenAI effort table (no true off) does not apply to it. A custom
        # value already went through the generic path above. The key is flat
        # like every other openresponses path: this wire's extractor folds
        # it into the catalogue's reasoning.effort wire path (a nested
        # `reasoning` dict is not a setting of that wire and would be dropped).
        return _merge(config, {"reasoning_effort": _STRATA_EFFORT[level]})
    return _openai_effort(config, model)


# Ollama's OpenAI-compatible /v1 reads ``reasoning_effort`` (its docs: "reasoning_effort and reasoning.effort control model
# thinking"; a boolean-only thinking model maps the recognised efforts to on "while "none" requests false", and GPT-OSS takes
# "none" as no thinking output). It does not read ``chat_template_kwargs``.
_OLLAMA_COMPAT_EFFORT: dict[ReasoningLevel, str] = {
    ReasoningLevel.OFF: "none",
    ReasoningLevel.MINIMAL: "minimal",
    ReasoningLevel.LOW: "low",
    ReasoningLevel.MEDIUM: "medium",
    ReasoningLevel.HIGH: "high",
    ReasoningLevel.XHIGH: "high",
    ReasoningLevel.MAX: "high",
}

# Strata, a flavor of both OpenAI wires (spec section 8): its levels are the
# ones its model was trained with (none, low, medium, high), none being a
# true off. xhigh and max are not verified there: both send what high sends
# (a custom value is the unverified path).
_STRATA_EFFORT: dict[ReasoningLevel, str] = {
    ReasoningLevel.OFF: "none",
    ReasoningLevel.MINIMAL: "low",
    ReasoningLevel.LOW: "low",
    ReasoningLevel.MEDIUM: "medium",
    ReasoningLevel.HIGH: "high",
    ReasoningLevel.XHIGH: "high",
    ReasoningLevel.MAX: "high",
}


def openchat_extended(
    config: ModelProfileConfig, *, flavor: str | None = None, model: str | None = None,
) -> dict[str, Any]:
    """Reasoning knobs for the Chat Completions wire.

    vLLM (and the Qwen-family templates it serves) gates thinking through
    ``chat_template_kwargs.enable_thinking``. VERIFIED working: with it
    false the response carries ``reasoning: null`` and real content; without
    it, reasoning is emitted and ``content`` is null.

    Ollama's ``/v1`` takes ``reasoning_effort`` instead, ``none`` turning
    thinking off (:data:`_OLLAMA_COMPAT_EFFORT`, audit G2-12): it ignores
    ``chat_template_kwargs``, so a profile set to off kept thinking on.

    Real OpenAI on this wire takes ``reasoning_effort``, with the value the
    model takes, and none for a model that does not reason (see
    :func:`_openai_effort`). A custom value is sent verbatim as
    ``reasoning_effort`` on every openchat flavor, template switch included.
    """
    level = config.reasoning
    if level is None:
        return dict(config.extended or {})
    if isinstance(level, CustomReasoning):
        return _custom_knobs(config, level, wire_of("openchat", flavor))
    if flavor == "ollama":
        return _merge(config, {"reasoning_effort": _OLLAMA_COMPAT_EFFORT[level]})
    if flavor == "strata":
        # Strata's own levels (spec section 8): none is a true off, so it
        # does not fall through to the template switch or the OpenAI table.
        # A custom value already went through the generic path above.
        return _merge(config, {"reasoning_effort": _STRATA_EFFORT[level]})
    if flavor in ("vllm", "lmstudio", "other"):
        return _merge(config, {
            "chat_template_kwargs": {
                "enable_thinking": level is not ReasoningLevel.OFF,
            },
        })
    return _openai_effort(config, model)


def anthropic_extended(
    config: ModelProfileConfig, *, model: str | None = None,
) -> dict[str, Any]:
    """Reasoning knobs for the Anthropic Messages wire, shaped for ``model``.

    Claude 4.5 and earlier take a thinking budget (never ``effort``); Claude
    4.6 and later take adaptive thinking with ``output_config.effort``
    (MINIMAL and LOW ask for low; xhigh and max ask for the model's recorded
    top, high where the table records none). OFF is whatever the model
    accepts: nothing where thinking is off by default, ``disabled``,
    ``between_tools`` on Claude Sonnet 5.5, or, where thinking cannot be
    turned off (Claude Opus 5.5, Fable, Mythos), no thinking parameter and
    low effort. A model
    the table does not know, or one with no thinking control, gets no
    reasoning parameter at all, logged once at DEBUG, for a preset. A custom
    value is written verbatim to ``output_config.effort`` and also carries
    adaptive thinking on the models the table marks adaptive (a budget
    thinking model gets the effort only). The adapter fits the
    rest of the request to what thinking allows (``_fit_thinking`` and
    ``_fit_sampling`` in :mod:`primer.llm.anthropic`).
    """
    level = config.reasoning
    if level is None:
        return dict(config.extended or {})
    traits = claude_traits(model)
    if isinstance(level, CustomReasoning):
        mapped: dict[str, Any] = _at_path(catalogue_for("anthropic").custom_reasoning_key, level.custom)
        if traits is not None and traits.thinking == "adaptive":
            # the same models a preset sends adaptive thinking for
            mapped["thinking"] = {"type": "adaptive"}
        return _merge(config, mapped)
    if traits is None or traits.thinking == "none":
        debug_once(
            ("anthropic-no-reasoning", str(model)),
            "Claude model %s: %s; the profile's reasoning level (%s) is not sent",
            model,
            "no thinking control" if traits is not None else "not in the model table",
            level.value,
        )
        return dict(config.extended or {})
    if traits.thinking == "budget":
        budget = _ANTHROPIC_BUDGET[level]
        if budget is None:
            return _merge(config, {"thinking": {"type": "disabled"}})
        return _merge(config, {"thinking": {"type": "enabled", "budget_tokens": budget}})
    if level is ReasoningLevel.OFF:
        if traits.off == "disabled":
            return _merge(config, {"thinking": {"type": "disabled"}})
        if traits.off == "between_tools":
            return _merge(config, {"thinking": {"type": "between_tools"}})
        if traits.off == "low_effort":
            out = _merge(config, {"output_config": {"effort": "low"}})
        else:
            out = dict(config.extended or {})
        out.pop("thinking", None)
        return out
    return _merge(config, {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": _adaptive_effort(level, model)},
    })


def gemini_extended(
    config: ModelProfileConfig, *, model: str | None = None,
) -> dict[str, Any]:
    """Reasoning knobs for the Gemini wire, shaped for ``model``.

    Gemini 2.5 takes a thinking budget, kept within the model's range: 2.5
    Pro cannot turn thinking off (a zero budget is a 400), so OFF sends its
    lowest budget, 128, logged once at DEBUG. Gemini 3 and later take
    ``thinking_level`` instead, never a budget and never both, clamped to
    the levels the model documents (:data:`_GEMINI_LEVEL_SETS`): a level it
    lacks becomes the nearest one it has, a tie going to the higher, so OFF
    and MINIMAL ask for its lowest; each clamp is logged once. A Gemini 3+
    model not in the table gets low, medium or high (an image model minimal
    or high on Flash, high on Pro). A model with no thinking control (2.0
    and earlier) or an id the adapter cannot read gets no reasoning
    parameter, logged once; the stream-open guard covers anything else a
    model refuses. A custom value is written verbatim to the wire's
    ``thinking_level`` target, with no model clamping.
    """
    level = config.reasoning
    if level is None:
        return dict(config.extended or {})
    if isinstance(level, CustomReasoning):
        return _merge(config, _at_path(
            catalogue_for("gemini").custom_reasoning_key, level.custom,
        ))
    out = dict(config.extended or {})
    name = (model or "").lower()
    name = name[name.find("gemini-"):] if "gemini-" in name else name
    match = _GEMINI_ID.match(name)
    version = (int(match.group(1)), int(match.group(2) or 0)) if match else None
    if version is None or version < (2, 5):
        debug_once(
            ("gemini-no-reasoning", str(model)),
            "Gemini model %s has no thinking control the adapter knows; the "
            "profile's reasoning level (%s) is not sent",
            model, level.value,
        )
        return out
    variant = match.group(3)
    if version >= (3, 0):
        out.pop("thinking_budget", None)
        out["thinking_level"] = _gemini_level(level, name, variant, model)
        return out
    out.pop("thinking_level", None)
    family = next((v for v in ("flash-lite", "flash", "pro") if variant.startswith(v)), None)
    if family is None:
        debug_once(
            ("gemini-no-reasoning", str(model)),
            "Gemini model %s has no thinking control the adapter knows; the "
            "profile's reasoning level (%s) is not sent",
            model, level.value,
        )
        return out
    lowest, highest, can_turn_off = _GEMINI_25_RANGE[family]
    budget = _GEMINI_BUDGET[level]
    if budget == 0 and not can_turn_off:
        debug_once(
            ("gemini-cannot-turn-off", str(model)),
            "Gemini model %s cannot turn thinking off; OFF sends its lowest "
            "thinking budget, %d",
            model, lowest,
        )
        budget = lowest
    elif budget:
        budget = min(max(budget, lowest), highest)
    out["thinking_budget"] = budget
    return out


def _gemini_level(level: ReasoningLevel, name: str, variant: str, model: str | None) -> str:
    """The thinking level a Gemini 3+ model gets for ``level``, clamped to its set."""
    prefix = max((p for p in _GEMINI_LEVEL_SETS if name.startswith(p)), key=len, default=None)
    if prefix is not None:
        levels = _GEMINI_LEVEL_SETS[prefix]
    else:
        if "image" in variant:
            levels = frozenset({"minimal", "high"}) if "flash" in variant else frozenset({"high"})
        else:
            levels = _NO_MINIMAL
        debug_once(
            ("gemini-level-table", str(model)),
            "Gemini model %s is not in the thinking-level table; its levels "
            "are taken to be %s",
            model, ", ".join(lv for lv in _GEMINI_LEVELS if lv in levels),
        )
    wanted = _GEMINI_WANTED[level]
    want = _GEMINI_LEVELS.index(wanted)
    chosen = min(
        levels,
        key=lambda lv: (abs(_GEMINI_LEVELS.index(lv) - want), -_GEMINI_LEVELS.index(lv)),
    )
    if chosen != wanted:
        debug_once(
            ("gemini-level-clamp", str(model), level.value),
            "Gemini model %s has no thinking level %r; the profile's reasoning "
            "level (%s) sends %r",
            model, wanted, level.value, chosen,
        )
    return chosen


def ollama_extended(config: ModelProfileConfig) -> dict[str, Any]:
    """Reasoning knobs for Ollama, which takes a plain ``think`` boolean.

    Ollama's native ``/api/chat`` answers ``think`` on a model without the
    thinking capability with a 400 ("does not support thinking"), and which
    pulled models can think is the server's to say. The adapter opens its
    stream lazily, so that 400 arrives as the call's first event, and
    :func:`profile_stream` makes the call once more without ``think``, logs
    it once, and calls that model without it for the rest of the process.
    A custom value is sent verbatim (the ``think`` setting is an open enum:
    a boolean or a word the model takes).
    """
    level = config.reasoning
    if level is None:
        return dict(config.extended or {})
    if isinstance(level, CustomReasoning):
        return _custom_knobs(config, level, "ollama")
    return _merge(config, {"think": level is not ReasoningLevel.OFF})


def openrouter_extended(config: ModelProfileConfig) -> dict[str, Any]:
    """Reasoning knobs for OpenRouter: its ``reasoning`` object.

    OpenRouter routes one request to many upstreams and translates
    ``reasoning.effort`` for each; ``"none"`` turns reasoning off. The object
    is not a parameter of the openai SDK, so the adapter sends it in the
    request body. Which upstream models make reasoning mandatory is
    OpenRouter's to say, not a list primer can keep: such a model refuses
    ``"none"`` with a 400 naming reasoning, and :func:`profile_stream` makes
    the call once more without the object, logs it once, and calls that
    model without it for the rest of the process. A custom value is sent
    verbatim as ``reasoning.effort``.
    """
    level = config.reasoning
    if level is None:
        return dict(config.extended or {})
    if isinstance(level, CustomReasoning):
        return _merge(config, _at_path(
            catalogue_for("openrouter").custom_reasoning_key, level.custom,
        ))
    return _merge(config, {"reasoning": {"effort": _OPENROUTER_EFFORT[level]}})


def passthrough_extended(config: ModelProfileConfig, *, adapter: str) -> dict[str, Any]:
    """What an adapter with no reasoning mapping takes from a profile.

    Its ``extended`` goes through as-is (the adapter's own whitelist still
    applies). A reasoning level cannot be applied, so it is logged once at
    DEBUG and the call goes ahead without it.
    """
    if config.reasoning is not None:
        debug_once(
            ("no-reasoning-mapping", adapter),
            "%s has no reasoning mapping; a profile's reasoning level (%s) "
            "is not applied to its calls",
            adapter, _level_label(config.reasoning),
        )
    return dict(config.extended or {})


def profile_extended(
    llm: Any, config: ModelProfileConfig | None, *, model: str | None = None,
) -> dict[str, Any]:
    """The ``extended`` knobs a call to ``model`` under a profile's ``config`` sends through ``llm``.

    The adapter translates for its own wire and for ``model``
    (:meth:`primer.int.llm.LLM.profile_extended`); an object without that
    method (a duck-typed test double) gets the passthrough. ``None``, anything
    that is not a :class:`ModelProfileConfig`, or a config that asks for
    nothing gives ``{}`` without consulting the adapter.
    """
    if not isinstance(config, ModelProfileConfig):
        return {}
    if config.reasoning is None and not config.extended:
        return {}
    translate = getattr(llm, "profile_extended", None)
    if translate is None:
        return passthrough_extended(config, adapter=type(llm).__name__)
    return translate(config, model=model)


# The words that name a setting in a provider's refusal of it, beyond its own
# key: its wire alias, and that setting's own refusal wording. A refusal is
# counted only when it names a setting the call actually sent, so a 400 about
# something else is never retried (OpenAI's moderation text links to its
# reasoning guide, and a seed-only profile is not a thinking setting).
_SETTING_WORDS: dict[str, tuple[str, ...]] = {
    # Ollama refuses a thinking setting for a model without the capability as "<model> does not support thinking".
    "reasoning_effort": ("reasoning.effort", "does not support thinking"),
    "thinking": ("budget_tokens",),
    "output_config": ("output_config.effort", "effort"),
    "thinking_budget": ("thinking_config", "budget", "thinking mode", "thinking"),
    "thinking_level": ("thinking_config", "thinking level", "thinking"),
    "think": ("does not support thinking",),
    "chat_template_kwargs": ("enable_thinking",),
}

# Codes that say a call failed for a reason other than what it asked for.
_NOT_A_REFUSAL: frozenset[str] = frozenset({
    "rate_limit", "server_error", "network_error", "auth_error",
    "stream_timeout", "generation_timeout", "connect_timeout",
})

# Per adapter instance, the (model, settings) a provider refused at stream
# open where the call then worked without them: later calls skip the
# settings, so a refused setting costs one failed request per process, not
# one per call. Keyed weakly on the instance itself, never on its id(): an id
# is reused once its object is collected, and a new adapter (a provider edit
# builds one) must not inherit another's refusals.
_REFUSED: "weakref.WeakKeyDictionary[Any, set[tuple[str, str]]]" = weakref.WeakKeyDictionary()


def _refused_by(llm: Any) -> set[tuple[str, str]]:
    """What ``llm`` has refused so far (empty for an object that cannot be weakly referenced)."""
    try:
        return _REFUSED.get(llm) or set()
    except TypeError:
        return set()


def _remember_refusal(llm: Any, key: tuple[str, str]) -> bool:
    """Remember that ``llm`` refused the settings ``key`` names; True when this is the first time it is remembered."""
    try:
        refused = _REFUSED.setdefault(llm, set())
    except TypeError:  # not weakly referenceable: nothing is remembered
        return False
    if key in refused:
        return False
    refused.add(key)
    return True


def _warn_remembered(llm: Any, model: str, knobs: dict[str, Any]) -> None:
    """Say at WARNING that a model now runs without a profile's settings (audit G2-11c): which provider, which model, and the
    NAMES of the settings dropped, never their values. The one-time DEBUG record before the retry quotes the refusal itself."""
    provider_id = getattr(getattr(llm, "_provider", None), "id", None) or type(llm).__name__
    logger.warning(
        "LLM provider %s refused the profile's settings %s for model %s; the call was made without them, and this model is "
        "called without them until the provider's adapter is rebuilt (a restart, or an edit of the provider)",
        provider_id, ", ".join(sorted(map(str, knobs))), model,
    )


def _names_a_setting(message: str | None, knobs: dict[str, Any]) -> bool:
    """Whether a refusal names one of the settings this call sent: its key,
    its wire alias, or its own refusal wording, each as a whole word."""
    text = (message or "").lower()
    for key in knobs:
        for word in (str(key).lower(), *_SETTING_WORDS.get(str(key), ())):
            if re.search(rf"(?<![a-z0-9_]){re.escape(word)}(?![a-z0-9_])", text):
                return True
    return False


async def _aclose(agen: Any) -> None:
    aclose = getattr(agen, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:  # noqa: BLE001 -- best-effort cleanup of an abandoned stream
        pass


def profile_stream(llm: Any, knobs: dict[str, Any], **kwargs: Any) -> AsyncIterator[Any]:
    """``llm.stream(**kwargs)`` carrying a profile's translated ``knobs`` in ``extended``.

    A profile setting must never turn a call that works into one that fails.
    When the provider refuses the call at stream open (a ``BadRequestError``
    raised before the first event, or a fatal first event, which is how the
    lazily-opened Ollama and Gemini adapters report a 400) and its message
    names one of the settings this call sent (its key, its wire alias or its
    own refusal wording, :data:`_SETTING_WORDS`), the call is made once more
    exactly as it would be without the profile's settings, and the refusal is
    logged once at DEBUG.
    When that call works, the model is called without those settings for the
    rest of the process, and that is logged at WARNING with the provider, the
    model and the names of the settings (never their values). A failure after
    the first event is never retried: output has already reached the consumer.

    ``kwargs`` may carry the caller's own ``extended`` (an aggregated member's
    call does): it rides on top of the profile's settings and stays on the
    retry. No knobs: ``llm.stream(**kwargs)``, exactly as before.
    """
    passed = "extended" in kwargs
    caller = kwargs.pop("extended", None)
    plain = dict(kwargs)
    if passed:
        plain["extended"] = caller
    if not knobs:
        return llm.stream(**plain)
    key = (str(kwargs.get("model")), json.dumps(knobs, sort_keys=True, default=str))
    if key in _refused_by(llm):
        return llm.stream(**plain)
    first = {**kwargs, "extended": {**knobs, **(caller or {})}}
    return _stream_with_fallback(llm, knobs, key, first, plain)


async def _stream_with_fallback(
    llm: Any,
    knobs: dict[str, Any],
    key: tuple[str, str],
    first_kwargs: dict[str, Any],
    plain_kwargs: dict[str, Any],
) -> AsyncIterator[Any]:
    agen = llm.stream(**first_kwargs)
    refusal = ""
    try:
        try:
            first = await agen.__anext__()
        except StopAsyncIteration:
            return
        except BadRequestError as exc:
            refusal = getattr(exc, "message", None) or str(exc)
            if not _names_a_setting(refusal, knobs):
                raise
        else:
            if not (
                isinstance(first, ChatError)
                and first.fatal
                and first.code not in _NOT_A_REFUSAL
                and _names_a_setting(first.message, knobs)
            ):
                yield first
                async for event in agen:
                    yield event
                return
            refusal = first.message
    finally:
        await _aclose(agen)
    debug_once(
        ("profile-settings-refused", type(llm).__name__, key[0], key[1]),
        "%s refused a profile's model settings for model %s (%s); the call was "
        "made again without them: %s",
        type(llm).__name__, key[0], ", ".join(sorted(map(str, knobs))),
        refusal[:300],
    )
    retry = llm.stream(**plain_kwargs)
    try:
        worked = False
        async for event in retry:
            if not worked:
                worked = not (isinstance(event, ChatError) and event.fatal)
                if worked and _remember_refusal(llm, key):
                    _warn_remembered(llm, key[0], knobs)
            yield event
    finally:
        await _aclose(retry)


__all__ = [
    "ClaudeTraits",
    "anthropic_extended",
    "antigravity_extended",
    "claude_code_extended",
    "claude_traits",
    "codex_extended",
    "debug_once",
    "gemini_extended",
    "ollama_extended",
    "openai_family",
    "openai_has_none",
    "openai_reasons",
    "openchat_extended",
    "openresponses_extended",
    "openrouter_extended",
    "passthrough_extended",
    "profile_extended",
    "profile_stream",
]
