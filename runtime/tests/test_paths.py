"""The wire form of a path (``/c/Users/...``) and the names Windows treats in its own way.

The rules are pure, so they are tested on every system by passing ``windows=``.
"""

from __future__ import annotations

import pathlib

import pytest

from primer_runtime import paths
from primer_runtime.ops import OpError
from primer_runtime.protocol import ErrorCode


@pytest.mark.parametrize(
    ("wire", "native"),
    [
        ("/c/Users/x", "C:\\Users\\x"),
        ("/C/x", "C:\\x"),
        ("/c", "C:\\"),
        ("/c/", "C:\\"),
        ("/d/a b/Jane Do\u00e9", "D:\\a b\\Jane Do\u00e9"),
        ("a/b", "a\\b"),
        ("../x", "..\\x"),
        (".", "."),
        ("", ""),
    ],
)
def test_to_native(wire: str, native: str) -> None:
    assert paths.to_native(wire, windows=True) == native


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/tmp/x",
        "/cc/x",
        "/\u00e9/x",
        "C:\\x",
        "C:/x",
        "c:x",
        "\\x",
        "\\\\server\\share",
        "//server/share",
    ],
)
def test_to_native_refuses_what_is_not_a_wire_path(path: str) -> None:
    with pytest.raises(OpError) as refused:
        paths.to_native(path, windows=True)
    assert refused.value.code == ErrorCode.EACCES
    assert "escapes workspace root" in refused.value.message


@pytest.mark.parametrize(
    ("native", "wire"),
    [
        ("C:\\Users\\x", "/c/Users/x"),
        ("D:\\a b\\c", "/d/a b/c"),
        ("C:\\", "/c"),
        ("c:/Users/x", "/c/Users/x"),
        ("a\\b", "a/b"),
        (pathlib.PureWindowsPath("C:\\x\\y"), "/c/x/y"),
    ],
)
def test_to_wire(native: str | pathlib.PureWindowsPath, wire: str) -> None:
    assert paths.to_wire(native, windows=True) == wire


@pytest.mark.parametrize("path", ["/c/x", "C:\\x", "a\\b", "/tmp/x", "a.txt:x", "nul", ""])
def test_without_windows_every_path_is_left_as_it_is(path: str) -> None:
    assert paths.to_native(path, windows=False) == path
    assert paths.to_wire(path, windows=False) == path
    paths.check_name(path, windows=False)


@pytest.mark.parametrize(
    "path",
    [
        "a<b",
        "a>b",
        'a"b',
        "a|b",
        "a?b",
        "a*b",
        "x/a.txt:x",
        "a.txt.",
        "a.txt ",
        "dir./x",
        "dir /x",
        "...",
        "a\x01b",
        "a\tb",
        "nul",
        "aux.txt",
        "x/CON/y",
        "COM1",
        "lpt9.log",
        "a\\nul",
    ],
)
def test_check_name_refuses_what_windows_cannot_store(path: str) -> None:
    with pytest.raises(OpError) as refused:
        paths.check_name(path, windows=True)
    assert refused.value.code == ErrorCode.EACCES
    assert "Windows cannot" in refused.value.message


@pytest.mark.parametrize(
    "path",
    ["a.txt", ".gitignore", ".", "..", "./a", "../a", "/c/Users/x/a.txt", "con1.txt", "nullable.py", ".nul", ""],
)
def test_check_name_allows_ordinary_names(path: str) -> None:
    paths.check_name(path, windows=True)
