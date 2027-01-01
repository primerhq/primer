"""Both backends seal the secrets of a row on every write and open them on every read."""

from __future__ import annotations

import importlib
import json
import pkgutil
import uuid
from collections.abc import AsyncIterator, Iterator
from urllib.parse import urlparse

import aiosqlite
import pytest
import pytest_asyncio

import primer.model
from primer.events import registry
from primer.model.channel import ChannelProvider
from primer.model.common import Identifiable, StoredSecret, dump_for_storage
from primer.model.except_ import ProviderError, RowDecodeError, ValidationError
from primer.model.mcp_oauth import McpOAuthClient, McpOAuthPendingSignIn, McpOAuthTokenSet
from primer.model.oidc import OidcProvider
from primer.model.provider import PoolConfig, PostgresConfig, SqliteConfig
from primer.model.providers.cross_encoder import CrossEncoderProvider
from primer.model.providers.embedding import EmbeddingProvider
from primer.model.providers.llm import LLMProvider
from primer.model.providers.object_store import ObjectStoreProvider
from primer.model.providers.speech import SpeechToTextProvider, TextToSpeechProvider
from primer.model.providers.toolset import Toolset
from primer.model.providers.vector import SemanticSearchProvider
from primer.model.secret import Secret
from primer.model.storage import OffsetPage
from primer.model.trigger import Trigger
from primer.model.web_fetch import WebFetchProvider
from primer.model.web_search import WebSearchProvider
from primer.model.workspace import Workspace, WorkspaceProvider, WorkspaceTemplate
from primer.storage._patch import PatchSpecError
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sealing import KeyState, SecretKey, Sealer, key_ids_in
from primer.storage.secret_fields import secret_fields_of
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

_WHAT = "the sealed row tests"
KEY = SecretKey.from_text("k" * 40)
OTHER = SecretKey.from_text("o" * 40)

#: Every secret of every sample holds this, so one search finds any of them.
SECRET = "XSECRETX"
_URL = f"https://bob:{SECRET}url@h.example/v1"
_NOW = "2027-01-01T00:00:00Z"
_LIMITS = {"max_concurrency": 1}
_ANY = {"absent": [None]}  # a guard that every row passes
_LOOKALIKE = "v2.deadbeef." + "A" * 40
_TEMPLATE = {
    "description": "d", "provider_id": "wp1", "env": {"TOKEN": SECRET + "env"},
    "files": [{"path": "a.txt", "source": {"kind": "url", "url": _URL}}],
}
_OAUTH = {
    "token_endpoint": "https://i.example/token", "client_id": "c", "client_source": "static", "config_fingerprint": "f",
}

