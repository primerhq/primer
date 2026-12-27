"""Masking the password of a URL's userinfo, and restoring it.

A provider's Base URL may carry ``user:password@`` (an operator's reverse proxy): httpx sends it as Basic auth, pydantic accepts it, and the API served it back in clear next to a
masked ``api_key``. ``mask_userinfo`` is what every JSON-mode dump of such a URL writes; ``restore_userinfo`` is what a full-replace PUT of the served body uses to put the stored
credential back (the way ``preserve_masked_secrets`` does for a ``SecretStr``).

The rules, from the lead:

* the username stays visible ONLY when a password is present (it tells an operator which account is configured, and is not the secret);
* a lone userinfo (``https://TOKEN@host``: the classic personal-access-token-in-the-username shape) is masked whole;
* scheme, host, port, path, query and fragment are never touched, and an ``@`` after the authority is not userinfo.
"""

from __future__ import annotations

import pytest

from primer.common.url_userinfo import MASK, MaskCannotBeRestored, carries_mask, mask_userinfo, restore_userinfo
from primer.common.url_userinfo import strip_userinfo


@pytest.mark.parametrize(
    ("url", "masked"),
    [
        ("http://svc:s3cr3t@host/v1", f"http://svc:{MASK}@host/v1"),
        ("https://svc:s3cr3t@host.example:8443/a/b?x=1#frag", f"https://svc:{MASK}@host.example:8443/a/b?x=1#frag"),
        ("http://svc:p%40ss%2Fword@host/", f"http://svc:{MASK}@host/"),
        ("http://svc:a:b:c@host/", f"http://svc:{MASK}@host/"),
        ("http://svc:p@ss@host/", f"http://svc:{MASK}@host/"),                       # a raw @ in the password: userinfo runs to the LAST @ of the authority
        ("http://svc:pa'ss@host/", f"http://svc:{MASK}@host/"),
        ("http://u:p@[::1]:8080/v1", f"http://u:{MASK}@[::1]:8080/v1"),
        ("http://:onlypw@host/", f"http://:{MASK}@host/"),                          # an empty username with a password
        ("HTTPS://svc:pw@Host/", f"HTTPS://svc:{MASK}@Host/"),
        ("postgresql+asyncpg://svc:pw@db/x", f"postgresql+asyncpg://svc:{MASK}@db/x"),
    ],
)
def test_the_password_is_masked_and_the_username_stays(url: str, masked: str) -> None:
    assert mask_userinfo(url) == masked


@pytest.mark.parametrize(
    ("url", "masked"),
    [
        ("https://ghp_abcdefghij@github.com/org/repo.git", f"https://{MASK}@github.com/org/repo.git"),
        ("https://TOKEN@host/", f"https://{MASK}@host/"),
        ("https://user:@host/", f"https://{MASK}@host/"),                            # an empty password is no password: the username may be the secret
        ("https://user@example.com", f"https://{MASK}@example.com"),                 # looks like an account name: it may be a token, so it goes
    ],
)
def test_a_lone_userinfo_is_masked_whole(url: str, masked: str) -> None:
    assert mask_userinfo(url) == masked


@pytest.mark.parametrize(
    "url",
    [
        "http://host/v1",
        "http://host:8080/v1",
        "http://host/v1?mail=a@b.example",                                           # an @ in the query is not userinfo
        "http://host/a@b",                                                           # nor one in the path
        "http://host/#a@b",
        "not a url",
        "",
        "//u:p@host/",                                                               # no scheme: not a URL this helper reads
        "mailto:user@example.com",
    ],
)
def test_text_without_userinfo_is_left_alone(url: str) -> None:
    assert mask_userinfo(url) == url


def test_masking_twice_is_masking_once() -> None:
    for url in ("http://svc:s3cr3t@host/v1", "https://TOKEN@host/", "http://host/"):
        once = mask_userinfo(url)
        assert mask_userinfo(once) == once


@pytest.mark.parametrize(
    ("incoming", "stored", "restored"),
    [
        # the served body comes back unchanged
        (f"http://svc:{MASK}@host/v1", "http://svc:s3cr3t@host/v1", "http://svc:s3cr3t@host/v1"),
        # the path or query changed on the SAME origin and the password was left alone (the rest of the URL is the person's)
        (f"http://svc:{MASK}@host/v2?x=1", "http://svc:s3cr3t@host/v1", "http://svc:s3cr3t@host/v2?x=1"),
        # the same origin spelled with another case of the host
        (f"http://svc:{MASK}@HOST/v1", "http://svc:s3cr3t@host/v1", "http://svc:s3cr3t@HOST/v1"),
        # a percent-encoded password is restored as stored
        (f"http://svc:{MASK}@host/", "http://svc:p%40ss@host/", "http://svc:p%40ss@host/"),
        # a lone userinfo
        (f"https://{MASK}@github.com/org/repo.git", "https://ghp_abcdefghij@github.com/org/repo.git", "https://ghp_abcdefghij@github.com/org/repo.git"),
    ],
)
def test_a_served_mask_gets_the_stored_credential_back(incoming: str, stored: str, restored: str) -> None:
    assert restore_userinfo(incoming, stored) == restored


