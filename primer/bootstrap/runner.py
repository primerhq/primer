"""BootstrapRunner: idempotent first-boot creation of the reserved providers.

Each ``_ensure_*`` step is independent. The completion marker (``system_state.bootstrap_completed_at``) is stamped only
when every step succeeded, so a failed run is retried later (or by ``primer init --force``).
"""

from __future__ import annotations

import asyncio
import copy
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from primer.common.optional import has_extra
from primer.model.access import Access
from primer.model.except_ import ConfigError, ConflictError
from primer.object_store.filesystem import prepare_root
from primer.bootstrap.defaults import (
    RESERVED_CROSS_ENCODERS,
    RESERVED_EMBEDDERS,
    RESERVED_HUGGINGFACE_CROSS_ENCODER,
    RESERVED_HUGGINGFACE_EMBEDDER,
    RESERVED_LANCE_SSP,
    RESERVED_LOCAL_WORKSPACE_PROVIDER,
    RESERVED_LOCAL_WORKSPACE_TEMPLATE,
    RESERVED_PGVECTOR_SSP,
    RESERVED_SSPS,
    RESERVED_WORKSPACE_PROVIDERS,
    RESERVED_WORKSPACE_TEMPLATES,
)
from primer.model.provider import (
    CrossEncoderProvider,
    EmbeddingProvider,
    SemanticSearchProvider,
    StorageProviderType,
)
from primer.model.providers.object_store import (
    ACTIVE_OBJECT_STORE_CONFIG_ID,
    LOCAL_OBJECT_STORE_ID,
    ActiveObjectStoreConfig,
    ObjectStoreProvider,
)
from primer.model.providers.storage import PostgresConfig, StorageProviderConfig
from primer.model.providers.vector import PgVectorConfig
from primer.model.workspace import WorkspaceProvider, WorkspaceTemplate

if TYPE_CHECKING:
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)


@dataclass
class BootstrapResult:
    """Outcome of one run: reserved ids ``created`` and ``skipped`` (already present), and ``errors`` as ``(id, repr)``
    pairs. Any error withholds the completion marker.
    """

    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)