SAMPLES: dict[type[Identifiable], dict] = {
    ChannelProvider: {
        "provider": "slack",
        "config": {"bot_token": "xoxb-" + SECRET, "signing_secret": SECRET + "sign", "app_token": "xapp-" + SECRET},
    },
    CrossEncoderProvider: {
        "provider": "huggingface", "models": [{"name": "m"}], "config": {"token": SECRET}, "limits": _LIMITS,
    },
    EmbeddingProvider: {
        "provider": "openai", "models": [{"name": "m"}], "config": {"url": _URL, "api_key": SECRET}, "limits": _LIMITS,
    },
    LLMProvider: {"provider": "openchat", "config": {"url": _URL, "api_key": SECRET}, "limits": _LIMITS},
    McpOAuthClient: {
        "issuer": "https://i.example", "redirect_uri": "https://r.example/cb", "client_id": "c", "registered_at": _NOW,
        "client_secret_enc": SECRET,
    },
    McpOAuthPendingSignIn: {
        **_OAUTH, "toolset_id": "t", "code_verifier_enc": SECRET, "redirect_uri": "https://r.example/cb",
        "issuer": "https://i.example", "created_at": _NOW, "expires_at": _NOW,
    },
    McpOAuthTokenSet: {
        **_OAUTH, "grant": "authorization_code", "access_token_enc": SECRET + "a",
        "refresh_token_enc": SECRET + "r", "connected_at": _NOW,
    },
    ObjectStoreProvider: {
        "provider": "s3",
        "config": {"bucket": "b", "access_key": SECRET + "ak", "secret_key": SECRET + "sk", "endpoint_url": _URL},
    },
    OidcProvider: {"name": "n", "discovery_url": _URL, "client_id": "c", "client_secret": SECRET},
    Secret: {"name": "n", "description": "d", "value": SECRET},
    SemanticSearchProvider: {
        "provider": "pgvector", "config": {"hostname": "h", "database": "d", "username": "u", "password": SECRET},
    },
    SpeechToTextProvider: {
        "provider": "openai", "default_model": "m", "config": {"url": _URL, "api_key": SECRET}, "limits": _LIMITS,
    },
    TextToSpeechProvider: {
        "provider": "openai", "default_model": "m", "default_voice": "v", "config": {"url": _URL, "api_key": SECRET},
        "limits": _LIMITS,
    },
    Toolset: {
        "provider": "mcp",
        "config": {"transport": "http", "config": {"url": _URL, "headers": {"Authorization": SECRET}}},
    },
    Trigger: {"slug": "hook", "name": "n", "config": {"kind": "webhook", "hmac_secret": SECRET}, "created_at": _NOW},
    WebFetchProvider: {"provider_type": "jina", "config": {"type": "jina", "api_key": SECRET}},
    WebSearchProvider: {"provider_type": "tavily", "config": {"type": "tavily", "api_key": SECRET}},
    Workspace: {
        "template_id": "t1", "provider_id": "wp1", "created_at": _NOW,
        "runtime_meta": {"url": "ws://r.example:5959/", "token": SECRET},
        "template_snapshot": {"id": "t1", **_TEMPLATE}, "overrides": {"env": {"TOKEN": SECRET + "over"}},
    },
    WorkspaceProvider: {
        "provider": "kubernetes",
        "config": {
            "kind": "kubernetes", "namespace": "ns", "reachability": {"kind": "in_cluster"},
            "connection": {
                "kind": "service_account_token", "apiserver_url": "https://k.example", "ca_data": "ca",
                "namespace": "ns", "token": SECRET,
            },
        },
    },
    WorkspaceTemplate: _TEMPLATE,
}


def _kind(model: type[Identifiable]) -> str:
    return registry.kind_for_model(model)


@pytest.fixture(autouse=True)
def _event_kinds(monkeypatch) -> None:
    """Every sample model publishes change events here, without leaking the kinds to other tests."""
    monkeypatch.setattr(registry, "_EVENT_KINDS", dict(registry._EVENT_KINDS))  # noqa: SLF001
    monkeypatch.setattr(registry, "_KIND_BY_MODEL", dict(registry._KIND_BY_MODEL))  # noqa: SLF001
    for model in SAMPLES:
        registry.register_event_kind(f"sealed{model.__name__.lower()}", model)


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def sp(request, tmp_path) -> AsyncIterator:
    schema = f"sealed{uuid.uuid4().hex[:14]}"
    if request.param == "sqlite":
        provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "sealed.sqlite"))
    else:
        url = urlparse(require_postgres_url(_WHAT))
        provider = PostgresStorageProvider(PostgresConfig(
            hostname=url.hostname or "localhost",
            port=explicit_port(url),
            username=url.username or "primer",
            password=url.password or "",  # type: ignore[arg-type]
            database=(url.path or "/").lstrip("/") or "postgres",
            db_schema=schema,
            pool=PoolConfig(min_size=1, max_size=2),
        ))
    await provider.initialize()
    provider.sealer = Sealer(KEY)
    try:
        yield provider
    finally:
        if request.param == "postgres":
            async with provider.pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await provider.aclose()


def _doc(entity: Identifiable) -> dict:
    return {k: v for k, v in dump_for_storage(entity).items() if k != "id"}


def _secret(row_id: str = "a", **fields) -> Secret:
    return Secret(**{"id": row_id, "name": row_id, "description": "d", "value": SECRET + row_id, **fields})


async def _raw(sp, model: type[Identifiable], row_id: str) -> dict:
    return dict(await sp.raw_rows(model))[row_id]


