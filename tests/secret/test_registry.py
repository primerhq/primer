"""The process-wide registry of resolved secret values (review C-1, fix round 1): register, skip empty, replace on rotation, snapshot, reset."""

from primer.secret.registry import all_pairs, register_pairs, reset

PLAINTEXT = "s3cr3t-value-42"


def test_register_then_snapshot_round_trips() -> None:
    register_pairs([("API_KEY", PLAINTEXT), ("TOKEN", "tok-9")])
    assert dict(all_pairs()) == {"API_KEY": PLAINTEXT, "TOKEN": "tok-9"}


def test_an_empty_value_is_skipped() -> None:
    register_pairs([("EMPTY", ""), ("API_KEY", PLAINTEXT)])
    assert dict(all_pairs()) == {"API_KEY": PLAINTEXT}
    # An empty value would write the placeholder back into every empty
    # stretch of text, so it must never be in the snapshot.
    assert all(value for _name, value in all_pairs())


def test_a_name_registered_again_keeps_every_value_it_has_held() -> None:
    # A rotation adds the new value and never drops the old one: a container
    # or a provider that keeps its environment may still surface the old
    # value, and it stays redacted for the process's life (the module's
    # docstring promise).
    register_pairs([("API_KEY", "old")])
    register_pairs([("API_KEY", PLAINTEXT)])
    assert {value for name, value in all_pairs() if name == "API_KEY"} == {"old", PLAINTEXT}


def test_register_twice_dedupes_within_one_call() -> None:
    register_pairs([("API_KEY", PLAINTEXT), ("API_KEY", PLAINTEXT)])
    assert dict(all_pairs()) == {"API_KEY": PLAINTEXT}


def test_register_accepts_an_empty_sequence() -> None:
    register_pairs([])
    assert all_pairs() == ()


def test_reset_drops_every_entry() -> None:
    register_pairs([("API_KEY", PLAINTEXT)])
    reset()
    assert all_pairs() == ()
