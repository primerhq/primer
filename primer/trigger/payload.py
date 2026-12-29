"""Sandboxed Jinja2 renderer for subscription payload templates, bounded (primer/common/bounded_template.py)."""

from __future__ import annotations
import json
from typing import Any

from jinja2 import StrictUndefined
from jinja2.exceptions import TemplateError as JinjaTemplateError, UndefinedError

from primer.common.bounded_template import BoundedSandboxedEnvironment, render_bounded
from primer.model.except_ import ValidationError


class PayloadTemplateError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _env() -> BoundedSandboxedEnvironment:
    env = BoundedSandboxedEnvironment(undefined=StrictUndefined, autoescape=False)
    env.filters["tojson"] = lambda obj: json.dumps(obj)
    return env


def render_payload(
    template: str | None,
    fire_context: dict[str, Any],
) -> str:
    """Render the template against ``fire_context``; no template means the context as sorted JSON."""
    if template is None:
        return json.dumps(fire_context, default=str, sort_keys=True)
    env = _env()
    try:
        tmpl = env.from_string(template)
        return render_bounded(tmpl, fire_context)
    except UndefinedError as exc:
        raise PayloadTemplateError(str(exc)) from exc
    except JinjaTemplateError as exc:
        raise PayloadTemplateError(str(exc)) from exc
    except Exception as exc:
        raise PayloadTemplateError(str(exc)) from exc


def refuse_unused_template(kind: str, template: Any) -> None:
    """Refuse a payload template on the one kind that sends no text, where it would do nothing."""
    if kind == "resume_failed" and isinstance(template, str):
        raise ValidationError("resume_failed sends no text, so it takes no payload_template")


__all__ = ["PayloadTemplateError", "refuse_unused_template", "render_payload"]
