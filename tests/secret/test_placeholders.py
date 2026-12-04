"""${secret:NAME} placeholders: find, resolve, redact, the redaction context, and provider-row resolution (design 2026-12-03, sections 2.2 and 2.4)."""

import logging

import pytest
from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator

from primer.common.log import _URL_SECRET_FILTER
from primer.model.except_ import ConfigError, PrimerError
from primer.secret.placeholders import (
    SecretNotAvailableError,
    find_placeholders,
    mask_values,
    redact,
    redact_exception_message,
    resolve,
    resolve_arguments,
    resolve_row,
    resolved_values,
    secret_redaction,
)
from primer.secret.registry import register_pairs

PLAINTEXT = "s3cr3t-value-42"


class _FakeProvider:
    """A SecretProvider stand-in: name -> (value or None), with an access gate."""

    def __init__(
        self, secrets: dict[str, str | None], *, deny: set[str] = frozenset()
    ) -> None:
        self._secrets = secrets
        self._deny = deny
        self.calls: list[tuple[str, object]] = []

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(self, name: str, *, identity=None) -> SecretStr | None:
        self.calls.append((name, identity))
        if name in self._deny:
            return None
        value = self._secrets.get(name)
        return SecretStr(value) if value is not None else None


OWNER = object()
STRANGER = object()


# ---- find_placeholders -------------------------------------------------------


def test_find_names_in_order_and_dedup() -> None:
    text = "a ${secret:B} and ${secret:A} then ${secret:B} again"
    assert find_placeholders(text) == ["B", "A"]


def test_find_returns_empty_for_plain_text() -> None:
    assert find_placeholders("no placeholders here, not even $secret:x") == []


@pytest.mark.parametrize(
    "name",
    ["A", "_lead", "deploy_key", "K9", "a" + "b" * 63],
)
def test_find_accepts_charset_boundaries(name: str) -> None:
    assert find_placeholders(f"${{secret:{name}}}") == [name]


@pytest.mark.parametrize(
    "text",
    [
        "${secret:9lead}",  # a digit leads
        "${secret:bad name}",  # a space
        "${secret:}",  # empty
        "${secret:" + "a" + "b" * 64 + "}",  # 65 chars
        "$secret:x",  # missing braces
        "${secret x}",  # missing colon
        "{secret:x}",  # not the ${...} shape
    ],
)
def test_find_ignores_out_of_charset_names(text: str) -> None:
    assert find_placeholders(text) == []


# ---- resolve -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_substitutes_every_placeholder() -> None:
    provider = _FakeProvider({"API_KEY": PLAINTEXT, "TOKEN": "tok-9"})
    text, used = await resolve(
        "curl -H ${secret:API_KEY} -t ${secret:TOKEN} ${secret:API_KEY}",
        identity=OWNER,
        provider=provider,
    )
    assert text == f"curl -H {PLAINTEXT} -t tok-9 {PLAINTEXT}"
    assert used == [("API_KEY", PLAINTEXT), ("TOKEN", "tok-9")]


@pytest.mark.asyncio
async def test_resolve_passes_the_identity_through() -> None:
    provider = _FakeProvider({"API_KEY": PLAINTEXT})
    await resolve("${secret:API_KEY}", identity=STRANGER, provider=provider)
    assert provider.calls == [("API_KEY", STRANGER)]


@pytest.mark.asyncio
async def test_resolve_without_a_placeholder_is_a_noop() -> None:
    provider = _FakeProvider({"API_KEY": PLAINTEXT})
    text, used = await resolve("plain", identity=OWNER, provider=provider)
    assert text == "plain"
    assert used == []
    assert provider.calls == []


@pytest.mark.asyncio
async def test_resolve_refuses_an_unknown_name() -> None:
    provider = _FakeProvider({"API_KEY": PLAINTEXT})
    with pytest.raises(SecretNotAvailableError, match="NOPE"):
        await resolve("${secret:NOPE}", identity=OWNER, provider=provider)


@pytest.mark.asyncio
async def test_resolve_refuses_a_name_the_identity_may_not_use() -> None:
    provider = _FakeProvider({"API_KEY": PLAINTEXT}, deny={"API_KEY"})
    with pytest.raises(SecretNotAvailableError, match="API_KEY"):
        await resolve("${secret:API_KEY}", identity=STRANGER, provider=provider)


# ---- redact ------------------------------------------------------------------


def test_redact_writes_the_placeholder_back_in_place_of_the_value() -> None:
    out = redact(f"got {PLAINTEXT} and again {PLAINTEXT}", [("API_KEY", PLAINTEXT)])
    assert out == "got ${secret:API_KEY} and again ${secret:API_KEY}"
    assert PLAINTEXT not in out


