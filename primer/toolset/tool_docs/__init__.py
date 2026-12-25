"""The one registry of tool docs.

Every agent-facing tool gets its description from here, not from the inline
text at its construction site: what the tool does, when to use it (with the
near miss and the tool to use instead when one exists), what it returns, the
errors that say more than ``primer.common.tool_errors``, and a worked example.
The builders (``make_tool``, the generated route-tool build,
the workspace descriptor, the MCP meta tools) look the doc up with
:func:`doc_for`; when one exists it wins, and the tool may carry no inline
text for the same fields.

One module per toolset (``tool_docs/<toolset_id>.py``, the canonical id, so
``_system`` and ``system`` share one module) exports
``DOCS: dict[str, ToolDoc]`` keyed by the bare tool id. The guard
(``tests/toolset/test_tool_docs.py``) keeps the registry and the live
catalogue in lockstep and renders every doc through :func:`render_doc`.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Sequence
from dataclasses import dataclass

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from primer.common.toolset_ids import canonical_toolset_id
from primer.model.chat import ToolExample


@dataclass(frozen=True)
class ToolErrorDoc:
    """One error the tool answers with: its type and what it means to the agent."""

    type: str
    meaning: str


@dataclass(frozen=True)
class ToolDoc:
    """The full doc for one tool, in the layout render_doc emits.

    ``when`` starts with ``Use when`` and carries the near miss (the tool to
    use instead when one exists). ``errors`` holds only what the general
    explanation (``primer.common.tool_errors``) does not already say. An error
    example is one whose ``returns`` starts with ``error <type>:``.
    """

    purpose: str
    when: str
    returns: str
    examples: tuple[ToolExample, ...]
    errors: tuple[ToolErrorDoc, ...] = ()


# toolset id -> imported module (or None when the module does not exist).
# Memoised so the 450+ make_tool calls at catalogue build each pay at most
# one import, and a missing module is probed once.
_loaded_modules: dict[str, type[None] | object] = {}


def doc_for(toolset_id: str, tool_id: str) -> ToolDoc | None:
    """The doc for one tool, or ``None`` when the module or the key is absent.

    ``toolset_id`` goes through ``canonical_toolset_id`` first, so a retired
    spelling (``_misc``) finds the same module as its current one (``misc``).
    The import is lazy: a toolset with no docs yet has no module, and
    ``doc_for`` must keep answering ``None`` for it without an import error.
    """
    tsid = canonical_toolset_id(toolset_id)
    if tsid not in _loaded_modules:
        try:
            _loaded_modules[tsid] = importlib.import_module(f"primer.toolset.tool_docs.{tsid}")
        except ModuleNotFoundError:
            _loaded_modules[tsid] = None
    module = _loaded_modules[tsid]
    if module is None:
        return None
    docs = getattr(module, "DOCS", None)
    return docs.get(tool_id) if docs else None


def inline_unless_documented(
    toolset_id: str,
    tool_id: str,
    *,
    purpose: str,
    when: str,
    examples: list[ToolExample],
) -> dict[str, object]:
    """The inline description kwargs for a factory-built tool, or none at all once a registry doc owns it.

    For factories that build many tools from one inline template
    (``_crud_tools_for`` and the like): when a doc exists it is the single
    source and the template must not be passed (``make_tool`` refuses two
    sources for one tool), so the helper yields ``{}``; otherwise the
    template kwargs pass through unchanged. A hand-written single tool must
    drop its inline text at its doc's landing instead of calling this.
    """
    if doc_for(toolset_id, tool_id) is not None:
        return {}
    return {"purpose": purpose, "when": when, "examples": examples}


def _errors_line(doc: ToolDoc) -> str:
    return "; ".join(f"{error.type} means {error.meaning}" for error in doc.errors)


def render_doc(doc: ToolDoc) -> str:
    """The doc in the fixed layout: purpose; Use when; Returns:; Errors: (when it has any); Example: lines.

    The examples go through the existing ``render_description`` line format
    (``primer/toolset/_describe.py``), so the LLM prompt, the conformance
    check and the generated wiki reference page all read one spelling. The
    import is function-scope on purpose: ``_describe`` imports this package
    at module scope, so a module-level import back would be a cycle.
    """
    from primer.toolset._describe import render_description

    body = f"{doc.purpose}\n\n{doc.when}\nReturns: {doc.returns}"
    if doc.errors:
        body += f"\nErrors: {_errors_line(doc)}"
    return render_description(body, list(doc.examples))


def _is_validation_error_example(example: ToolExample) -> bool:
    """True for the example that shows a failed validation (its ``returns`` starts with ``error validation-error:``)."""
    return (example.returns or "").startswith("error validation-error:")


def validated_examples(doc: ToolDoc, args_schema: dict, scoped_id: str) -> list[ToolExample]:
    """The doc's examples validated against the tool's live args_schema.

    A doc that survives a schema change without its examples updated is
    wrong in a way only the builder can catch: validation runs at catalogue
    build, so a broken example fails the build (an import-time
    ``ValueError``), not the agent's turn.

    Every example must pass the schema, in one reversed direction: an
    example whose ``returns`` starts with ``error validation-error:`` must
    fail the schema, because the invalidity is the error it demonstrates and
    schema-valid args could not trigger a validation error.
    """
    validator = Draft202012Validator(args_schema)
    for example in doc.examples:
        if _is_validation_error_example(example):
            if not list(validator.iter_errors(example.args)):
                raise ValueError(f"tool {scoped_id}: validation-error example args pass the schema")
            continue
        try:
            validator.validate(example.args)
        except ValidationError as exc:
            raise ValueError(
                f"tool {scoped_id}: doc example does not validate against the tool schema: {exc.message}"
            ) from exc
    return list(doc.examples)


def resolve_description(
    *,
    toolset_id: str,
    tool_id: str,
    fallback_description: str,
    fallback_examples: Sequence[ToolExample],
    args_schema: dict,
    scoped_id: str,
) -> tuple[str, list[ToolExample]]:
    """The description and examples one tool reads: the registry doc when it has one, else the inline text.

    The workspace builders (the tool-manager descriptor and the session
    catalogue) go through here, so one tool never reads two descriptions:
    when the registry doc exists it is the one source (rendered, its
    examples validated against the live ``args_schema``, above); otherwise
    the inline text renders exactly as before.
    """
    doc = doc_for(toolset_id, tool_id)
    if doc is not None:
        return render_doc(doc), validated_examples(doc, args_schema, scoped_id)
    from primer.toolset._describe import render_description

    return (
        render_description(fallback_description, list(fallback_examples)),
        list(fallback_examples),
    )


def all_docs() -> dict[tuple[str, str], ToolDoc]:
    """Every registry entry as ``(toolset_id, tool_id) -> ToolDoc``.

    The toolset id is the module name, which is the canonical id. Used by the
    stale-doc guard: a doc whose tool no longer exists in the live catalogue
    (renamed or removed by a later change) must fail the build until its doc
    moves or goes.
    """
    import primer.toolset.tool_docs as package

    out: dict[tuple[str, str], ToolDoc] = {}
    for info in pkgutil.iter_modules(package.__path__):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        docs = getattr(module, "DOCS", None)
        if not docs:
            continue
        for tool_id, doc in docs.items():
            out[(info.name, tool_id)] = doc
    return out


__all__ = [
    "ToolDoc",
    "ToolErrorDoc",
    "all_docs",
    "doc_for",
    "inline_unless_documented",
    "render_doc",
    "resolve_description",
    "validated_examples",
]
