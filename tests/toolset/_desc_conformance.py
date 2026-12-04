"""Shared assertion: a Tool obeys the description anatomy and its examples
validate against its own args_schema, with the one reversed direction the
builders enforce in validated_examples: a validation-error example (returns
starting "error validation-error:") must fail the schema, since the
invalidity is the error it demonstrates. Used by per-toolset tests and the
global conformance test.
"""
from __future__ import annotations

from jsonschema import Draft202012Validator

from primer.model.chat import Tool


def assert_tool_conforms(tool: Tool) -> None:
    assert tool.description, f"{tool.id}: empty description"
    assert len(tool.description) > 30, f"{tool.id}: too-thin description"
    assert "Use when" in tool.description, f"{tool.id}: missing 'Use when' clause"
    assert "Example:" in tool.description, f"{tool.id}: missing 'Example:' line"
    assert tool.examples, f"{tool.id}: no structured examples"
    validator = Draft202012Validator(tool.args_schema)
    for i, ex in enumerate(tool.examples):
        if (ex.returns or "").startswith("error validation-error:"):
            # A validation-error example proves a real validation error, so
            # its args must fail the schema (the invalidity is the error);
            # schema-valid args could not trigger one.
            if not list(validator.iter_errors(ex.args)):
                raise AssertionError(
                    f"{tool.id}: example #{i} is a validation-error example but its args pass the schema"
                )
            continue
        try:
            validator.validate(ex.args)
        except Exception as exc:  # noqa: BLE001 - re-raise with tool context
            raise AssertionError(
                f"{tool.id}: example #{i} args do not validate: {exc}"
            ) from exc
