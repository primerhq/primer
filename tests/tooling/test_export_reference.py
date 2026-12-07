"""Tests for scripts/docs/export_reference.py (docs revamp, task P1)."""

from __future__ import annotations

import typer

import click
import pytest
import yaml

from primer.api.config import AppConfig
from primer.cli import app
from scripts.docs.export_reference import (
    _public,
    env_name,
    render_api_pages,
    render_cli_page,
    render_config_page,
    render_tool_pages,
)


def _board_id(n: int, suffix: str = "") -> str:
    """A board ticket id shape for a test input.

    The numbers are synthetic; the export only needs the shape (01a plus
    five hex digits, optional -dddd suffix), and the ids are stripped, so
    the expected outputs never depend on their values.
    """
    return "01a" + format(n, "05x") + suffix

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


# The internal references the site's published reference pages carried
# (docs revamp P1e): board ticket ids, plan task refs, review ids, design-
# doc paths, user-approved and leader-ruling notes. Each pair is the copy as
# rendered and the copy the export must publish instead.
INTERNAL_REFERENCE_CASES = [
    pytest.param(
        f"probably do not ({_board_id(1)}): an output cap that fills the model's "
        "context window.",
        "probably do not: an output cap that fills the model's context window.",
        id="board-id-alone",
    ),
    pytest.param(
        "The caller must own the workspace (P2 Task 2, replacing the old "
        "session-rank scan): a stranger answers the missing-row text",
        "The caller must own the workspace (replacing the old session-rank "
        "scan): a stranger answers the missing-row text",
        id="task-ref-keeps-its-explanation",
    ),
    pytest.param(
        "the program must be on the allowlist and no argument may carry "
        f"shell syntax (400 otherwise). Before {_board_id(2)} (A-06) only the "
        "first token was checked and the whole string then ran through a "
        "shell.",
        "the program must be on the allowlist and no argument may carry "
        "shell syntax (400 otherwise).",
        id="change-history-sentence-dropped",
    ),
    pytest.param(
        f"Since {_board_id(3)} the workspace was renamed, so the old rows keep "
        "their name. New rows use the new name.",
        "New rows use the new name.",
        id="since-id-sentence-dropped",
    ),
    pytest.param(
        "so only on the user's first login (pivot plan P2 task 14). The "
        "session runs",
        "so only on the user's first login (pivot plan). The session runs",
        id="lowercase-task-word",
    ),
    pytest.param(
        f"Gated like a steer (G3-01 / ticket {_board_id(4, '-0001')}): the switch re-points",
        "Gated like a steer: the switch re-points",
        id="review-id-and-ticket",
    ),
    pytest.param(
        f"leaves the row PAUSED with the flag still set (ticket {_board_id(5)}; an "
        "autonomous session whose turn ends it still ends).",
        "leaves the row PAUSED with the flag still set (an autonomous session "
        "whose turn ends it still ends).",
        id="ticket-keeps-its-explanation",
    ),
    pytest.param(
        "the one path the ``pause_workspace_session`` tool takes too "
        f"(ticket {_board_id(6, '-0002')}).",
        "the one path the ``pause_workspace_session`` tool takes too.",
        id="ticket-alone",
    ),
    pytest.param(
        f"the pending response served. {_board_id(7)}: the field carries a unique index",
        "the pending response served. The field carries a unique index",
        id="sentence-leading-id",
    ),
    pytest.param(
        "(the lookup always missed, so every fan-out node showed \"pending\" "
        f"forever regardless of its real status - {_board_id(8)} item 1). "
        "Resolution mirrors",
        "(the lookup always missed, so every fan-out node showed \"pending\" "
        "forever regardless of its real status). Resolution mirrors",
        id="board-id-with-item",
    ),
    pytest.param("Size caps answer 413 (FS-04)", "Size caps answer 413",
                 id="review-id-alone"),
    pytest.param("could make their browser begin one (GS-39).",
                 "could make their browser begin one.", id="gs-review-id"),
    pytest.param("and a user's does not (A-20).", "and a user's does not.",
                 id="a20-review-id"),
    pytest.param("with ``files_hidden: true`` (A-22). Admins get the full tree",
                 "with ``files_hidden: true``. Admins get the full tree",
                 id="a22-review-id"),
    pytest.param(
        "Ends only the caller's own session (SEC-05, declared rule): the "
        "user's other sessions",
        "Ends only the caller's own session (declared rule): the user's other "
        "sessions",
        id="review-id-keeps-its-explanation",
    ),
    pytest.param(
        "Phase 3 stage 7a (docs/superpowers/2026-08-29-phase3-execution-"
        f"topology-design.md, {_board_id(9)}, user-approved). Standalone non-gated "
        "agent batches are implemented with this boundary:",
        "Phase 3 stage 7a. Standalone non-gated agent batches are implemented "
        "with this boundary:",
        id="design-doc-path",
    ),
    pytest.param(
        f"Phase 3 stage 7a ({_board_id(9)}) pool-class separation (leader ruling C: "
        "'build the minimal form into 7a's first cut'). None (default) = no "
        "reservation;",
        "Phase 3 stage 7a pool-class separation. None (default) = no "
        "reservation;",
        id="leader-ruling",
    ),
    pytest.param(
        "What this process should do: 'api' / 'worker' / 'api+worker'. See "
        "docs/superpowers/specs/2026-05-10-background-execution-scheduler-"
        "design.md.",
        "What this process should do: 'api' / 'worker' / 'api+worker'.",
        id="see-design-doc-sentence",
    ),
    pytest.param(
        "0 is the kill switch: no new segment is started; existing segments "
        "are always read. See docs/superpowers/specs/2026-11-02-segmented-"
        "session-log-design.md.",
        "0 is the kill switch: no new segment is started; existing segments "
        "are always read.",
        id="see-design-doc-sentence-2",
    ),
    pytest.param(
        "Access (P2 Task 3): a pause is a full act in the session",
        "Access: a pause is a full act in the session",
        id="task-ref-keeps-its-colon",
    ),
    pytest.param(
        "Delegates to :func:`x.cancel_session`.",
        "Delegates to `x.cancel_session`.",
        id="role-becomes-code-span",
    ),
    pytest.param(
        "is always a non-restricted, authenticated :class:`User` - reading it",
        "is always a non-restricted, authenticated `User` - reading it",
        id="class-role",
    ),
    pytest.param(
        "builds an AND-joined predicate and dispatches to :meth:`Storage.find`.",
        "builds an AND-joined predicate and dispatches to `Storage.find`.",
        id="meth-role",
    ),
    pytest.param(
        "the tool's resume hook IS called with a :class:`YieldCancelled` payload",
        "the tool's resume hook IS called with a `YieldCancelled` payload",
        id="class-role-mid-sentence",
    ),
    pytest.param(
        "Rewrites the name on the on-disk :class:`~primer.model.SessionInfo` row",
        "Rewrites the name on the on-disk `primer.model.SessionInfo` row",
        id="role-keeps-the-dotted-path",
    ),
    pytest.param(
        "Parent directories are created on demand at initialize() time.",
        "Parent directories are created on demand at initialize() time.",
        id="literal-call-parens-1",
    ),
    pytest.param(
        "the lifespan raises and the process exits (``storage_provider."
        "initialize()`` is unconditional)",
        "the lifespan raises and the process exits (``storage_provider."
        "initialize()`` is unconditional)",
        id="literal-call-parens-2",
    ),
    pytest.param(
        "so a naive CRUD .get() returns 404 for them",
        "so a naive CRUD.get() returns 404 for them",
        id="literal-call-parens-3",
    ),
    pytest.param(
        "Renamed from 'schema' to avoid shadowing Pydantic's BaseModel.schema().",
        "Renamed from 'schema' to avoid shadowing Pydantic's BaseModel.schema().",
        id="literal-call-parens-4",
    ),
    pytest.param(
        "List sessions across workspaces, optionally filtered.  Per spec "
        "\u00a711.2. When no filter query param is given",
        "List sessions across workspaces, optionally filtered. When no filter "
        "query param is given",
        id="per-spec-sentence",
    ),
    pytest.param(
        "the text format is a scrape target, not a UI API "
        "(12-s7-design.md section 6). Values are this process's own "
        "instruments",
        "the text format is a scrape target, not a UI API. Values are this "
        "process's own instruments",
        id="design-doc-paren",
    ),
    pytest.param(
        "Pure derivation (12-s7-design.md section 6): no trace system, no "
        "new write path.",
        "Pure derivation: no trace system, no new write path.",
        id="design-doc-paren-keeps-its-colon",
    ),
    pytest.param(
        "so the retry answers ``recorded`` and redelivers nothing (W57c)",
        "so the retry answers ``recorded`` and redelivers nothing",
        id="work-item-tag",
    ),
    pytest.param(
        "distinct from cancel-session (\u00a79.2 of the spec): the tool's "
        "resume hook IS called",
        "distinct from cancel-session: the tool's resume hook IS called",
        id="section-paren",
    ),
    pytest.param(
        "Gated like a steer (studio-agents-interact \u00a74.4): the switch "
        "re-points",
        "Gated like a steer: the switch re-points",
        id="named-section-paren",
    ),
    pytest.param(
        "fail loudly on a mismatch (Task 14 stage 1). Costs one full parse "
        "per read",
        "fail loudly on a mismatch. Costs one full parse per read",
        id="task-stage-paren",
    ),
    pytest.param(
        "Commit the pending documents of a writable collection and push "
        "them (spec 3.4). A read-only collection is refused 403",
        "Commit the pending documents of a writable collection and push "
        "them. A read-only collection is refused 403",
        id="spec-number-paren",
    ),
    pytest.param(
        "the live client toolset (S3 spec section 4). ``attached_seq`` is "
        "the replay cursor",
        "the live client toolset. ``attached_seq`` is the replay cursor",
        id="s-plan-spec-section-paren",
    ),
    pytest.param(
        "the same per-token rate-limit bucket as the POST (S6 section 4), "
        "so a caller that received a burst",
        "the same per-token rate-limit bucket as the POST, so a caller "
        "that received a burst",
        id="s-plan-section-paren",
    ),
    pytest.param(
        "an account, handing over what it owned (access-control Phase 6 "
        "Task 1).  The sequence is idempotent",
        "an account, handing over what it owned. The sequence is "
        "idempotent",
        id="access-control-phase-task-paren",
    ),
    pytest.param(
        "only the sessions of workspaces they read (access-control P2 "
        "Task 5): the filter is part of the query",
        "only the sessions of workspaces they read: the filter is part "
        "of the query",
        id="access-control-p-task-paren",
    ),
    pytest.param(
        "and index it.  S2: the old asynchronous bootstrap pipeline is "
        "gone. Enabling runs the pipeline",
        "and index it. The old asynchronous bootstrap pipeline is gone. "
        "Enabling runs the pipeline",
        id="s-plan-label-recapitalised",
    ),
    pytest.param(
        "none of them are read, so none can come back here. The child env "
        "is Task 5's scrubbed child_env (controller ruling).",
        "none of them are read, so none can come back here.",
        id="plan-task-sentence-dropped",
    ),
    pytest.param(
        "whatever an approval's spec admits stays",
        "whatever an approval's spec admits stays",
        id="prose-spec-kept-1",
    ),
    pytest.param(
        "the gate's stamped spec does not admit the override",
        "the gate's stamped spec does not admit the override",
        id="prose-spec-kept-2",
    ),
]


@pytest.mark.parametrize(("source", "published"), INTERNAL_REFERENCE_CASES)
def test_the_export_publishes_no_internal_references(source, published):
    assert _public(source) == published


def test_the_export_keeps_legitimate_text():
    # Review ids are matched only inside parentheses, so standard codes stay
    # wherever they appear, and the config page's own cross-reference does.
    for text in (
        "(UTF-8)",
        "ISO-8601 timestamps",
        "SHA-256 digest",
        "RFC 7807 problem envelope",
        "(default 30)",
        "(see tool_call_reserved_concurrency, derived when unset)",
    ):
        assert _public(text) == text
