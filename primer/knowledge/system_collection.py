"""Unconditional system-collection regeneration (amendment M12, decision D-B).

The ``system`` collection is a read-only wiki describing the platform to
its own agents. It holds two things (pivot plan 01, task 11):

* the platform wiki at the root: the hand-written ``docs/wiki`` pages, one
  generated reference page per agent-callable tool. A build writes it only when the version stamp
  (:mod:`primer.knowledge.wiki.stamp`) lets it, and a build that is missing
  hand-written pages or a skipped toolset never claims it and never deletes
  stored pages (lead ruling (b));
* the live install map under ``this-install/``, rebuilt from live state on
  every boot no matter what the stamp says.

Needs no embedder to be useful, and only gains vectors if an operator
enables search on it like any other collection.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import tempfile
import time
import weakref
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from primer.knowledge.git_source import default_cache_root, materialize_commit_files
from primer.knowledge.row_writes import write_collection_fields
from primer.knowledge.indexing import (
    make_document_indexer,
    make_document_unindexer,
)
from primer.knowledge.tree import DocumentTreeService
from primer.knowledge.wiki.build import LIVE_ROOT, LIVE_SUMMARY, build_wiki
from primer.knowledge.wiki.pages import indexed_body
from primer.knowledge.wiki.pages import (
    WIKI_REPO_BRANCH,
    WIKI_REPO_URL_ENV,
    WikiPage,
    WikiSourceError,
    load_source_pages,
    resolve_wiki_dir,
    wiki_repo_url,
)
from primer.knowledge.wiki.reference import REFERENCE_ROOT
from primer.knowledge.wiki.stamp import claim, decide, read_stamp, still_mine
from primer.model.access import Access
from primer.model.agent import Agent
from primer.model.collection import Collection, CollectionSource, Document
from primer.model.except_ import BadRequestError, ConflictError, NotFoundError, PrimerError, ProviderError
from primer.model.graph import Graph
from primer.model.internal import SYSTEM_COLLECTION_ID
from primer.model.storage import OffsetPage

logger = logging.getLogger(__name__)

WIKI_TITLE = "Platform wiki"
# ``LIVE_ROOT``/``LIVE_SUMMARY`` come from the build so the map the live
# part writes and the table of contents that links to it cannot drift.
ROOT_INDEX_SLUG = "index"
# Outer attempts of the claim loop: a higher version that loses the race to
# a peer keeps going while the decision still says write, so it lands
# without a reboot (lead ruling for slice 6).
_CLAIM_PASSES = 3
# Optional override for tests; None reads primer.api.registries.provider_registry.RESERVED_TOOLSET_IDS.
RESERVED_TOOLSET_IDS: frozenset[str] | None = None
_LIVE_SLUG_RE = re.compile(r"[a-z0-9._-]+")
_HASH_SUFFIX_RE = re.compile(r".*--[0-9a-f]{8}\Z")


def _live_slug(entity_id: str) -> str:
    """Map an entity id onto a deterministic, lowercased, collision-safe Document slug."""
    if (
        _LIVE_SLUG_RE.fullmatch(entity_id)
        and entity_id not in (".", "..")
        and not _HASH_SUFFIX_RE.fullmatch(entity_id)
    ):
        return entity_id
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", entity_id.lower()).strip(".-_") or "entity"
    digest = hashlib.sha256(entity_id.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned}--{digest}"


async def _list_all(storage, model_cls) -> list:
    out: list = []
    offset, page = 0, 200
    while True:
        resp = await storage.get_storage(model_cls).list(
            OffsetPage(offset=offset, length=page, want_total=False)
        )
        out.extend(resp.items)
        if len(resp.items) < page:
            return out
        offset += page


async def _all_rows(storage_provider, model_cls) -> list:
    """Page every row of one model. Alias of :func:`_list_all`."""
    return await _list_all(storage_provider, model_cls)


def _enum_value(value) -> str:
    """Render an enum as its wire value, never its repr.

    A provider type stringifies as ``LLMProviderType.OLLAMA``, which is a
    python detail; what an agent greps for is ``ollama``.
    """
    return str(getattr(value, "value", value))


def _index(
    title: str,
    entries: list[tuple[str, str | None, str]],
    *,
    preamble: str | None = None,
) -> str:
    """Render a subtree index: a heading, an optional preamble, bullets.

    Each entry is ``(label, path_or_None, note)``; a None path renders the
    label unlinked, which is how an empty class still names itself.
    """
    lines = [f"# {title}", ""]
    if preamble:
        lines.extend([preamble, ""])
    if not entries:
        lines.append("_(none)_")
    for label, path, note in entries:
        head = f"[{label}]({path})" if path else label
        lines.append(f"- {head}" + (f" - {note}" if note else ""))
    return "\n".join(lines) + "\n"


def _wiki_git_source() -> CollectionSource:
    """The git source the boot records on the system collection (spec 4.2): the wiki
    repository, read-only and manual-only, with the platform's own trees reserved so a
    sync never deletes or rewrites them and a push never sends them. A boot never
    syncs it: the documents are seeded from the bundled copy (``resolve_wiki_dir``),
    and the state stays "never synced" until the first real sync, so the console shows it.

    The layout is the wiki's (task 3.2 step B): the hand-written pages live under
    ``pages/`` in the repository, and a sync of this source rebuilds the collection
    the way the boot does instead of mapping files.

    ``PRIMER_WIKI_REPO_URL`` passes the ``CollectionSource`` url validator here, at boot
    (fix round 4 follow-up): an invalid value is a clear startup error naming the setting,
    not a crash at the first sync, and a credential-bearing value never reaches the message.
    The url is stored only once it validates.
    """
    url = wiki_repo_url()
    try:
        return CollectionSource(
            kind="git",
            url=url,
            branch=WIKI_REPO_BRANCH,
            layout="wiki",
            subdir="pages",
            reserved_prefixes=[REFERENCE_ROOT, LIVE_ROOT],
        )
    except ValidationError as exc:
        # The validator's own messages never echo the value, so a url that carries a
        # credential is named by its problem, not by itself.
        raise RuntimeError(
            f"{WIKI_REPO_URL_ENV} is set to a git url that fails validation ({exc.errors()[0]['msg']}); "
            f"it must be https://, ssh:// or user@host:path, without a credential in it"
        ) from None


async def _ensure_collection(storage_provider) -> Collection:
    colls = storage_provider.get_storage(Collection)
    existing = await colls.get(SYSTEM_COLLECTION_ID)
    if existing is None:
        try:
            # Public (P3 Decision 7): every full user reads the wiki, and the wiki tools depend on it; the system flag
            # keeps it read-only for everyone. The git source is recorded from the start (spec 4.2): the boot seeds
            # the documents from the bundled copy, so it never needs the network.
            return await colls.create(Collection(
                id=SYSTEM_COLLECTION_ID,
                description=WIKI_TITLE,
                system=True,
                access=Access(public=True),
                source=_wiki_git_source(),
            ))
        except ConflictError:
            # A fresh install starts the API and every worker at once and they
            # all seed, so the miss above races the create. Losing means the
            # collection exists, which is the whole point of the call.
            existing = await colls.get(SYSTEM_COLLECTION_ID)
            if existing is None:
                raise
    if existing.description != WIKI_TITLE:
        # A pre-wiki install holds "Primer system reference". The title is
        # the platform's (the table of contents is the page it points at);
        # the operator's search block travels with the model copy.
        existing = await write_collection_fields(colls, existing, {"description": WIKI_TITLE})
    if not existing.access.public:
        existing = await _make_public(colls, existing)
    if existing.source is None:
        # An install from before the wiki moved to its own repository: add the
        # same source the fresh install gets, once (spec 4.2). The boot never
        # syncs it - the bundled copy seeds the documents, and the state stays
        # "never synced" until the first real sync.
        existing = await write_collection_fields(colls, existing, {"source": _wiki_git_source()})
    elif (
        existing.source.layout != "wiki" or existing.source.subdir != "pages"
    ):
        # A row from before the wiki layout (step A): the platform's source is the
        # repository's pages/ tree, rebuilt the way the boot builds it. The layout and
        # the subdir are the platform's; every admin edit (refresh period and so on)
        # stands.
        existing = await write_collection_fields(
            colls, existing,
            {"source": existing.source.model_copy(update={"layout": "wiki", "subdir": "pages"})},
        )
    return existing


async def _make_public(colls, row: Collection) -> Collection:
    """Turn ``public`` on, keeping the rest of the row's sharing; guarded on its ``rev`` like every sharing write.

    A sharing change that lands in between wins this boot (the row is returned as stored); the next boot retries.
    """
    current = row.access
    new = Access(**{**current.model_dump(), "public": True, "rev": current.rev + 1})
    guard = [current.rev, None] if current.rev == 0 else [current.rev]
    written = await colls.patch_if(row.id, {"access": new.model_dump(mode="json")}, where={("access", "rev"): guard})
    return written if written is not None else await colls.get(row.id) or row


def _listed(row) -> bool:
    """Whether the live map lists ``row``: only public rows of an owned kind (P3 Decision 7), never the wiki itself.

    The map is public (the system collection is), so a private entity's name and description must not reach it. Kinds
    with no ``access`` of their own (the providers) are listed as before.
    """
    if isinstance(row, Collection) and row.id == SYSTEM_COLLECTION_ID:
        return False
    access = getattr(row, "access", None)
    return access is None or access.public


def _quote_user_text(text: str | None) -> str:
    """Render user-written text in this-install/ as quoted user-supplied text."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "User-supplied description: _(none)_"
    return f"User-supplied description: {json.dumps(cleaned, ensure_ascii=False)}"


