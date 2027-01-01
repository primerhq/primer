"""Workspace registry: one backend per ``WorkspaceProvider`` row, plus :meth:`get_workspace` and :meth:`destroy`."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal

from pydantic_core import to_jsonable_python

from primer.bootstrap.prime import is_reserved_user_default_id, is_user_default_workspace, resolve_default_workspace_id
from primer.access.person import Person
from primer.api.registries._invalidation import BusInvalidated
from primer.api.registries.retirement import AdapterRetirement
from primer.access.policy import level_of
from primer.int.coordinator import InvalidationTopic
from primer.model.access import Access
from primer.model.common import dump_for_storage
from primer.model.except_ import ConflictError, ConfigError, NotFoundError, ValidationError
from primer.model.workspace_refusal import (
    MachineOfflineError,
    ReservedWorkspaceError,
    WorkspaceNotImplementedError,
    WorkspaceRefusedError,
)
from primer.model.workspace import WORKSPACE_ID_PATTERN, Workspace as WorkspaceRow
from primer.model.workspace import (
    ContainerTemplateConfig,
    KubernetesTemplateConfig,
    WorkspaceChannelLink,
    WorkspaceProvider,
    WorkspaceProviderType,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
    validate_kubernetes_workspace_volume_identity,
    validate_workspace_root,
)
from primer.secret.placeholders import resolve_row
from primer.secret.references import referrer_identity, secret_referrer_after_write
from primer.storage import raw_generation
from primer.workspace.browser import may_have_a_browser
from primer.workspace.env_names import refuse_bad_env_names
from primer.workspace.files import FileResolvers
from primer.workspace.local_policy import LocalWorkspacePolicy
from primer.workspace.probe import unfinished_delete_reason
from primer.workspace.resolvers import (
    make_document_resolver,
    make_secret_resolver,
)
from primer.workspace.session_reconcile import reconcile_sessions_to_workspace_lost
from primer.workspace.size_overrides import (
    asks_for_a_size,
    refuse_oversized_template_sizes,
    refuse_unsupported_resource_overrides,
)


if TYPE_CHECKING:
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage_provider import StorageProvider
    from primer.int.workspace import Workspace, WorkspaceBackend
    from primer.workspace.factory import RemoteDeps


logger = logging.getLogger(__name__)

#: How many times :meth:`WorkspaceRegistry._mark_terminating` reads the phase again when it moved under the fenced mark.
_MARK_TRIES = 3


#: The phase every create door writes a new row with; the probe's first good ping promotes it to ``running``.
NEW_WORKSPACE_PHASE: Literal["pending"] = "pending"


def new_workspace_row(
    *,
    workspace_id: str,
    template: WorkspaceTemplate,
    overrides: WorkspaceTemplateOverrides | None,
    live: "Workspace",
    name: str | None = None,
    purpose: str | None = None,
    retention: Literal["kept", "throwaway"] = "throwaway",
    reply_binding: WorkspaceChannelLink | None = None,
    access: Access | None = None,
    person: Person | None = None,
) -> WorkspaceRow:
    """The durable row of a freshly materialised workspace, as every create door writes it.

    ``access`` is the creator as sole owner (None: an unowned bootstrap row). ``person`` becomes ``secret_referrer``
    when the overrides reference a secret.
    """
    return WorkspaceRow(
        id=workspace_id,
        name=name,
        purpose=purpose,
        retention=retention,
        template_id=template.id,
        template_snapshot=template,
        provider_id=template.provider_id,
        overrides=overrides,
        created_at=datetime.now(timezone.utc),
        phase=NEW_WORKSPACE_PHASE,
        runtime_meta=live.runtime_meta,
        reply_binding=reply_binding,
        access=access or Access(),
        secret_referrer=secret_referrer_after_write(
            overrides or WorkspaceTemplateOverrides(),
            None,
            person.user_id if person is not None else None,
        ),
    )


def _make_default_factory(
    subprocess_timeout_seconds: float = 120.0,
    remote: "RemoteDeps | None" = None,
) -> "Callable[[WorkspaceProvider], WorkspaceBackend]":
    """A backend factory carrying the subprocess timeout and the remote-machine link."""
    def _factory(provider: WorkspaceProvider) -> "WorkspaceBackend":  # pragma: no cover
        from primer.workspace.factory import WorkspaceBackendFactory
        return WorkspaceBackendFactory.create(
            provider,
            subprocess_timeout_seconds=subprocess_timeout_seconds,
            remote=remote,
        )
    return _factory


# Back-compat shim: kept so existing test code that imports _default_factory
# or passes factory=None still works (zero timeout argument -> default 120s).
def _default_factory(
    provider: WorkspaceProvider,
) -> "WorkspaceBackend":  # pragma: no cover
    """Production dispatch via :class:`WorkspaceBackendFactory`, imported lazily."""
    from primer.workspace.factory import WorkspaceBackendFactory

    return WorkspaceBackendFactory.create(provider)


class WorkspaceRegistry(BusInvalidated):
    """Lazy backend cache keyed by :class:`WorkspaceProvider` row id."""

    def __init__(
        self,
        storage_provider: "StorageProvider",
        *,
        factory: Callable[[WorkspaceProvider], "WorkspaceBackend"] | None = None,
        subprocess_timeout_seconds: float = 120.0,
        secret_provider: "SecretProvider | None" = None,
        local_policy: LocalWorkspacePolicy | None = None,
        remote: "RemoteDeps | None" = None,
    ) -> None:
        self._sp = storage_provider
        self._secret_provider = secret_provider
        # The default policy is permissive.
        self._local_policy = local_policy or LocalWorkspacePolicy()
        # If a custom factory is supplied, use it as-is; otherwise build a
        # default factory that captures the configured subprocess timeout.
        self._factory = factory or _make_default_factory(
            subprocess_timeout_seconds, remote
        )
        self._cache: dict[str, "WorkspaceBackend"] = {}
        # The provider row, secrets filled in, that each cached backend was built from, and how many flushes there had
        # been when it was last read: after another one, an edit may have been missed.
        self._built_from: dict[str, WorkspaceProvider] = {}
        self._read_at: dict[str, int] = {}
        self._flushes = 0
        self._lock = asyncio.Lock()
        self._retirement = AdapterRetirement()                 # only a bus-reconnect flush retires; an edit still closes the backend at once
        self._init_invalidation(InvalidationTopic.WORKSPACE_PROVIDER)
        # Workspace ids a destroy() is running for in this process (a count, so two overlapping destroys of one id hold the mark until both end).
        self._destroying: dict[str, int] = {}
        # Creates of one explicit workspace id in this process, run one at a time: a lock and how many creates hold or
        # wait on it.
        self._creating: dict[str, tuple[asyncio.Lock, list[int]]] = {}

    # ---- backend cache -----------------------------------------------

    @property
    def local_policy(self) -> LocalWorkspacePolicy:
        """Where a workspace on a local provider may be used; the health route and the create paths read it."""
        return self._local_policy

    async def get_backend(self, provider_id: str) -> "WorkspaceBackend":
        """The backend for *provider_id*, the ONE funnel every workspace access passes through.

        :class:`WorkspaceRefusedError` for a local provider the deployment refuses, BEFORE the backend is built, so it
        never creates directories here.
        """
        async with self._lock:
            cached = self._cache.get(provider_id)
            flushes = self._flushes
            if cached is not None and self._read_at.get(provider_id, 0) == flushes:
                return cached
            row = await self._sp.get_storage(WorkspaceProvider).get(provider_id)
            if row is None:
                raise NotFoundError(
                    f"WorkspaceProvider {provider_id!r} does not exist"
                )
            # Credential fields may hold ${secret:NAME}, resolved as the row's recorded referrer; a disabled one fails
            # closed.
            row = await resolve_row(
                row, self._secret_provider,
                identity=await referrer_identity(row, self._sp, site=f"workspace provider {provider_id!r}"),
                site=f"workspace provider {provider_id!r}",
            )
            self._local_policy.check_provider(row)
            if cached is not None:
                if row == self._built_from.get(provider_id):
                    self._read_at[provider_id] = flushes
                    return cached
                self._retirement.retire(self._cache.pop(provider_id))
            backend = self._factory(row)             # not instrumented: it is retired after the idle period alone
            await backend.initialize()
            self._cache[provider_id] = backend
            self._built_from[provider_id] = row
            self._read_at[provider_id] = flushes
            return backend

    async def check_workspace_allowed(self, workspace_id: str) -> None:
        """Raise :class:`WorkspaceRefusedError` for a workspace on a refused provider, from the rows alone (no backend
        built).
        """
        if not self._local_policy.refuses_local:
            return
        row = await self.get_workspace_row(workspace_id)
        provider = await self._sp.get_storage(WorkspaceProvider).get(row.provider_id)
        if provider is None:
            return
        try:
            self._local_policy.check_provider(provider)
        except WorkspaceRefusedError as exc:
            raise exc.for_workspace(workspace_id) from None

    async def _invalidate_local(self, provider_id: str) -> None:
        async with self._lock:
            backend = self._cache.pop(provider_id, None)
        if backend is not None:
            await backend.aclose()

    def _flush_local(self) -> None:
        """A bus reconnect may have dropped evictions: the next get of each backend looks whether its row has changed. The
        connection is lost whenever the database is, and closing a backend cuts the turns that run in its workspaces.
        """
        self._flushes += 1

    async def aclose(self) -> None:
        await self._unbind_invalidation_bus()
        async with self._lock:
            backends = list(self._cache.values())
            self._cache.clear()
        for backend in backends:
            try:
                await backend.aclose()
            except Exception as exc:  # noqa: BLE001 -- best-effort
                logger.warning(
                    "WorkspaceRegistry: aclose failed on %s: %s",
                    type(backend).__name__,
                    exc,
                )
        await self._retirement.close_all()

    # ---- per-workspace helpers ---------------------------------------

    def is_being_destroyed(self, workspace_id: str) -> bool:
        """Whether a :meth:`destroy` of *workspace_id* is running in this process.

        The row lives until the end, so a caller whose write to the workspace failed asks here.
        """
        return self._destroying.get(workspace_id, 0) > 0

    async def get_workspace_row(self, workspace_id: str) -> WorkspaceRow:
        """Fetch the persisted ``Workspace`` row; 404 if missing."""
        row = await self._sp.get_storage(WorkspaceRow).get(workspace_id)
        if row is None:
            raise NotFoundError(
                f"Workspace {workspace_id!r} does not exist"
            )
        return row

    async def get_workspace(self, workspace_id: str) -> "Workspace":
        """The live :class:`Workspace` handle; the create-time template snapshot lets any backend re-attach after a
        restart.

        A row with none re-attaches from its template row and gets one (:meth:`_backfill_template_snapshot`).
        """
        row = await self.get_workspace_row(workspace_id)
        try:
            backend = await self.get_backend(row.provider_id)
        except WorkspaceRefusedError as exc:
            # The gate only sees a provider; say which workspace the caller was resolving.
            raise exc.for_workspace(workspace_id) from None
        template = row.template_snapshot
        if template is None:
            template = await self._backfill_template_snapshot(row)
        owner_id = row.access.owners[0] if row.access.owners else None
        fallback = Person(owner_id, "user") if owner_id else None
        if template is not None:
            # Template and override env may hold ${secret:NAME}: resolve the halves separately, as create did. Template
            # references as the template's recorded referrer else the workspace owner; override references as the
            # workspace row's referrer else the owner. A person who lost read access fails closed.
            try:
                template = await resolve_row(
                    template,
                    self._secret_provider,
                    identity=await referrer_identity(template, self._sp, site="workspace template") or fallback,
                    site="workspace template",
                )
                if row.overrides is not None and row.overrides.env:
                    overrides = await resolve_row(
                        row.overrides,
                        self._secret_provider,
                        identity=await referrer_identity(row, self._sp, site="workspace overrides") or fallback,
                        site="workspace overrides",
                    )
                    # Merge the workspace's env overrides as create did, or they are gone after a restart (a container
                    # or pod keeps its own).
                    template = template.model_copy(update={"env": {**template.env, **overrides.env}})
            except ConfigError as exc:
                # Fail closed with a status naming the secret, never its value; a legacy row has no owner to re-share
                # with.
                if owner_id is None:
                    detail = (
                        "workspace env: the workspace has no recorded owner, "
                        f"so its secret cannot be resolved ({exc.message})"
                    )
                else:
                    detail = (
                        "workspace env: the workspace owner may no longer use a "
                        "secret its environment names; re-share it with the owner "
                        f"or remove it from the template or the overrides ({exc.message})"
                    )
                raise ConfigError(detail) from exc
        ws = await backend.get(workspace_id, template=template)
        if ws is None:
            raise NotFoundError(
                f"Workspace {workspace_id!r} row exists but the backend "
                "has no live instance and re-attach failed — the "
                "underlying container/pod may have been destroyed "
                "out-of-band."
            )
        return ws

    async def attached(self, workspace_id: str) -> "Workspace | None":
        """The handle this process holds whose runtime is connected, for a look that must start and attach nothing.

        A local workspace that may have a browser has nothing to start, so it is attached as usual.
        """
        row = await self.get_workspace_row(workspace_id)
        provider = await self._sp.get_storage(WorkspaceProvider).get(row.provider_id)
        if provider is not None and provider.provider == WorkspaceProviderType.LOCAL:
            # A sandboxed one shows no browser: not worth attaching for a look that comes every few seconds.
            return await self.get_workspace(workspace_id) if may_have_a_browser(row.template_snapshot) else None
        backend = self._cache.get(row.provider_id)
        handle = None if backend is None else backend.held(workspace_id)
        return handle if handle is not None and handle.connected else None

    async def _backfill_template_snapshot(self, row: WorkspaceRow) -> WorkspaceTemplate | None:
        """The template a row without a snapshot re-attaches with, written back as its snapshot (older processes still
        write such rows).

        A ``patch_if`` of ``template_snapshot`` alone, guarded on ``template_id`` and an absent snapshot; best effort.
        None when the template is gone.
        """
        template = await self._sp.get_storage(WorkspaceTemplate).get(row.template_id)
        if template is None:
            logger.warning(
                "workspace %s has no template snapshot and its template %r no longer exists: it cannot be re-attached",
                row.id, row.template_id,
            )
            return None
        storage = self._sp.get_storage(WorkspaceRow)
        try:
            written = await storage.patch_if(
                row.id,
                {"template_snapshot": dump_for_storage(template)},
                where={"template_id": [raw_generation(row, "template_id")], "template_snapshot": [None]},
            )
            if written is None:
                written = await storage.get(row.id)      # a snapshot was written meanwhile: that one is the workspace's
        except Exception:  # noqa: BLE001 - best effort: the re-attach does not depend on the write
            logger.warning("workspace %s: writing the missing template snapshot failed", row.id, exc_info=True)
            return template
        if written is not None and written.template_snapshot is not None:
            return written.template_snapshot
        return template

    async def materialise(
        self,
        *,
        template: WorkspaceTemplate,
        overrides: WorkspaceTemplateOverrides | None = None,
        workspace_id: str | None = None,
        person: Person | None = None,
    ) -> "Workspace":
        """Create a live workspace on the right backend (no row), refusing bad input BEFORE any backend runs.

        ``person`` must hold a use grant on the provider (else the same 404 as a missing one), and file mounts are read
        as them. A ``workspace_id`` is checked here, the ONE point every create passes: one DNS-1123 label. Also
        refused: a size the provider cannot honour (422 naming ``overrides.resources.<field>``), env names Kubernetes
        rejects or the platform sets, sizes above the maxima, and ``agent_sandbox``.
        """
        if workspace_id is not None and re.fullmatch(
            WORKSPACE_ID_PATTERN, workspace_id
        ) is None:
            raise ValidationError(
                f"workspace id {workspace_id!r} is not a valid workspace id: "
                "expected one DNS-1123 label (lowercase letters, digits and "
                f"'-', at most 63 characters) matching {WORKSPACE_ID_PATTERN} "
                "(it names a directory under the workspace root)"
            )
        # The provider's refusal first: a provider that does not exist is get_backend's 404, not these checks'.
        provider = await self._sp.get_storage(WorkspaceProvider).get(template.provider_id)
        if person is not None and provider is not None and level_of(person, provider.access) is None:
            raise NotFoundError(f"WorkspaceProvider {template.provider_id!r} does not exist")
        if provider is not None and provider.config.kind == "kubernetes" and getattr(provider.config, "variant", "system") == "agent_sandbox":
            raise WorkspaceNotImplementedError(provider.id)
        # Input checks before any backend runs; override sizes carry their maxima in the model.
        refuse_bad_env_names(template, overrides)
        if isinstance(template.backend, KubernetesTemplateConfig):
            try:
                validate_kubernetes_workspace_volume_identity(
                    template.backend.extra_volumes,
                    template.backend.extra_volume_mounts,
                )
            except ValueError as exc:
                raise ValidationError(f"template {template.id!r} has an unsafe Kubernetes volume identity: {exc}") from exc
        if isinstance(template.backend, (ContainerTemplateConfig, KubernetesTemplateConfig)):
            try:
                validate_workspace_root(template.backend.workdir)
            except ValueError as exc:
                raise ValidationError(
                    f"template {template.id!r} sets backend.workdir to an unsafe workspace root: {exc}"
                ) from exc
        refuse_oversized_template_sizes(template, overrides)
        if provider is not None and asks_for_a_size(overrides):
            # A remote provider takes templates of all three kinds, so the size rule follows the TEMPLATE's kind.
            size_rule_kind = (
                template.backend.kind if provider.config.kind == "remote" else provider.config.kind
            )
            refuse_unsupported_resource_overrides(size_rule_kind, overrides)
        # Env values may hold ${secret:NAME}, resolved after every other refusal; the row keeps the placeholder. A
        # template's recorded referrer resolves its own references, else the creator does.
        if self._secret_provider is not None:
            template = await resolve_row(
                template, self._secret_provider,
                identity=await referrer_identity(template, self._sp, site="workspace template") or person,
                site="workspace template",
            )
            if overrides is not None:
                overrides = await resolve_row(
                    overrides, self._secret_provider, identity=person, site="workspace overrides"
                )
        backend = await self.get_backend(template.provider_id)
        resolvers = FileResolvers(
            document_resolver=make_document_resolver(self._sp, person),
            secret_resolver=(
                make_secret_resolver(self._secret_provider)
                if self._secret_provider is not None
                else None
            ),
        )
        return await backend.create(
            template,
            overrides=overrides,
            workspace_id=workspace_id,
            resolvers=resolvers,
        )

    async def create(
        self,
        *,
        template: WorkspaceTemplate,
        overrides: WorkspaceTemplateOverrides | None = None,
        workspace_id: str | None = None,
        name: str | None = None,
        purpose: str | None = None,
        retention: Literal["kept", "throwaway"] = "throwaway",
        reply_binding: WorkspaceChannelLink | None = None,
        access: Access | None = None,
        person: Person | None = None,
    ) -> WorkspaceRow:
        """Create a workspace, live instance then row: the one path of ``POST /v1/workspaces`` and the
        ``create_workspace`` tool.

        The row is written LAST, so any failure or cancel tears the instance down, or nothing ever would. Creates of one
        explicit id in this process run one at a time, as a local backend ADOPTS an existing directory. A row conflict
        for a given id is never rolled back: the instance is the winner's.
        """
        if workspace_id is None:
            return await self._create(
                template=template, overrides=overrides, workspace_id=None, name=name, purpose=purpose,
                retention=retention, reply_binding=reply_binding, access=access, person=person,
            )
        # Every caller is a client door; the platform creates a user's default itself.
        if await is_reserved_user_default_id(self._sp, workspace_id):
            raise ConflictError(f"Workspace id {workspace_id!r} is reserved: ws-<user id> is that user's default workspace")
        lock, holders = self._creating.setdefault(workspace_id, (asyncio.Lock(), [0]))
        holders[0] += 1
        try:
            async with lock:
                if await self._sp.get_storage(WorkspaceRow).get(workspace_id) is not None:
                    raise ConflictError(f"Workspace with id {workspace_id!r} already exists")
                return await self._create(
                    template=template, overrides=overrides, workspace_id=workspace_id, name=name, purpose=purpose,
                    retention=retention, reply_binding=reply_binding, access=access, person=person,
                )
        finally:
            holders[0] -= 1
            if holders[0] == 0:
                self._creating.pop(workspace_id, None)

    async def _create(
        self,
        *,
        template: WorkspaceTemplate,
        overrides: WorkspaceTemplateOverrides | None,
        workspace_id: str | None,
        name: str | None,
        purpose: str | None = None,
        retention: Literal["kept", "throwaway"] = "throwaway",
        reply_binding: WorkspaceChannelLink | None,
        access: Access | None = None,
        person: Person | None = None,
    ) -> WorkspaceRow:
        """:meth:`create`'s body: materialise, then the row, with the rollback."""
        if person is not None and person.artifact_id is not None and (overrides is not None or reply_binding is not None):
            # Its commands, files and variables would be the page's, and so would where the approvals of its runs are asked.
            raise ValidationError("A page creates a workspace as its template says: without overrides and without a reply binding.")
        live = await self.materialise(template=template, overrides=overrides, workspace_id=workspace_id, person=person)
        try:
            row = new_workspace_row(
                workspace_id=workspace_id if workspace_id is not None else live.id,
                template=template,
                overrides=overrides,
                live=live,
                name=name,
                purpose=purpose,
                retention=retention,
                reply_binding=reply_binding,
                access=access,
                person=person,
            )
            await self._sp.get_storage(WorkspaceRow).create(row)
        except BaseException as exc:
            if workspace_id is not None and isinstance(exc, ConflictError):
                # Another process won the row for this id: the live instance is the winner's, so it is not torn down.
                logger.warning("create_workspace: workspace %s was created by another caller first; its instance is left alone", workspace_id)
                raise
            try:
                backend = await self.get_backend(template.provider_id)
                await backend.destroy(live.id)
            except Exception:
                logger.exception("create_workspace: failed to roll back orphaned live workspace %s after a post-materialise error", live.id)
            raise
        return row

    async def destroy(self, workspace_id: str, *, forget: bool = False) -> None:
        """Destroy the live workspace AND drop the row: the one funnel every workspace delete passes.

        Default workspaces raise :class:`ReservedWorkspaceError` first. An offline machine raises
        :class:`MachineOfflineError`, row untouched, unless ``forget``. Order: mark ``terminating``, tear down the
        runtime, end open sessions ``workspace_lost``, delete the stored files, cut its pages loose, delete the row (once
        it is gone they cannot be reconciled). A failed session read is logged, not retried. While it runs
        :meth:`is_being_destroyed` is true and a session start refuses.
        """
        if workspace_id == await resolve_default_workspace_id(self._sp) or await is_user_default_workspace(self._sp, workspace_id):
            raise ReservedWorkspaceError(workspace_id)
        row = await self.get_workspace_row(workspace_id)
        # From here to the row delete the runtime may be gone while the row still says the workspace exists: see is_being_destroyed.
        self._destroying[workspace_id] = self._destroying.get(workspace_id, 0) + 1
        try:
            forgotten = await self._forgets_an_offline_machine(row, forget=forget)
            marked_from = await self._mark_terminating(workspace_id)
            teardown_started = False
            try:
                try:
                    backend = None if forgotten else await self.get_backend(row.provider_id)
                except WorkspaceRefusedError:
                    # An explicit destroy abandons a refused local workspace: only the row and sessions go, its disk
                    # stays.
                    logger.warning(
                        "WorkspaceRegistry: destroying workspace %s on the refused local provider %s drops "
                        "its row only; its files are left in place",
                        workspace_id, row.provider_id,
                    )
                    backend = None
                teardown_started = True
                try:
                    if backend is not None:
                        await backend.destroy(workspace_id)
                except NotFoundError:
                    # No live instance: still drop the row so a re-create does not collide.
                    pass
                except MachineOfflineError as exc:
                    if not forget:
                        raise
                    logger.warning(
                        "WorkspaceRegistry: forgetting workspace %s, which its machine cannot delete (%s); its files are "
                        "left there", workspace_id, exc.message,
                    )

                from primer.artifacts.service import leave_workspace
                from primer.object_store.stored_files import delete_workspace_files

                await reconcile_sessions_to_workspace_lost(self._sp, workspace_id)
                # Sessions go with their workspace, or they are orphans only an admin could delete. Best effort.
                try:
                    from primer.session.purge import purge_workspace_sessions

                    await purge_workspace_sessions(self._sp, workspace_id)
                except Exception:  # noqa: BLE001 - a failure leaves the orphans the retention sweep (when configured) removes; the destroy goes on
                    logger.warning("WorkspaceRegistry: could not delete the sessions of workspace %s", workspace_id, exc_info=True)
                # No write can add one now: it locks the workspace's row and finds it terminating. A failure here keeps the row,
                # so deleting the workspace again finishes the job.
                await delete_workspace_files(self._sp, workspace_id)
                await leave_workspace(self._sp, workspace_id)
                await self._sp.get_storage(WorkspaceRow).delete(workspace_id)
                # The mark is lifted when another destroy of it fails, so a file or a page may have come in just before the row went.
                try:
                    await delete_workspace_files(self._sp, workspace_id)
                    await leave_workspace(self._sp, workspace_id)
                except Exception:  # noqa: BLE001 - the workspace is gone, which is what was asked
                    logger.warning("WorkspaceRegistry: could not look for late files and pages of workspace %s", workspace_id, exc_info=True)
            except BaseException as exc:
                # BaseException: a cancel leaves the teardown as unfinished as an error does; an offline machine changed
                # nothing.
                torn_down = teardown_started and not isinstance(exc, MachineOfflineError)
                await self._after_a_failed_destroy(workspace_id, exc, teardown_started=torn_down, marked_from=marked_from)
                raise
        finally:
            left = self._destroying[workspace_id] - 1
            if left > 0:
                self._destroying[workspace_id] = left
            else:
                del self._destroying[workspace_id]

    async def check_reachable(self, workspace_id: str) -> None:
        """Raise :class:`MachineOfflineError` when the workspace's machine cannot be reached now; ask before a change
        that must not be half made.

        A gone workspace or an unresolvable backend does not raise.
        """
        try:
            row = await self.get_workspace_row(workspace_id)
            backend = await self.get_backend(row.provider_id)
        except Exception:  # noqa: BLE001 - see above
            return
        try:
            await backend.check_reachable()
        except MachineOfflineError as exc:
            raise exc.for_workspace(workspace_id) from None

    async def _forgets_an_offline_machine(self, row: WorkspaceRow, *, forget: bool) -> bool:
        """Ask before anything is marked: an offline machine raises unless ``forget``, which returns True."""
        try:
            await self.check_reachable(row.id)
        except MachineOfflineError:
            if not forget:
                raise
            logger.warning(
                "WorkspaceRegistry: forgetting workspace %s on the offline provider %s drops its row only; "
                "its files are left on the machine", row.id, row.provider_id,
            )
            return True
        return False

    async def _mark_terminating(self, workspace_id: str) -> str | None:
        """Write ``phase = terminating`` and return the phase it replaced, or None if another destroy already marked it.

        A field-scoped write fenced on the phase just read, re-read a few times if it moves, so a rename or probe stamp
        survives.
        """
        storage = self._sp.get_storage(WorkspaceRow)
        # Timed, so the probe can fail a mark whose destroy died with its process.
        mark = {"phase": "terminating", "terminating_since": to_jsonable_python(datetime.now(timezone.utc))}
        for _ in range(_MARK_TRIES):
            current = await self.get_workspace_row(workspace_id)
            if current.phase == "terminating":
                return None
            written = await storage.patch_if(
                workspace_id, mark, where={"phase": [raw_generation(current, "phase")]},
            )
            if written is not None:
                return current.phase
        written = await storage.patch_if(workspace_id, mark, where={"phase": ["pending", "running", "failed"]})
        return current.phase if written is not None else None

    async def _after_a_failed_destroy(
        self, workspace_id: str, exc: BaseException, *, teardown_started: bool, marked_from: str | None,
    ) -> None:
        """Leave a true phase after a destroy failed or was cancelled past its ``terminating`` mark.

        Nothing torn down (backend unresolved, machine offline): put the replaced phase back. Teardown or row delete
        failed (the runtime may be gone): ``failed`` with a reason, and open sessions end ``workspace_lost``; the probe
        can recover an intact one. Both writes are fenced on ``terminating``, best effort.
        """
        storage = self._sp.get_storage(WorkspaceRow)
        try:
            if not teardown_started:
                if marked_from is not None:
                    await storage.patch_if(workspace_id, {"phase": marked_from}, where={"phase": ["terminating"]})
                return
            cause = " ".join(str(exc).split()) or type(exc).__name__
            reason = unfinished_delete_reason(f"{type(exc).__name__}: {cause[:300]}")
            written = await storage.patch_if(
                workspace_id, {"phase": "failed", "failure_reason": reason}, where={"phase": ["terminating"]},
            )
            if written is not None:
                await reconcile_sessions_to_workspace_lost(self._sp, workspace_id)
        except NotFoundError:
            return      # the row is gone after all: nothing is left to describe
        except Exception:  # noqa: BLE001 - best effort, never masks the destroy's own error
            logger.warning(
                "WorkspaceRegistry: destroy of %s failed and its phase could not be corrected; the row stays terminating",
                workspace_id, exc_info=True,
            )


__all__ = ["NEW_WORKSPACE_PHASE", "WorkspaceRegistry", "new_workspace_row"]
