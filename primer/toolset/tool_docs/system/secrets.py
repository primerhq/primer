"""The ``system`` toolset's secret area: the four curated secret tools (task 1.3).

``list_secrets``, ``create_secret``, ``update_secret`` and ``delete_secret``.
The value is write-only (a plaintext write is sealed before storage and no
read of any kind returns it, only the mask and the fingerprint), so the row's
read operations are the REST router's generated route tools (``secrets__get``,
``secrets__find``), which the ``secrets`` module documents. Each doc is
written from the handler (``_crud_tools_for`` in
``primer/toolset/_system_crud.py`` with the secret pre-write checks from
``primer/secret/checks.py``): the returns and the error types are what the
handler really answers, and the example args validate against the tool's
args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "list_secrets": ToolDoc(
        purpose=(
            "List the secret rows the caller may read, as a page object "
            "(an admin lists every row; everyone else lists what they own, "
            "are granted or hold public)."
        ),
        when=(
            "Use when you need to browse or paginate the secrets visible to "
            "the caller; for one known id use ``secrets__get``, for a "
            "predicate ``secrets__find``, and for a write the sibling tools "
            "here."
        ),
        returns=(
            "`{kind, items, length, total}`: a page of secret rows, each "
            "carrying ``name``, ``description``, ``value`` as the mask "
            "``\"***\"``, ``fingerprint``, ``last_used_at``, ``created_at`` "
            "and ``updated_at``; the value itself never comes back."
        ),
        examples=(
            ToolExample(
                args={"offset": 0, "limit": 20, "order_by": ["name:asc"]},
                returns=(
                    '{"kind":"offset","items":[{"id":"secret-1","name":"deploy_key",'
                    '"value":"***","fingerprint":"9f86d081"}],"length":1,"total":1}'
                ),
            ),
        ),
    ),
    "create_secret": ToolDoc(
        purpose=(
            "Create a new secret from the full ``entity`` body; the "
            "plaintext ``value`` is sealed by the platform before storage, "
            "so no read of any kind returns it."
        ),
        when=(
            "Use when adding a secret a run should reference as "
            "`${secret:NAME}`; the ``id`` must be unique and the ``name`` is "
            "unique across the install. To change an existing row use "
            "``update_secret``, to read a row back (masked) ``secrets__get``."
        ),
        returns=(
            "the stored row with ``value`` masked to ``\"***\"`` and the "
            "new ``fingerprint`` (the first 8 hex of the value's SHA-256)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is malformed (a ``name`` outside letters, digits "
                    "and underscores, or a missing field), the ``value`` "
                    "carries the mask a read served, or the value is already sealed"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the ``id`` or the ``name`` another row already holds",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "secret-1",
                        "name": "deploy_key",
                        "description": "Deploy key for the CI runner",
                        "value": "sk-9f86d081",
                    }
                },
                returns='{"id":"secret-1","name":"deploy_key","value":"***","fingerprint":"14966595"}',
            ),
        ),
    ),
    "update_secret": ToolDoc(
        purpose=(
            "Replace an existing secret in full (``id`` plus the complete "
            "``entity``, not a patch); a new plaintext ``value`` is sealed, "
            "and sending back the served mask keeps the stored value."
        ),
        when=(
            "Use when overwriting a row; the body ``id`` must equal the path "
            "``id``. Sending the mask ``\"***\"`` back in place of the value "
            "keeps the stored value unchanged. To add a row use "
            "``create_secret``."
        ),
        returns=(
            "the updated row with ``value`` masked to ``\"***\"`` and the "
            "``fingerprint`` of the value now stored."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the path and body ids disagree, a writer moved the row "
                    "meanwhile, or the ``name`` another row holds"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is malformed, or the ``value`` is sealed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "secret-1",
                    "entity": {
                        "id": "secret-1",
                        "name": "deploy_key",
                        "description": "Deploy key for the CI runner (rotated)",
                        "value": "sk-8d4b2e77",
                    },
                },
                returns='{"id":"secret-1","name":"deploy_key","value":"***","fingerprint":"e30c00bd"}',
            ),
        ),
    ),
    "delete_secret": ToolDoc(
        purpose="Delete a secret row by its ``id``.",
        when=(
            "Use when removing a secret you own; runs that still reference "
            "it by placeholder stop resolving it. To change the row instead "
            "use ``update_secret``."
        ),
        returns="`{deleted, id}`: the confirmation and the id that went.",
        examples=(
            ToolExample(
                args={"id": "secret-1"},
                returns='{"deleted":true,"id":"secret-1"}',
            ),
        ),
    ),
}
