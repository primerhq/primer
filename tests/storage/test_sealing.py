"""Sealing the secrets of one stored row (primer.storage.sealing), without a database."""

from __future__ import annotations

import json

import pytest
from pydantic import BaseModel, SecretStr

from primer.model.common import Identifiable, StoredSecret, dump_for_storage
from primer.model.except_ import ValidationError
from primer.model.masked_url import MaskedUserinfoUrl
from primer.storage._patch import json_equal, json_identical
from primer.storage.sealing import SealError, SecretKey, Sealer, is_sealed_text, key_ids_in


class _Auth(BaseModel):
    token: SecretStr


class _Config(BaseModel):
    url: MaskedUserinfoUrl
    auth: _Auth
    headers: dict[str, SecretStr]
    keys: list[SecretStr]
    model: str = "gpt"


class _Provider(Identifiable):
    name: str = "p"
    config: _Config


class _Plain(Identifiable):
    name: str = "n"


KEY = SecretKey.from_text("k" * 40)
OTHER = SecretKey.from_text("o" * 40)
SEALER = Sealer(KEY)
AT = (_Provider, "provider", "p1")
SECRETS = ("pw-1", "tok-1", "hdr-1", "lst-1")


def _doc(url: str = "https://bob:pw-1@h.example/x") -> dict:
    """A row as a backend holds it: the storage dump without the id."""
    entity = _Provider(
        id="p1",
        config=_Config(url=url, auth=_Auth(token="tok-1"), headers={"A": "hdr-1"}, keys=["lst-1"]),
    )
    return {k: v for k, v in dump_for_storage(entity).items() if k != "id"}


def _sealed(value: str) -> str:
    """A text of the sealed form that no key made."""
    return f"v2.{KEY.id[:8]}." + value * 40


def test_a_row_round_trips_and_no_secret_is_left_in_it() -> None:
    doc = _doc()
    assert all(
        isinstance(v, StoredSecret)
        for v in (doc["config"]["auth"]["token"], doc["config"]["headers"]["A"], doc["config"]["keys"][0])
    )

    sealed = SEALER.seal_row(*AT, doc)

    text = json.dumps(sealed)
    assert not [secret for secret in SECRETS if secret in text]
    assert sealed["config"]["model"] == "gpt" and sealed["name"] == "p"
    assert key_ids_in(sealed) == {KEY.id[:8]}
    # The marks are gone after a round trip through JSON; the sealed form alone opens.
    assert SEALER.open_row(*AT, json.loads(text)) == doc


def test_a_place_is_the_same_before_and_after_json() -> None:
    """A key that is no text and a tuple change their form when the row is written."""
    doc = {"config": {1: ("plain", StoredSecret("one")), None: StoredSecret("two")}}

    stored = json.loads(json.dumps(SEALER.seal_row(*AT, doc)))

    assert SEALER.open_row(*AT, stored) == {"config": {"1": ["plain", "one"], "null": "two"}}
    assert SEALER.left_plain(_Provider, doc, stored) == frozenset()


def test_a_url_without_a_password_stays_readable() -> None:
    sealed = SEALER.seal_row(*AT, _doc("https://h.example/x"))

    assert sealed["config"]["url"] == "https://h.example/x"


@pytest.mark.parametrize(
    ("at", "move"),
    [
        ((_Provider, "provider", "p2"), False),
        ((_Provider, "other", "p1"), False),
        (AT, True),
    ],
    ids=["another row", "another table", "another field"],
)
def test_a_sealed_value_opens_only_where_it_was_sealed(at, move) -> None:
    sealed = SEALER.seal_row(*AT, _doc())
    if move:
        sealed["config"]["auth"]["token"] = sealed["config"]["keys"][0]

    with pytest.raises(SealError) as caught:
        SEALER.open_row(*at, sealed)

    message = str(caught.value)
    assert "_Provider" in message and repr(at[2]) in message
    assert not [secret for secret in SECRETS if secret in message]
    assert "v2." not in message


@pytest.mark.parametrize("sealer", [Sealer(OTHER), Sealer()], ids=["another key", "no key"])
def test_a_sealer_without_the_key_refuses_and_says_nothing_of_the_value(sealer) -> None:
    sealed = SEALER.seal_row(*AT, _doc())

    with pytest.raises(SealError) as caught:
        sealer.open_row(*AT, sealed)

    assert not [secret for secret in SECRETS if secret in str(caught.value)]
    assert "v2." not in str(caught.value)


def test_the_old_key_still_opens() -> None:
    sealed = SEALER.seal_row(*AT, _doc())

    assert Sealer(OTHER, old=KEY).open_row(*AT, sealed) == _doc()


