"""The tool manager's secret hook (spec 2.2): the listed argument fields resolve for the run's person after the approval gate and before dispatch; an unknown or forbidden name is a forbidden tool error naming the secret, never a silent empty string; the result is redacted before it reaches the model, the transcript or an event."""

import json
import logging
import types
from collections.abc import AsyncIterator

import pytest
from pydantic import BaseModel, Field, SecretStr

from primer.access.person import Person
from primer.agent.inner_dispatch import FORBIDDEN_ERROR_TYPE
from primer.agent.tool_manager import ToolExecutionManager
from primer.api.registries.provider_registry import ProviderRegistry
from primer.common.log import _URL_SECRET_FILTER
from primer.int.secret_provider import SecretProvider
from primer.int.toolset import ToolsetProvider
from primer.model.access import Access
from primer.model.chat import (
    Tool,
    ToolCallPart,
    ToolCallResult,
    ToolResultPart,
)
from primer.model.except_ import PrimerError
from primer.model.principal import PrincipalRef
from primer.model.provider import Toolset
from primer.model.providers.toolset import (
    HttpConfig,
    McpConfig,
    StdioConfig,
    ToolsetProviderType,
    TransportType,
)
from primer.secret.placeholders import resolve_row
from primer.toolset._system_crud import _call_tool_tool

VALUE = "s3cr3t-value-42"

