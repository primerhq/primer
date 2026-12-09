"""The docs for the egress allowlist tools of the ``system`` toolset (the twins of GET / PUT /v1/egress_policy)."""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_egress_policy": ToolDoc(
        purpose=(
            "Read the egress allowlist setting: the stored list of internal "
            "targets the agent web tools may reach."
        ),
        when=(
            "Use when you need the stored half of the egress allowlist, and "
            "before ``set_egress_policy``: it returns the stored ``allow`` "
            "list (empty until a set stores one). The env baseline "
            "(``AppConfig.egress_allow``) is the separate read-only half and "
            "is not in the row. Admin role."
        ),
        returns=(
            "`{allow}`: the stored list of internal targets (each entry a "
            "CIDR, a single IP or an exact host name), or an empty list "
            "until a set stores one."
        ),
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin (the setting is admin-only)",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage backend failed while reading the row",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns='{"allow":["100.64.0.0/10","registry.internal"]}',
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
    "set_egress_policy": ToolDoc(
        purpose=(
            "Replace the egress allowlist setting: the stored list of "
            "internal targets the agent web tools may reach."
        ),
        when=(
            "Use when you are asked to allow (or disallow) internal "
            "addresses for the agent web tools (``http_request``, "
            "``web_fetch``'s local adapter, ``download``) without a "
            "restart. Send ``allow`` as the whole new list (each entry a "
            "CIDR, a single IP or an exact host name). A floor entry (one "
            "covering 169.254.0.0/16 or fe80::/10, its IPv4-mapped forms "
            "included, or a metadata host name) or an unparseable entry "
            "returns ``type=validation-error`` naming it and stores nothing. "
            "Admin role. It takes effect in every server process within 5 "
            "seconds: each process refreshes the setting every 5 seconds "
            "and this tool does not apply it in its own process."
        ),
        returns=(
            "`{allow}`: the stored list after the write."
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
                meaning="the caller is not an admin (the setting is admin-only)",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage backend failed while writing the row",
            ),
        ),
        examples=(
            ToolExample(
                args={"allow": ["100.64.0.0/10", "registry.internal"]},
                returns='{"allow":["100.64.0.0/10","registry.internal"]}',
            ),
            ToolExample(
                args={"allow": "10.0.0.0/8"},
                returns=(
                    "error validation-error: argument validation failed "
                    "(allow must be a list of entries)"
                ),
            ),
        ),
    ),
}


__all__ = ["DOCS"]