def test_redact_holds_multiple_values() -> None:
    out = redact(
        f"a {PLAINTEXT} b tok-9 c",
        [("API_KEY", PLAINTEXT), ("TOKEN", "tok-9")],
    )
    assert out == "a ${secret:API_KEY} b ${secret:TOKEN} c"


def test_redact_leaves_text_without_values_untouched() -> None:
    assert redact("nothing here", [("API_KEY", PLAINTEXT)]) == "nothing here"


def test_redact_masks_a_rotated_names_old_value_too() -> None:
    # A rotation registers the new value without dropping the old one: a
    # long-lived process attached before the rotation may still hold the old
    # value in its environment, and it must be written back, not passed through.
    register_pairs([("API_KEY", "old-rotated")])
    register_pairs([("API_KEY", PLAINTEXT)])
    out = redact(f"env shows old-rotated and {PLAINTEXT}", [])
    assert out == "env shows ${secret:API_KEY} and ${secret:API_KEY}"
    assert "old-rotated" not in out
    assert PLAINTEXT not in out


# ---- the redaction context ----------------------------------------------------


def test_resolved_values_are_none_outside_the_context() -> None:
    assert resolved_values() is None


@pytest.mark.asyncio
async def test_the_context_exposes_the_values_and_restores() -> None:
    with secret_redaction(["v1", "v2"]):
        assert set(resolved_values()) == {"v1", "v2"}
        with secret_redaction(["v3"]):
            assert set(resolved_values()) == {"v1", "v2", "v3"}
        assert set(resolved_values()) == {"v1", "v2"}
    assert resolved_values() is None


def test_mask_values_masks_only_current_values() -> None:
    with secret_redaction([PLAINTEXT]):
        assert mask_values(f"x {PLAINTEXT} y") == "x *** y"
    assert mask_values(f"x {PLAINTEXT} y") == f"x {PLAINTEXT} y"


def test_mask_values_skips_an_empty_value_in_the_window() -> None:
    # A set-but-empty PRIMER_SECRET_* resolves to "": text.replace("", mask)
    # would scatter the mask between every character of the text.
    with secret_redaction([""]):
        assert mask_values("hello world") == "hello world"
    with secret_redaction(["", "v1"]):
        assert mask_values("hello v1 world") == "hello *** world"


# ---- resolve_arguments (the tool manager's listed fields, spec 2.4) --------


@pytest.mark.asyncio
async def test_resolve_arguments_resolves_command_and_header_values() -> None:
    provider = _FakeProvider({"API_KEY": PLAINTEXT})
    args = {
        "command": "echo ${secret:API_KEY}",
        "headers": {
            "Authorization": "Bearer ${secret:API_KEY}",
            "X-Plain": "p",
        },
        "other": "left alone ${secret:API_KEY}",
    }
    new_args, used = await resolve_arguments(args, identity=OWNER, provider=provider)
    assert new_args["command"] == f"echo {PLAINTEXT}"
    assert new_args["headers"]["Authorization"] == f"Bearer {PLAINTEXT}"
    assert new_args["headers"]["X-Plain"] == "p"
    # A field outside the listed set keeps its placeholder as written.
    assert new_args["other"] == "left alone ${secret:API_KEY}"
    assert [name for name, _ in used] == ["API_KEY"]


@pytest.mark.asyncio
async def test_resolve_arguments_refuses_an_unknown_name() -> None:
    provider = _FakeProvider({})
    with pytest.raises(SecretNotAvailableError, match="NOPE"):
        await resolve_arguments(
            {"command": "echo ${secret:NOPE}"}, identity=OWNER, provider=provider
        )


@pytest.mark.asyncio
async def test_resolve_arguments_is_a_noop_without_placeholders() -> None:
    provider = _FakeProvider({})
    args = {"command": "plain", "headers": {"A": "b"}}
    new_args, used = await resolve_arguments(args, identity=OWNER, provider=provider)
    assert new_args is args
    assert used == []
    assert provider.calls == []


# ---- resolve_row (provider credentials, spec 2.4) -----------------------------


class _NestedCreds(BaseModel):
    client_secret: SecretStr | None = Field(default=None)


class _ProviderRow(BaseModel):
    name: str = "p"
    api_key: SecretStr
    env: dict[str, SecretStr] = Field(default_factory=dict)
    nested: _NestedCreds = Field(default_factory=_NestedCreds)


