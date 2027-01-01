"""The model server of the upgrade test: the scripted mock behind a bearer key check, so a wrong key fails a call."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import uvicorn
from starlette.responses import JSONResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests._support.mock_llm import Rule, ScriptRegistry, build_app  # noqa: E402

MODEL = "upgrade-model"
CHAT_KEY = "upgrade-plain-chat-key-5c1a"
RESPONSES_KEY = "upgrade-plain-responses-key-9d2e"
EMBED_KEY = "upgrade-plain-embed-key-3b7f"


class SeesImage(Rule):
    """A request that still carries the picture: the stored attachment was read back."""

    def matches(self, req: dict) -> bool:
        return any(
            part.get("type") == "image_url"
            for message in req.get("messages", []) if isinstance(message.get("content"), list)
            for part in message["content"]
        )


def _calls(marker: str, tool: str, **args) -> Rule:
    return Rule(when_last_user_contains=marker, when_tool_offered=tool, emit_tool=tool, emit_args=args)


RULES = [
    Rule(when_tool_result=True, emit_text="SEED-FINISHED"),
    _calls("SEED-ASK", "system__ask_user", prompt="Which colour?"),
    _calls("SEED-APPROVAL", "system__list_artifact_storage_providers"),
    _calls("SEED-KEPT", "system__get_agent", id="upgrade-agent"),
    _calls("SEED-GATE", "system__list_object_store_providers"),
    SeesImage(emit_text="SEED-SAW-IMAGE"),
    Rule(emit_text="SEED-DONE"),
]


def keyed(app):
    allowed = {f"Bearer {key}".encode() for key in (CHAT_KEY, RESPONSES_KEY, EMBED_KEY)}

    async def checked(scope, receive, send):
        if scope["type"] == "http" and dict(scope["headers"]).get(b"authorization") not in allowed:
            await JSONResponse({"error": {"message": "wrong key"}}, status_code=401)(scope, receive, send)
            return
        await app(scope, receive, send)

    return checked


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--port", type=int, default=8899)
    registry = ScriptRegistry()
    registry.register(MODEL, RULES)
    uvicorn.run(keyed(build_app(registry)), host="127.0.0.1", port=args.parse_args().port, log_level="warning")
