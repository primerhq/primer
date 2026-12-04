"""Docs for the ``setup`` toolset: first-run setup state and actions.

Written from the handlers in ``primer/api/routers/setup.py``: the seed pass
reports its failures in-band instead of aborting, the agent reset preserves
each agent's model profile, and the two live setup predicates make real
round-trips.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_setup_state": ToolDoc(
        purpose=(
            "Evaluate the six first-run setup predicates live and report "
            "which are complete: the LLM provider responds, a model profile "
            "is registered, the default workspace is reachable, the primer "
            "and builder agents are seeded, and the system collection "
            "exists."
        ),
        when=(
            "Use when you need to see exactly what first-run setup still "
            "lacks and why, before running setup__seed_now to fix it. The "
            "two live predicates make a real round-trip, so the call can be "
            "slow when the provider or the workspace is down."
        ),
        returns=(
            "`{complete, missing, predicates}`: predicates is one "
            "`{key, label, ok, live, detail}` entry per predicate in a fixed "
            "order, with detail naming what is missing (credentials "
            "redacted) when it is not ok; missing lists the keys that are "
            "not ok."
        ),
        errors=(
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="a live predicate round-trips the LLM provider or the workspace and the dispatch timed out; retry",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the setup state; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"complete":false,"missing":["llm_provider"],'
                    '"predicates":[{"key":"llm_provider","label":"LLM provider responds",'
                    '"ok":false,"live":true,"detail":"connection refused"},'
                    '{"key":"model_profile","label":"Model profile registered",'
                    '"ok":true,"live":false,"detail":null},'
                    '{"key":"default_workspace","label":"Default workspace reachable",'
                    '"ok":true,"live":true,"detail":null},'
                    '{"key":"primer_agent","label":"Primer agent seeded",'
                    '"ok":true,"live":false,"detail":null},'
                    '{"key":"builder_agent","label":"Builder agent seeded",'
                    '"ok":true,"live":false,"detail":null},'
                    '{"key":"system_collection","label":"System collection exists",'
                    '"ok":true,"live":false,"detail":null}]}'
                ),
            ),
            ToolExample(
                args={},
                returns="error route-tool-timeout: generated REST dispatch timed out",
            ),
        ),
    ),
    "seed_now": ToolDoc(
        purpose=(
            "Run the first-run ensure pass now: create whatever is missing "
            "(the default workspace, the seeded agents, the system "
            "collection, the built-in toolsets) and report the resulting "
            "setup state."
        ),
        when=(
            "Use when first-run setup is incomplete and you want it finished "
            "immediately rather than waiting for the next boot pass. It is "
            "idempotent: existing rows are skipped, not rewritten."
        ),
        returns=(
            "`{created, skipped, errors, setup_complete, setup_missing}`: the "
            "names created and skipped this run, per-item failures "
            "(credentials redacted) reported in-band instead of aborting, "
            "and the six-predicate state afterwards."
        ),
        errors=(
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the pass touches many rows and external providers and the dispatch timed out; retry",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure inside the ensure pass; read the errors list for per-item detail",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"created":["primer","builder","planner","explorer","tool-runner"],'
                    '"skipped":["default-workspace"],"errors":[],'
                    '"setup_complete":true,"setup_missing":[]}'
                ),
            ),
            ToolExample(
                args={},
                returns="error route-tool-timeout: generated REST dispatch timed out",
            ),
        ),
    ),
    "reset_agents": ToolDoc(
        purpose=(
            "Restore the default prompt, tools and description of every "
            "seeded agent, preserving the model profile each one runs under."
        ),
        when=(
            "Use when a seeded agent has drifted from its defaults and the "
            "operator wants the stock definitions back. It overwrites "
            "exactly the seeded roster and nothing else; other agents are "
            "untouched."
        ),
        returns="`{reset: [...]}`: the ids of the agents that were reset.",
        errors=(
            ToolErrorDoc(
                type="unavailable",
                meaning="no model profile exists yet; finish first-run setup first",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "an agent kept changing while it was being reset "
                    "(a share or edit landed mid-reset after the fenced "
                    "retries); try again"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while writing the agents; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns='{"reset":["primer","builder","planner","explorer","tool-runner"]}',
            ),
            ToolExample(
                args={},
                returns=(
                    "error unavailable: cannot reset the seeded agents: no model "
                    "profile exists (finish first-run setup first)"
                ),
            ),
        ),
    ),
}