def _secret_leaf(doc: dict, path: tuple = ()) -> tuple | None:
    """The path of the first secret reachable through objects only (what ``set_paths`` can name)."""
    for key, value in doc.items():
        if isinstance(value, StoredSecret):
            return (*path, key)
        if isinstance(value, dict) and (found := _secret_leaf(value, (*path, key))):
            return found
    return None


def _below(cls: type) -> Iterator[type]:
    for sub in cls.__subclasses__():
        yield sub
        yield from _below(sub)


def test_every_model_with_a_secret_has_a_sample_row() -> None:
    for module in pkgutil.walk_packages(primer.model.__path__, "primer.model."):
        importlib.import_module(module.name)
    models = {m for m in _below(Identifiable) if m.__module__.startswith("primer.model.") and secret_fields_of(m)}

    assert models, "no model was found: the search itself is broken"
    assert sorted(m.__name__ for m in models - SAMPLES.keys()) == []


@pytest.mark.parametrize("model", list(SAMPLES), ids=lambda m: m.__name__)
async def test_no_secret_is_stored_or_published_plain(sp, model) -> None:
    storage = sp.get_storage(model)
    entity = model.model_validate({"id": "row-1", **SAMPLES[model]})
    doc = _doc(entity)
    fields = {name: doc[name] for name in secret_fields_of(model) if doc.get(name) is not None}
    leaf = _secret_leaf(doc)
    assert fields and leaf, "the sample holds no secret"

    async def check(expected: dict) -> None:
        assert SECRET not in json.dumps(await _raw(sp, model, "row-1"))
        events = await sp.get_event_store().read_after(0, entity_kind=_kind(model))
        assert events and SECRET not in json.dumps([e.payload for e in events])
        assert _doc(await storage.get("row-1")) == expected

    await storage.create(entity)
    await check(doc)
    await storage.update(entity)
    await check(doc)
    # The values as a read-back of dump_for_storage gives them, then bare texts as a caller would type them.
    assert await storage.patch_if("row-1", fields, where=_ANY) is not None
    await check(doc)
    assert await storage.patch_if("row-1", json.loads(json.dumps(fields)), where=_ANY) is not None
    await check(doc)

    changed = json.loads(json.dumps(doc))
    node = changed
    for part in leaf[:-1]:
        node = node[part]
    node[leaf[-1]] += "new"  # appended, so a token keeps the prefix its model asks for
    assert await storage.patch_if("row-1", set_paths={leaf: node[leaf[-1]]}, where=_ANY) is not None
    await check(changed)

    listed = (await storage.list(OffsetPage(offset=0, length=10))).items
    assert [_doc(row) for row in listed] == [changed]


@pytest.mark.parametrize(
    ("before", "after"),
    [(Sealer(), Sealer(KEY)), (Sealer(KEY), Sealer(OTHER, old=KEY))],
    ids=["written without a key", "written under the old key"],
)
async def test_a_patch_seals_what_the_row_still_holds_plain_or_old(sp, before, after) -> None:
    storage = sp.get_storage(Secret)
    sp.sealer = before
    await storage.create(_secret())
    sp.sealer = after

    assert await storage.patch_if("a", {"description": "x"}, where={"name": ["a"]}) is not None

    raw = await _raw(sp, Secret, "a")
    assert SECRET not in json.dumps(raw) and key_ids_in(raw) == {after.key.id[:8]}
    assert (await storage.get("a")).value.get_secret_value() == SECRET + "a"


async def test_a_patch_never_hands_sqlite_a_secret_in_the_clear(tmp_path) -> None:
    """The row ends sealed even when the first statement was plain, but the write-ahead log would keep that one."""
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "trace.sqlite"))
    await sp.initialize()
    sp.sealer = Sealer(KEY)
    try:
        storage = sp.get_storage(LLMProvider)
        entity = await storage.create(LLMProvider.model_validate({"id": "row-1", **SAMPLES[LLMProvider]}))
        config = _doc(entity)["config"]
        statements: list[str] = []
        await sp.connection.set_trace_callback(statements.append)

        assert await storage.patch_if("row-1", {"config": config}, where=_ANY) is not None
        assert await storage.patch_if(
            "row-1", set_paths={("config", name): config[name] for name in ("url", "api_key")}, where=_ANY,
        ) is not None

        updates = [text for text in statements if text.startswith('UPDATE "llmprovider"')]
        assert len(updates) >= 2 and "v2." in updates[0]
        assert not [text for text in statements if SECRET in text]
    finally:
        await sp.aclose()