@pytest.mark.asyncio
async def test_resolve_row_resolves_every_secretstr_leaf() -> None:
    row = _ProviderRow(
        api_key=SecretStr("${secret:LLM_KEY}"),
        env={"TOKEN": SecretStr("pre ${secret:LLM_KEY} post")},
        nested=_NestedCreds(client_secret=SecretStr("${secret:OTHER}")),
    )
    provider = _FakeProvider({"LLM_KEY": "llm-1", "OTHER": "oth-1"})
    fixed = await resolve_row(row, provider, identity=OWNER)
    assert fixed.api_key.get_secret_value() == "llm-1"
    assert fixed.env["TOKEN"].get_secret_value() == "pre llm-1 post"
    assert fixed.nested.client_secret is not None
    assert fixed.nested.client_secret.get_secret_value() == "oth-1"
    # The input row is untouched (provider rows are cached and shared).
    assert row.api_key.get_secret_value() == "${secret:LLM_KEY}"


@pytest.mark.asyncio
async def test_resolve_row_is_a_noop_without_placeholders() -> None:
    row = _ProviderRow(api_key=SecretStr("literal"))
    provider = _FakeProvider({})
    assert await resolve_row(row, provider) is row
    assert provider.calls == []


@pytest.mark.asyncio
async def test_resolve_row_fails_closed_naming_the_secret() -> None:
    row = _ProviderRow(api_key=SecretStr("${secret:GONE}"))
    provider = _FakeProvider({})
    with pytest.raises(ConfigError, match="GONE"):
        await resolve_row(row, provider)


def test_secret_not_available_names_the_secret() -> None:
    assert "API_KEY" in str(SecretNotAvailableError("API_KEY"))


# ---- redact_exception_message (spec 2.4: an exception's message is a text that comes back) ----


def test_a_primer_error_message_loses_the_value_but_keeps_its_type() -> None:
    exc = PrimerError(f"bad token {PLAINTEXT}")
    redact_exception_message(exc, [("API_KEY", PLAINTEXT)])
    assert isinstance(exc, PrimerError)
    assert exc.message == "bad token ${secret:API_KEY}"
    assert str(exc) == "bad token ${secret:API_KEY}"
    assert PLAINTEXT not in repr(exc)


def test_a_prefixed_primer_error_keeps_its_prefix_once() -> None:
    exc = ConfigError(f"bad token {PLAINTEXT}", code="oops", status_code=500)
    redact_exception_message(exc, [("API_KEY", PLAINTEXT)])
    assert str(exc) == "[500 oops] bad token ${secret:API_KEY}"
    assert PLAINTEXT not in str(exc)


def test_an_ordinary_exception_loses_the_value_from_its_args() -> None:
    exc = ValueError(f"bad token {PLAINTEXT}")
    redact_exception_message(exc, [("API_KEY", PLAINTEXT)])
    assert str(exc) == "bad token ${secret:API_KEY}"
    assert exc.args == ("bad token ${secret:API_KEY}",)


def test_a_message_without_the_value_is_left_alone() -> None:
    exc = ValueError("nothing secret here")
    redact_exception_message(exc, [("API_KEY", PLAINTEXT)])
    assert exc.args == ("nothing secret here",)


def test_no_resolved_values_is_a_no_op() -> None:
    exc = ValueError(f"bad token {PLAINTEXT}")
    redact_exception_message(exc, [])
    assert str(exc) == f"bad token {PLAINTEXT}"


# ---- the process-wide registry at the redaction points (fix round 1, C-1) ----


def test_redact_writes_back_a_registered_value_that_is_not_in_used() -> None:
    register_pairs([("CONFIG_KEY", "cfg-1")])
    assert redact("x cfg-1 y", [("API_KEY", PLAINTEXT)]) == "x ${secret:CONFIG_KEY} y"


def test_mask_values_masks_a_registered_value_outside_the_window() -> None:
    register_pairs([("CONFIG_KEY", "cfg-1")])
    assert mask_values("x cfg-1 y") == "x *** y"


@pytest.mark.asyncio
async def test_resolve_arguments_registers_the_pairs_it_resolves() -> None:
    provider = _FakeProvider({"API_KEY": PLAINTEXT})
    await resolve_arguments(
        {"command": "echo ${secret:API_KEY}"}, identity=OWNER, provider=provider
    )
    # Outside any redaction window the value is still masked: the call that
    # resolved it is long over by the time a later tool dumps it.
    assert mask_values(f"x {PLAINTEXT} y") == "x *** y"