def _agent_body(a, public_profiles: frozenset[str] | set[str] = frozenset()) -> str:
    # The map is public: a private profile's id stays out of it (review finding 5).
    profile = getattr(a.model, "profile_id", "")
    return (
        f"# {a.id}\n\n{_quote_user_text(a.description)}\n\n"
        f"- model profile: {f'`{profile}`' if profile in public_profiles else 'a private profile'}\n"
    )


#: How long the set of public model profile ids is reused by the per-agent convergence; a ModelProfile event drops it at once.
_PROFILE_IDS_TTL_S = 5.0
_PROFILE_IDS: "weakref.WeakKeyDictionary[Any, tuple[float, set[str]]]" = weakref.WeakKeyDictionary()


def _forget_public_profile_ids(storage_provider) -> None:
    _PROFILE_IDS.pop(storage_provider, None)


async def _public_profile_ids(storage_provider, *, cached: bool = False) -> set[str]:
    """The ids of the public model profiles. ``cached`` (the per-agent convergence) reuses a set read less than ``_PROFILE_IDS_TTL_S`` ago."""
    from primer.model.model_profile import ModelProfile

    if cached:
        hit = _PROFILE_IDS.get(storage_provider)
        if hit is not None and time.monotonic() - hit[0] < _PROFILE_IDS_TTL_S:
            return set(hit[1])
    ids = {p.id for p in await _list_all(storage_provider, ModelProfile) if _listed(p)}
    try:
        _PROFILE_IDS[storage_provider] = (time.monotonic(), ids)
    except TypeError:                                         # a provider that cannot be weakly referenced is simply not cached
        pass
    return set(ids)


def _graph_body(g) -> str:
    return f"# {g.id}\n\n{_quote_user_text(g.description)}\n"


def _collection_body(c) -> str:
    best = (
        "semantic"
        if c.search is not None and c.search.state == "ready"
        else "fulltext"
    )
    return (
        f"# {c.id}\n\n{_quote_user_text(c.description)}\n\n"
        f"- search: {best}\n"
    )


# Entity types the CRUD routers fire CDC for, mapped onto their subtree,
# model and renderer. The subtrees live under this-install/ (the wiki's own
# agents/, graphs/ and collections/ need those root paths). Tools are absent
# on purpose: they are enumerated from toolset providers rather than stored
# as rows, so nothing mutates one and there is no hook to hang this on.
def _workspace_body(w, public_templates: frozenset[str] | set[str] = frozenset(), public_providers: frozenset[str] | set[str] = frozenset()) -> str:
    """A public workspace's page. Its template and provider are named only when they are public too: the map is public, and a private row's id is not."""
    quoted_label = json.dumps(w.name or w.id, ensure_ascii=False)
    template = w.template_id if w.template_id in public_templates else "a private template"
    provider = w.provider_id if w.provider_id in public_providers else "a private provider"
    quoted_purpose = json.dumps(w.purpose, ensure_ascii=False) if w.purpose else "_(none)_"
    last_used = w.last_used_at.isoformat() if w.last_used_at else "never"
    return (
        f"# Workspace {w.id}\n\n"
        f"- name (user-supplied): {quoted_label}\n"
        f"- purpose (user-supplied): {quoted_purpose}\n"
        f"- retention: {w.retention}\n"
        f"- last used: {last_used}\n"
        f"- template: {template}\n"
        f"- provider: {provider}\n"
        f"- phase: {w.phase}\n"
    )


async def _public_workspace_parts(storage_provider) -> tuple[set[str], set[str]]:
    """The ids of the public workspace templates and the public workspace providers."""
    from primer.model.workspace import WorkspaceProvider, WorkspaceTemplate

    templates = {r.id for r in await _list_all(storage_provider, WorkspaceTemplate) if _listed(r)}
    providers = {r.id for r in await _list_all(storage_provider, WorkspaceProvider) if _listed(r)}
    return templates, providers


