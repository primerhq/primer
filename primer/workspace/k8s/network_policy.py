"""The default-deny egress NetworkPolicy of Kubernetes workspaces (``default_deny_egress``): one namespaced policy that
selects the primer workspace pods by label and allows NO egress until the operator adds rules.

The platform's inbound reach is not affected. The backend never deletes it (removing it under running pods would open
egress), so its lifecycle is the operator's.
"""

from __future__ import annotations

from typing import Any

#: The policy name, stable across workspaces and processes (idempotent create).
DEFAULT_DENY_EGRESS_POLICY_NAME = "primer-workspaces-default-deny-egress"

#: The label every workspace pod carries (the StatefulSet template labels,
#: k8s/backend.py): the podSelector binding.
_WORKSPACE_POD_LABEL = {"app.kubernetes.io/managed-by": "primer"}


def build_default_deny_egress_policy_manifest(namespace: str) -> dict[str, Any]:
    """The NetworkPolicy body the k8s backend applies when the default-deny
    egress opt-in is on: no egress for the workspace pods of *namespace*."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": DEFAULT_DENY_EGRESS_POLICY_NAME,
            "namespace": namespace,
            "labels": dict(_WORKSPACE_POD_LABEL),
        },
        "spec": {
            "podSelector": {"matchLabels": dict(_WORKSPACE_POD_LABEL)},
            "policyTypes": ["Egress"],
            "egress": [],  # an empty egress list DENIES all egress
        },
    }


__all__ = ["DEFAULT_DENY_EGRESS_POLICY_NAME", "build_default_deny_egress_policy_manifest"]
