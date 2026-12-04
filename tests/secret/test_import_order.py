"""Each module that reads the placeholder grammar imports cleanly when it is the first primer import.

``primer.model.workspace`` imports ``primer.secret.placeholders``; if importing that also runs heavy package code that
reaches back into ``primer.model.workspace``, a process whose first import is ``primer.workspace`` dies with a circular
ImportError (the user-regex isolation test caught it on CI).
"""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module",
    ["primer.workspace", "primer.model.workspace", "primer.model.channel", "primer.secret.placeholders"],
)
def test_the_module_imports_first_in_a_fresh_interpreter(module: str) -> None:
    done = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
