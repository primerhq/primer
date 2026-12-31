"""Storage provider configuration (postgres, sqlite); ``PoolConfig`` and ``_PostgresBaseConfig`` are reused by the
vector configs.
"""

from __future__ import annotations

from pathlib import Path
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, PositiveInt, SecretStr, model_validator


class StorageProviderType(str, Enum):
    """Supported Storage provider backends."""

    POSTGRES = "postgres"
    SQLITE = "sqlite"


class PoolConfig(BaseModel):
    """Connection pool settings shared by Postgres-backed providers.

    Maps onto asyncpg's :func:`asyncpg.create_pool` parameters, except the
    ``tcp_keepalive_*`` fields: asyncpg has no keepalive option, so those are
    applied to every new connection's socket by the pool's ``init`` hook
    (:mod:`primer.storage._pg_pool`). ``max_lifetime`` is accepted but NOT
    enforced (see its description).
    Defaults are tuned for a small-to-medium application; large
    deployments should raise ``max_size`` to match expected concurrency.
    """

    min_size: PositiveInt = Field(
        default=1,
        description="Minimum number of connections kept open in the pool.",
    )
    max_size: PositiveInt = Field(
        default=25,
        description=(
            "Maximum number of connections the pool will open. asyncpg opens "
            "connections lazily up to this ceiling and closes idle ones, so a "
            "high ceiling costs nothing for a quiet process. The default "
            "accounts for a worker/coordinator process, which pins several "
            "long-lived LISTEN connections from this same pool (scheduler "
            "session_ready + session_cancel, claim engine claim_ready, and one "
            "per event-bus subscriber: yield listener, session/chat tick "
            "forwarders, mcp-task bridge, watchers) on top of per-turn storage "
            "and rate-limiter acquires at worker concurrency. When too low, "
            "those listeners starve the per-turn acquires and a turn blocks on "
            "pool.acquire. Large deployments should raise this to match "
            "expected concurrency."
        ),
    )
    acquire_timeout: float = Field(
        default=30.0,
        gt=0,
        description="Seconds a caller will wait to acquire a connection before raising.",
    )
    max_idle: float = Field(
        default=300.0,
        gt=0,
        description="Seconds an idle connection may stay in the pool before being closed.",
    )
    max_lifetime: float = Field(
        default=3600.0,
        gt=0,
        description=(
            "NOT ENFORCED. Accepted so that a saved config which sets it still "
            "validates, but nothing reads it. asyncpg has no maximum connection "
            "age, and an age limit could only ever recycle idle pooled "
            "connections (which max_idle already closes), never the LISTEN "
            "connections a worker holds checked out for its whole life. Leave "
            "it at its default: a non-default value logs one warning when the "
            "pool is created."
        ),
    )
    tcp_keepalive_idle_seconds: int = Field(
        default=60,
        ge=0,
        le=32767,
        description=(
            "Seconds a pooled connection may sit idle before the kernel starts "
            "sending TCP keepalive probes on it. 0 turns keepalive off; the "
            "maximum is 32767 (the Linux limit). An idle "
            "connection (above all a LISTEN connection, which a worker holds "
            "for its whole life) sends no packets, so when its peer vanishes "
            "without a FIN or RST (a conntrack or NAT idle timeout, a network "
            "partition) nothing ever notices and the watcher on it stays deaf "
            "for good. The probes make that an ordinary connection loss within "
            "idle + interval * count seconds (90 with the defaults), and they "
            "also keep a NAT or conntrack entry alive (kube-proxy expires "
            "idle ones after 24 hours). Applied through an asyncpg pool init "
            "hook, because asyncpg has no keepalive option. On a platform "
            "without the socket options it is skipped with one warning."
        ),
    )
    tcp_keepalive_interval_seconds: PositiveInt = Field(
        default=10,
        le=32767,
        description=(
            "Seconds between TCP keepalive probes once the idle time has "
            "passed with no answer. At most 32767 (the Linux limit). Ignored "
            "when tcp_keepalive_idle_seconds is 0."
        ),
    )
    tcp_keepalive_count: PositiveInt = Field(
        default=3,
        le=127,
        description=(
            "Unanswered TCP keepalive probes after which the connection is "
            "declared dead. At most 127 (the Linux limit). Ignored when "
            "tcp_keepalive_idle_seconds is 0."
        ),
    )

    @model_validator(mode="after")
    def _validate_sizes(self) -> "PoolConfig":
        if self.max_size < self.min_size:
            raise ValueError(
                f"max_size ({self.max_size}) must be >= min_size ({self.min_size})"
            )
        return self