@pytest.mark.parametrize("sealer", [SEALER, Sealer()], ids=["with a key", "without a key"])
@pytest.mark.parametrize("marked", [True, False], ids=["a secret", "a plain text"])
def test_a_text_that_looks_sealed_is_refused(sealer, marked) -> None:
    doc = _doc()
    value = _sealed("a")
    if marked:
        doc["config"]["auth"]["token"] = StoredSecret(value)
    else:
        doc["config"]["model"] = value

    with pytest.raises(ValidationError, match="looks like a value primer has encrypted") as caught:
        sealer.seal_row(*AT, doc)

    assert value not in str(caught.value)


def test_without_a_key_a_row_is_written_as_it_is() -> None:
    doc = _doc()

    assert Sealer().seal_row(*AT, doc) == doc


def test_a_model_without_secrets_is_passed_through() -> None:
    doc = {"name": "n", "note": _sealed("a")}

    assert SEALER.seal_row(_Plain, "plain", "n1", doc) is doc
    assert SEALER.open_row(_Plain, "plain", "n1", doc) is doc


def test_a_patch_is_sealed_for_the_places_it_is_written_to() -> None:
    row = SEALER.seal_row(*AT, _doc())
    patch = {"name": "renamed"}
    paths = {("config", "auth", "token"): StoredSecret("tok-2"), ("config", "headers"): {"B": StoredSecret("hdr-2")}}

    sealed_patch, sealed_paths = SEALER.seal_patch(*AT, patch, paths)

    assert sealed_patch == patch
    assert "tok-2" not in json.dumps(list(sealed_paths.values()))
    assert "hdr-2" not in json.dumps(list(sealed_paths.values()))
    row["config"]["auth"]["token"] = sealed_paths[("config", "auth", "token")]
    row["config"]["headers"] = sealed_paths[("config", "headers")]
    opened = SEALER.open_row(*AT, row)
    assert opened["config"]["auth"]["token"] == "tok-2"
    assert opened["config"]["headers"] == {"B": "hdr-2"}


@pytest.mark.parametrize(
    ("raw", "sealer", "names"),
    [
        (_doc(), SEALER, {"config"}),
        (SEALER.seal_row(*AT, _doc()), SEALER, set()),
        (Sealer(OTHER).seal_row(*AT, _doc()), SEALER, {"config"}),
        (_doc(), Sealer(), set()),
    ],
    ids=["plain", "sealed", "another key", "no key"],
)
def test_left_plain_names_the_fields_to_seal(raw, sealer, names) -> None:
    assert sealer.left_plain(_Provider, _doc(), raw) == names


def test_reseal_changes_only_the_secrets() -> None:
    raw = {**_doc(), "unknown": "kept"}
    raw["config"]["extra"] = "kept too"

    out = SEALER.reseal_row(*AT, raw, _doc())

    assert out["unknown"] == "kept" and out["config"]["extra"] == "kept too"
    assert not [secret for secret in SECRETS if secret in json.dumps(out)]
    assert raw["config"]["auth"]["token"] == "tok-1", "the raw document is not changed in place"
    assert SEALER.reseal_row(*AT, out, _doc()) == out, "nothing is left to change"


def test_reseal_moves_old_key_values_to_the_new_key_and_rewraps_them() -> None:
    old = SEALER.seal_row(*AT, _doc())
    sealer = Sealer(OTHER, old=KEY)

    out = sealer.reseal_row(*AT, old, _doc(), rewrap=lambda text: text.upper())

    assert key_ids_in(out) == {OTHER.id[:8]}
    assert sealer.open_row(*AT, out)["config"]["auth"]["token"] == "TOK-1"


def test_reseal_writes_the_whole_row_when_a_secret_is_stored_elsewhere() -> None:
    # An older shape: the key at the top of the config, where the model no longer keeps it.
    raw = _doc()
    raw["config"]["token"] = raw["config"].pop("auth")["token"]

    out = SEALER.reseal_row(*AT, raw, _doc())

    assert "tok-1" not in json.dumps(out)
    assert SEALER.open_row(*AT, out) == _doc()


def test_a_key_shows_its_id_only() -> None:
    assert KEY.id == SecretKey.from_text("k" * 40).id != OTHER.id
    assert len(KEY.id) == 16
    assert repr(KEY) == f"SecretKey(id={KEY.id!r})"
    assert is_sealed_text(SEALER.seal_row(*AT, _doc())["config"]["keys"][0])
    assert not is_sealed_text("v2.short") and not is_sealed_text(None)
    with pytest.raises(ValueError):
        SecretKey.from_text("")


def test_a_marked_secret_compares_as_its_text() -> None:
    marked, plain = {"a": [StoredSecret("x")]}, {"a": ["x"]}

    assert json_equal(marked, plain) and json_identical(marked, plain)
    assert not json_equal(marked, {"a": ["y"]}) and not json_identical(marked, {"a": [1]})