def _entity_kinds() -> dict:
    from primer.model.workspace import Workspace

    return {
        # A workspace made private (or deleted) leaves the public live map at once, not at the next boot (access-control P3 SEC, finding 10).
        "workspace": (f"{LIVE_ROOT}/workspaces", Workspace, _workspace_body, "Workspaces"),
        "agent": (f"{LIVE_ROOT}/agents", Agent, _agent_body, "Agents"),
        "graph": (f"{LIVE_ROOT}/graphs", Graph, _graph_body, "Graphs"),
        "collection": (
            f"{LIVE_ROOT}/collections", Collection, _collection_body, "Collections",
        ),
    }


def _index_body(title: str, children: list[tuple[str, str]]) -> str:
    lines = [f"# {title}", ""]
    if not children:
        lines.append("_(none)_")
    for path, label in sorted(children):
        lines.append(f"- [{label}]({path})")
    return "\n".join(lines) + "\n"


async def _workspaces_map(storage_provider, *, root: str = "") -> dict[str, str]:
    """/workspaces: one page per workspace row plus an index, under ``root``."""
    from primer.model.workspace import Workspace

    prefix = f"{root}/" if root else ""
    rows = [r for r in await _all_rows(storage_provider, Workspace) if _listed(r)]
    public_templates, public_providers = await _public_workspace_parts(storage_provider)
    out: dict[str, str] = {}
    lines = ["# Workspaces", "", "Places sessions run. One page each.", ""]
    for row in rows:
        label = row.name or row.id
        quoted_label = json.dumps(label, ensure_ascii=False)
        slug = _live_slug(row.id)
        # The index lists the purpose too (workspaces-as-pets design 3.2), after the name and in the
        # same short form the page uses: the quoted text, or _(none)_ when unset.
        quoted_purpose = json.dumps(row.purpose, ensure_ascii=False) if row.purpose else "_(none)_"
        last_used = row.last_used_at.isoformat() if row.last_used_at else "never"
        lines.append(
            f"- [{row.id}]({prefix}workspaces/{slug}) - name (user-supplied): {quoted_label}, "
            f"purpose {quoted_purpose}, phase {row.phase}, "
            f"retention {row.retention}, last used {last_used}"
        )
        out[f"{prefix}workspaces/{slug}"] = _workspace_body(row, public_templates, public_providers)
    if not rows:
        lines.append("No workspaces exist yet.")
    out[f"{prefix}workspaces"] = "\n".join(lines) + "\n"
    return out


async def _providers_map(storage_provider, *, root: str = "") -> dict[str, str]:
    """/providers: what this install can talk to, by class, under ``root``.

    Config VALUES are never rendered: a provider config carries API keys.
    Only the key NAMES go in, which is what an agent needs to reason about
    whether a provider is configured.
    """
    from primer.model.model_profile import ModelProfile
    from primer.model.provider import (
        EmbeddingProvider,
        LLMProvider,
        SemanticSearchProvider,
    )

    prefix = f"{root}/" if root else ""
    out: dict[str, str] = {}
    # The live map is public: a grantable row (a provider, a profile) that is not public stays out of it (access-control P5 Task 5).
    llms = [r for r in await _all_rows(storage_provider, LLMProvider) if _listed(r)]
    for row in llms:
        keys = sorted(row.config.model_dump(mode="json").keys())
        slug = _live_slug(row.id)
        out[f"{prefix}providers/llm/{slug}"] = (
            f"# LLM provider {row.id}\n\n"
            f"- type: {_enum_value(row.provider)}\n"
            f"- config keys (values omitted): {', '.join(keys)}\n"
        )
    out[f"{prefix}providers/llm"] = _index(
        "LLM providers",
        [(r.id, f"{prefix}providers/llm/{_live_slug(r.id)}", _enum_value(r.provider)) for r in llms],
    )

    def _profile_label(p) -> str:
        # kind="aggregated" (01a067c4) profiles have no model_name/
        # provider_id/context_length of their own -- the single-profile
        # label would literally render "None on None, context None".
        # A private provider's or member profile's id stays out of the public map (review finding 5).
        if p.kind == "aggregated":
            return f"aggregated pool of {len(p.members or [])}: " + ", ".join(
                m if m in public_profiles else "a private profile" for m in p.members or []
            )
        provider = p.provider_id if p.provider_id in public_llms else "a private provider"
        return f"{p.model_name} on {provider}, context {p.context_length}"

    profiles = [r for r in await _all_rows(storage_provider, ModelProfile) if _listed(r)]
    public_llms, public_profiles = {r.id for r in llms}, {p.id for p in profiles}
    out[f"{prefix}providers/model-profiles"] = _index(
        "Model profiles",
        [(p.id, None, _profile_label(p)) for p in profiles],
        preamble=(
            "An agent names a profile, not a model. These are the profiles "
            "this install has registered."
        ),
    )

    for cls, sub, label in (
        (EmbeddingProvider, "embedding", "Embedding providers"),
        (SemanticSearchProvider, "semantic-search", "Semantic-search providers"),
    ):
        rows = [r for r in await _all_rows(storage_provider, cls) if _listed(r)]
        for row in rows:
            slug = _live_slug(row.id)
            out[f"{prefix}providers/{sub}/{slug}"] = (
                f"# {label[:-1]} {row.id}\n\n- type: {_enum_value(row.provider)}\n"
            )
        out[f"{prefix}providers/{sub}"] = _index(
            label, [(r.id, f"{prefix}providers/{sub}/{_live_slug(r.id)}", _enum_value(r.provider)) for r in rows],
        )

    out[f"{prefix}providers"] = _index(
        "Providers",
        [
            ("llm", f"{prefix}providers/llm", "chat/completion backends"),
            ("model-profiles", f"{prefix}providers/model-profiles", "what agents bind to"),
            ("embedding", f"{prefix}providers/embedding", "vector embedders"),
            ("semantic-search", f"{prefix}providers/semantic-search", "vector stores"),
        ],
        preamble="Everything this install can talk to, by class.",
    )
    return out


def _title_of(path: str, body: str) -> str:
    """A live page's title: the body's first heading, else the slug."""
    first = body.splitlines()[0] if body else ""
    return first[2:].strip() if first.startswith("# ") else path.rsplit("/", 1)[-1]


def _live_page(path: str, body: str, *, summary: str = "") -> WikiPage:
    return WikiPage(
        path=path, title=_title_of(path, body), summary=summary,
        body=body, kind="live", meta={"kind": "live", "summary": summary},
    )


