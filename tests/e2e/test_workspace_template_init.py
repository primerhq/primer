"""E2E: a new local workspace runs the template's init commands with its env and files, plus the overrides."""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx
import pytest

from tests._support.workspace_rows import Made, made_template

_SPECIAL = "sp::dollar=$VAR::brace={a}::quote=\"::apos='::backslash=\\\\::tab=\t"


def _write(path: str, text: str, mode: str = "w") -> str:
    return f"python -c \"open('{path}','{mode}').write('{text}')\""


def _dump_env(path: str, expression: str) -> str:
    return f"python -c \"import os; open('{path}','w').write({expression})\""


_DUMP_MARKER = _dump_env("marker.txt", "os.environ['MARKER']")
_DUMP_MERGE = _dump_env(
    "env.txt",
    "'A=' + os.environ.get('A_KEY','') + ' B=' + os.environ.get('B_KEY','') + ' C=' + os.environ.get('C_KEY','')",
)


def _inline(path: str, content: str) -> dict:
    return {"path": path, "source": {"kind": "inline", "content": content}}


@dataclass(frozen=True)
class Init:
    id: str
    template: dict
    files: dict[str, str] = field(default_factory=dict)  # what the workspace holds afterwards
    overrides: dict | None = None


INITS = [
    Init("command-runs", {"init_commands": [_write("init_marker.txt", "init-was-here")]},
         {"init_marker.txt": "init-was-here"}),
    Init("template-env-reaches-it", {"env": {"MARKER": "from-template"}, "init_commands": [_DUMP_MARKER]},
         {"marker.txt": "from-template"}),
    Init("override-env-wins", {"env": {"MARKER": "from-template"}, "init_commands": [_DUMP_MARKER]},
         {"marker.txt": "from-override"}, {"env": {"MARKER": "from-override"}}),
    Init("override-env-merges", {"env": {"A_KEY": "tA", "B_KEY": "tB"}, "init_commands": [_DUMP_MERGE]},
         {"env.txt": "A=tA B=oB C=oC"}, {"env": {"B_KEY": "oB", "C_KEY": "oC"}}),
    Init("env-with-shell-characters", {"env": {"MARKER": _SPECIAL}, "init_commands": [_DUMP_MARKER]},
         {"marker.txt": _SPECIAL}),
    Init("env-with-both-quotes", {"env": {"MARKER": "a\"b'c"}, "init_commands": [_DUMP_MARKER]},
         {"marker.txt": "a\"b'c"}),
    Init("override-commands-add-to-the-template", {"init_commands": [_write("t.txt", "from-template")]},
         {"t.txt": "from-template", "o.txt": "from-override"}, {"init_commands": [_write("o.txt", "from-override")]}),
    Init("empty-overrides-keep-the-template", {"init_commands": [_write("marker.txt", "kept")]},
         {"marker.txt": "kept"}, {"env": {}, "files": [], "init_commands": []}),
    Init("commands-run-in-order",
         {"init_commands": [_write("order.txt", f"line-{n}\\n", "a") for n in range(1, 6)]},
         {"order.txt": "".join(f"line-{n}\n" for n in range(1, 6))}),
    Init("fifty-commands", {"init_commands": [_write(f"m{n:02d}.txt", f"{n:02d}") for n in range(50)]},
         {f"m{n:02d}.txt": f"{n:02d}" for n in range(50)}),
    Init("template-and-override-files", {"files": [_inline("from-template.txt", "from-template")]},
         {"from-template.txt": "from-template", "from-overrides.txt": "from-overrides"},
         {"files": [_inline("from-overrides.txt", "from-overrides")]}),
    Init("stderr-only-is-fine",
         {"init_commands": ["python -c \"import sys; sys.stderr.write('noise on stderr\\n'); sys.exit(0)\""]}),
    Init("megabyte-of-stdout-is-fine", {"init_commands": ["python -c \"print('x' * 1100000, end='')\""]}),
    Init("thirty-seconds-is-within-the-limit", {"init_commands": ["python -c \"import time; time.sleep(30)\""]}),
]


@pytest.mark.parametrize("row", INITS, ids=lambda row: row.id)
async def test_a_workspace_is_set_up_as_its_template_says(
    client: httpx.AsyncClient, shared_client: httpx.Client, tmp_path, row: Init,
) -> None:
    with made_template(shared_client, tmp_path, **row.template) as (provider_id, template_id):
        body = {"template_id": template_id}
        if row.overrides is not None:
            body["overrides"] = row.overrides
        ws = await client.post("/v1/workspaces", json=body, timeout=120.0)
        assert ws.status_code == 201, ws.text[:500]
        box = Made(provider_id, template_id, ws.json()["id"], tmp_path)
        try:
            for path, expected in row.files.items():
                read = await client.get(f"{box.files}/read", params={"path": path})
                assert read.status_code == 200, f"{path}: {read.text}"
                assert read.json()["content"].replace("\r\n", "\n") == expected, path
        finally:
            await client.delete(box.url)


async def test_a_failing_init_command_leaves_no_workspace(
    client: httpx.AsyncClient, shared_client: httpx.Client, tmp_path,
) -> None:
    with made_template(shared_client, tmp_path, init_commands=["exit 1"]) as (_, template_id):
        r = await client.post("/v1/workspaces", json={"template_id": template_id})

        assert r.status_code == 400, r.text
        assert r.json()["type"] == "/errors/bad-request"
        assert "init command failed (rc=1)" in r.text
        found = await client.post("/v1/workspaces/find", json={
            "predicate": {"kind": "predicate", "op": "=", "left": {"kind": "field", "name": "template_id"},
                          "right": {"kind": "value", "value": template_id}},
            "page": {"kind": "offset", "offset": 0, "length": 50},
        })
        assert found.status_code == 200, found.text
        assert found.json()["items"] == []
