"""Tests for scripts/docs/export_reference.py."""

from __future__ import annotations

import json

import typer

import click
import yaml

from primer.api.app import create_app
from primer.api.config import AppConfig
from primer.cli import app
from scripts.check_growth import HISTORY
from scripts.docs.export_reference import (
    _clean,
    env_name,
    render_api_pages,
    render_cli_page,
    render_config_page,
    render_tool_pages,
)


SAMPLE = [
    {"id": "system__b", "description": "B. More.", "input_schema": {}},
    {"id": "system__a", "description": "A.", "input_schema": {}},
    {"id": "trigger__create", "description": "C.", "input_schema": {}},
]

# Shaped like trigger__create's live config field: a oneOf of four $refs,
# plus one bare $ref that resolves to no $defs entry (the name fallback).
TRIGGER_CONFIG_SCHEMA = {
    "type": "object",
    "$defs": {
        "DelayedTriggerConfig": {"type": "object"},
        "ScheduledTriggerConfig": {"type": "object"},
        "WebhookTriggerConfig": {"type": "object"},
        "ChannelTriggerConfig": {"type": "object"},
    },
    "properties": {
        "config": {
            "oneOf": [
                {"$ref": "#/$defs/DelayedTriggerConfig"},
                {"$ref": "#/$defs/ScheduledTriggerConfig"},
                {"$ref": "#/$defs/WebhookTriggerConfig"},
                {"$ref": "#/$defs/ChannelTriggerConfig"},
            ]
        },
        "limit": {"$ref": "#/$defs/Limit"},
    },
}


def parse_frontmatter(md: str) -> dict[str, str]:
    """The flat `key: value` frontmatter the export writes (values are quoted)."""
    lines = md.splitlines()
    assert lines[0] == "---"
    end = lines.index("---", 1)
    fm: dict[str, str] = {}
    for line in lines[1:end]:
        if line.startswith(" "):
            continue
        key, sep, value = line.partition(":")
        assert sep, line
        fm[key.strip()] = value.strip().strip('"')
    return fm


def frontmatter_block(md: str) -> str:
    """The raw frontmatter block, for a real YAML parse."""
    lines = md.splitlines()
    assert lines[0] == "---"
    return "\n".join(lines[1 : lines.index("---", 1)])


def test_tools_are_grouped_per_toolset_and_sorted():
    pages = render_tool_pages(SAMPLE)
    assert sorted(pages) == ["system.md", "trigger.md"]
    assert pages["system.md"].index("`system__a`") < pages["system.md"].index(
        "`system__b`"
    )


def test_every_page_has_title_and_a_description_of_seo_length():
    for md in render_tool_pages(SAMPLE).values():
        fm = parse_frontmatter(md)
        assert fm["title"] and 120 <= len(fm["description"]) <= 160


def test_env_name_uses_double_underscore_for_nesting():
    assert env_name(("db", "config", "password")) == "PRIMER_DB__CONFIG__PASSWORD"


def test_config_page_lists_every_top_level_field():
    schema = AppConfig.model_json_schema()
    page = render_config_page(schema)
    assert all(f"`PRIMER_{name.upper()}`" in page for name in schema["properties"])


def test_cli_page_names_every_command():
    page = render_cli_page(typer.main.get_command(app))
    assert "primer api" in page


