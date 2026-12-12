"""Workspaces-as-pets design, section 3.1: ``Workspace`` gains ``purpose``, ``retention`` and ``last_used_at``.

Each is optional (or defaulted), so a stored row written before this change loads unchanged.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from primer.model.workspace import Workspace


def _row(**overrides) -> Workspace:
    base = dict(
        id="ws-1",
        template_id="tpl-1",
        provider_id="prov-1",
        created_at=datetime.now(timezone.utc),
        runtime_meta={"url": "ws://x", "token": "t"},
    )
    base.update(overrides)
    return Workspace.model_validate(base)


def test_defaults_are_unset_purpose_throwaway_retention_and_no_last_use():
    row = _row()
    assert row.purpose is None
    assert row.retention == "throwaway"
    assert row.last_used_at is None


def test_a_stored_row_without_the_new_fields_loads_unchanged():
    """A row dict written before this change (no purpose/retention/last_used_at key at all) still loads."""
    row = Workspace.model_validate({
        "id": "ws-legacy", "template_id": "tpl-1", "provider_id": "prov-1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "runtime_meta": {"url": "ws://x", "token": "t"},
    })
    assert (row.purpose, row.retention, row.last_used_at) == (None, "throwaway", None)


def test_purpose_accepts_up_to_500_characters():
    row = _row(purpose="x" * 500)
    assert len(row.purpose) == 500


def test_purpose_over_500_characters_is_refused():
    with pytest.raises(ValidationError):
        _row(purpose="x" * 501)


def test_retention_accepts_only_kept_or_throwaway():
    assert _row(retention="kept").retention == "kept"
    with pytest.raises(ValidationError):
        _row(retention="archived")


def test_last_used_at_round_trips():
    stamp = datetime.now(timezone.utc)
    row = _row(last_used_at=stamp)
    again = Workspace.model_validate(row.model_dump(mode="json"))
    assert again.last_used_at == stamp