# A mask the served row could have sent is restored ONLY for the origin and the user it was served for. Anything else is REFUSED, never stored as the literal mask (which would become
# the password, served exactly like a real masked one) and never given to another host (an update that points the URL at a host the person controls would otherwise be sent the
# stored credential on the next probe or call).
@pytest.mark.parametrize(
    ("incoming", "stored"),
    [
        pytest.param(f"http://other:{MASK}@host/v1", "http://svc:s3cr3t@host/v1", id="another username"),
        pytest.param(f"http://svc:{MASK}@host/v1", "http://host/v1", id="the stored URL never held a credential"),
        pytest.param(f"http://svc:{MASK}@host/v1", "http://TOKEN@host/v1", id="the stored one was a lone userinfo"),
        pytest.param(f"https://{MASK}@host/", "https://svc:s3cr3t@host/", id="a lone mask for a stored user:password"),
        pytest.param(f"http://svc:{MASK}@other.example/v1", "http://svc:s3cr3t@host/v1", id="the host changed"),
        pytest.param(f"http://svc:{MASK}@host:9000/v1", "http://svc:s3cr3t@host/v1", id="the port changed"),
        pytest.param(f"https://svc:{MASK}@host/v1", "http://svc:s3cr3t@host/v1", id="the scheme changed"),
        pytest.param(f"https://{MASK}@evil.example/x.git", "https://ghp_abcdefghij@github.com/org/repo.git", id="a lone token pointed at another host"),
        pytest.param(f"http://svc:{MASK}@host/v1", "not a url", id="the stored value is not a URL"),
    ],
)
def test_a_mask_that_cannot_be_restored_is_refused(incoming: str, stored: str) -> None:
    with pytest.raises(MaskCannotBeRestored) as caught:
        restore_userinfo(incoming, stored)
    assert "s3cr3t" not in str(caught.value) and "ghp_abcdefghij" not in str(caught.value), "the refusal names no credential"


@pytest.mark.parametrize(
    ("incoming", "stored"),
    [
        ("http://svc:newpass@host/v1", "http://svc:s3cr3t@host/v1"),                 # a real new password is the person's change
        ("http://host/v1", "http://svc:s3cr3t@host/v1"),                             # the credential was removed on purpose
        ("https://newtoken@host/", "https://oldtoken@host/"),                        # a real new lone token
        ("not a url", "http://svc:s3cr3t@host/"),
        ("http://host/v1", "http://host/v1"),
    ],
)
def test_a_url_that_carries_no_mask_is_left_as_sent(incoming: str, stored: str) -> None:
    assert restore_userinfo(incoming, stored) is None


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"http://svc:{MASK}@host/v1", True),
        (f"https://{MASK}@host/", True),
        ("http://svc:[REDACTED]@host/v1", True),                                      # copied from an event or an error
        ("http://svc:%5BREDACTED%5D@host/v1", True),                                  # the same after a URL type parsed it
        ("https://%5BREDACTED%5D@host/", True),
        ("http://svc:s3cr3t@host/v1", False),
        ("https://TOKEN@host/", False),
        ("http://host/v1", False),
        ("not a url", False),
        (f"http://host/{MASK}@x", False),                                             # the mask in a path is not the mask of a userinfo
    ],
)
def test_carries_mask_says_whether_the_userinfo_is_the_served_mask(url: str, expected: bool) -> None:
    assert carries_mask(url) is expected


@pytest.mark.parametrize(("url", "served"), [
    ("http://svc:pw@host:8080/v1?q=1", "http://host:8080/v1?q=1"),
    ("https://TOKEN@host/", "https://host/"),
    ("http://svc:p@ss@host/", "http://host/"),
    ("http://host/a@b", "http://host/a@b"),  # an @ after the authority is not userinfo
    ("not a url", "not a url"),
])
def test_strip_userinfo_removes_the_whole_userinfo(url, served):
    """What a non-admin's read of a global setting serves."""
    assert strip_userinfo(url) == served
