"""Git source url and branch validation (fix round 4: argument injection).

The url and branch reach a git subprocess built as one argv list. A value in
option position (a leading ``-``, a ``<transport>::`` helper form) is
command injection on the server; a credential in an https url lands in the
row and in ``ps``. The model refuses the dangerous forms at create and
update, and accepts only remote forms - a local path or ``file://`` url is
accepted only under the operator flag ``PRIMER_GIT_ALLOW_LOCAL_URLS=1``.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from primer.model.collection import CollectionSource

ALLOW_LOCAL_ENV = "PRIMER_GIT_ALLOW_LOCAL_URLS"


def _url(v: str) -> CollectionSource:
    return CollectionSource(kind="git", url=v)


@pytest.mark.parametrize(
    "bad",
    [
        "-upload-pack=touch /tmp/x",  # option position: git would run it as a command
        "--help",
        "ext::sh",  # a remote-helper transport form
        "file::/tmp/x",
        "git::/tmp/x",
        "https://user:token@host/repo",  # a credential in the url
        "https://x-access-token:ghp_x@host/repo",  # the OAuth form: a token as the password
    ],
)
def test_an_injection_or_credential_url_is_refused(bad: str, monkeypatch):
    monkeypatch.delenv(ALLOW_LOCAL_ENV, raising=False)
    with pytest.raises(ValidationError, match="url"):
        _url(bad)


@pytest.mark.parametrize(
    "good",
    [
        "https://example.com/x.git",
        "https://user@host/repo",  # a bare user is not a credential
        "https://host:443/repo",  # a port is not a credential
        "ssh://git@host:22/org/repo.git",
        "git@github.com:org/repo.git",  # scp-like
        "host:/abs/repo.git",  # scp-like, absolute path
    ],
)
def test_a_remote_url_form_passes(good: str, monkeypatch):
    monkeypatch.delenv(ALLOW_LOCAL_ENV, raising=False)
    assert _url(good).url == good


@pytest.mark.parametrize("bad", ["http://host/x", "git://host/x", "svn+ssh://host/x"])
def test_an_unsupported_scheme_is_refused(bad: str, monkeypatch):
    monkeypatch.delenv(ALLOW_LOCAL_ENV, raising=False)
    with pytest.raises(ValidationError, match="url"):
        _url(bad)


@pytest.mark.parametrize(
    "bad",
    [
        "ssh://-oProxyCommand=x/a",  # the CVE-2017-1000117 host pattern
        "ssh://-x@host/a",  # a user in option position
        "ssh://host/-a",  # a path in option position
        "git@-oProxyCommand=x:a/b",  # the scp-like host pattern
        "git@host:-a",  # the scp-like path pattern
        "https://-host/x",  # symmetry
        "https://-user@host/x",  # symmetry
        "https://host/-x",  # symmetry
    ],
)
def test_a_dash_starting_url_component_is_refused(bad: str, monkeypatch):
    """A user, host or path beginning with a dash would reach ssh or git in option
    position; the validator must refuse it, not rely on the installed git doing so."""
    monkeypatch.delenv(ALLOW_LOCAL_ENV, raising=False)
    with pytest.raises(ValidationError, match="url"):
        _url(bad)


def test_local_forms_need_the_flag(monkeypatch):
    for local in ("/tmp/repo", "relative/repo", "../repo", "file:///tmp/repo"):
        monkeypatch.delenv(ALLOW_LOCAL_ENV, raising=False)
        with pytest.raises(ValidationError, match="PRIMER_GIT_ALLOW_LOCAL_URLS"):
            _url(local)
        monkeypatch.setenv(ALLOW_LOCAL_ENV, "1")
        assert _url(local).url == local
    monkeypatch.setenv(ALLOW_LOCAL_ENV, "0")
    with pytest.raises(ValidationError):
        _url("/tmp/repo")


@pytest.mark.parametrize(
    "bad",
    [
        "-x",  # option position in --branch / fetch
        "",
        "a" * 256,
        "..",
        "a..b",
        "a b",
        "a\tb",
        "a\nb",
        "a\x00b",
        "a:b",
        "a~b",
        "a^b",
        "a?b",
        "a*b",
        "a[b",
        "a`b",
        "a/",
        "a.lock",
        "a@{b",
    ],
)
def test_a_dangerous_branch_is_refused(bad: str):
    with pytest.raises(ValidationError, match="branch"):
        CollectionSource(kind="git", url="https://example.com/x.git", branch=bad)


@pytest.mark.parametrize("good", ["main", "feature/x-y", "release/1.0", "1", "a" * 255])
def test_a_plain_branch_passes(good: str):
    assert CollectionSource(kind="git", url="https://example.com/x.git", branch=good).branch == good
    assert CollectionSource(kind="git", url="https://example.com/x.git").branch is None