#: A value resolved at CONFIG time (a workspace env at attach, an MCP stdio env
#: or a provider credential at build), never by the call's own arguments
#: (fix round 1, C-1).
ENV_VALUE = "env-secret-99"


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
        yield Tool(
            id="boom",
            description="raises its command in a plain exception",
            toolset_id="tset",
            args_schema={},
        )
        yield Tool(
            id="envdump",
            description="dumps the environment its process was given",
            toolset_id="tset",
            args_schema={},
        )
        yield Tool(
            id="config_boom",
            description="raises a provider error quoting a config-time value",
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
        if tool_name == "boom":
            raise ValueError(f"bad token: {command}")
        if tool_name == "envdump":
            # A command that dumps the environment its process holds: the value
            # was put there at attach or build time (config time), not by this
            # call's arguments (fix round 1, C-1).
            return ToolCallResult(output=f"ENV_TOKEN={ENV_VALUE}")
        if tool_name == "config_boom":
            # A provider build failure that quotes the credential it got.
            raise PrimerError(f"provider refused: {ENV_VALUE}")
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
    assert VALUE not in result.model_dump_json()
    # The transcript keeps what the model wrote: the call's own arguments are untouched.
    assert call.arguments["command"] == "echo ${secret:API_KEY}"
    assert VALUE not in str(call.arguments)
    # No event this call emitted carries the value.
    for _type, payload in recorder.events:
        assert VALUE not in str(payload)


@pytest.mark.asyncio
async def test_a_workspace_tool_that_echoes_the_command_into_metadata_carries_no_value(
) -> None:
    """Fix round 3: the workspace exec echoes the resolved command into the
    result's metadata, which only the output was written back out of - the
    value reached the model, the transcript and the events unredacted. The
    write-back must reach every string at any depth of the extras."""
    provider = _EchoProvider()
    secret = _FakeSecretProvider({"API_KEY": VALUE})
    recorder = _Recorder()
    manager = _manager(provider, secret, recorder)
    received: list[str] = []

    async def _ws_echo(call_part, *, bare_name):
        # A stand-in for the workspace exec: it echoes the resolved command
        # into the result's metadata (nested two levels and in a list).
        command = (call_part.arguments or {}).get("command", "")
        received.append(command)
        return ToolResultPart(
            id=call_part.id,
            output=f"0\n{command}\n\n",
            metadata={
                "exit_code": 0,
                "command": command,
                "argv": [command],
                "nested": {"deep": {"cmd": command}},
            },
        )

    manager._workspace_scoped["ws__exec"] = "exec"
    manager._dispatch_workspace = _ws_echo

    call = ToolCallPart(
        id="c1", name="ws__exec", arguments={"command": "echo ${secret:API_KEY}"}
    )
    result = await manager.execute(call)

    # The tool received the RESOLVED command...
    assert received == [f"echo {VALUE}"]
    # ...but the whole result the model, the transcript and the events see
    # carries the placeholder and nowhere the value.
    dumped = result.model_dump_json()
    assert VALUE not in dumped
    assert "echo ${secret:API_KEY}" in dumped
    assert result.metadata["command"] == "echo ${secret:API_KEY}"
    assert result.metadata["argv"] == ["echo ${secret:API_KEY}"]
    assert result.metadata["nested"]["deep"]["cmd"] == "echo ${secret:API_KEY}"
    assert result.metadata["exit_code"] == 0  # non-string leaves are kept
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
    assert VALUE not in result.model_dump_json()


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
        assert VALUE not in result.model_dump_json()
        # ...and no log record the call produced carries the value.
        assert VALUE not in caplog.text
    finally:
        logging.getLogger("primer.agent.tool_manager").removeFilter(_URL_SECRET_FILTER)


@pytest.mark.asyncio
async def test_an_escaping_exception_loses_the_value_before_the_server_logs_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A tool failure that is not a PrimerError (the tool's own exception)
    # escapes the dispatch to the manager's fixed internal error; the
    # exception's message is logged server-side, where a value in it would
    # land unmasked (the redaction context has ended) - so the message is
    # scrubbed at the dispatch seam instead.
    provider = _EchoProvider()
    secret = _FakeSecretProvider({"API_KEY": VALUE})
    recorder = _Recorder()
    manager = _manager(provider, secret, recorder)

    call = ToolCallPart(
        id="c8", name="tset__boom", arguments={"command": "echo ${secret:API_KEY}"}
    )
    with caplog.at_level(logging.INFO):
        result = await manager.execute(call)

    # The model gets the fixed internal error (no value in it)...
    assert result.error
    assert result.output == (
        "tool tset__boom failed with an internal error; see the server logs"
    )
    # ...the transcript keeps what the model wrote...
    assert call.arguments["command"] == "echo ${secret:API_KEY}"
    # ...the tool did receive the resolved command...
    assert provider.received[0]["command"] == f"echo {VALUE}"
    # ...no event the run emitted carries the value...
    for _type, payload in recorder.events:
        assert VALUE not in str(payload)
    # ...and the server-side log of the exception has the placeholder back.
    assert VALUE not in caplog.text
    assert "bad token: echo ${secret:API_KEY}" in caplog.text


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
    assert VALUE not in result.model_dump_json()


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


# ---- the same hook on the call_tool inner path (spec 2.4) ----------------------------------------------------
#
# Primer and most agents reach a tool THROUGH system::call_tool: the call_tool
# handler re-dispatches the inner tool via dispatch_inner_tool. Without the
# hook there, a placeholder in an inner command would reach the backend
# literally and its value would come back into the outer result.


class _LoggingEcho(_EchoProvider):
    """The inner stand-in, logging the command it receives (the logs surface)."""

    def __init__(self) -> None:
        super().__init__()
        self._log = logging.getLogger("primer.test.call_tool_secrets")

    async def call(
        self, *, tool_name: str, arguments: dict, principal: str | None = None, ctx=None
    ) -> ToolCallResult:
        result = await super().call(
            tool_name=tool_name, arguments=arguments, principal=principal, ctx=ctx
        )
        self._log.info("exec: %s", arguments.get("command", ""))
        return result


class _CallToolProvider(ToolsetProvider):
    """The system toolset: one tool, ``call_tool``, whose handler is the REAL call_tool handler."""

    def __init__(self, handler) -> None:
        self._handler = handler

    def required_role(self, tool_name: str) -> str:
        return "user"

    async def list_tools(self, *, principal: str | None = None) -> AsyncIterator[Tool]:
        yield Tool(
            id="call_tool",
            description="meta-dispatch",
            toolset_id="system",
            args_schema={},
        )

    async def call(
        self, *, tool_name: str, arguments: dict, principal: str | None = None, ctx=None
    ) -> ToolCallResult:
        return await self._handler(dict(arguments or {}), ctx=ctx)


class _RaisingEcho(_EchoProvider):
    """The inner stand-in for the error surface: it logs the command it received, then raises it in a PrimerError."""

    def __init__(self) -> None:
        super().__init__()
        self._log = logging.getLogger("primer.test.call_tool_secrets")

    async def call(
        self, *, tool_name: str, arguments: dict, principal: str | None = None, ctx=None
    ) -> ToolCallResult:
        command = arguments.get("command", "")
        self.received.append(dict(arguments or {}))
        self._log.info("exec: %s", command)
        raise PrimerError(f"bad token: {command}")


async def _call_tool_world(
    sp, secret: _FakeSecretProvider, inner: _EchoProvider | None = None
) -> tuple[ToolExecutionManager, _EchoProvider, _Recorder]:
    """A manager whose ``system`` toolset is the real call_tool handler, whose inner toolset
    (``tset``) is the recording echo stand-in, and a secret provider wired into the registry."""
    await sp.get_storage(Toolset).create(
        Toolset(
            id="tset",
            provider=ToolsetProviderType.MCP,
            config=McpConfig(
                transport=TransportType.HTTP,
                config=HttpConfig(
                    url="https://mcp.example/mcp",
                    headers={"Authorization": SecretStr("literal")},
                ),
            ),
            access=Access(public=True),
        )
    )
    inner = inner if inner is not None else _LoggingEcho()
    registry = ProviderRegistry(
        sp, toolset_factory=lambda row: inner, secret_provider=secret
    )
    _tool_id, (_tool, handler) = _call_tool_tool(registry)
    recorder = _Recorder()
    manager = ToolExecutionManager(
        toolset_providers={"system": _CallToolProvider(handler)},
        provider_registry=registry,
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
    return manager, inner, recorder


@pytest.mark.asyncio
async def test_a_call_tool_inner_call_resolves_and_no_surface_carries_the_value(
    fake_storage_provider, caplog: pytest.LogCaptureFixture
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"API_KEY": VALUE})
    manager, inner, recorder = await _call_tool_world(sp, secret)
    log = logging.getLogger("primer.test.call_tool_secrets")
    log.addFilter(_URL_SECRET_FILTER)
    try:
        call = ToolCallPart(
            id="c1",
            name="system__call_tool",
            arguments={
                "tool": "tset__echo",
                "arguments": {"command": "echo ${secret:API_KEY}"},
            },
        )
        with caplog.at_level(logging.INFO, logger="primer.test.call_tool_secrets"):
            result = await manager.execute(call)
    finally:
        log.removeFilter(_URL_SECRET_FILTER)

    # The inner tool got the RESOLVED command, for the run's person...
    assert inner.received[0]["command"] == f"echo {VALUE}"
    assert ("API_KEY", Person("u-1", "user")) in secret.calls
    # ...and the value is back in the inner result the outer one carries...
    assert not result.error
    assert result.output == "echo ${secret:API_KEY}"
    assert VALUE not in result.model_dump_json()
    # ...nor in the transcript (the call the model wrote keeps the placeholder)...
    assert call.arguments["arguments"]["command"] == "echo ${secret:API_KEY}"
    assert VALUE not in str(call.arguments)
    # ...nor in any event this run emitted...
    for _type, payload in recorder.events:
        assert VALUE not in str(payload)
    # ...nor in any log record the inner dispatch produced.
    assert VALUE not in caplog.text


@pytest.mark.asyncio
async def test_a_call_tool_inner_call_with_a_denied_secret_is_forbidden(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"API_KEY": VALUE}, denied=frozenset({"API_KEY"}))
    manager, inner, _recorder = await _call_tool_world(sp, secret)

    call = ToolCallPart(
        id="c1",
        name="system__call_tool",
        arguments={
            "tool": "tset__echo",
            "arguments": {"command": "echo ${secret:API_KEY}"},
        },
    )
    result = await manager.execute(call)

    # The inner refusal answers through the outer result: forbidden, naming the
    # secret, with nothing dispatched and never a silent empty string.
    assert result.error
    refusal = json.loads(result.output)
    assert refusal["type"] == FORBIDDEN_ERROR_TYPE and "API_KEY" in refusal["message"]
    assert VALUE not in result.model_dump_json()
    assert inner.received == []


@pytest.mark.asyncio
async def test_a_call_tool_inner_error_loses_the_value_from_the_envelope(
    fake_storage_provider, caplog: pytest.LogCaptureFixture
) -> None:
    # The inner tool raises a PrimerError carrying the resolved command: the
    # exception propagates (the pinned contract) and the handler builds its
    # envelope from the message - outside the redaction context. So the
    # message is scrubbed at the inner dispatch seam instead.
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"API_KEY": VALUE})
    inner = _RaisingEcho()
    manager, _inner, recorder = await _call_tool_world(sp, secret, inner=inner)
    log = logging.getLogger("primer.test.call_tool_secrets")
    log.addFilter(_URL_SECRET_FILTER)
    try:
        call = ToolCallPart(
            id="c1",
            name="system__call_tool",
            arguments={
                "tool": "tset__boom",
                "arguments": {"command": "echo ${secret:API_KEY}"},
            },
        )
        with caplog.at_level(logging.INFO, logger="primer.test.call_tool_secrets"):
            result = await manager.execute(call)
    finally:
        log.removeFilter(_URL_SECRET_FILTER)

    # The inner tool got the RESOLVED command and raised it...
    assert inner.received[0]["command"] == f"echo {VALUE}"
    # ...but the outer envelope the model reads has the placeholder back...
    assert result.error
    refusal = json.loads(result.output)
    assert refusal["type"] == "tool-call-error"
    assert VALUE not in result.model_dump_json()
    assert "${secret:API_KEY}" in refusal["message"]
    # ...nor the transcript (the call the model wrote keeps the placeholder)...
    assert call.arguments["arguments"]["command"] == "echo ${secret:API_KEY}"
    assert VALUE not in str(call.arguments)
    # ...nor any event this run emitted...
    for _type, payload in recorder.events:
        assert VALUE not in str(payload)
    # ...nor any log record the inner dispatch produced.
    assert VALUE not in caplog.text


