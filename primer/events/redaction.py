"""Event-payload redaction: CRUD events carry the stored row with secrets unwrapped, so every event read passes through here.

An admin's read too. Over-inclusive on purpose: a field any ``primer.model`` class declares ``SecretStr``, and any key that looks
secret (key, token, secret, password, credential, dsn, authorization, cookie), is masked.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import re
import typing
from typing import Any

from pydantic import BaseModel, SecretStr

from primer.common.log import REDACTED as MASK
from primer.common.log import redact_url_secrets
from primer.common.url_userinfo import mask_userinfo

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])("
    r"key|keys|token|tokens|secret|secrets|password|passwd|"
    r"credential|credentials|dsn|authorization|cookie|cookies"
    r")$"
)

_secret_field_names: frozenset[str] | None = None


def _mentions_secretstr(annotation: Any) -> bool:
    """True when ``SecretStr`` appears anywhere in a type annotation."""
    if annotation is SecretStr:
        return True
    return any(
        _mentions_secretstr(arg) for arg in typing.get_args(annotation)
    )


def secret_field_names() -> frozenset[str]:
    """Field names declared with ``SecretStr`` anywhere in ``primer.model``.

    An import error in a model module propagates rather than shrinking the set.
    """
    global _secret_field_names
    if _secret_field_names is None:
        import primer.model as model_pkg

        names: set[str] = set()
        # walk_packages, not iter_modules: secret-bearing models live in subpackages too.
        for modinfo in pkgutil.walk_packages(
            model_pkg.__path__, prefix="primer.model.",
        ):
            mod = importlib.import_module(modinfo.name)
            for _, cls in inspect.getmembers(mod, inspect.isclass):
                if not (
                    issubclass(cls, BaseModel)
                    and cls.__module__ == mod.__name__
                ):
                    continue
                for fname, finfo in cls.model_fields.items():
                    # "value" is a generic payload key (canvas events, message bodies), not a secret marker; the in-flight registry
                    # masks real values.
                    if mod.__name__ == "primer.model.secret" and fname == "value":
                        continue
                    if _mentions_secretstr(finfo.annotation):
                        names.add(fname)
        _secret_field_names = frozenset(names)
    return _secret_field_names


def _is_sensitive_key(key: str) -> bool:
    return key in secret_field_names() or bool(_SENSITIVE_KEY_RE.search(key))


def _mask_value(value: Any) -> Any:
    """Mask a sensitive field's value keeping its shape: dict keys stay, list elements are masked each, ``None`` stays ``None``."""
    if value is None:
        return None
    if isinstance(value, dict):
        return {k: _mask_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_value(v) for v in value]
    return MASK


def _mask_inflight(text: str) -> str:
    """Mask in-flight secret values. Runs before the URL handling so no value inside a URL reaches the URL redactor in the clear."""
    from primer.secret.placeholders import mask_values

    return mask_values(text)


def redact_payload(payload: Any) -> Any:
    """Deep copy of ``payload`` with sensitive fields, URL credentials and in-flight secret values masked."""
    if isinstance(payload, dict):
        return {
            k: _mask_value(v) if _is_sensitive_key(str(k)) else redact_payload(v)
            for k, v in payload.items()
        }
    if isinstance(payload, list):
        return [redact_payload(v) for v in payload]
    if isinstance(payload, str):
        from primer.storage.sealing import is_sealed_text  # here: the storage backends import this module

        if is_sealed_text(payload):  # a sealed URL has no key name that marks it
            return MASK
        payload = _mask_inflight(payload)
        if "://" in payload and "@" in payload:
            return _redact_leaf(payload)
    return payload


# A leaf that BEGINS with a URL: the scheme and the authority, which holds no whitespace (an authority that does is free text that happens to start with "x://").
_LEADING_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^/?#\s]*")


def _redact_leaf(text: str) -> str:
    """Mask a leading URL's password as the served row does (the username stays when there is one); redact the rest as free text."""
    # The whitespace-aware reading goes FIRST: a password with a raw "@" before its whitespace would otherwise be masked
    # only up to the first space.
    spaced = _mask_spaced_userinfo(text)
    if spaced is not None:
        return spaced
    lead = _LEADING_URL.match(text)
    if lead is not None and "@" in lead.group(0):
        return mask_userinfo(lead.group(0), MASK) + redact_url_secrets(text[lead.end() :])
    return redact_url_secrets(text)          # a credentialed URL inside free text (an error text, a copied log line)


# The authority read the way ``mask_userinfo`` reads it: up to the first "/", "?" or "#", whitespace included.
_AUTHORITY = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://([^/?#]*)")


def _mask_spaced_userinfo(text: str) -> str | None:
    """Mask a leaf beginning with a URL whose PASSWORD holds whitespace, redacting what follows; ``None`` when it is not that.

    ``redact_url_secrets`` stops at whitespace, so it would leave such a password in the clear. The user is one token: a space
    before the first ``:`` means a sentence that begins with a scheme, which stays as it is.
    """
    whole = _AUTHORITY.match(text)
    if whole is None:
        return None
    userinfo, at, _ = whole.group(1).rpartition("@")
    user, colon, password = userinfo.partition(":")
    # An empty password ('https://user:@host') makes the username the only candidate secret: ``mask_userinfo`` masks it whole, which is the lead branch's job.
    if not at or not colon or not password or any(ch.isspace() for ch in user):
        return None
    start = whole.start(1)
    return f"{text[:start]}{user}:{MASK}@" + redact_url_secrets(text[start + len(userinfo) + 1 :])


def redact_event(event: Any) -> Any:
    """A copy of the :class:`~primer.model.event.Event` with its payload redacted."""
    return event.model_copy(update={"payload": redact_payload(event.payload)})


__all__ = [
    "MASK",
    "redact_event",
    "redact_payload",
    "secret_field_names",
]
