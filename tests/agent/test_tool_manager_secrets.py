"""The tool manager's secret hook (spec 2.2): the listed argument fields resolve for the run's person after the approval gate and before dispatch; an unknown or forbidden name is a forbidden tool error naming the secret, never a silent empty string; the result is redacted before it reaches the model, the transcript or an event."""

import logging
import types
from collections.abc import AsyncIterator

import pytest
from pydantic import SecretStr

from primer.access.person import Person
from primer.agent.tool_manager import ToolExecutionManager
from primer.common.log import _URL_SECRET_FILTER
from primer.int.secret_provider import SecretProvider
from primer.int.toolset import ToolsetProvider
from primer.model.chat import (
    Tool,
    ToolCallPart,
    ToolCallResult,
)
from primer.model.except_ import PrimerError
from primer.model.principal import PrincipalRef

VALUE = "s3cr3t-value-42"


class _FakeSecretProvider(SecretProvider):
    def __init__(
        self, secrets: dict[str, str], *, denied: frozenset[str] = frozenset()
    ) -> None:
        self._secrets = secrets
        self._denied = denied
        self.calls: list[tuple[str, object]] = []

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(self, name: str, *, identity=None) -> SecretStr | None:
        self.calls.append((name, identity))
        if name in self._denied:
            return None
        value = self._secrets.get(name)
        return SecretStr(value) if value is not None else None


class _EchoProvider(ToolsetProvider):
    """A toolset whose tools echo their arguments: the stand-in for workspace exec (command) and web fetch (headers)."""

    def __init__(self) -> None:
        self.received: list[dict] = []

    def required_role(self, tool_name: str) -> str:
        # The base is "admin" (fail-closed for providers without a per-tool
        # registry): this stand-in declares its tools usable by a user.
        return "user"

    async def list_tools(self, *, principal: str | None = None) -> AsyncIterator[Tool]:
        yield Tool(
            id="echo",
            description="echoes its command",
            toolset_id="tset",
            args_schema={},
        )
        yield Tool(
            id="header",
            description="echoes its first header",
            toolset_id="tset",
            args_schema={},
        )
        yield Tool(
            id="error_echo",
            description="raises its command in a PrimerError",
            toolset_id="tset",
            args_schema={},
        )

    async def call(
        self, *, tool_name: str, arguments: dict, principal: str | None = None, ctx=None
    ) -> ToolCallResult:
        self.received.append(dict(arguments or {}))
        command = arguments.get("command", "")
        if tool_name == "header":
            values = list((arguments.get("headers") or {}).values())
            return ToolCallResult(output=values[0] if values else "")
        if tool_name == "error_echo":
            raise PrimerError(f"boom: {command}")
        return ToolCallResult(output=command)


class _Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    async def emit(
        self, event_type: str, *, payload: dict | None = None, **kwargs
    ) -> None:
        self.events.append((event_type, payload or {}))


def _manager(
    provider: _EchoProvider, secret: _FakeSecretProvider, recorder: _Recorder
) -> ToolExecutionManager:
    return ToolExecutionManager(
        toolset_providers={"tset": provider},
        provider_registry=types.SimpleNamespace(secret_provider=secret),
        event_recorder=recorder,
        initiated_by=PrincipalRef(
            type="user",
            id="u-1",
            display="u1",
            source="local",
            user_id="u-1",
            role="user",
        ),
    )


@pytest.mark.asyncio
async def test_the_command_resolves_for_the_run_and_the_echo_prints_the_placeholder() -> (
    None
):
    provider = _EchoProvider()
    secret = _FakeSecretProvider({"API_KEY": VALUE})
    recorder = _Recorder()
    manager = _manager(provider, secret, recorder)

    call = ToolCallPart(
        id="c1", name="tset__echo", arguments={"command": "echo ${secret:API_KEY}"}
    )
    result = await manager.execute(call)

    # The tool received the RESOLVED command (the run's person may use it)...
    assert provider.received[0]["command"] == f"echo {VALUE}"
    assert secret.calls == [("API_KEY", Person("u-1", "user"))]
    # ...but the output the model reads has the placeholder back in place of the value.
    assert not result.error
    assert result.output == "echo ${secret:API_KEY}"
    assert VALUE not in result.output
    # The transcript keeps what the model wrote: the call's own arguments are untouched.
    assert call.arguments["command"] == "echo ${secret:API_KEY}"
    assert VALUE not in str(call.arguments)
    # No event this call emitted carries the value.
    for _type, payload in recorder.events:
        assert VALUE not in str(payload)


