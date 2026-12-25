"""Reserved ids and factory specs for the bootstrapped rows.

The specs mirror the model fields, so ``Model(**spec)`` builds a row. The API protects the reserved provider ids (POST
409, DELETE 403). LLM providers are not bootstrapped: they need API keys.
"""

from __future__ import annotations


RESERVED_LOCAL_WORKSPACE_PROVIDER: str = "local"
RESERVED_HUGGINGFACE_EMBEDDER: str = "huggingface"
RESERVED_LANCE_SSP: str = "lance"
# The pgvector provider is created only on Postgres, with its config derived from the app's connection (or a legacy
# ``vector_store`` block), so it is not a static entry in RESERVED_SSPS. Lance is the default on SQLite.
RESERVED_PGVECTOR_SSP: str = "pgvector"
RESERVED_HUGGINGFACE_CROSS_ENCODER: str = "huggingface-ce"
RESERVED_LOCAL_WORKSPACE_TEMPLATE: str = "local-default"

# Seeded-world ids, deliberately not in ALL_RESERVED_IDS (that set guards the provider routers): these rows stay
# user-editable and deletable.
RESERVED_PRIMER_AGENT: str = "primer"

# Read the default workspace through ``primer.bootstrap.prime.resolve_default_workspace_id``, never from these names:
# ``tests/bootstrap/test_default_workspace_not_hardcoded.py`` fails when another module uses them. ``primer`` is the id
# an older install kept, ``prime`` the one a fresh install creates.
LEGACY_DEFAULT_WORKSPACE_ID: str = "primer"
PRIME_WORKSPACE_ID: str = "prime"
PRIME_WORKSPACE_NAME: str = "prime"

# All reserved provider ids, for the router guards and BootstrapRunner.
ALL_RESERVED_IDS: frozenset[str] = frozenset({
    RESERVED_LOCAL_WORKSPACE_PROVIDER,
    RESERVED_HUGGINGFACE_EMBEDDER,
    RESERVED_LANCE_SSP,
    RESERVED_PGVECTOR_SSP,
    RESERVED_HUGGINGFACE_CROSS_ENCODER,
    RESERVED_LOCAL_WORKSPACE_TEMPLATE,
})

# Factory specs: keys match the model's fields. ``~`` stays unresolved here so BootstrapRunner expands it against its
# ``root_dir``, not the process's home at import.

# ---- local workspace provider -------------------------------------------

RESERVED_WORKSPACE_PROVIDERS: dict[str, dict] = {
    RESERVED_LOCAL_WORKSPACE_PROVIDER: {
        "id": RESERVED_LOCAL_WORKSPACE_PROVIDER,
        "provider": "local",
        "config": {
            "kind": "local",
            # Tilde is resolved by BootstrapRunner at creation time.
            "root_path": "~/.primer/workspaces",
        },
    },
}

# A public model: no token needed (the adapter turns an empty one into None).

RESERVED_EMBEDDERS: dict[str, dict] = {
    RESERVED_HUGGINGFACE_EMBEDDER: {
        "id": RESERVED_HUGGINGFACE_EMBEDDER,
        "provider": "huggingface",
        "models": [
            {"name": "BAAI/bge-small-en-v1.5"},
        ],
        "config": {
            # Empty string → token=None inside HuggingFaceEmbedder._get_model.
            # bge-small-en-v1.5 is public; no real token needed.
            "token": "",
        },
        "limits": {
            "max_concurrency": 2,
        },
    },
}


RESERVED_SSPS: dict[str, dict] = {
    RESERVED_LANCE_SSP: {
        "id": RESERVED_LANCE_SSP,
        "provider": "lance",
        "config": {
            # Tilde is resolved by BootstrapRunner at creation time.
            "path": "~/.primer/vector",
            "hnsw_m": 16,
            "hnsw_ef_construction": 64,
            "hnsw_ef_search": 100,
            "index_min_rows": 1000,
        },
    },
}

# A public model: no token needed.

RESERVED_CROSS_ENCODERS: dict[str, dict] = {
    RESERVED_HUGGINGFACE_CROSS_ENCODER: {
        "id": RESERVED_HUGGINGFACE_CROSS_ENCODER,
        "provider": "huggingface",
        "models": [
            {
                "name": "cross-encoder/ms-marco-MiniLM-L-6-v2",
                "max_pair_length": None,
            },
        ],
        "config": {
            "token": None,
        },
        "limits": {
            "max_concurrency": 2,
        },
    },
}

# A minimal template on the reserved ``local`` provider, so a fresh install can create a workspace with no setup.

RESERVED_WORKSPACE_TEMPLATES: dict[str, dict] = {
    RESERVED_LOCAL_WORKSPACE_TEMPLATE: {
        "id": RESERVED_LOCAL_WORKSPACE_TEMPLATE,
        "description": "Default minimal local workspace template (auto-bootstrapped).",
        "provider_id": RESERVED_LOCAL_WORKSPACE_PROVIDER,
        "backend": {"kind": "local"},
        # Public and owned by no one: every user may create workspaces from it; admins manage it.
        "access": {"public": True},
    },
}


__all__ = [
    "RESERVED_PRIMER_AGENT",
    "LEGACY_DEFAULT_WORKSPACE_ID",
    "PRIME_WORKSPACE_ID",
    "PRIME_WORKSPACE_NAME",
    "ALL_RESERVED_IDS",
    "RESERVED_CROSS_ENCODERS",
    "RESERVED_EMBEDDERS",
    "RESERVED_HUGGINGFACE_CROSS_ENCODER",
    "RESERVED_HUGGINGFACE_EMBEDDER",
    "RESERVED_LANCE_SSP",
    "RESERVED_LOCAL_WORKSPACE_PROVIDER",
    "RESERVED_LOCAL_WORKSPACE_TEMPLATE",
    "RESERVED_SSPS",
    "RESERVED_WORKSPACE_PROVIDERS",
    "RESERVED_WORKSPACE_TEMPLATES",
]