# The fixed one-line summary of each index page of the live map (a leaf
# page carries none). The root's line is the build's, so the map and the
# table of contents that links to it cannot drift.
_LIVE_INDEX_SUMMARIES: dict[str, str] = {
    LIVE_ROOT: LIVE_SUMMARY,
    f"{LIVE_ROOT}/agents": "every public agent on this install",
    f"{LIVE_ROOT}/graphs": "every public graph on this install",
    f"{LIVE_ROOT}/collections": "every public collection on this install",
    f"{LIVE_ROOT}/workspaces": "every public workspace and its phase",
    f"{LIVE_ROOT}/providers": "LLM, embedding and search backends",
    f"{LIVE_ROOT}/providers/llm": "chat/completion backends",
    f"{LIVE_ROOT}/providers/model-profiles": "what agents bind to",
    f"{LIVE_ROOT}/providers/embedding": "vector embedders",
    f"{LIVE_ROOT}/providers/semantic-search": "vector stores",
}


def _this_install_body() -> str:
    return (
        "# This install\n\n"
        "This is the map of THIS install. It is rebuilt from live state at "
        "every startup (and agent, graph and collection pages update on "
        "change), and it is read-only: grep it, read it, do not write to it. It lists only what is public; "
        "your own and shared entities are in the console and the CRUD tools.\n\n"
        f"- [agents]({LIVE_ROOT}/agents) - every public agent, its purpose and its model\n"
        f"- [graphs]({LIVE_ROOT}/graphs) - every public graph and what it orchestrates\n"
        f"- [collections]({LIVE_ROOT}/collections) - every public collection on this install\n"
        f"- [workspaces]({LIVE_ROOT}/workspaces) - every public workspace and its phase\n"
        f"- [providers]({LIVE_ROOT}/providers) - LLM, embedding and search backends\n"
    )


async def _live_pages(storage_provider) -> dict[str, WikiPage]:
    """The live install map: what THIS install holds, under ``this-install``."""
    live: dict[str, WikiPage] = {}

    def put(path: str, body: str) -> None:
        live[path] = _live_page(
            path, body, summary=_LIVE_INDEX_SUMMARIES.get(path, ""),
        )

    agents = [a for a in await _list_all(storage_provider, Agent) if _listed(a)]
    public_profiles = await _public_profile_ids(storage_provider)
    for a in agents:
        put(f"{LIVE_ROOT}/agents/{_live_slug(a.id)}", _agent_body(a, public_profiles))
    put(LIVE_ROOT + "/agents", _index_body(
        "Agents", [(f"{LIVE_ROOT}/agents/{_live_slug(a.id)}", a.id) for a in agents],
    ))

    graphs = [g for g in await _list_all(storage_provider, Graph) if _listed(g)]
    for g in graphs:
        put(f"{LIVE_ROOT}/graphs/{_live_slug(g.id)}", _graph_body(g))
    put(LIVE_ROOT + "/graphs", _index_body(
        "Graphs", [(f"{LIVE_ROOT}/graphs/{_live_slug(g.id)}", g.id) for g in graphs],
    ))

    colls = [c for c in await _list_all(storage_provider, Collection) if _listed(c)]
    for c in colls:
        put(f"{LIVE_ROOT}/collections/{_live_slug(c.id)}", _collection_body(c))
    put(LIVE_ROOT + "/collections", _index_body(
        "Collections",
        [(f"{LIVE_ROOT}/collections/{_live_slug(c.id)}", c.id) for c in colls],
    ))

    for path, body in (
        await _workspaces_map(storage_provider, root=LIVE_ROOT)
    ).items():
        put(path, body)
    for path, body in (
        await _providers_map(storage_provider, root=LIVE_ROOT)
    ).items():
        put(path, body)

    put(LIVE_ROOT, _this_install_body())
    return {path: live[path] for path in sorted(live)}


async def _write_tree_page(
    tree: DocumentTreeService,
    *,
    path: str,
    body: str,
    title: str,
    meta: dict[str, Any],
) -> None:
    """Update or create ``path`` in the system collection, recovering if its
    content row was orphaned by an earlier entity-only delete."""
    parent, _, slug = path.rpartition("/")
    try:
        await tree.update(
            collection_id=SYSTEM_COLLECTION_ID, path=path,
            body=body, title=title, meta=meta,
        )
    except NotFoundError:
        try:
            await tree.create(
                collection_id=SYSTEM_COLLECTION_ID, parent=parent, slug=slug,
                body=body, title=title, strict_slugs=False,
                meta=meta,
            )
        except ConflictError:
            # Either a concurrent CDC convergence hook wrote this page between
            # the miss above and this create, or the Document entity row was
            # deleted earlier leaving an orphaned content row.
            try:
                await tree.update(
                    collection_id=SYSTEM_COLLECTION_ID, path=path,
                    body=body, title=title, meta=meta,
                )
            except NotFoundError:
                orphan_id = await tree._content.resolve_id(
                    SYSTEM_COLLECTION_ID, path,
                )
                if orphan_id is not None:
                    await tree._content.delete(orphan_id)
                    # Its vectors are orphans too: nothing else will ever remove them (KN-19e).
                    if tree._unindexer is not None:
                        await tree._unindexer(document_id=orphan_id, collection_id=SYSTEM_COLLECTION_ID)
                created = await tree.create(
                    collection_id=SYSTEM_COLLECTION_ID, parent=parent,
                    slug=slug, body=body, title=title,
                    strict_slugs=False, meta=meta,
                )
                if orphan_id is not None:
                    for child in await tree._children(
                        SYSTEM_COLLECTION_ID, orphan_id,
                    ):
                        assert child.id is not None
                        await tree._docs.patch_if(
                            child.id,
                            {"parent_id": created.id},
                            where={"parent_id": [orphan_id]},
                        )


async def _converge(
    tree: DocumentTreeService, pages: dict[str, WikiPage],
    guard: Callable[[], Awaitable[bool]] | None = None,
) -> int:
    """Write every page whose body, title or meta differs; return the count.

    Parents before children so each create resolves its parent. ``guard`` is
    consulted before every write and the pass stops at the first ``False``
    (the stamp was taken by a newer build mid-write); pass None for the live
    map, which is written whatever the decision.
    """
    written = 0
    for path in sorted(pages, key=lambda p: (p.count("/"), p)):
        if guard is not None and not await guard():
            break
        page = pages[path]
        # The stored body carries the page's summary line ahead of the body
        # (the search indexes over the stored content see it; wiki_read returns
        # the stored body as is, so its line numbers count the summary line as
        # line 1, like every other reader of the page).
        body = indexed_body(page)
        try:
            current = await tree.read(
                collection_id=SYSTEM_COLLECTION_ID, path=path, with_children=False,
            )
        except PrimerError:
            current = None
        if (
            current is not None
            and current.body == body
            and current.document.title == page.title
            and current.document.meta == page.meta
        ):
            continue
        try:
            await _write_tree_page(
                tree, path=path, body=body, title=page.title, meta=page.meta,
            )
            written += 1
        except Exception as exc:  # noqa: BLE001 - one bad page never stops the pass
            logger.warning("system collection: skipping page %r: %s", path, exc)
    return written