class _PostgresBaseConfig(BaseModel):
    """Common Postgres connection fields shared by every Postgres-backed provider.

    Note ``db_schema`` rather than ``schema`` -- ``schema`` would shadow
    Pydantic's deprecated ``BaseModel.schema()`` method.
    """

    hostname: str = Field(
        ...,
        min_length=1,
        description="Postgres host (e.g. 'db.internal' or '127.0.0.1').",
    )
    port: int = Field(
        default=5432,
        ge=1,
        le=65535,
        description="Postgres TCP port.",
    )
    username: str = Field(
        ...,
        min_length=1,
        description="Postgres role to authenticate as.",
    )
    password: SecretStr = Field(
        ...,
        description="Password for the role.",
    )
    database: str = Field(
        ...,
        min_length=1,
        description="Database name to connect to.",
    )
    db_schema: str = Field(
        default="public",
        min_length=1,
        description=(
            "Postgres schema where tables and indexes are created. Renamed "
            "from 'schema' to avoid shadowing Pydantic's BaseModel.schema()."
        ),
    )
    pool: PoolConfig = Field(
        default_factory=PoolConfig,
        description="Connection pool settings.",
    )
    # No default: unset leaves the driver's own choice, so an operator's PGSSLMODE still counts.
    tls: Literal["disable", "prefer", "require", "verify-full"] | None = Field(
        default=None,
        description=(
            "How the connection is encrypted: 'disable', 'prefer' (when the server offers it), 'require', or "
            "'verify-full' (required, and the server's certificate and name are checked). Unset: the PGSSLMODE "
            "variable when it is set, else 'prefer'."
        ),
    )
    tls_ca: str | None = Field(
        default=None,
        description=(
            "The CA that signs the server's certificate, as PEM text or the path of a file. Used with tls "
            "'verify-full', which takes the system's CAs when this is unset."
        ),
    )

    @model_validator(mode="after")
    def _validate_tls_ca(self) -> "_PostgresBaseConfig":
        # An empty one is unset: a compose file often passes an empty variable.
        if self.tls_ca and self.tls != "verify-full":
            raise ValueError("tls_ca is used with tls 'verify-full': set that, or leave tls_ca out")
        return self


class PostgresConfig(_PostgresBaseConfig):
    """Connection settings for the plain Postgres Storage provider.

    No vector extensions required; suitable for the generic CRUD +
    predicate-search :class:`Storage` interface backed by JSONB tables.
    """


class SqliteConfig(BaseModel):
    """Connection settings for the embedded SQLite Storage provider.

    Single-file backend. aiosqlite serialises queries through one
    connection so we expose no pool knobs. WAL mode is the
    recommended default — concurrent readers + single writer.
    """

    path: Path = Field(
        ...,
        description=(
            "Filesystem path to the SQLite database file. Parent "
            "directories are created on demand at initialize() "
            "time. Use a '.sqlite' or '.db' extension by convention."
        ),
    )
    busy_timeout_ms: int = Field(
        default=5000,
        ge=0,
        description=(
            "PRAGMA busy_timeout in milliseconds — how long to wait "
            "when another writer holds the lock before raising "
            "SQLITE_BUSY. 5000 is generous for embedded use."
        ),
    )
    synchronous: Literal["off", "normal", "full"] = Field(
        default="normal",
        description=(
            "PRAGMA synchronous mode. 'normal' is the WAL-recommended "
            "default (one fsync per checkpoint). 'full' = one fsync "
            "per transaction. 'off' = no fsync (risk DB corruption "
            "on power loss)."
        ),
    )
    journal_mode: Literal["wal", "delete", "truncate", "memory"] = Field(
        default="wal",
        description=(
            "PRAGMA journal_mode. 'wal' is the recommended default. "
            "'memory' is for ephemeral test DBs only."
        ),
    )


class StorageProviderConfig(BaseModel):
    """Top-level Storage provider configuration -- discriminated by ``provider``."""

    provider: StorageProviderType = Field(
        ...,
        description="Which Storage backend to use.",
    )
    config: PostgresConfig | SqliteConfig = Field(
        ...,
        description="Backend-specific connection settings; must match ``provider``.",
    )

    @model_validator(mode="after")
    def _validate_config_matches(self) -> "StorageProviderConfig":
        if self.provider == StorageProviderType.POSTGRES and not isinstance(
            self.config, PostgresConfig
        ):
            raise ValueError(
                "provider='postgres' requires a PostgresConfig in 'config'"
            )
        if self.provider == StorageProviderType.SQLITE and not isinstance(
            self.config, SqliteConfig
        ):
            raise ValueError(
                "provider='sqlite' requires a SqliteConfig in 'config'"
            )
        return self
