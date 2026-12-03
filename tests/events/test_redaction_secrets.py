"""redact_payload also masks the values a secret resolution put in flight (spec 2.2: the existing payload redaction masks resolved values)."""

import pytest

from primer.events.redaction import redact_payload
from primer.secret.placeholders import secret_redaction

VALUE = "s3cr3t-value-42"


def test_a_resolved_value_is_masked_in_any_string_leaf() -> None:
    payload = {"command": f"echo {VALUE}", "list": [f"{VALUE}x", "plain"], "n": 3}
    with secret_redaction([VALUE]):
        masked = redact_payload(payload)
    assert VALUE not in str(masked)
    assert masked["n"] == 3
    assert "plain" in str(masked)


def test_outside_the_context_the_payload_is_untouched() -> None:
    payload = {"command": f"echo {VALUE}"}
    assert redact_payload(payload) == payload


def test_the_value_mask_is_the_event_mask() -> None:
    # The console shows one redaction shape: the events module's MASK.
    from primer.events.redaction import MASK

    with secret_redaction([VALUE]):
        masked = redact_payload({"body": f"a{VALUE}b"})
    assert masked["body"] == f"a{MASK}b"


def test_masking_runs_before_the_url_leaf_handling() -> None:
    # A leaf that both holds a resolved value and looks like a URL must not
    # hand the value to the URL redactor first.
    payload = {"url": f"https://h/?k={VALUE}"}
    with secret_redaction([VALUE]):
        masked = redact_payload(payload)
    assert VALUE not in str(masked)