async def _live_entity_for_path(
    storage_provider, path: str,
) -> tuple[bool, str | None, str | None]:
    """Check whether a live-map leaf path still corresponds to a stored entity.

    Returns ``(exists, entity_type_if_cdc, entity_id)``.
    """
    from primer.model.provider import (
        EmbeddingProvider,
        LLMProvider,
        SemanticSearchProvider,
    )
    from primer.model.workspace import Workspace

    parent, _, slug = path.rpartition("/")
    subtrees: dict[str, tuple[type, str | None]] = {
        f"{LIVE_ROOT}/agents": (Agent, "agent"),
        f"{LIVE_ROOT}/graphs": (Graph, "graph"),
        f"{LIVE_ROOT}/collections": (Collection, "collection"),
        f"{LIVE_ROOT}/workspaces": (Workspace, None),
        f"{LIVE_ROOT}/providers/llm": (LLMProvider, None),
        f"{LIVE_ROOT}/providers/embedding": (EmbeddingProvider, None),
        f"{LIVE_ROOT}/providers/semantic-search": (SemanticSearchProvider, None),
    }
    spec = subtrees.get(parent)
    if spec is None or not slug:
        return False, None, None
    model_cls, entity_type = spec
    row = await storage_provider.get_storage(model_cls).get(slug)
    if row is not None and _live_slug(row.id) != slug:
        row = None
    if row is None:
        for candidate in await _list_all(storage_provider, model_cls):
            if _live_slug(candidate.id) == slug:
                row = candidate
                break
    if row is None or not _listed(row):
        return False, None, None
    return True, entity_type, row.id


async def _prune_live(
    storage_provider, tree: DocumentTreeService, live: dict[str, WikiPage],
    *, provider_registry=None, semantic_search_registry=None,
) -> int:
    """Every node under this-install/ that the live map no longer holds."""
    deleted = 0
    try:
        nodes = await tree.tree(
            collection_id=SYSTEM_COLLECTION_ID, parent=LIVE_ROOT, depth=10,
        )
    except PrimerError:
        return 0  # first pass: this-install/ does not exist yet
    for node in sorted(nodes, key=lambda n: -n.path.count("/")):
        if node.path in live:
            continue
        try:
            exists, entity_type, entity_id = await _live_entity_for_path(
                storage_provider, node.path,
            )
            if exists:
                if entity_type is not None and entity_id is not None:
                    await converge_entity(
                        storage_provider,
                        entity_type=entity_type,
                        entity_id=entity_id,
                        provider_registry=provider_registry,
                        semantic_search_registry=semantic_search_registry,
                    )
                continue
            await tree.delete(
                collection_id=SYSTEM_COLLECTION_ID, path=node.path,
                recursive=True,
            )
            deleted += 1
        except Exception as exc:  # noqa: BLE001 - one bad node never stops pruning
            logger.warning("system collection: failed to prune %r: %s", node.path, exc)
            continue
    return deleted


async def _prune_wiki(
    tree: DocumentTreeService, build_pages: dict[str, WikiPage],
    guard: Callable[[], Awaitable[bool]] | None,
) -> int:
    """Every node outside this-install/ that the build no longer holds.

    Called after a won claim and on a ``same`` decision behind ``still_mine``:
    a build that may not replace the wiki may not delete its pages either
    (the old layout outlives a degraded build).
    """
    deleted = 0
    try:
        nodes = await tree.tree(
            collection_id=SYSTEM_COLLECTION_ID, parent="", depth=10,
        )
    except PrimerError:
        return 0
    for node in sorted(nodes, key=lambda n: -n.path.count("/")):
        if node.path == LIVE_ROOT or node.path.startswith(LIVE_ROOT + "/"):
            continue  # the live map owns its own subtree
        if node.path in build_pages:
            continue
        if guard is not None and not await guard():
            break
        try:
            await tree.delete(
                collection_id=SYSTEM_COLLECTION_ID, path=node.path,
                recursive=True,
            )
            deleted += 1
        except PrimerError:
            continue
    return deleted


async def _fetched_wiki_source(
    storage_provider, source: CollectionSource,
) -> tuple[Path, Path | None]:
    """Which copy the boot builds from (task 3.2 step B): ``(path, temp_dir)``.

    When the collection's source state names a commit the cached clone
    (``default_cache_root()`` + the collection id, the sync engine's cache) holds,
    that commit's ``subdir`` tree materializes from the git objects and the boot
    builds from it, so a restart never undoes a Fetch. Otherwise the bundled copy
    stands, and a state that named a commit the cache does not hold resets to
    never synced (last_commit and last_synced_at null, status idle), so the
    console does not claim a sync the content does not reflect. A non-None
    ``temp_dir`` is the materialized copy, removed by the caller after the build.
    """
    last_commit = source.state.last_commit
    repo_dir = default_cache_root() / SYSTEM_COLLECTION_ID
    temp_dir: Path | None = None
    if last_commit and (repo_dir / ".git").exists():
        temp_dir = Path(tempfile.mkdtemp(prefix="primer-wiki-boot-"))
        try:
            await materialize_commit_files(
                repo_dir, last_commit, source.subdir or "", temp_dir,
            )
        except (ProviderError, BadRequestError, OSError):
            # The commit is not an object of the clone (a wiped cache, a pruned shallow one),
            # or its tree is unsafe (a crafted `..` or `.git` entry that a pre-flag cached
            # clone still holds): the bundled copy stands and the state resets below (fix
            # round 1).
            shutil.rmtree(temp_dir, ignore_errors=True)
            temp_dir = None
    if temp_dir is not None:
        return temp_dir, temp_dir
    if last_commit:
        colls = storage_provider.get_storage(Collection)
        row = await colls.get(SYSTEM_COLLECTION_ID)
        if row is not None and row.source is not None and row.source.state.last_commit:
            state = row.source.state.model_copy(update={
                "last_commit": None, "last_synced_at": None, "status": "idle",
            })
            await write_collection_fields(
                colls, row,
                {"source": row.source.model_copy(update={"state": state})},
            )
    return resolve_wiki_dir(), None


async def _wiki_pass(
    storage_provider, tree: DocumentTreeService,
    toolset_providers: dict, app_version: str,
    *, source: CollectionSource | None = None,
    wiki_dir: Path | None = None, strict: bool = False,
) -> int:
    """The versioned build: written only when the stamp says this build may.

    ``wiki_dir`` names the hand-written pages' directory (a git sync of a
    wiki-layout source materializes the fetched commit there). Without it the
    boot's choice applies (:func:`_fetched_wiki_source`). ``strict`` (the sync
    path) turns a degraded or malformed build into an error: a sync that cannot
    apply the fetched tree must fail, not record a state it did not apply.
    """
    if wiki_dir is not None:
        source_root = Path(wiki_dir)
        temp_dir: Path | None = None
    elif source is not None and source.state.last_commit is not None:
        source_root, temp_dir = await _fetched_wiki_source(storage_provider, source)
    else:
        source_root = resolve_wiki_dir()
        temp_dir = None
    try:
        return await _build_wiki(
            storage_provider, tree, toolset_providers, app_version,
            source_root=source_root, strict=strict,
        )
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)


