"""The docs for the ``ssp`` toolset: the use-grant access pair of the semantic-search provider rows.

The access sub-resource is mounted on the user tier from
``primer/api/routers/infra_access.py`` with ``use_only=True``: a semantic
search provider is shared by use grants only (there are no owners and no
per-tool flags), a grantee reads the view, a stranger answers not found,
and only an admin may change the grants. The error types are the problem
slugs the dispatch answers (``primer/api/errors.py``) in the glossary's
words. Example args validate against the live ``args_schema`` at catalogue
build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_VIEW = (
    '{"owners":[],"grants":[{"user":{"id":"u_9c8b7a6d","username":"sam.okafor"},'
    '"level":"read"}],"public":false,"public_tools":[],"rev":2,"your_level":"owner"}'
)

DOCS: dict[str, ToolDoc] = {
    "get_access": ToolDoc(
        purpose="Show who may use this semantic-search provider: its use grants and your own level on it.",
        when=(
            "Use when you need to see a provider's sharing or check your own "
            "access to it; to change the sharing, use put_access."
        ),
        returns=(
            "{owners, grants, public, public_tools, rev, your_level}. A "
            "provider is shared by use grants only, so a non-admin caller "
            "sees your_level and public with owners, grants and public_tools "
            "empty and rev 0; an admin sees every grant and the current rev."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no semantic-search provider with that id, or the "
                    "caller holds no access to it: both answers read as the "
                    "same not-found"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the row",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "semantic-search-provider-3e4f5a"},
                returns=_VIEW,
            ),
            ToolExample(
                args={"entity_id": "semantic-search-provider-0b1c2d"},
                returns="error not-found: SemanticSearchProvider 'semantic-search-provider-0b1c2d' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Set who may use this semantic-search provider: replace its use grants in full.",
        when=(
            "Use when you are granting or revoking use of a provider; the "
            "body replaces the whole sharing, so read it first with "
            "get_access. Admins only: for these rows only an admin may "
            "change the grants, and a non-admin caller is refused."
        ),
        returns=(
            "the updated sharing, the same shape as get_access, with rev "
            "incremented; pass the rev you read back to guard a race."
        ),
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin; only admins change a provider's use grants",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="no semantic-search provider with that id",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the rev you passed is stale: the sharing changed after "
                    "you read it, so reload it and retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "owners is not empty, a grant is not 'read', or "
                    "public_tools is set: a provider has no owners and no "
                    "per-tool flags"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "semantic-search-provider-3e4f5a",
                    "body": {
                        "owners": [],
                        "grants": {"u_9c8b7a6d": "read"},
                        "rev": 2,
                    },
                },
                returns=(
                    '{"owners":[],"grants":[{"user":{"id":"u_9c8b7a6d","username":"sam.okafor"},'
                    '"level":"read"}],"public":false,"public_tools":[],"rev":3,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "semantic-search-provider-3e4f5a",
                    "body": {"owners": [], "grants": {"u_9c8b7a6d": "read"}, "rev": 9},
                },
                returns=(
                    "error conflict: the sharing of SemanticSearchProvider "
                    "'semantic-search-provider-3e4f5a' changed since rev 9; reload it"
                ),
            ),
        ),
    ),
}