@pytest.mark.asyncio
async def test_resolve_row_registers_the_pairs_it_resolves() -> None:
    row = _ProviderRow(
        api_key=SecretStr("${secret:LLM_KEY}"),
        nested=_NestedCreds(client_secret=SecretStr("${secret:OTHER}")),
    )
    provider = _FakeProvider({"LLM_KEY": "llm-1", "OTHER": "oth-1"})
    await resolve_row(row, provider, identity=OWNER)
    assert mask_values("llm-1 oth-1") == "*** ***"


class _StrictKey(BaseModel):
    """A field whose validator refuses long values, quoting the value it got: the stand-in for a provider factory that fails on the credential it was handed."""

    key: str

    @field_validator("key")
    @classmethod
    def _refuse_long(cls, v: str) -> str:
        if len(v) > 4:
            raise ValueError(f"the gateway refused api key {v}")
        return v


@pytest.mark.asyncio
async def test_a_config_time_error_is_masked_in_the_log_outside_the_window(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A provider row is resolved at build time (config time); the build then
    # fails with a pydantic ValidationError quoting the resolved credential.
    # The log of that failure happens OUTSIDE any redaction window, so the
    # mask must come from the process-wide registry (fix round 1, I-1).
    row = _ProviderRow(api_key=SecretStr("${secret:LLM_KEY}"))
    provider = _FakeProvider({"LLM_KEY": "llm-cred-77"})
    fixed = await resolve_row(row, provider, identity=OWNER)
    assert fixed.api_key.get_secret_value() == "llm-cred-77"

    log = logging.getLogger("primer.secret.placeholders")
    log.addFilter(_URL_SECRET_FILTER)
    try:
        with caplog.at_level(logging.INFO):
            try:
                _StrictKey.model_validate({"key": fixed.api_key.get_secret_value()})
            except ValidationError:
                log.exception("provider build failed")
        assert "llm-cred-77" not in caplog.text
        assert "***" in caplog.text
    finally:
        log.removeFilter(_URL_SECRET_FILTER)


# ---- redact_exception_message: the __cause__/__context__ chain (fix round 1, M-1) ----


def test_the_scrub_reaches_the_cause_and_context_chain() -> None:
    # A failure wrapped after the resolution keeps the value in the exception
    # it is chained from; a log formatted with exc_info renders the whole
    # chain, so the chain is scrubbed too.
    cause = ValueError(f"cause quotes {PLAINTEXT}")
    wrapped: RuntimeError
    try:
        try:
            raise cause
        except ValueError:
            raise RuntimeError("wrapper") from cause
    except RuntimeError as w:
        wrapped = w
    assert wrapped.__cause__ is cause and wrapped.__context__ is cause
    redact_exception_message(wrapped, [("API_KEY", PLAINTEXT)])
    assert PLAINTEXT not in str(wrapped)
    assert str(cause) == "cause quotes ${secret:API_KEY}"


def test_the_scrub_reaches_a_registered_value_in_the_chain() -> None:
    # A config-time value (registered, not in this call's used) is scrubbed
    # from the chain the same way.
    register_pairs([("API_KEY", PLAINTEXT)])
    cause = ValueError(f"cause quotes {PLAINTEXT}")
    wrapped: RuntimeError
    try:
        try:
            raise cause
        except ValueError:
            raise RuntimeError("wrapper") from cause
    except RuntimeError as w:
        wrapped = w
    redact_exception_message(wrapped, [])
    assert str(cause) == "cause quotes ${secret:API_KEY}"


def test_the_chain_scrub_is_cycle_safe() -> None:
    # A hand-built cycle (each exception the other's context and cause) must
    # not loop the scrub.
    a = ValueError(f"a {PLAINTEXT}")
    b = ValueError(f"b {PLAINTEXT}")
    a.__context__ = b
    b.__context__ = a
    b.__cause__ = a
    redact_exception_message(a, [("API_KEY", PLAINTEXT)])
    assert PLAINTEXT not in str(a)
    assert PLAINTEXT not in str(b)


def test_the_chain_scrub_walks_a_bounded_number_of_links() -> None:
    # A chain far longer than the bound still terminates: the links within
    # the bound are scrubbed, the ones beyond it are untouched.
    link = ValueError(f"first {PLAINTEXT}")
    scrubbed_link: ValueError
    current = link
    for i in range(40):
        nxt = ValueError(f"link {i} {PLAINTEXT}")
        nxt.__cause__ = current
        current = nxt
        if i == 31:  # the 32nd link back from the head: the last one within the bound
            scrubbed_link = nxt
    redact_exception_message(current, [("API_KEY", PLAINTEXT)])
    assert str(link) == f"first {PLAINTEXT}"  # beyond the bound: untouched
    assert PLAINTEXT not in str(scrubbed_link)