async def _build_wiki(
    storage_provider, tree: DocumentTreeService,
    toolset_providers: dict, app_version: str,
    *, source_root: Path, strict: bool = False,
) -> int:
    """The build proper, over ``source_root`` (the body of :func:`_wiki_pass`)."""
    from primer.toolset.tool_catalog import collect_tool_entries

    entries = await collect_tool_entries(toolset_providers or {})
    try:
        source = load_source_pages(source_root)
    except WikiSourceError as exc:
        if strict:
            raise
        # A malformed page must never raise out of the boot: the stored
        # wiki stays exactly as it is, and the operator sees the file.
        logger.error("system wiki degraded: %s (the stored wiki is kept)", exc)
        return 0

    # Lead ruling (b): a build that is not the full build may not replace
    # the stored wiki - it is missing the hand-written pages or a toolset
    # that failed to list, and writing it would delete pages it does not
    # hold. It never claims the stamp (a stored build of a healthy content
    # must keep writing) and never deletes.
    problems: list[str] = []
    if not source:
        problems.append(f"no hand-written pages under {source_root}")
    required_toolsets = RESERVED_TOOLSET_IDS
    if required_toolsets is None:
        from primer.api.registries.provider_registry import (
            RESERVED_TOOLSET_IDS as required_toolsets,
        )
    # A toolset the install has switched off on purpose (the canvas while
    # canvas.agent_tools_enabled is off, audit G8-02) is not a skipped one:
    # the seed leaves it out, so the build must not wait for it (it would
    # never write the wiki) and its stale pages are pruned like any other.
    from primer.api.registries.provider_registry import toolsets_off_by_design

    try:
        off_by_design = await toolsets_off_by_design(storage_provider)
    except Exception:  # noqa: BLE001 - unreadable settings: expect every toolset, so the build degrades instead of pruning pages
        logger.warning("system collection: could not read which toolsets are switched off", exc_info=True)
        off_by_design = frozenset()
    expected_toolsets = (set(required_toolsets) - off_by_design) | set(toolset_providers or {})
    skipped = sorted(expected_toolsets - {e.toolset_id for e in entries})
    if skipped:
        problems.append("skipped toolset(s): " + ", ".join(skipped))
    if problems:
        if strict:
            # A sync must not record a state the content does not reflect (task 3.2 step B):
            # the fetched build is not the full build, so it fails instead of standing.
            raise WikiSourceError("degraded wiki build: " + "; ".join(problems))
        logger.info(
            "system collection: wiki left as stored (degraded: %s)",
            "; ".join(problems),
        )
        return 0

    try:
        build = build_wiki(source_root, entries)
    except WikiSourceError as exc:
        if strict:
            raise
        logger.error("system wiki degraded: %s (the stored wiki is kept)", exc)
        return 0

    async def still_mine_guard() -> bool:
        """The wiki part writes and deletes only while this build holds the stamp."""
        return await still_mine(storage_provider, build.content_hash)

    stored = await read_stamp(storage_provider)
    decision = decide(
        stored, app_version=app_version, content_hash=build.content_hash, source_hash=build.source_hash,
    )
    if decision in ("older", "superseded"):
        logger.info(
            "system collection: wiki left as stored (%s): stored %s/%s, this build %s/%s",
            decision, stored.app_version, stored.content_hash,
            app_version, build.content_hash,
        )
        return 0
    if decision == "same":
        # Ruling (a): same holds the stamp, not a complete page set (a peer
        # that claimed and died mid-write leaves one). Converge and prune
        # behind still_mine.
        written = await _converge(tree, build.pages, still_mine_guard)
        written += await _prune_wiki(tree, build.pages, still_mine_guard)
        return written

    claimed = False
    for _ in range(_CLAIM_PASSES):
        claimed = await claim(
            storage_provider,
            app_version=app_version, content_hash=build.content_hash, source_hash=build.source_hash,
        )
        if claimed:
            break
        # A peer may have won the race. If the decision is no longer write
        # (an older build took over, or our hash is now superseded) there is
        # nothing left to do.
        stored = await read_stamp(storage_provider)
        decision = decide(
            stored, app_version=app_version, content_hash=build.content_hash, source_hash=build.source_hash,
        )
        if decision != "write":
            logger.info(
                "system collection: wiki left as stored (%s): stored %s/%s, this build %s/%s",
                decision, stored.app_version, stored.content_hash,
                app_version, build.content_hash,
            )
            return 0
    if not claimed:
        # The passes are exhausted and a peer keeps winning. The pages land
        # on the next boot, or in the peer's own pass.
        logger.info(
            "system collection: wiki left as stored (claim lost %d in a row)",
            _CLAIM_PASSES,
        )
        return 0
    written = await _converge(tree, build.pages, still_mine_guard)
    written += await _prune_wiki(tree, build.pages, still_mine_guard)
    return written


