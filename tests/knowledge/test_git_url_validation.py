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


@pytest.mark.parametrize(
    "bad",
    [
        "https://host/x\x00",  # a NUL: it would die in create_subprocess_exec, not the validator
        "https://host/x\x1b[31m",  # an escape control character
        "ssh://host\x7f/x",  # DEL
        "git@host:repo\x00",  # the scp-like form
    ],
)
def test_a_url_with_a_control_character_is_refused(bad: str, monkeypatch):
    """A control character (NUL and kin) can neither be stored usefully nor reach git,
    so the validator refuses it like the branch validator does (M-1)."""
    monkeypatch.delenv(ALLOW_LOCAL_ENV, raising=False)
    with pytest.raises(ValidationError, match="control"):
        _url(bad)


@pytest.mark.parametrize(
    "bad",
    [
        "EXT::sh",  # the remote-helper form, upper-case
        "Ext::sh",
        "FILE://tmp/x",  # the file scheme, upper-case: local, not an scp-like remote
    ],
)
def test_an_any_case_helper_or_file_form_is_refused(bad: str, monkeypatch):
    """The transport-helper and scheme matching is case-insensitive, like git's own
    lookup: the validator refuses the dangerous form in any case (M-2)."""
    monkeypatch.delenv(ALLOW_LOCAL_ENV, raising=False)
    with pytest.raises(ValidationError, match="url"):
        _url(bad)


@pytest.mark.parametrize(
    "good",
    [
        "HTTPS://example.com/x.git",  # the scheme is case-insensitive, like in git
        "SSH://git@host:22/org/repo.git",
        "hTtPs://host/repo",
    ],
)
def test_an_upper_case_scheme_is_accepted(good: str, monkeypatch):
    """git reads the scheme case-insensitively, so the validator normalises it
    instead of refusing it (M-2); the stored url keeps the value as given."""
    monkeypatch.delenv(ALLOW_LOCAL_ENV, raising=False)
    assert _url(good).url == good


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


@pytest.mark.parametrize("bad", ["--upload-pack=x", "ext::sh", "file:///tmp/x"])
def test_a_stored_row_with_a_now_refused_url_decodes_leniently(bad: str, monkeypatch):
    """A row written before the validator tightened keeps its value on decode (fix round 5):
    the refusal lives on the write path and right before the git call, not at read-back -
    a tightened validator must never make a stored row unreadable."""
    from primer.model.common import stored_row_context

    monkeypatch.delenv(ALLOW_LOCAL_ENV, raising=False)
    with pytest.raises(ValidationError):
        _url(bad)  # the write path still refuses
    src = CollectionSource.model_validate({"kind": "git", "url": bad},
                                          context=stored_row_context())
    assert src.url == bad


@pytest.mark.parametrize("bad", ["-oProxyCommand=x", "..", "main@{1"])
def test_a_stored_row_with_a_now_refused_branch_decodes_leniently(bad: str):
    from primer.model.common import stored_row_context

    with pytest.raises(ValidationError):
        CollectionSource(kind="git", url="https://example.com/x.git", branch=bad)
    src = CollectionSource.model_validate(
        {"kind": "git", "url": "https://example.com/x.git", "branch": bad},
        context=stored_row_context(),
    )
    assert src.branch == bad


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
