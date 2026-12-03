"""The ``crud`` toolset's agent and graph tools carry the guards the REST routers and the system toolset carry.

``build_crud_toolset`` re-homes ``create_/update_`` for agents and graphs from the generic factory
(:func:`primer.toolset._system_crud._crud_tools_for`) under the builder's scope. The factory's default is NO guards, so a caller has
to pass them: the system toolset does (task 01a111d1, D5 phase 1), and this toolset has to as well, or a builder can create or delete
a row through a scope the system toolset's own guards do not cover. Only create and update are exposed here (no delete), so those are
the two verbs pinned.

The last test is structural: every call of the factory under ``primer/toolset`` must pass ``guards=``, so a future caller cannot
silently get the empty default.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

import primer.toolset
from primer.model.agent import Agent
from primer.model.graph import Graph
from primer.toolset.crud import build_crud_toolset
from tests._support.caller import ADMIN_CALLER

KINDS = {
    "agent": (Agent, {"id": "agent-m", "description": "managed", "model": {"profile_id": "prov--model"}}),
    "graph": (Graph, {"id": "graph-m", "description": "managed"}),
}


async def _call(toolset, name: str, **args):
    result = await toolset.call(tool_name=name, arguments=args, ctx=ADMIN_CALLER)
    try:
        body = json.loads(result.output)
    except ValueError:
        body = result.output
    return result.is_error, body


@pytest.mark.parametrize("kind", sorted(KINDS))
class TestTheBuilderToolsetWritesUnmanagedRows:
    async def test_an_unmanaged_row_is_created_and_updated_as_before(self, fake_storage_provider, kind) -> None:
        model, body = KINDS[kind]
        toolset = build_crud_toolset(storage_provider=fake_storage_provider)

        created_error, _ = await _call(toolset, f"create_{kind}", entity=body)
        updated_error, _ = await _call(toolset, f"update_{kind}", id=body["id"], entity={**body, "description": "edited"})

        assert not (created_error or updated_error)
        assert (await fake_storage_provider.get_storage(model).get(body["id"])).description == "edited"


def test_every_caller_of_the_generic_crud_factory_passes_guards() -> None:
    root = Path(primer.toolset.__file__).parent
    callers: list[str] = []
    missing: list[str] = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if getattr(func, "id", getattr(func, "attr", None)) != "_crud_tools_for":
                continue
            callers.append(f"{path.name}:{node.lineno}")
            if not any(keyword.arg == "guards" for keyword in node.keywords):
                missing.append(f"{path.name}:{node.lineno}")

    assert len(callers) >= 2, f"the scan found no callers of _crud_tools_for ({callers}); the test would pass vacuously"
    assert not missing, f"callers of _crud_tools_for that pass no guards= (the factory default is none): {missing}"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["Team-Graph", "my graph", ".."])
async def test_create_graph_refuses_non_slug_id_in_crud_and_system_toolsets(fake_storage_provider, bad_id: str) -> None:
    from primer.toolset.system import build_system_toolset

    crud_ts = build_crud_toolset(storage_provider=fake_storage_provider)
    sys_ts = build_system_toolset(storage_provider=fake_storage_provider, provider_registry=None)
    for ts in (crud_ts, sys_ts):
        is_error, answer = await _call(ts, "create_graph", entity={"id": bad_id, "description": "x"})
        assert is_error and answer["type"] == "validation-error", answer
    assert await fake_storage_provider.get_storage(Graph).get(bad_id) is None