@pytest.mark.asyncio
async def test_headers_resolve_before_dispatch_and_the_echo_is_redacted() -> None:
    provider = _EchoProvider()
    secret = _FakeSecretProvider({"API_KEY": VALUE})
    manager = _manager(provider, secret, _Recorder())

    call = ToolCallPart(
        id="c2",
        name="tset__header",
        arguments={"headers": {"Authorization": "Bearer ${secret:API_KEY}"}},
    )
    result = await manager.execute(call)

    assert provider.received[0]["headers"]["Authorization"] == f"Bearer {VALUE}"
    assert not result.error
    assert result.output == "Bearer ${secret:API_KEY}"
    assert VALUE not in result.output


@pytest.mark.asyncio
async def test_an_error_echoing_the_resolved_command_is_redacted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The filter must sit on the origin logger (production runs it on the root
    # handler; caplog only sees records that were already masked in place).
    logging.getLogger("primer.agent.tool_manager").addFilter(_URL_SECRET_FILTER)
    try:
        provider = _EchoProvider()
        secret = _FakeSecretProvider({"API_KEY": VALUE})
        manager = _manager(provider, secret, _Recorder())

        call = ToolCallPart(
            id="c3",
            name="tset__error_echo",
            arguments={"command": "echo ${secret:API_KEY}"},
        )
        with caplog.at_level(logging.INFO):
            result = await manager.execute(call)

        # The in-band error the model reads has the placeholder back...
        assert result.error
        assert result.output == "boom: echo ${secret:API_KEY}"
        assert VALUE not in result.output
        # ...and no log record the call produced carries the value.
        assert VALUE not in caplog.text
    finally:
        logging.getLogger("primer.agent.tool_manager").removeFilter(_URL_SECRET_FILTER)


@pytest.mark.asyncio
async def test_an_unknown_secret_is_a_forbidden_tool_error_naming_it() -> None:
    provider = _EchoProvider()
    secret = _FakeSecretProvider({"API_KEY": VALUE})
    manager = _manager(provider, secret, _Recorder())

    call = ToolCallPart(
        id="c4", name="tset__echo", arguments={"command": "echo ${secret:NOPE}"}
    )
    result = await manager.execute(call)

    assert result.error
    assert "forbidden" in result.output
    assert "NOPE" in result.output
    assert result.output.strip()  # never a silent empty string
    assert provider.received == []  # nothing was dispatched
    assert VALUE not in result.output


@pytest.mark.asyncio
async def test_a_secret_the_run_may_not_use_is_a_forbidden_tool_error() -> None:
    provider = _EchoProvider()
    secret = _FakeSecretProvider({"API_KEY": VALUE}, denied=frozenset({"API_KEY"}))
    manager = _manager(provider, secret, _Recorder())

    call = ToolCallPart(
        id="c5", name="tset__echo", arguments={"command": "echo ${secret:API_KEY}"}
    )
    result = await manager.execute(call)

    assert result.error
    assert "forbidden" in result.output
    assert "API_KEY" in result.output
    assert provider.received == []


@pytest.mark.asyncio
async def test_a_call_without_placeholders_never_touches_the_provider() -> None:
    provider = _EchoProvider()
    secret = _FakeSecretProvider({"API_KEY": VALUE})
    manager = _manager(provider, secret, _Recorder())

    call = ToolCallPart(id="c6", name="tset__echo", arguments={"command": "echo plain"})
    result = await manager.execute(call)

    assert not result.error
    assert result.output == "echo plain"
    assert secret.calls == []


@pytest.mark.asyncio
async def test_a_manager_without_a_secret_provider_leaves_placeholders_alone() -> None:
    # No provider wired (a test or an unwired path): the placeholder is not
    # resolved, and the call still runs (the backend answers, as today).
    provider = _EchoProvider()
    recorder = _Recorder()
    manager = ToolExecutionManager(
        toolset_providers={"tset": provider},
        event_recorder=recorder,
        initiated_by=PrincipalRef(
            type="user",
            id="u-1",
            display="u1",
            source="local",
            user_id="u-1",
            role="user",
        ),
    )
    call = ToolCallPart(
        id="c7", name="tset__echo", arguments={"command": "echo ${secret:API_KEY}"}
    )
    result = await manager.execute(call)
    assert not result.error
    assert result.output == "echo ${secret:API_KEY}"