async def regenerate_system_collection(
    storage_provider, *, toolset_providers: dict,
    provider_registry=None, semantic_search_registry=None,
    app_version: str | None = None,
    wiki_dir: Path | None = None,
    wiki_strict: bool = False,
) -> int:
    """Rebuild the system collection: the live map, always; the wiki, behind the stamp.

    The live install map is written under ``this-install/`` whatever the
    stamp says, and every node it no longer holds is deleted. The platform
    wiki is the versioned part: :mod:`primer.knowledge.wiki.build` assembles
    it from the hand-written pages and the tool catalog,
    and :mod:`primer.knowledge.wiki.stamp` decides whether THIS build may
    replace the stored one. See :func:`_wiki_pass` for the rules (a build
    that is missing hand-written pages or a skipped toolset never claims
    and never deletes; a malformed page never raises).

    Returns the number of pages written or deleted, live and wiki
    together. That matters beyond the write count, because when the
    registries are supplied the writes carry indexing hooks: converging
    only what changed keeps the vector index in step with the platform at
    a cost proportional to the diff, instead of re-embedding the whole
    collection at every boot.

    ``app_version`` defaults to ``primer.api.version.APP_VERSION``; supply
    it to exercise the stamp's version order. The registries are optional:
    with search off, or on a caller that has no provider stack, this is the
    plain content-only regeneration.

    ``wiki_dir`` names the hand-written pages' directory; it defaults to the
    bundled copy's resolution (the boot's choice, which prefers the fetched
    commit's pages when the cached clone holds the commit the state names).
    ``wiki_strict`` (a git sync of a wiki-layout source) makes a degraded or
    malformed build raise instead of leaving the stored wiki.
    """
    if app_version is None:
        from primer.api.version import APP_VERSION

        app_version = APP_VERSION

    coll = await _ensure_collection(storage_provider)
    indexer = unindexer = None
    if semantic_search_registry is not None:
        unindexer = make_document_unindexer(
            storage_provider=storage_provider,
            semantic_search_registry=semantic_search_registry,
        )
        if provider_registry is not None:
            indexer = make_document_indexer(
                storage_provider=storage_provider,
                provider_registry=provider_registry,
                semantic_search_registry=semantic_search_registry,
            )
    tree = DocumentTreeService(
        storage_provider, indexer=indexer, unindexer=unindexer,
    )

    # The live map, whatever the stamp says. Even if the live part fails,
    # _wiki_pass still runs so the versioned wiki is never blocked by live state.
    written = 0
    try:
        live = await _live_pages(storage_provider)
        written += await _converge(tree, live)
        written += await _prune_live(
            storage_provider, tree, live,
            provider_registry=provider_registry,
            semantic_search_registry=semantic_search_registry,
        )
    except Exception:  # noqa: BLE001 - live map failure must not block the wiki pass
        logger.exception("system collection: live map pass failed")

    # The wiki, behind the stamp.
    written += await _wiki_pass(
        storage_provider, tree, toolset_providers, app_version,
        source=coll.source, wiki_dir=wiki_dir, strict=wiki_strict,
    )
    return written


def make_wiki_rebuilder(
    storage_provider,
    toolset_providers: dict,
    *,
    provider_registry=None,
    semantic_search_registry=None,
) -> Callable[[Path], Awaitable[int]]:
    """The callable a :class:`~primer.knowledge.git_source.GitCollectionSyncer` takes for a
    wiki-layout sync (task 3.2 step B): the boot's own regeneration, run strict on the wiki
    part over the materialized ``wiki_dir``. Wired in the lifespan, the worker and the toolset
    door -- never imported from ``primer.api`` -- because the sync engine lives in
    ``primer.knowledge`` and the registries live in the process."""
    async def rebuild(wiki_dir: Path) -> int:
        return await regenerate_system_collection(
            storage_provider,
            toolset_providers=toolset_providers,
            provider_registry=provider_registry,
            semantic_search_registry=semantic_search_registry,
            wiki_dir=Path(wiki_dir),
            wiki_strict=True,
        )
    return rebuild


# Background index tasks, held so the event loop does not garbage-collect
# a task nobody is awaiting.
_INDEX_TASKS: set[asyncio.Task] = set()


def _deferred(indexer):
    """Run an index-on-write hook off the caller's critical path.

    The page write itself must stay synchronous: a CRUD create is
    expected to leave the entity's page readable the moment it returns.
    Embedding that page is a different matter. It calls out to the
    embedding provider, which on a cold container also downloads the
    model, and doing that inline put a network round trip inside every
    agent, graph and collection write. Five concurrent creates against a
    bootstrap that is already regenerating the collection then queue
    behind each other and the client times out before any of them
    answer.

    Deferring only the embed keeps the page immediate and lets search
    catch up a moment later, which is what searchability has always
    been: index_document is best-effort and a document is simply not
    findable until something indexes it.
    """

    async def _run(*, document: Document, content: str) -> None:
        try:
            await indexer(document=document, content=content)
        except Exception:
            logger.exception(
                "deferred index failed for %s", getattr(document, "path", "?"),
            )

    async def _schedule(*, document: Document, content: str) -> None:
        task = asyncio.create_task(_run(document=document, content=content))
        _INDEX_TASKS.add(task)
        task.add_done_callback(_INDEX_TASKS.discard)

    return _schedule


# The kinds whose change re-renders the provider pages and the agent pages that name a profile (the live map converges as a whole: providers are few).
_PROVIDER_KINDS = frozenset({"llm_provider", "model_profile", "embedding_provider", "semantic_search_provider"})


def _make_tree(storage_provider, provider_registry, semantic_search_registry) -> DocumentTreeService:
    """The tree service the live map writes through: with the indexing hooks when the registries are supplied."""
    indexer = unindexer = None
    if semantic_search_registry is not None:
        unindexer = make_document_unindexer(storage_provider=storage_provider, semantic_search_registry=semantic_search_registry)
        if provider_registry is not None:
            indexer = _deferred(make_document_indexer(
                storage_provider=storage_provider, provider_registry=provider_registry, semantic_search_registry=semantic_search_registry,
            ))
    return DocumentTreeService(storage_provider, indexer=indexer, unindexer=unindexer)


async def _converge_providers(storage_provider, *, provider_registry=None, semantic_search_registry=None) -> bool:
    """A provider or a model profile changed: bring ``this-install/providers`` and the agent pages (they name a public profile) up to date.

    Never raises, like the per-entity convergence: a map that is briefly stale must not fail the write that changed the row.
    """
    try:
        if await storage_provider.get_storage(Collection).get(SYSTEM_COLLECTION_ID) is None:
            return False
        tree = _make_tree(storage_provider, provider_registry, semantic_search_registry)
        live = await _live_pages(storage_provider)
        written = await _converge(tree, live)
        written += await _prune_live(
            storage_provider, tree, live, provider_registry=provider_registry, semantic_search_registry=semantic_search_registry,
        )
        return written > 0
    except Exception:  # noqa: BLE001 - never fail the write that changed the row
        logger.exception("system collection: converging the provider pages failed")
        return False


# --- coalescing ------------------------------------------------------------------------------------------------------------------------------
# A bulk change fires one event per entity, and each used to rewrite the whole subtree index (a scan of every row of the kind) or, for a
# provider or a profile, the whole provider map and every agent page: O(N^2) for N changes. The index is a function of the FINAL state, so
# the rewrite is deferred per (storage, kind) and runs once, ``_INDEX_DEBOUNCE_S`` after the last change of a burst (trailing edge).

#: Quiet time after the last change of a burst before the index of its kind is rebuilt.
_INDEX_DEBOUNCE_S = 0.25


class _Pending:
    def __init__(self, run: Callable[[], Awaitable[Any]], deadline: float) -> None:
        self.run, self.deadline, self.dirty = run, deadline, False
        self.wake = asyncio.Event()
        self.task: asyncio.Task | None = None


_PENDING: dict[tuple[int, str], _Pending] = {}