def test_output_has_no_em_or_en_dash():
    # The API docstrings also write an em dash as a space-delimited double
    # hyphen; the site pipeline would turn that into an en dash, so a
    # standalone `--` must come out as a single hyphen.
    doc = {
        "paths": {
            "/v1/a": {
                "get": {
                    "tags": ["a"],
                    "summary": "List \u2014 the rows.",
                    "description": "More \u2013 detail. -- and more.",
                    "parameters": [
                        {
                            "name": "q",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                            "description": "A \u2014 filter.",
                        }
                    ],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
        "components": {"schemas": {}},
    }
    for md in [
        *render_tool_pages(SAMPLE).values(),
        render_config_page(AppConfig.model_json_schema()),
        render_cli_page(typer.main.get_command(app)),
        *render_api_pages(doc).values(),
    ]:
        assert "\u2014" not in md and "\u2013" not in md
        assert " -- " not in md


def test_every_title_is_21_to_51_chars():
    # The site renders "<title> | Primer" (a 9-char suffix); the built
    # title must be 30 to 60 chars, so a frontmatter title must be 21 to 51.
    pages = render_tool_pages(
        [
            {"id": "mcp__a", "description": "A.", "input_schema": {}},
            {
                "id": "artifact_storage_providers__b",
                "description": "B.",
                "input_schema": {},
            },
        ]
    )
    for md in pages.values():
        assert 21 <= len(parse_frontmatter(md)["title"]) <= 51
    for md in (
        render_config_page(AppConfig.model_json_schema()),
        render_cli_page(typer.main.get_command(app)),
    ):
        assert 21 <= len(parse_frontmatter(md)["title"]) <= 51


def test_a_union_of_refs_names_the_referenced_models():
    page = render_tool_pages(
        [
            {
                "id": "trigger__create",
                "description": "Create a trigger.",
                "input_schema": TRIGGER_CONFIG_SCHEMA,
            }
        ]
    )["trigger.md"]
    assert (
        "DelayedTriggerConfig \\| ScheduledTriggerConfig \\| "
        "WebhookTriggerConfig \\| ChannelTriggerConfig" in page
    )
    assert "| `limit` | Limit |" in page


def test_the_tool_count_is_singular_for_one_tool():
    one = parse_frontmatter(
        render_tool_pages([{"id": "mcp__a", "description": "A.", "input_schema": {}}])[
            "mcp.md"
        ]
    )["description"]
    two = parse_frontmatter(
        render_tool_pages(
            [
                {"id": "mcp__a", "description": "A.", "input_schema": {}},
                {"id": "mcp__b", "description": "B.", "input_schema": {}},
            ]
        )["mcp.md"]
    )["description"]
    assert "The 1 tool of the" in one
    assert "All 2 tools of the" in two
    assert 120 <= len(one) <= 160 and 120 <= len(two) <= 160


# A shaped OpenAPI document: two tagged operations on one path, an
# untagged operation, and a components block the $refs resolve into.
API_SAMPLE = {
    "paths": {
        "/v1/agents": {
            "get": {
                "tags": ["agents"],
                "summary": "List agents.",
                "description": "List the agents you may read.",
                "parameters": [
                    {
                        "name": "limit",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "integer"},
                        "description": "Page size.",
                    }
                ],
                "responses": {
                    "200": {
                        "description": "ok",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/AgentsPage"}
                            }
                        },
                    }
                },
            },
            "post": {
                "tags": ["agents"],
                "summary": "Create agent.",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/AgentCreate"}
                        }
                    }
                },
                "responses": {
                    "201": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/Agent"}
                            }
                        }
                    }
                },
            },
        },
        "/v1/health": {"get": {"summary": "Health."}},
    },
    "components": {
        "schemas": {
            "AgentsPage": {"type": "object"},
            "AgentCreate": {"type": "object"},
            "Agent": {"type": "object"},
        }
    },
}


def test_api_pages_are_grouped_per_tag_with_untagged_last():
    pages = render_api_pages(API_SAMPLE)
    assert sorted(pages) == ["agents.md", "other.md"]
    agents = pages["agents.md"]
    assert "`GET /v1/agents`" in agents and "`POST /v1/agents`" in agents
    assert "AgentsPage" in agents and "AgentCreate" in agents
    other = pages["other.md"]
    assert "`GET /v1/health`" in other
    assert "/v1/health" not in agents
    assert yaml.safe_load(frontmatter_block(agents))["sidebar"]["order"] == 1
    assert yaml.safe_load(frontmatter_block(other))["sidebar"]["order"] == 2


def test_api_titles_and_descriptions_fit_the_site_window_for_short_and_long_tags():
    doc = {
        "paths": {
            f"/v1/{tag}": {"get": {"tags": [tag], "summary": "S."}}
            for tag in ("db", "artifact-storage-providers", "x" * 60)
        },
        "components": {"schemas": {}},
    }
    for md in render_api_pages(doc).values():
        fm = yaml.safe_load(frontmatter_block(md))
        assert 21 <= len(fm["title"]) <= 51
        assert 120 <= len(fm["description"]) <= 160


