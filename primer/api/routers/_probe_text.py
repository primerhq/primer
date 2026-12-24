"""The failure text a draft-probe route returns, with URL credentials masked.

Libraries print request URLs and invalid input, and the text goes into a response (and onto a saved row), so it is
cleaned where it is made.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from pydantic import ValidationError

from primer.common.log import redact_url_secrets
from primer.llm._failure import scrub


def validation_detail(exc: ValidationError) -> str:
    """pydantic's validation-error layout WITHOUT the input, which its ``str()`` prints cut short.

    The cut removes the "@" and can leave a slice of a Base URL's password readable past any URL mask. The setup wizard
    parses the field and reason lines.
    """
    errors = exc.errors(include_url=False, include_context=False)
    lines = [f"{len(errors)} validation error{'' if len(errors) == 1 else 's'} for {exc.title}"]
    for err in errors:
        lines.append(".".join(str(part) for part in err["loc"]))
        lines.append(f"  {err['msg']} [type={err['type']}, input_type={type(err.get('input')).__name__}]")
    return "\n".join(lines)


def draft_error(exc: BaseException) -> str:
    """Why a draft did not validate: the layout of a pydantic error without its input, else the exception's text, either way with URL credentials masked."""
    return redact_url_secrets(validation_detail(exc) if isinstance(exc, ValidationError) else str(exc))


#: The fields of a provider config that hold a secret; ``probe_error`` masks the value of each one the probe's config has, wherever the text prints it.
_SECRET_FIELDS = ("api_key", "password")


def probe_error(exc: BaseException, config: Any = None) -> str:
    """``TypeName: text`` of a failed probe, with URL credentials masked.

    With ``config``, its ``api_key`` and ``password`` are masked wherever printed, by ``primer.llm._failure.scrub``'s
    rule (secrets under 4 characters and keyless placeholders such as ``none`` are left).
    """
    text = f"{type(exc).__name__}: {exc}"
    for name in _SECRET_FIELDS:
        secret = getattr(config, name, None)
        if secret is not None:
            text = scrub(text, SimpleNamespace(config=SimpleNamespace(api_key=secret)))
    return redact_url_secrets(text)


__all__ = ["draft_error", "probe_error", "validation_detail"]