@pytest.mark.parametrize("write", ["create", "patch"])
async def test_a_value_that_looks_sealed_is_refused(sp, write) -> None:
    storage = sp.get_storage(Secret)
    if write == "patch":
        await storage.create(_secret())

    with pytest.raises(ValidationError, match="looks like a value primer has encrypted"):
        if write == "create":
            await storage.create(_secret(value=_LOOKALIKE))
        else:
            await storage.patch_if("a", {"value": _LOOKALIKE}, where={"name": ["a"]})

    stored = await storage.get("a")
    assert stored is None if write == "create" else stored.value.get_secret_value() == SECRET + "a"


async def test_a_sealed_value_copied_to_another_row_does_not_open(sp) -> None:
    storage = sp.get_storage(Secret)
    await storage.create(_secret("a"))
    await storage.create(_secret("b"))
    a, b = await _raw(sp, Secret, "a"), await _raw(sp, Secret, "b")
    assert await sp.write_raw(Secret, "b", b, {**b, "value": a["value"]})

    with pytest.raises(RowDecodeError) as caught:
        await storage.get("b")

    message = str(caught.value)
    assert "Secret row 'b'" in message and SECRET not in message and "v2." not in message


async def test_without_the_key_nothing_sealed_is_handed_on(sp) -> None:
    storage = sp.get_storage(Secret)
    await storage.create(_secret())
    await sp.set_session_secret(SECRET + "session")
    sp.sealer = Sealer()

    with pytest.raises(RowDecodeError):
        await storage.get("a")
    with pytest.raises(RowDecodeError):
        await storage.list(OffsetPage(offset=0, length=10))
    with pytest.raises(RowDecodeError):
        await storage.patch_if("a", {"description": "x"}, where={"name": ["a"]})
    with pytest.raises(RowDecodeError):
        await sp.get_system_state()

    sp.sealer = Sealer(KEY)
    assert (await storage.get("a")).description == "d", "the refused patch was not committed"


async def test_a_guard_cannot_compare_a_secret(sp) -> None:
    storage = sp.get_storage(Secret)
    await storage.create(_secret())
    guard = {"value": [SECRET + "a"]}

    with pytest.raises(PatchSpecError, match="compares a secret"):
        await storage.patch_if("a", {"description": "x"}, where=guard)
    with pytest.raises(PatchSpecError, match="compares a secret"):
        await storage.delete_if("a", where=guard)

    # A guard that only asks whether the field is empty compares nothing.
    assert await storage.patch_if("a", {"description": "x"}, where={"value": [None]}) is None


async def test_the_session_secret_is_stored_sealed(sp) -> None:
    await sp.set_session_secret(SECRET)

    raw = await sp.raw_session_secret()
    assert SECRET not in raw
    assert (await sp.get_system_state()).session_secret == SECRET
    assert not await sp.write_raw_session_secret("another", None)
    assert await sp.write_raw_session_secret(raw, None)
    assert (await sp.get_system_state()).session_secret is None


async def test_the_key_state_is_kept(sp) -> None:
    assert await sp.get_key_state() is None
    state = KeyState(key_id=KEY.id, pending=["plain"])

    await sp.set_key_state(state)
    assert await sp.get_key_state() == state
    await sp.set_key_state(None)
    assert await sp.get_key_state() is None


async def test_raw_rows_are_paged_and_written_only_over_what_was_read(sp) -> None:
    storage = sp.get_storage(Secret)
    for row_id in "abc":
        await storage.create(_secret(row_id))
    events = sp.get_event_store()
    published = len(await events.read_after(0))

    first = await sp.raw_rows(Secret, limit=2)
    assert [row_id for row_id, _ in first] == ["a", "b"]
    assert [row_id for row_id, _ in await sp.raw_rows(Secret, after="b")] == ["c"]

    old = dict(first)["a"]
    new = {**old, "description": "raw"}
    assert not await sp.write_raw(Secret, "a", new, old), "the row does not hold what the caller read"
    assert await sp.write_raw(Secret, "a", old, new)
    assert (await storage.get("a")).description == "raw"
    assert await sp.write_raw(Secret, "a", new, None)
    assert await storage.get("a") is None
    assert len(await events.read_after(0)) == published, "a raw write publishes nothing"


