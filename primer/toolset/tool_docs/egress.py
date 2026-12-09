"""The docs for the ``egress`` toolset: the egress allowlist setting's read and write (the twins of GET / PUT /v1/egress_policy).

Each doc is written from the routes in ``primer/api/routers/egress.py``
and what they call: a success is the route's JSON response body, and a
failure is the route's problem answer, named by the slug of its error
type.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_policy": ToolDoc(
        purpose=(
            "Read the egress allowlist setting: the stored list of internal "
            "targets the agent web tools may reach."
        ),
        when=(
            "Use when you need the stored half of the egress allowlist, or "
            "before ``egress__put_policy``; both the read and the write are "
            "admin-only."
        ),
        returns=(
            "the answer: `{allow, baseline}`; `allow` is the stored "
            "list (each entry a CIDR, a single IP or an exact host "
            "name), an empty list until a put stores one; `baseline` "
            "is the env baseline (`AppConfig.egress_allow`), "
            "read-only and not changeable by the routes."
        ),
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin (the setting is admin-only)",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="the server failed internally while reading the row",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"allow":["100.64.0.0/10","registry.internal"],"baseline":[]}'
                ),
            ),
            ToolExample(
                args={},
                returns=(
                    "error forbidden: the caller is not an admin (the "
                    "setting is admin-only)"
                ),
            ),
        ),
    ),
    "put_policy": ToolDoc(
        purpose=(
            "Replace the egress allowlist setting: the stored list of "
            "internal targets the agent web tools may reach."
        ),
        when=(
            "Use when you are asked to allow (or disallow) internal "
            "addresses for the agent web tools (``http_request``, "
            "``web_fetch``'s local adapter, ``download``) without a "
            "restart. Send ``allow`` as the whole new list (each entry a "
            "CIDR, a single IP or an exact host name). The env baseline "
            "(``AppConfig.egress_allow``) is the read-only half: the "
            "answer carries it as ``baseline``; the write only replaces "
            "the stored list. Admin role. This write applies the new "
            "list in its own process at once; the other server processes "
            "pick it up within their 5 second refresh."
        ),
        returns=(
            "the answer: `{allow, baseline}` with the new stored "
            "list and the env baseline."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "an entry is not a CIDR, an IP address or a host name, "
                    "or it is under the metadata floor (it covers "
                    "169.254.0.0/16 or fe80::/10, its IPv4-mapped forms "
                    "included, or it is a metadata host name); the message "
                    "names it and nothing is stored"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin (the write side is admin-only)",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="the server failed internally while writing the row",
            ),
        ),
        examples=(
            ToolExample(
                args={"body": {"allow": ["100.64.0.0/10", "registry.internal"]}},
                returns=(
                    '{"allow":["100.64.0.0/10","registry.internal"],"baseline":[]}'
                ),
            ),
            ToolExample(
                args={"body": {}},
                returns=(
                    "error validation-error: the body must carry the allow "
                    "list to store (an empty list is a valid clear)"
                ),
            ),
        ),
    ),
}


__all__ = ["DOCS"]
