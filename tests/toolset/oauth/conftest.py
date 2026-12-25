"""Fixtures shared by the OAuth tests."""

from __future__ import annotations

import pytest

from tests.toolset.oauth._service_helpers import Clock


@pytest.fixture
def clock() -> Clock:
    return Clock()