def _schedule(storage_provider, kind: str, run: Callable[[], Awaitable[Any]]) -> None:
    """Rebuild ``kind``'s index once the burst of changes it is part of has been quiet for ``_INDEX_DEBOUNCE_S``; the latest ``run`` wins."""
    loop = asyncio.get_running_loop()
    key = (id(storage_provider), kind)
    pending = _PENDING.get(key)
    if pending is not None:
        pending.run, pending.deadline, pending.dirty = run, loop.time() + _INDEX_DEBOUNCE_S, True
        return
    pending = _Pending(run, loop.time() + _INDEX_DEBOUNCE_S)
    _PENDING[key] = pending
    pending.task = loop.create_task(_drain(key, pending))


async def _drain(key: tuple[int, str], pending: _Pending) -> None:
    loop = asyncio.get_running_loop()
    try:
        while True:
            wait = pending.deadline - loop.time()
            if wait > 0:
                try:
                    await asyncio.wait_for(pending.wake.wait(), wait)
                except TimeoutError:
                    pass
                pending.wake.clear()
                continue
            pending.dirty = False
            try:
                await pending.run()
            except Exception:  # noqa: BLE001 - a rebuild never takes the dispatcher down
                logger.exception("system collection: rebuilding the %s index failed", key[1])
            if not pending.dirty:                         # nothing arrived while it ran: done (no await between here and the pop)
                return
    finally:
        if _PENDING.get(key) is pending:
            del _PENDING[key]


async def settle() -> None:
    """Run every deferred index rebuild now and wait for it: the end of a burst for a test, and the flush at shutdown."""
    while _PENDING:
        batch = list(_PENDING.values())
        for pending in batch:
            pending.deadline = 0.0
            pending.wake.set()
        await asyncio.gather(*(p.task for p in batch if p.task is not None), return_exceptions=True)


async def _rewrite_kind_index(storage_provider, entity_type: str, provider_registry, semantic_search_registry) -> bool:
    """Re-render the ``this-install/<kind>`` index from the rows as they are now; True when the page was written."""
    subtree, model_cls, _render, title = _entity_kinds()[entity_type]
    if await storage_provider.get_storage(Collection).get(SYSTEM_COLLECTION_ID) is None:
        return False
    tree = _make_tree(storage_provider, provider_registry, semantic_search_registry)
    rows = await _list_all(storage_provider, model_cls)
    children = [(f"{subtree}/{_live_slug(r.id)}", r.id) for r in rows if _listed(r)]
    index = _live_page(subtree, _index_body(title, children), summary=_LIVE_INDEX_SUMMARIES.get(subtree, ""))
    try:
        current = await tree.read(collection_id=SYSTEM_COLLECTION_ID, path=subtree, with_children=False)
    except PrimerError:
        current = None
    if current is not None and current.body == index.body and current.document.title == index.title and current.document.meta == index.meta:
        return False
    await _write_tree_page(tree, path=subtree, body=index.body, title=index.title, meta=index.meta)
    return True


async def converge_entity(
    storage_provider, *, entity_type: str, entity_id: str,
    provider_registry=None, semantic_search_registry=None, coalesce: bool = False,
) -> bool:
    """Bring one entity's page in the system collection up to date.

    Called from the CRUD CDC hooks so that creating, editing or deleting
    an agent, graph or collection is reflected immediately, rather than
    waiting for the next startup regeneration. It writes
    ``this-install/<kind>/<id>`` and re-renders the ``this-install/<kind>``
    index that links to it. When the registries are supplied the write
    carries the indexing hooks, so the change reaches the vector store too
    and the entity becomes searchable at once.

    Deliberately narrow: it writes the entity's own page and re-renders
    the one subtree index that links to it. Running the full
    regeneration per mutation would enumerate every toolset provider's
    tools on each write, which is the slow, network-touching part of
    that pass and has no business on a CRUD path.

    ``coalesce`` (the event dispatcher): the subtree index (and, for a provider or a profile, the whole provider map) is not rebuilt per
    event but once per burst, ``_INDEX_DEBOUNCE_S`` after the last change, from the rows as they are then; ``settle()`` runs it at once.
    The entity's own page is still written at once. The return value then says only whether the entity's own page was written.

    Returns True when something was written. Never raises: a system
    collection that is briefly stale must not fail the write that
    changed the entity.
    """
    kinds = _entity_kinds()
    if entity_type == "model_profile":
        _forget_public_profile_ids(storage_provider)
    if entity_type in _PROVIDER_KINDS:
        if coalesce:
            _schedule(storage_provider, "providers", lambda: _converge_providers(
                storage_provider, provider_registry=provider_registry, semantic_search_registry=semantic_search_registry,
            ))
            return False
        return await _converge_providers(
            storage_provider, provider_registry=provider_registry, semantic_search_registry=semantic_search_registry,
        )
    if entity_type not in kinds:
        return False
    subtree, model_cls, render, title = kinds[entity_type]

    try:
        colls = storage_provider.get_storage(Collection)
        if await colls.get(SYSTEM_COLLECTION_ID) is None:
            return False

        tree = _make_tree(storage_provider, provider_registry, semantic_search_registry)

        entity = await storage_provider.get_storage(model_cls).get(entity_id)
        path = f"{subtree}/{_live_slug(entity_id)}"
        wrote_page = False

        if entity is None or not _listed(entity):
            # Gone, not public (any more), or the system collection itself,
            # which never lists itself: drop the page if one is there.
            try:
                await tree.delete(
                    collection_id=SYSTEM_COLLECTION_ID, path=path,
                    recursive=True,
                )
            except PrimerError:
                pass
            wrote_page = True
        else:
            if entity_type == "agent":
                body = _agent_body(entity, await _public_profile_ids(storage_provider, cached=True))
            elif entity_type == "workspace":
                body = _workspace_body(entity, *await _public_workspace_parts(storage_provider))
            else:
                body = render(entity)
            page = _live_page(path, body)
            try:
                current = await tree.read(
                    collection_id=SYSTEM_COLLECTION_ID, path=path, with_children=False,
                )
            except PrimerError:
                current = None
            if (
                current is None
                or current.body != page.body
                or current.document.title != page.title
                or current.document.meta != page.meta
            ):
                await _write_tree_page(
                    tree, path=path, body=page.body,
                    title=page.title, meta=page.meta,
                )
                wrote_page = True

        # Re-render the subtree index so its links match what is there.
        if coalesce:
            _schedule(storage_provider, entity_type, lambda: _rewrite_kind_index(
                storage_provider, entity_type, provider_registry, semantic_search_registry,
            ))
            return wrote_page
        wrote_index = await _rewrite_kind_index(storage_provider, entity_type, provider_registry, semantic_search_registry)
        return wrote_page or wrote_index
    except Exception:  # noqa: BLE001 - never fail the entity write
        logger.exception(
            "system collection: converging %s %r failed", entity_type, entity_id,
        )
        return False


__all__ = [
    "LIVE_ROOT",
    "SYSTEM_COLLECTION_ID",
    "WIKI_TITLE",
    "converge_entity",
    "regenerate_system_collection",
    "settle",
]
