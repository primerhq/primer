"""The connection to a session's browser, against a stand-in for the tool."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import web

from primer.workspace.browser_link import BrowserCommandError, LocalBrowserLink
from tests._support.agent_browser import FakeBrowser


async def test_commands_and_input_reach_the_tool_and_its_messages_come_back():
    async with asyncio.timeout(30), FakeBrowser() as tool:
        link = await LocalBrowserLink.open(tool.port)
        assert link is not None
        try:
            messages = link.messages()
            assert await anext(messages) == {"type": "status", "connected": True}
            # The tool refuses a command that does not come from its own origin, so an answer proves the header.
            assert await link.command("url") == {"url": "http://one.test/"}
            await link.command("navigate", url="http://two.test/")
            assert tool.commands[-1] == {"action": "navigate", "url": "http://two.test/"}

            await link.send({"type": "input_read_clipboard"})
            assert await anext(messages) == {"type": "clipboard", "text": tool.selection}

            await tool.stop()
            assert [message async for message in messages] == [], "the messages end with the tool"
            await link.send({"type": "ack", "seq": 1})   # dropped, not an error
            with pytest.raises(BrowserCommandError, match="connection to the browser was lost"):
                await link.command("url")
        finally:
            await link.close()


async def test_nothing_listening_is_no_browser():
    async with asyncio.timeout(30):
        async with FakeBrowser() as tool:
            port = tool.port

        assert await LocalBrowserLink.open(port) is None


@pytest.mark.parametrize(("listening", "answers"), [("the tool", True), ("nothing", False), ("something else", False)])
async def test_only_the_tool_answers_as_one(listening, answers):
    async def _other(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    other = web.Application()
    other.add_routes([web.get("/api/status", _other)])
    runner = web.AppRunner(other)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        async with asyncio.timeout(30), FakeBrowser() as tool:
            port = runner.addresses[0][1] if listening == "something else" else tool.port
            if listening == "nothing":
                await tool.stop()

            assert await LocalBrowserLink.answers(port) is answers
    finally:
        await runner.cleanup()


async def test_a_refused_command_carries_the_tools_words_and_a_silent_one_times_out():
    async with asyncio.timeout(30), FakeBrowser() as tool:
        tool.failures["navigate"] = "Navigation failed: net::ERR_UNSAFE_PORT"
        tool.holds["reload"] = asyncio.Event()
        link = await LocalBrowserLink.open(tool.port)
        try:
            with pytest.raises(BrowserCommandError, match="ERR_UNSAFE_PORT"):
                await link.command("navigate", url="http://127.0.0.1:1/")
            with pytest.raises(BrowserCommandError, match="did not answer within 0.2 seconds"):
                await link.command("reload", timeout=0.2)
        finally:
            await link.close()