def test_a_colon_in_a_title_stays_valid_yaml():
    for page in (
        render_config_page(AppConfig.model_json_schema()),
        render_cli_page(typer.main.get_command(app)),
    ):
        fm = yaml.safe_load(frontmatter_block(page))
        assert ":" in fm["title"]


def test_cli_flags_come_out_in_backticks():
    @click.command()
    @click.option("--force", is_flag=True, help="Re-run.")
    def bootstrap():
        """Run first-time bootstrap. Idempotent; --force re-runs it."""

    page = render_cli_page(bootstrap)
    assert "`--force`" in page
    assert page.count("--force") == page.count("`--force`")
    # A flag inside a parenthetical is prose too, not a glued-on token.
    doc = {
        "paths": {
            "/v1/commits": {
                "get": {
                    "tags": ["commits"],
                    "summary": "List commits.",
                    "parameters": [
                        {
                            "name": "with_files",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "boolean"},
                            "description": (
                                "Off by default. On the local backend it costs no extra "
                                "git process (--numstat rides the same git log)."
                            ),
                        }
                    ],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
        "components": {"schemas": {}},
    }
    api = render_api_pages(doc)["commits.md"]
    assert "`--numstat`" in api
    assert api.count("--numstat") == api.count("`--numstat`")


def test_unions_in_body_and_response_lists_carry_no_pipe_escape():
    # The request body and the response list are emitted as a paragraph
    # and a bulleted list, not table rows, so a union's `|` stays a plain
    # pipe (a table escape would render literally inside the code span).
    doc = {
        "paths": {
            "/v1/pages": {
                "post": {
                    "tags": ["pages"],
                    "summary": "P.",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/PageCreate"}
                            }
                        }
                    },
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "oneOf": [
                                            {"$ref": "#/components/schemas/OffsetPage"},
                                            {"$ref": "#/components/schemas/CursorPage"},
                                        ]
                                    }
                                }
                            }
                        }
                    },
                }
            }
        },
        "components": {
            "schemas": {
                "PageCreate": {"type": "object"},
                "OffsetPage": {"type": "object"},
                "CursorPage": {"type": "object"},
            }
        },
    }
    md = render_api_pages(doc)["pages.md"]
    assert "`PageCreate` (application/json)" in md
    assert "- `200`: `OffsetPage | CursorPage`" in md
    assert "\\|" not in md


def test_main_writes_no_openapi_document(tmp_path, monkeypatch):
    # The site no longer reads src/reference/openapi.json (starlight-openapi
    # dropped), so the export fetches the document for the api pages and
    # leaves it out of the site checkout.
    import scripts.docs.export_reference as export

    class Response:
        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

        def raise_for_status(self):
            pass

    class Client:
        def __init__(self, base_url, timeout):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, path, headers=None):
            if path == "/v1/openapi.json":
                return Response(API_SAMPLE)
            return Response({"items": SAMPLE})

    monkeypatch.setattr(export.httpx, "Client", Client)
    assert export.main(["--server", "http://pinned", "--site", str(tmp_path)]) == 0
    reference = tmp_path / "src" / "content" / "docs" / "docs" / "reference"
    assert (reference / "api" / "agents.md").is_file()
    assert (reference / "api" / "other.md").is_file()
    assert (reference / "tools" / "system.md").is_file()
    assert not (tmp_path / "src" / "reference").exists()


def test_a_role_becomes_a_code_span():
    assert _clean("Rewrites the on-disk :class:`~primer.model.SessionInfo` row.") == (
        "Rewrites the on-disk `primer.model.SessionInfo` row."
    )


def test_public_texts_name_no_ticket_spec_or_plan():
    """The site, the console and every API client show these descriptions exactly as the code has them."""
    public = json.dumps([create_app(AppConfig()).openapi(), AppConfig.model_json_schema()], indent=1, ensure_ascii=False)
    lines = public.replace("\\n", "\n").splitlines()
    assert [line for line in lines if "RFC" not in line and HISTORY.search(line)] == []