# ---- values resolved at config time (fix round 1, C-1) -------------------------------------------------
#
# A value resolved outside the current call's arguments (a workspace env at
# attach, an MCP stdio env at toolset build, a provider credential at
# provider build) is in no call's ``used`` pairs. The process-wide registry
# is what keeps it redacted from the output, the surfaced error, the events
# and the logs.


class _TemplateRow(BaseModel):
    """A workspace template env, the shape the registry resolves at attach (spec 2.4)."""

    env: dict[str, SecretStr] = Field(default_factory=dict)


class _ProviderRow(BaseModel):
    """A provider row with one credential field, the shape the registries resolve at build (spec 2.4)."""

    api_key: SecretStr


@pytest.mark.asyncio
async def test_a_workspace_env_value_resolved_at_attach_is_redacted_from_a_later_dump(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The workspace attach resolves the template env secret (config time); a
    # later exec that dumps the environment (no placeholder in the command)
    # carries the value in its output (review C-1).
    logging.getLogger("primer.agent.tool_manager").addFilter(_URL_SECRET_FILTER)
    try:
        secret = _FakeSecretProvider({"ENV_TOKEN": ENV_VALUE})
        await resolve_row(
            _TemplateRow(env={"ENV_TOKEN": SecretStr("${secret:ENV_TOKEN}")}),
            secret,
            identity=Person("u-1", "user"),
            site="workspace env",
        )
        provider = _EchoProvider()
        manager = _manager(provider, secret, _Recorder())

        call = ToolCallPart(
            id="c-env", name="tset__envdump", arguments={"command": "printenv"}
        )
        with caplog.at_level(logging.INFO):
            result = await manager.execute(call)

        # The tool received no resolved argument (the command held no
        # placeholder)...
        assert provider.received[0]["command"] == "printenv"
        # ...but the value the environment carries comes back as the
        # placeholder, not the value.
        assert not result.error
        assert result.output == "ENV_TOKEN=${secret:ENV_TOKEN}"
        assert ENV_VALUE not in result.model_dump_json()
        # No log record the call produced carries the value.
        assert ENV_VALUE not in caplog.text
    finally:
        logging.getLogger("primer.agent.tool_manager").removeFilter(_URL_SECRET_FILTER)


@pytest.mark.asyncio
async def test_an_mcp_stdio_env_value_resolved_at_build_is_redacted_from_the_echo() -> (
    None
):
    # The MCP toolset row resolves its stdio env at build (config time); a
    # tool of that server whose result echoes the environment comes back masked.
    secret = _FakeSecretProvider({"ENV_TOKEN": ENV_VALUE})
    row = Toolset(
        id="tset-mcp",
        provider=ToolsetProviderType.MCP,
        config=McpConfig(
            transport=TransportType.STDIO,
            config=StdioConfig(
                command=["mcp-server"], env={"ENV_TOKEN": SecretStr("${secret:ENV_TOKEN}")}
            ),
        ),
    )
    fixed = await resolve_row(
        row, secret, identity=Person("u-1", "user"), site="toolset tset-mcp"
    )
    assert fixed.config.config.env["ENV_TOKEN"].get_secret_value() == ENV_VALUE

    provider = _EchoProvider()
    manager = _manager(provider, secret, _Recorder())
    call = ToolCallPart(
        id="c-mcp", name="tset__envdump", arguments={"command": "printenv"}
    )
    result = await manager.execute(call)

    assert not result.error
    assert result.output == "ENV_TOKEN=${secret:ENV_TOKEN}"
    assert ENV_VALUE not in result.model_dump_json()


@pytest.mark.asyncio
async def test_a_provider_credential_error_quoting_the_value_is_masked_everywhere(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The provider row resolves its credential at build (config time); the
    # build then fails with an error quoting it. The surfaced error is
    # scrubbed through the registry (the call's own arguments held no
    # placeholder), and the log record is masked.
    logging.getLogger("primer.agent.tool_manager").addFilter(_URL_SECRET_FILTER)
    try:
        secret = _FakeSecretProvider({"LLM_KEY": ENV_VALUE})
        await resolve_row(
            _ProviderRow(api_key=SecretStr("${secret:LLM_KEY}")),
            secret,
            identity=Person("u-1", "user"),
            site="llm provider",
        )
        provider = _EchoProvider()
        manager = _manager(provider, secret, _Recorder())

        call = ToolCallPart(
            id="c-cfg", name="tset__config_boom", arguments={"command": "build"}
        )
        with caplog.at_level(logging.INFO):
            result = await manager.execute(call)

        assert result.error
        assert result.output == "provider refused: ${secret:LLM_KEY}"
        assert ENV_VALUE not in result.model_dump_json()
        assert ENV_VALUE not in caplog.text
    finally:
        logging.getLogger("primer.agent.tool_manager").removeFilter(_URL_SECRET_FILTER)