@pytest.mark.parametrize("delete", [False, True], ids=["update", "delete"])
async def test_a_raw_write_never_replaces_one_that_came_in_between(tmp_path, delete) -> None:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "between.sqlite"))
    await sp.initialize()
    try:
        await sp.get_storage(Secret).create(_secret())
        old = await _raw(sp, Secret, "a")
        theirs = {**old, "description": "theirs"}
        real = sp._write  # noqa: SLF001

        async def beaten(sql, *params):
            await real('UPDATE "secret" SET data = ? WHERE id = ?', json.dumps(theirs), "a")
            return await real(sql, *params)

        sp._write = beaten  # noqa: SLF001
        assert not await sp.write_raw(Secret, "a", old, None if delete else {**old, "description": "ours"})
        assert await _raw(sp, Secret, "a") == theirs
    finally:
        await sp.aclose()


async def test_stored_event_payloads_can_be_rewritten(sp) -> None:
    await sp.get_storage(Secret).create(_secret())
    events = sp.get_event_store()
    kinds = [_kind(Secret)]

    assert await events.rewrite_payloads(kinds, lambda p: {**p, "description": "gone"}) == 1
    assert [e.payload["description"] for e in await events.read_after(0)] == ["gone"]
    assert await events.rewrite_payloads(kinds, lambda p: p) == 0
    assert await events.rewrite_payloads(["another"], lambda p: {}) == 0


async def test_full_text_search_still_finds_its_documents_after_the_rewrite(tmp_path) -> None:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "docs.sqlite"))
    await sp.initialize()
    try:
        content = sp.get_content_store()
        await content.ensure_schema()
        for name, word in (("a", "apple"), ("b", "banana"), ("c", "cherry")):
            await content.upsert(document_id=name, collection_id="col", path=f"{name}.md", content=word)
        await content.delete("a")

        await sp.drop_old_copies()

        assert [hit.path for hit in await content.search_fulltext("col", "cherry")] == ["c.md"]
    finally:
        await sp.aclose()


async def test_sqlite_keeps_no_old_copy_after_the_rewrite(tmp_path) -> None:
    path = tmp_path / "old.sqlite"
    sp = SqliteStorageProvider(SqliteConfig(path=path))
    await sp.initialize()
    try:
        storage = sp.get_storage(Secret)
        entity = await storage.create(_secret())
        raw = await _raw(sp, Secret, "a")
        assert SECRET in json.dumps(raw)
        sealed = Sealer(KEY).reseal_row(Secret, "secret", "a", raw, dump_for_storage(entity))
        assert await sp.write_raw(Secret, "a", raw, sealed)
        await sp.get_event_store().rewrite_payloads([_kind(Secret)], lambda payload: {})

        await sp.drop_old_copies()

        files = [f for f in (path, path.with_name(path.name + "-wal")) if f.exists()]
        assert files and not [f.name for f in files if SECRET.encode() in f.read_bytes()]
    finally:
        await sp.aclose()


async def test_a_log_that_another_process_still_reads_is_reported(tmp_path) -> None:
    """Else a start would record that no old copy is left while the write-ahead log holds them."""
    path = tmp_path / "busy.sqlite"
    sp = SqliteStorageProvider(SqliteConfig(path=path, busy_timeout_ms=1))
    await sp.initialize()
    try:
        await sp.get_storage(Secret).create(_secret())
        async with aiosqlite.connect(path) as reader:
            await reader.execute("BEGIN")
            async with reader.execute("SELECT count(*) FROM secret") as cur:
                await cur.fetchone()
            with pytest.raises(ProviderError, match="still holds old copies"):
                await sp.drop_old_copies()
        await sp.drop_old_copies()
    finally:
        await sp.aclose()
