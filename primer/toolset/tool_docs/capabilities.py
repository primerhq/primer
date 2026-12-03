"""Docs for the ``capabilities`` toolset: what this deployment has installed.

Written from the handler in ``primer/api/routers/capabilities.py``: the
extras map is computed live from importability, and the speech flags come
from provider storage, not from the extras.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_capabilities": ToolDoc(
        purpose=(
            "Report which optional extras this deployment has installed and "
            "whether speech-to-text and text-to-speech are configured."
        ),
        when=(
            "Use when you need to know what the deployment can do before "
            "offering a feature (channel platforms, vector stores, kubernetes "
            "workspaces). The extras answer is computed live from "
            "importability, so a pip install plus restart is reflected "
            "immediately."
        ),
        returns=(
            "`{version, extras, speech}`: extras maps each extra name to "
            "`{installed, platforms}`, where platforms is a per-platform "
            "boolean map for the channels extra and null for the rest; "
            "speech is `{stt_configured, tts_configured}`, true when at "
            "least one provider row exists."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning=(
                    "an internal failure while reading the speech provider "
                    "rows; retry"
                ),
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the in-process dispatch timed out; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"version":"2.14.0","extras":{"channels":{"installed":true,'
                    '"platforms":{"slack":true,"telegram":true,"discord":false}},'
                    '"docker":{"installed":false,"platforms":null},'
                    '"huggingface":{"installed":true,"platforms":null},'
                    '"kubernetes":{"installed":false,"platforms":null},'
                    '"lance":{"installed":true,"platforms":null},'
                    '"s3":{"installed":false,"platforms":null}},'
                    '"speech":{"stt_configured":true,"tts_configured":false}}'
                ),
            ),
            ToolExample(
                args={},
                returns="error backend-error: internal error",
            ),
        ),
    ),
}
