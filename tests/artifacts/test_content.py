"""What a page's files answer: the token that opens them, their addresses, and the policy of the frame that holds them."""

from __future__ import annotations

import pytest
from itsdangerous import URLSafeTimedSerializer
from pydantic import ValidationError

from primer.artifacts import content
from primer.canvas.html_check import SCRIPT_HOSTS
from primer.int.storage_provider import StorageProvider
from primer.model.page_artifact import ARTIFACT_SITES_ID, ArtifactSites

SECRET = "test secret"
TOKEN = "t"


@pytest.mark.parametrize(("version", "viewer"), [(3, "ann"), (None, "ann"), (3, None)])
def test_a_token_names_the_page_the_version_and_the_viewer(version: int | None, viewer: str | None) -> None:
    token = content.mint_content_token(SECRET, page_id="page-1", version=version, viewer=viewer, epoch=2)
    assert content.read_content_token(SECRET, token) == content.ContentToken("page-1", version, viewer, 2)


@pytest.mark.parametrize("which", ["empty", "changed", "another secret", "another salt", "too long"])
def test_a_token_that_is_not_ours_opens_nothing(which: str) -> None:
    token = content.mint_content_token(SECRET, page_id="page-1", version=3, viewer="ann")
    others = {
        "empty": "",
        "changed": f"x{token}",
        "another secret": content.mint_content_token("another secret", page_id="page-1", version=3, viewer="ann"),
        "another salt": URLSafeTimedSerializer(SECRET, salt="primer.canvas.file.v1").dumps({"p": "page-1", "n": 3, "u": None, "e": 0}),
        "too long": "x" * 5000,
    }
    assert content.read_content_token(SECRET, others[which]) is None


@pytest.mark.parametrize("payload", [[1], {}, {"p": "page-1", "n": 1, "u": None}, {"p": "page-1", "n": 1, "u": None, "e": 0, "x": 1}])
def test_a_token_of_another_release_opens_nothing(payload: object) -> None:
    token = URLSafeTimedSerializer(SECRET, salt=content._SALT).dumps(payload)
    assert content.read_content_token(SECRET, token) is None


def test_a_token_ends_after_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(content, "CONTENT_TOKEN_TTL_S", -1)
    token = content.mint_content_token(SECRET, page_id="page-1", version=3, viewer=None)
    assert content.read_content_token(SECRET, token) is None


def test_an_address_keeps_the_names_of_files() -> None:
    assert content.content_url(TOKEN, "a b/ü #1%.json") == "/a/_content/t/a%20b/%C3%BC%20%231%25.json"


@pytest.mark.parametrize(("host", "public_url", "expected"), [
    ("primer.test:8000", None, ["primer.test:8000"]),
    ("inside:8000", "https://primer.example.com", ["inside:8000", "primer.example.com"]),
    ("primer.example.com", "https://primer.example.com/", ["primer.example.com"]),
    ("a.test; script-src *", None, []),
    (None, None, []),
])
def test_the_names_of_this_server(host: str | None, public_url: str | None, expected: list[str]) -> None:
    assert content.own_hosts(host, public_url) == expected


def _policy(sites: ArtifactSites | None = None, hosts: tuple[str, ...] = ("primer.test",)) -> dict[str, list[str]]:
    """The policy of one page, by directive."""
    policy = content.content_policy(hosts, TOKEN, sites or ArtifactSites(id=ARTIFACT_SITES_ID))
    return {name: sources.split() for name, _, sources in (part.partition(" ") for part in policy.split("; "))}


def test_a_page_reaches_only_its_own_files() -> None:
    policy = _policy()
    assert policy["connect-src"] == ["primer.test/a/_content/t/"]
    for name in ("script-src", "style-src", "img-src", "media-src", "font-src"):
        assert "primer.test/a/_content/t/" in policy[name]
    for name in ("form-action", "base-uri", "object-src", "frame-src", "default-src"):
        assert policy[name] == ["'none'"]
    assert policy["frame-ancestors"] == ["'self'"]
    assert not {"allow-same-origin", "allow-popups", "allow-top-navigation"} & set(policy["sandbox"])
    assert not {"https:", "*"} & {source for sources in policy.values() for source in sources}
    assert {f"https://{host}" for host in SCRIPT_HOSTS} <= set(policy["script-src"])


@pytest.mark.parametrize(("field", "directives"), [
    ("scripts", {"script-src"}),
    ("styles", {"style-src"}),
    ("images", {"img-src", "media-src"}),
    ("fonts", {"font-src"}),
    ("data", {"connect-src"}),
])
def test_a_site_an_admin_added_opens_only_what_it_was_added_for(field: str, directives: set[str]) -> None:
    policy = _policy(ArtifactSites(id=ARTIFACT_SITES_ID, **{field: ["https://data.example.com"]}))
    named = {name for name, sources in policy.items() if "https://data.example.com" in sources}
    assert named == directives


def test_the_second_list_holds_what_the_policy_lets_through_and_keeps_webrtc_off() -> None:
    sites = ArtifactSites(id=ARTIFACT_SITES_ID, data=["https://data.example.com"], images=["https://data.example.com"])
    listed, _, more = content.connection_allowlist(("primer.test:8800",), TOKEN, sites).partition("); ")
    addresses = listed.removeprefix("(").split()
    assert addresses == [
        '"https://primer.test:8800/a/_content/t/*"', '"https://primer.test:8800/a/_client/primer.js"',
        '"http://primer.test:8800/a/_content/t/*"', '"http://primer.test:8800/a/_client/primer.js"',
        *(f'"https://{host}/*"' for host in SCRIPT_HOSTS), '"https://data.example.com/*"',
    ]
    assert more == "redirects=allow"


def test_without_a_name_of_its_own_a_page_connects_nowhere() -> None:
    assert _policy(hosts=())["connect-src"] == ["'none'"]


@pytest.mark.parametrize("site", [
    "*",
    "https://*.example.com",
    "http://example.com",
    "https://example.com/x",
    "https://example.com;",
    "https://example.com\n",
    "example.com",
    "https://",
])
def test_what_is_no_whole_host_is_no_site(site: str) -> None:
    with pytest.raises(ValidationError):
        ArtifactSites(id="x", data=[site])


@pytest.mark.parametrize("site", ["https://data.example.com", "https://example.com:8443"])
def test_a_whole_host_is_a_site(site: str) -> None:
    assert ArtifactSites(id="x", data=[site]).data == [site]


async def test_no_site_is_allowed_until_an_admin_adds_one(sp: StorageProvider) -> None:
    none = await content.read_artifact_sites(sp)
    assert (none.scripts, none.styles, none.images, none.fonts, none.data) == ([], [], [], [], [])

    added = ArtifactSites(id=ARTIFACT_SITES_ID, data=["https://data.example.com"])
    await sp.get_storage(ArtifactSites).create(added)
    assert (await content.read_artifact_sites(sp)).data == added.data


@pytest.mark.parametrize(("mime_type", "expected"), [
    ("text/html", "text/html; charset=utf-8"),
    ("text/plain; charset=latin-1", "text/plain; charset=latin-1"),
    ("image/png", "image/png"),
])
def test_text_says_how_it_is_written(mime_type: str, expected: str) -> None:
    assert content.content_type(mime_type) == expected
