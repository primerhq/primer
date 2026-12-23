"""No test contacts a cluster through the machine's default Kubernetes settings.

A test that falls back to them reaches whatever cluster they name, with the login of whoever runs the tests. Tests that need
a cluster take its kubeconfig path from ``PRIMER_TEST_K8S_KUBECONFIG`` only, and skip without it.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parents[1]

#: Files that name the default path as data and never connect: a config row, and this file.
_ALLOWED = {"test_workspace_models.py", "tooling/test_no_default_kubeconfig.py"}


def _default_settings(source: str) -> list[int]:
    """The lines whose code names the default kubeconfig, or loads one without saying which."""
    if ".kube" not in source and "load_kube_config" not in source:
        return []  # parsing every test file takes many seconds
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            # A sentence (it has a space) may name the path; code that builds the path has it alone or in parts.
            if " " not in node.value and (node.value == ".kube" or node.value.endswith(".kube/config")):
                lines.append(node.lineno)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            if name == "load_kube_config" and not any(k.arg == "config_file" for k in node.keywords):
                lines.append(node.lineno)
    return lines


def test_no_test_falls_back_to_the_default_cluster() -> None:
    files = {path.relative_to(TESTS).as_posix(): path for path in TESTS.rglob("*.py")}
    assert files.keys() >= _ALLOWED

    found = [
        f"tests/{rel}:{line}"
        for rel, path in sorted(files.items()) if rel not in _ALLOWED
        for line in _default_settings(path.read_text(encoding="utf-8"))
    ]

    assert not found, f"take the kubeconfig path from PRIMER_TEST_K8S_KUBECONFIG and skip without it: {found}"


@pytest.mark.parametrize(("source", "caught"), [
    ('os.path.expanduser("~/.kube/config")', True),
    ('Path.home() / ".kube" / "config"', True),
    ('f"{home}/.kube/config"', True),
    ("await kconfig.load_kube_config()", True),
    ('load_kube_config(context="x")', True),
    ("load_kube_config(config_file=path)", False),
    ('pytest.skip("no fallback to ~/.kube/config")', False),
])
def test_the_check_knows_each_way_to_the_default(source: str, caught: bool) -> None:
    assert bool(_default_settings(source)) is caught
