"""Concrete :class:`primer.int.CrossEncoder` adapters. The default is
:class:`HuggingFaceCrossEncoder` (local inference, requires the optional ``huggingface`` extra), imported lazily so
importing this package never pulls the heavy ML stack.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from primer.cross_encoder.huggingface import HuggingFaceCrossEncoder


__all__ = ["HuggingFaceCrossEncoder"]


def __getattr__(name: str):
    if name == "HuggingFaceCrossEncoder":
        try:
            from primer.cross_encoder.huggingface import HuggingFaceCrossEncoder
        except ModuleNotFoundError as exc:  # pragma: no cover - import guard
            from primer.common.optional import install_hint

            raise ModuleNotFoundError(
                "HuggingFaceCrossEncoder requires the optional 'huggingface' "
                f"extra; {install_hint('huggingface')}."
            ) from exc
        return HuggingFaceCrossEncoder
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