class BootstrapRunner:
    """Idempotently creates the reserved providers on first boot.

    ``root_dir`` resolves the ``~/.primer`` paths in the factory specs and is not created here. On Postgres,
    ``db_config`` seeds and follows the reserved pgvector provider; a legacy ``vector_store`` block is migrated into it,
    with a WARNING.
    """

    def __init__(
        self,
        *,
        storage: "StorageProvider",
        embedder_storage: "Storage[EmbeddingProvider]",
        ssp_storage: "Storage[SemanticSearchProvider]",
        cross_encoder_storage: "Storage[CrossEncoderProvider]",
        workspace_provider_storage: "Storage[WorkspaceProvider]",
        workspace_template_storage: "Storage[WorkspaceTemplate]",
        root_dir: Path,
        db_config: StorageProviderConfig | None = None,
        legacy_vector_store: dict[str, Any] | None = None,
    ) -> None:
        self._storage = storage
        self._embedder_storage = embedder_storage
        self._ssp_storage = ssp_storage
        self._cross_encoder_storage = cross_encoder_storage
        self._wp_storage = workspace_provider_storage
        self._wt_storage = workspace_template_storage
        self._root_dir = root_dir
        self._db_config = db_config
        self._legacy_vector_store = legacy_vector_store
        self._skip_log = logger.info      # a marked boot repeats the skips every restart: it lowers this to DEBUG

    async def needs_bootstrap(self) -> bool:
        """Return ``True`` iff ``system_state.bootstrap_completed_at IS NULL``."""
        state = await self._storage.get_system_state()
        return state.bootstrap_completed_at is None

    async def run(self, *, force: bool = False) -> BootstrapResult:
        """Create the reserved providers that are missing. ``force`` ignores the completion marker; existing rows
        stay.
        """
        first_boot = await self.needs_bootstrap()
        if not force and not first_boot:
            # The marker is set: rows that need no extra were settled on the first boot. Extra-gated rows are re-checked
            # each boot, so installing an extra creates its rows. The API refuses to delete a reserved row, so nothing
            # is resurrected.
            result = BootstrapResult()
            await self._skip_all_present(result)
            self._skip_log = logger.debug
            try:
                await self._ensure_huggingface_embedder(result)
                await self._ensure_lance_ssp(result)
                await self._ensure_huggingface_cross_encoder(result)
            finally:
                self._skip_log = logger.info
            await self._follow_app_settings()
            return result

        result = BootstrapResult()
        await self._ensure_local_workspace_provider(result)
        await self._ensure_local_workspace_template(result)
        # ``--force`` on an install that is already set up must not move where its files go.
        if first_boot:
            await self._ensure_local_object_store(result)
        await self._ensure_huggingface_embedder(result)
        await self._ensure_pgvector_ssp(result)
        await self._ensure_lance_ssp(result)
        await self._ensure_huggingface_cross_encoder(result)
        await self._follow_app_settings()

        if not result.errors:
            await self._storage.set_bootstrap_completed(datetime.now(UTC))
            logger.info(
                "bootstrap complete — created=%r skipped=%r",
                result.created,
                result.skipped,
            )
        else:
            logger.warning(
                "bootstrap finished with errors — marker NOT stamped; "
                "retry with 'primer init --force'. errors=%r",
                result.errors,
            )

        return result

    async def _ensure_local_workspace_provider(
        self, result: BootstrapResult
    ) -> None:
        reserved_id = RESERVED_LOCAL_WORKSPACE_PROVIDER
        try:
            existing = await self._wp_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
                return

            raw_spec = RESERVED_WORKSPACE_PROVIDERS[reserved_id]
            spec = self._resolve_wp_paths(copy.deepcopy(raw_spec))
            entity = WorkspaceProvider(**spec)
            entity.access = Access(public=True)  # platform-written infrastructure is public
            await self._wp_storage.create(entity)
            result.created.append(reserved_id)
            logger.debug("bootstrap: created workspace provider %r", reserved_id)
        except ConflictError:
            # Another process won the create: normal when the API and every worker boot together. It is skipped, not an
            # error, since an error would withhold the marker.
            result.skipped.append(reserved_id)
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                reserved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_local_workspace_provider failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    async def _ensure_local_workspace_template(
        self, result: BootstrapResult
    ) -> None:
        reserved_id = RESERVED_LOCAL_WORKSPACE_TEMPLATE
        try:
            existing = await self._wt_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
                return

            spec = copy.deepcopy(RESERVED_WORKSPACE_TEMPLATES[reserved_id])
            entity = WorkspaceTemplate(**spec)
            await self._wt_storage.create(entity)
            result.created.append(reserved_id)
            logger.debug("bootstrap: created workspace template %r", reserved_id)
        except ConflictError:
            # Lost the create race: skipped, not an error.
            result.skipped.append(reserved_id)
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                reserved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_local_workspace_template failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    async def _ensure_local_object_store(self, result: BootstrapResult) -> None:
        """Create the local folder store and make it active, not chosen; run() calls it on the first boot only.

        An upgraded install never reaches this step, so its behaviour is unchanged. A folder that cannot be prepared
        logs a WARNING and creates no row: the start must not be held up, and the files go to the database until an
        admin adds a store.
        """
        reserved_id = LOCAL_OBJECT_STORE_ID
        root = (self._root_dir / "objects").resolve()
        provider_storage = self._storage.get_storage(ObjectStoreProvider)
        active_storage = self._storage.get_storage(ActiveObjectStoreConfig)
        try:
            if await provider_storage.get(reserved_id) is None:
                await asyncio.to_thread(prepare_root, str(root))
                entity = ObjectStoreProvider(
                    id=reserved_id,
                    provider="filesystem",
                    config={"root": str(root)},
                )
                try:
                    await provider_storage.create(entity)
                    result.created.append(reserved_id)
                    logger.debug("bootstrap: created object store provider %r", reserved_id)
                except ConflictError:
                    # Another process won the create: skipped, not an error, since an error would withhold the marker.
                    result.skipped.append(reserved_id)
                    logger.debug(
                        "bootstrap: %r created concurrently by another boot",
                        reserved_id,
                    )
            else:
                result.skipped.append(reserved_id)
            # Also after a stop between the two rows, or when another process made the first one.
            if await active_storage.get(ACTIVE_OBJECT_STORE_CONFIG_ID) is None:
                await self._create_active_object_store_choice(active_storage)
        except ConfigError as exc:
            logger.warning("no local object store: %s; stored files go to the database until an admin adds a store", exc)
            result.skipped.append(reserved_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_local_object_store failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    async def _create_active_object_store_choice(self, active_storage: Storage) -> None:
        """Create the not-chosen active row; a ConflictError means another boot won it, which is fine."""
        try:
            await active_storage.create(
                ActiveObjectStoreConfig(
                    id=ACTIVE_OBJECT_STORE_CONFIG_ID,
                    provider_id=LOCAL_OBJECT_STORE_ID,
                    chosen=False,
                )
            )
        except ConflictError:
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                ACTIVE_OBJECT_STORE_CONFIG_ID,
            )

    async def _ensure_huggingface_embedder(
        self, result: BootstrapResult
    ) -> None:
        reserved_id = RESERVED_HUGGINGFACE_EMBEDDER
        try:
            existing = await self._embedder_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
                return

            # The slim image ships without the ``huggingface`` extra, so a default embedder row would fail at use time.
            if not has_extra("huggingface"):
                result.skipped.append(reserved_id)
                self._skip_log(
                    "bootstrap: skipping default embedder %r — the "
                    "'huggingface' extra (sentence-transformers) is not "
                    "installed",
                    reserved_id,
                )
                return

            spec = copy.deepcopy(RESERVED_EMBEDDERS[reserved_id])
            entity = EmbeddingProvider(**spec)
            entity.access = Access(public=True)  # platform-written infrastructure is public
            await self._embedder_storage.create(entity)
            result.created.append(reserved_id)
            logger.debug("bootstrap: created embedder %r", reserved_id)
        except ConflictError:
            # Lost the create race: skipped, not an error.
            result.skipped.append(reserved_id)
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                reserved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_huggingface_embedder failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    async def _ensure_pgvector_ssp(
        self, result: BootstrapResult
    ) -> None:
        """Seed the reserved pgvector provider, the default vector backend on Postgres, from the app's own connection
        settings.

        A legacy ``vector_store`` block is migrated into the row, with a WARNING. A no-op on SQLite. An unavailable
        pgvector raises; there is no silent fallback to Lance.
        """
        reserved_id = RESERVED_PGVECTOR_SSP
        legacy = self._legacy_vector_store
        migrated = legacy is not None

        if migrated:
            provider = legacy.get("provider")
            if provider != "pgvector":
                raise ConfigError(
                    "legacy 'vector_store' config block: the migration "
                    f"supports only provider 'pgvector', got "
                    f"{provider!r}. Register the backend via POST /v1/ssp "
                    "and remove the 'vector_store' block from your config."
                )
            from pydantic import ValidationError

            try:
                cfg = PgVectorConfig(**(legacy.get("config") or {}))
            except ValidationError as exc:
                raise ConfigError(
                    "legacy 'vector_store' config block: the nested "
                    f"'config' is not a valid pgvector connection config: "
                    f"{exc}"
                ) from exc
            source = "the legacy 'vector_store' config block"
        elif (
            self._db_config is not None
            and self._db_config.provider == StorageProviderType.POSTGRES
            and isinstance(self._db_config.config, PostgresConfig)
        ):
            pg = self._db_config.config
            cfg = PgVectorConfig(
                hostname=pg.hostname,
                port=pg.port,
                database=pg.database,
                username=pg.username,
                password=pg.password,
                db_schema=pg.db_schema,      # two installs on one database keep to a schema each (GI-1)
                pool=pg.pool,
                tls=pg.tls,
                tls_ca=pg.tls_ca,
            )
            source = "the app's Postgres storage settings"
        else:
            # Embedded-SQLite mode: no Postgres to point a pgvector
            # provider at; Lance (extra-gated) is the default there.
            result.skipped.append(reserved_id)
            return

        try:
            existing = await self._ssp_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
            else:
                # No silent fallback: if the selected pgvector backend is
                # unreachable, fail loudly with an actionable error.
                from primer.vector.pgvector import probe_postgres_reachable

                await probe_postgres_reachable(cfg)
                entity = SemanticSearchProvider(
                    id=reserved_id,
                    provider="pgvector",
                    config=cfg,
                )
                entity.access = Access(public=True)  # platform-written infrastructure is public
                await self._ssp_storage.create(entity)
                result.created.append(reserved_id)
                logger.debug("bootstrap: created SSP %r", reserved_id)
        except ConfigError:
            raise
        except ConflictError:
            # Another boot won the create between the miss above and here.
            result.skipped.append(reserved_id)
        except Exception as exc:  # noqa: BLE001 - re-raised with detail
            raise ConfigError(
                f"pgvector bootstrap: the selected pgvector backend "
                f"({source}) is unreachable (host={cfg.hostname}, "
                f"port={cfg.port}, database={cfg.database}): check the "
                "connection settings and make sure the 'vector' extension "
                "can be created on that database "
                "(CREATE EXTENSION IF NOT EXISTS vector). No silent "
                f"fallback to Lance is performed. ({exc})"
            ) from exc

        if migrated:
            logger.warning(
                "DEPRECATION: legacy top-level 'vector_store' config key: "
                "translated into the pgvector semantic-search provider "
                "row %r (the replacement is a persisted provider, "
                "registered via POST /v1/ssp); remove the 'vector_store' "
                "block from your config.",
                reserved_id,
            )

    async def _follow_app_settings(self) -> None:
        """Every boot: bring the reserved pgvector row in step with the app's Postgres settings. Never fails the
        boot.
        """
        db = self._db_config
        if self._legacy_vector_store is not None or db is None or db.provider != StorageProviderType.POSTGRES or not isinstance(db.config, PostgresConfig):
            return
        pg = db.config
        app_cfg = PgVectorConfig(
            hostname=pg.hostname, port=pg.port, database=pg.database, username=pg.username, password=pg.password,
            db_schema=pg.db_schema, pool=pg.pool, tls=pg.tls, tls_ca=pg.tls_ca,
        )
        try:
            existing = await self._ssp_storage.get(RESERVED_PGVECTOR_SSP)
            if existing is not None:
                await self._converge_pgvector_ssp(existing, app_cfg)
        except Exception:  # noqa: BLE001 - a failed convergence leaves the row as it was
            logger.warning("bootstrap: could not bring the reserved pgvector provider in step with the app", exc_info=True)

    async def _converge_pgvector_ssp(self, existing: Any, app_cfg: PgVectorConfig) -> None:
        """Keep the reserved row's password, pool, schema and TLS setting in step with the app's, only while it points
        at the app's own server. TLS follows only when the app sets it: a row's own setting is never cleared.

        The schema moves only while its current one holds no vector collections, so no vector table is orphaned. The
        operator's tuning is never touched.
        """
        old = existing.config
        if not isinstance(old, PgVectorConfig) or (old.hostname, old.port, old.database, old.username) != (
            app_cfg.hostname, app_cfg.port, app_cfg.database, app_cfg.username,
        ):
            return
        changes: dict[str, Any] = {}
        if old.password.get_secret_value() != app_cfg.password.get_secret_value():
            changes["password"] = app_cfg.password
        if old.pool != app_cfg.pool:
            changes["pool"] = app_cfg.pool
        if app_cfg.tls is not None and (old.tls, old.tls_ca) != (app_cfg.tls, app_cfg.tls_ca):
            changes.update(tls=app_cfg.tls, tls_ca=app_cfg.tls_ca)
        if old.db_schema != app_cfg.db_schema:
            from primer.vector import pgvector

            try:
                occupied = await pgvector.catalogue_has_collections(old)
            except Exception as exc:  # noqa: BLE001 - cannot tell: keep the schema the tables may be in
                logger.warning("bootstrap: could not read the vector catalogue of schema %r (%s); the pgvector provider keeps it", old.db_schema, exc)
                occupied = True
            if occupied:
                logger.warning(
                    "bootstrap: the app's database schema is %r but the reserved pgvector provider is on %r, which holds vector collections; it is left "
                    "there (move the collections or edit the provider to change it)", app_cfg.db_schema, old.db_schema,
                )
            else:
                changes["db_schema"] = app_cfg.db_schema
        if changes:
            await self._ssp_storage.update(existing.model_copy(update={"config": old.model_copy(update=changes)}))
            logger.info("bootstrap: reserved pgvector provider follows the app's settings (%s)", ", ".join(sorted(changes)))

    async def _ensure_lance_ssp(
        self, result: BootstrapResult
    ) -> None:
        reserved_id = RESERVED_LANCE_SSP
        try:
            existing = await self._ssp_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
                return

            # A build without the ``lance`` extra must not carry a default provider that cannot open a store.
            if not has_extra("lance"):
                result.skipped.append(reserved_id)
                self._skip_log(
                    "bootstrap: skipping default Lance SSP %r — the 'lance' "
                    "extra (lancedb) is not installed",
                    reserved_id,
                )
                return

            raw_spec = RESERVED_SSPS[reserved_id]
            spec = self._resolve_ssp_paths(copy.deepcopy(raw_spec))
            entity = SemanticSearchProvider(**spec)
            entity.access = Access(public=True)  # platform-written infrastructure is public
            await self._ssp_storage.create(entity)
            result.created.append(reserved_id)
            logger.debug("bootstrap: created SSP %r", reserved_id)
        except ConflictError:
            # Lost the create race: skipped, not an error.
            result.skipped.append(reserved_id)
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                reserved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_lance_ssp failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    async def _ensure_huggingface_cross_encoder(
        self, result: BootstrapResult
    ) -> None:
        reserved_id = RESERVED_HUGGINGFACE_CROSS_ENCODER
        try:
            existing = await self._cross_encoder_storage.get(reserved_id)
            if existing is not None:
                result.skipped.append(reserved_id)
                return

            # Slim image ships without the 'huggingface' extra; don't register
            # a default cross-encoder that can't import at rerank time.
            if not has_extra("huggingface"):
                result.skipped.append(reserved_id)
                self._skip_log(
                    "bootstrap: skipping default cross-encoder %r — the "
                    "'huggingface' extra (sentence-transformers) is not "
                    "installed",
                    reserved_id,
                )
                return

            spec = copy.deepcopy(RESERVED_CROSS_ENCODERS[reserved_id])
            entity = CrossEncoderProvider(**spec)
            entity.access = Access(public=True)  # platform-written infrastructure is public
            await self._cross_encoder_storage.create(entity)
            result.created.append(reserved_id)
            logger.debug("bootstrap: created cross-encoder %r", reserved_id)
        except ConflictError:
            # Lost the create race: skipped, not an error.
            result.skipped.append(reserved_id)
            logger.debug(
                "bootstrap: %r created concurrently by another boot",
                reserved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "bootstrap: _ensure_huggingface_cross_encoder failed: %s", exc
            )
            result.errors.append((reserved_id, repr(exc)))

    def _resolve_wp_paths(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Resolve a ``~/.primer`` ``root_path`` in a workspace-provider spec against ``root_dir``."""
        cfg = spec.get("config", {})
        if isinstance(cfg, dict) and "root_path" in cfg:
            cfg["root_path"] = str(self._resolve_path(str(cfg["root_path"])))
            spec["config"] = cfg
        return spec

    def _resolve_ssp_paths(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Resolve a ``~/.primer`` ``path`` in an SSP spec against ``root_dir``."""
        cfg = spec.get("config", {})
        if isinstance(cfg, dict) and "path" in cfg:
            cfg["path"] = self._resolve_path(str(cfg["path"]))
            spec["config"] = cfg
        return spec

    def _resolve_path(self, raw: str) -> Path:
        """Resolve ``~/.primer/...`` against ``root_dir``; other ``~`` paths expand, the rest pass through."""
        _tilde_primer = "~/.primer"
        if raw.startswith(_tilde_primer):
            suffix = raw[len(_tilde_primer):]  # e.g. "/workspaces"
            return self._root_dir / suffix.lstrip("/")
        return Path(raw).expanduser()

    async def _skip_all_present(self, result: BootstrapResult) -> None:
        """Report the extra-independent reserved ids as skipped without a read: the marker was stamped once they
        succeeded.
        """
        result.skipped.extend([
            RESERVED_LOCAL_WORKSPACE_PROVIDER,
            RESERVED_LOCAL_WORKSPACE_TEMPLATE,
        ])


__all__ = ["BootstrapResult", "BootstrapRunner"]
