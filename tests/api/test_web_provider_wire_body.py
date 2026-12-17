"""The server accepts the console's web-provider wire body and refuses the old one (design 13.4).

The old form posted ``{id, provider: "tavily", config: {api_key}}``:
``provider`` is not a field on the model (the model names the kind
``provider_type``) and ``config`` carries no ``type`` discriminant, so
the create 422'd. The console names the body
``{id, provider_type, config: {type, ...}}``; the form that builds it
lives in ``web/`` and its own behavior is pinned by the web/ vitest
suite. What this file pins is the server end of the same round trip:
the named body creates, the old body is refused, and a served row put
back unchanged (its key masked) restores the stored secret.
"""

from __future__ import annotations

_WS_PATH = "/v1/web_search_providers"
_WF_PATH = "/v1/web_fetch_providers"


async def test_the_console_body_creates_a_web_search_provider(client) -> None:
    answer = await client.post(_WS_PATH, json={
        "id": "tav", "provider_type": "tavily",
        "config": {"type": "tavily", "api_key": "tvly-1"},
    })
    assert answer.status_code == 201, answer.text
    row = answer.json()
    assert row["provider_type"] == "tavily"
    assert row["config"]["type"] == "tavily"


async def test_the_console_body_creates_a_web_fetch_provider(client) -> None:
    """Jina is keyless on the server (rate-limited); the console body
    for it is exactly {id, provider_type, config: {type}}."""
    answer = await client.post(_WF_PATH, json={
        "id": "jf", "provider_type": "jina", "config": {"type": "jina"},
    })
    assert answer.status_code == 201, answer.text
    row = answer.json()
    assert row["provider_type"] == "jina"
    # The optional secret round-trips as an explicit null, not a missing
    # key: an unkeyed jina row reads back keyless.
    assert row["config"] == {"type": "jina", "api_key": None}


async def test_the_old_body_was_refused(client) -> None:
    """Design 13.4's bug, pinned at the server end: the old console body
    named the kind ``provider`` and carried no ``config.type``; the
    server was right to refuse it."""
    answer = await client.post(
        _WS_PATH,
        json={"id": "tav", "provider": "tavily", "config": {"api_key": "k"}},
    )
    assert answer.status_code == 422, answer.text


async def test_a_served_web_row_puts_back_unchanged(client, fake_storage_provider) -> None:
    """The edit path end to end (the #762 review): a served web search row
    (its key masked, ``provider_type`` and ``config.type`` set) goes back
    unchanged on a PUT: 200, the row as it was served, and the stored key
    is still the real one (the server restored the secret it served
    masked, rather than storing the mask)."""
    from primer.model.web_search import WebSearchProvider

    created = await client.post(_WS_PATH, json={
        "id": "tav", "provider_type": "tavily",
        "config": {"type": "tavily", "api_key": "tvly-real-1234"},
    })
    assert created.status_code == 201, created.text
    served = (await client.get(f"{_WS_PATH}/tav")).json()
    assert served["config"]["api_key"] != "tvly-real-1234", "the key is served masked"

    answer = await client.put(f"{_WS_PATH}/tav", json=served)
    assert answer.status_code == 200, answer.text
    row = answer.json()
    assert row["provider_type"] == "tavily"
    assert row["config"] == served["config"]
    stored = await fake_storage_provider.get_storage(WebSearchProvider).get("tav")
    assert stored.config.api_key.get_secret_value() == "tvly-real-1234"