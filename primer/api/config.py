"""Application configuration loaded from env vars (and an optional TOML file).

Carries DB connection parameters (via a provider-factory shape) plus
HTTP/scheduler/worker knobs. Provider rows, toolset rows, vector-store
rows all live in storage and are managed via the API itself.

Every field has a default. The zero-config path — no env vars, no
TOML, no init args — constructs successfully and is interpreted by
``primer.api.app._build_storage_provider`` as "embedded SQLite at
``~/.primer/db/data.sqlite``".
"""

from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, PrivateAttr, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

from primer.model.except_ import ConfigError
from primer.model.provider import (
    SecretProviderConfig,
    StorageProviderConfig,
    StorageProviderType,
)
from primer.model.scheduler import (
    RuntimeMode,
    SchedulerProviderConfig,
    SchedulerProviderType,
    WorkerConfig,
)


if TYPE_CHECKING:
    from primer.workspace.local_policy import LocalWorkspacePolicy


# Headroom (extra pool connections beyond worker.concurrency) the Postgres
# worker lane needs. Each in-flight turn pins one dedicated LISTEN connection
# from the shared storage pool, and a handful of persistent LISTEN
# connections live for the whole process (scheduler session_ready +
# session_cancel, claim engine claim_ready, the yield-event listener, the
# session/chat tick forwarders, the mcp-task bridge, and workspace watchers),
# all on top of per-turn storage + rate-limiter acquires. This fixed margin
# keeps ``pool.max_size`` above ``concurrency`` by enough that raised
# concurrency cannot starve those persistent connections and block per-turn
# acquires until PoolTimeout.
_WORKER_POOL_HEADROOM = 8


class ObservabilityConfig(BaseModel):
    """Configuration for OTEL tracing + Prometheus metrics."""

    enabled: bool = True
    traces_enabled: bool = True
    metrics_enabled: bool = True
    # ``GET /metrics`` needs a signed-in admin (a session cookie, or an admin's API token as a bearer token, which is what a Prometheus
    # ``authorization`` block sends) unless this is true (architecture review A-11). The registry names workspaces, providers, profiles,
    # models, tools and workers and how busy each is. Set it only where the network already protects the port.
    metrics_public: bool = False
    trace_llm_io: bool = False
    otlp_endpoint: str | None = None
    otlp_headers: dict[str, str] = Field(default_factory=dict)
    service_name: str = "primer"
    service_namespace: str = "default"


class AuthConfig(BaseModel):
    """Cookie-based session authentication.

    ``session_secret`` priority:
    1. The session-secret env var: PRIMER_AUTH__SESSION_SECRET, the name
       the env prefix + nested delimiter bind onto this field, or the
       flat alias PRIMER_SESSION_SECRET, which AppConfig's
       ``_apply_flat_session_secret_env`` validator fills onto the same
       field. When both are set, the nested name wins; the operator owns
       rotation.
    2. system_state.session_secret column (auto-generated on first
       need by the auth layer).

    ``cookie_secure`` defaults to False so dev installs work over http.
    Production deployments behind TLS should set it True to make the
    browser refuse to send the cookie over a non-https connection."""

    enabled: bool = True
    session_secret: str | None = None
    session_ttl_days: int = 7
    cookie_name: str = "primer_session"
    cookie_secure: bool = False
    cookie_samesite: str = "lax"
    revalidate_interval_s: float = Field(
        default=5.0,
        ge=0,
        description=(
            "How often, in seconds, a connection that is still open is checked against its account (default 5; 0 turns the check off). "
            "Auth is read when a request or WebSocket opens; a terminal shell, a tap or MCP stream can outlive the account that opened it. "
            "Every request that lives longer than this is re-checked at this interval, and is closed when its user was disabled or deleted, "
            "its session epoch moved (sign-out-everywhere, a password change), its role changed, or its API token was revoked or expired."
        ),
    )


#: Seconds uvicorn waits for open connections (the console's SSE taps among them) after SIGTERM before it cancels them and lets the lifespan shutdown
#: run (worker drain, lease release, deferred flushes). Short of the default lease TTL (30 s) and of systemd's default TimeoutStopSec (90 s), so the
#: lifespan still has the rest of the orchestrator's grace period. Shared by `python -m primer.api` and `primer api` / `primer worker`.
UVICORN_GRACEFUL_SHUTDOWN_SECONDS = 10

#: Seconds uvicorn waits for a WebSocket ping's answer. The answer waits behind the data already queued on the link, so uvicorn's own 20 s closes a remote
#: workspace machine that reads at once but cannot clear the queue in 20 s. The same as primer-runner's own ping (``primer.runner.streams._PING_SECONDS``).
#: Also the terminal's: a browser that vanished is noticed after 140 s, not 40 s. Shared by both entry points, as above.
UVICORN_WS_PING_TIMEOUT_SECONDS = 120


class RequestLimitsConfig(BaseModel):
    """Request-body size caps enforced app-wide by ``BodySizeLimitMiddleware`` (FS-05).

    A body over its route's cap answers 413 problem+json, whether the client declares the size
    (Content-Length) or streams it chunked: the bytes actually received are counted. Two routes take
    legitimately big bodies and carry their own caps; every other route gets ``max_body_bytes``.
    """

    max_body_bytes: int = Field(
        default=32 * 1024 * 1024,
        gt=0,
        description=(
            "Largest request body any route accepts, in bytes (default 32 MiB). Covers JSON bodies, "
            "multipart uploads (audio transcription, collection zip import) and MCP posts."
        ),
    )
    anonymous_max_body_bytes: int = Field(
        default=1024 * 1024,
        gt=0,
        description=(
            "Largest body an ANONYMOUS (unauthenticated) request may send (default 1 MiB, review 4.4): "
            "register and login are a few KB of JSON and webhook deliveries are small events, so an "
            "unauthenticated client can no longer buffer a 128 MiB route body pre-auth. Authenticated "
            "callers keep ``max_body_bytes`` and the per-route overrides; the effective cap is the "
            "smaller of the two. Raise via PRIMER_LIMITS__ANONYMOUS_MAX_BODY_BYTES if an anonymous "
            "payload legitimately needs more."
        ),
    )
    workspace_file_max_body_bytes: int = Field(
        default=128 * 1024 * 1024,
        gt=0,
        description=(
            "Cap for PUT /v1/workspaces/{id}/files (default 128 MiB). The body is JSON, and a base64 "
            "file grows by a third on the wire, so this admits a file of roughly 96 MiB."
        ),
    )


class LocalWorkspacesConfig(BaseModel):
    """Where a workspace on a local provider may be used (ticket 01a1072f).

    A local workspace's write lock exists only inside one process, so a deployment whose API and worker are
    separate processes, or whose scheduler is Postgres (so any process may claim), must use docker or
    kubernetes workspaces, which carry their own locking.
    """

    refuse_when_distributed: bool = Field(
        default=False,
        description=(
            "Refuse to hand out a workspace on a local provider when the deployment is distributed "
            "(runtime_mode is not 'api+worker', or the scheduler is postgres). OFF by default: turn it on "
            "only after the existing local workspaces have been migrated to a docker or kubernetes "
            "provider and default_workspace_template points at one. A refused workspace fails its turn "
            "and leaves the session resumable; it is never treated as lost."
        ),
    )
    single_process: bool = Field(
        default=False,
        description=(
            "Operator assertion that exactly one process runs the API and the worker together, which the "
            "rule would otherwise refuse when the scheduler is postgres. Logged at boot and shown on "
            "/v1/health. Never set it for a deployment that may run a second replica."
        ),
    )


class SelfRepairConfig(BaseModel):
    """Self-diagnosis and repair: the in-memory diagnostic buffers and the
    upstream repository a repair targets.

    The buffers keep the newest records/spans in memory (redacted and
    capped) so the diagnostics tools can show what the process recently
    logged and traced without a file or an external collector.
    """

    upstream_repo: str = Field(
        default="primerhq/primer",
        description=(
            "The upstream primer repository a repair pull request or issue "
            "targets. Env: PRIMER_SELF_REPAIR__UPSTREAM_REPO."
        ),
    )
    log_buffer_records: int = Field(
        default=5000,
        description=(
            "How many recent log records the in-memory diagnostics buffer "
            "keeps; older records fall off the ring. Env: "
            "PRIMER_SELF_REPAIR__LOG_BUFFER_RECORDS."
        ),
    )
    span_buffer_spans: int = Field(
        default=2000,
        description=(
            "How many finished spans the in-memory diagnostics buffer keeps; "
            "older spans fall off the ring. Env: "
            "PRIMER_SELF_REPAIR__SPAN_BUFFER_SPANS."
        ),
    )


class AppConfig(BaseSettings):
    """Lightweight app-level configuration."""

    model_config = SettingsConfigDict(
        env_prefix="PRIMER_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    #: The config files this process read, resolved when read: the workspace sandbox closes them to commands.
    _config_files: tuple[Path, ...] = PrivateAttr(default=())

    def model_post_init(self, context: Any) -> None:
        if toml := os.environ.get("PRIMER_CONFIG_PATH"):
            self._config_files = (Path(toml).expanduser().resolve(),)

    # --- Home ------------------------------------------------------------
    home_dir: str = Field(
        default="~/.primer",
        description=(
            "The primer home: where the bootstrap file root lives "
            "(workspaces, vector data, seeded-provider paths). "
            "Resolved through this field by the API and CLI bootstrap "
            "roots and by the diagnostics data_dir fallback. Default "
            "~/.primer keeps the long-standing operator behavior; "
            "point e2e/browser servers elsewhere (PRIMER_HOME_DIR) so "
            "they never write into the machine owner's real home."
        ),
    )

    # --- Storage ---------------------------------------------------------
    db: StorageProviderConfig | None = Field(
        default=None,
        description=(
            "Entity-storage backend. None (default) means 'use embedded "
            "SQLite at ~/.primer/db/data.sqlite'. Set to a "
            "StorageProviderConfig with provider='postgres' (or 'sqlite' "
            "with a custom path) to override."
        ),
    )
    db_schema: str | None = Field(
        default=None,
        description=(
            "Override the Postgres schema used by the storage provider. "
            "Applies only when the backend is Postgres; has no effect on "
            "SQLite (which has no schema concept). Intended for test "
            "isolation: set PRIMER_DB_SCHEMA=<name> to place all tables "
            "in a dedicated schema so concurrent test runs don't collide."
        ),
    )
    # --- Legacy config migration -----------------------------------------
    legacy_vector_store: dict[str, Any] | None = Field(
        default=None,
        description=(
            "The legacy top-level 'vector_store' config block, captured by "
            "the loader (primer.cli._load_config) BEFORE AppConfig would "
            "silently drop it. NOT a live setting: bootstrap translates it "
            "into a persisted pgvector semantic-search provider row and "
            "logs a deprecation warning. Operators should remove the block "
            "and register providers via POST /v1/ssp instead."
        ),
    )

    # --- Secrets ---------------------------------------------------------
    secrets: SecretProviderConfig | None = Field(
        default=None,
        description=(
            "Secret provider backing secret-sourced workspace file "
            "mounts. None (default) means 'use the env-backed provider' "
            "(PRIMER_SECRET_<NAME>). Set to a SecretProviderConfig to "
            "override."
        ),
    )

    # --- Encryption at rest ----------------------------------------------
    encryption_key: SecretStr | None = Field(
        default=None,
        description=(
            "Key material for the values primer stores encrypted: the MCP OAuth tokens and client secrets. At least 16 characters, and the SAME "
            "value on every server process (the API and each worker), so a value one process sealed another opens. Env: PRIMER_ENCRYPTION_KEY. "
            "Unset, a key derived from the session secret is used and a warning is logged at start: anyone who can read the database can read "
            "the session secret too, so the values are then only obfuscated. Changing the key makes every stored value unreadable and the "
            "toolsets that held them are connected again."
        ),
    )

    # --- HTTP server -----------------------------------------------------
    host: str = Field(
        default="127.0.0.1",
        description=(
            "Bind host for uvicorn. Loopback by default (review 7.2): first "
            "registration mints an admin, so a reachable bind must be a "
            "deliberate choice. Set 0.0.0.0 (PRIMER_HOST) for a deployment "
            "that must accept connections from other hosts; the Docker "
            "entrypoint and compose set it explicitly."
        ),
    )
    port: int = Field(default=8000, description="Bind port for uvicorn.")
    public_url: str | None = Field(
        default=None,
        description=(
            "Public base URL for callbacks, such as https://primer.example.com. "
            "When unset, request-derived URLs are used where safe. Env: PRIMER_PUBLIC_URL."
        ),
    )

    advertise_url: str | None = Field(
        default=None,
        description=(
            "The address another process of THIS deployment (a worker, or another API process behind a load "
            "balancer) dials to reach this one directly (spec 2026-12-22-remote-workspace-provider-design, 5.5): "
            "RunnerMachine.owner_url. Unset, resolved_advertise_url derives it from host and port: host itself, or, "
            "when host is a wildcard bind, the address this machine uses to reach others. That default suits a single "
            "machine, Docker Compose and Kubernetes pods. Env: PRIMER_ADVERTISE_URL."
        ),
    )

    @field_validator("public_url", "advertise_url")
    @classmethod
    def _validate_base_url(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if (
            parts.scheme.lower() not in ("http", "https")
            or not parts.hostname
            or "?" in value
            or "#" in value
        ):
            raise ValueError(
                f"{info.field_name} must be an absolute http(s) URL without a query or fragment, e.g. https://primer.example.com"
            )
        return value.removesuffix("/")

    # --- Documentation site ----------------------------------------------
    docs_url: str = Field(
        default="https://primerhq.github.io/docs/",
        description=(
            "Published docs site URL the operator console's 'Docs' link "
            "points at (opened in a new tab). Defaults to the docs landing "
            "page. The docs are a standalone static site published to the "
            "primerhq GitHub Pages org; override with PRIMER_DOCS_URL if "
            "the site moves."
        ),
    )

    # --- Background execution (scheduler + worker pool) ------------------
    runtime_mode: RuntimeMode = Field(
        default=RuntimeMode.API_PLUS_WORKER,
        description=(
            "What this process should do: 'api' / 'worker' / 'api+worker'."
        ),
    )
    scheduler: SchedulerProviderConfig | None = Field(
        default=None,
        description=(
            "Scheduler backend. None (default) means 'use the in-memory "
            "scheduler' — appropriate for single-process embedded use. "
            "Set provider='postgres' for production deployments."
        ),
    )
    worker: WorkerConfig = Field(
        default_factory=WorkerConfig,
        description="Worker pool knobs (concurrency, lease TTL, etc.).",
    )
    local_workspaces: LocalWorkspacesConfig = Field(
        default_factory=LocalWorkspacesConfig,
        description=(
            "Where workspaces on a local provider may be used; see LocalWorkspacesConfig."
        ),
    )
    workspace_allow_private_url_sources: bool = Field(
        default=False,
        description=(
            "Let a workspace template's kind=url file source fetch from private and loopback addresses (refused by "
            "default, with link-local and the other non-global ranges: the platform fetches the URL, so any template author could "
            "otherwise read an internal endpoint). Link-local and cloud-metadata addresses (169.254.0.0/16, fe80::/10, "
            "169.254.169.254, fd00:ec2::254) stay refused even when this is on. Turn it on only when every "
            "template author is trusted with the platform's network position, e.g. a deployment seeding workspaces "
            "from an internal file server, or the e2e suite. The same switch covers the OAuth endpoints an MCP server names on "
            "another host than its own (its protected-resource and authorization-server metadata, token, registration and revocation "
            "URLs): refused on such addresses by default, private and loopback ones allowed when this is on (never link-local or metadata). "
            "Env: PRIMER_WORKSPACE_ALLOW_PRIVATE_URL_SOURCES."
        ),
    )

    limits: RequestLimitsConfig = Field(
        default_factory=RequestLimitsConfig,
        description="Request-body size caps; see RequestLimitsConfig.",
    )

    # --- Self-repair ------------------------------------------------------
    self_repair: SelfRepairConfig = Field(
        default_factory=SelfRepairConfig,
        description=(
            "Self-diagnosis and repair: the in-memory diagnostic buffers and "
            "the upstream repository; see SelfRepairConfig."
        ),
    )

    # --- MCP toolset stdio safety ----------------------------------------
    mcp_stdio_allowed_commands: list[str] | None = Field(
        default=None,
        description=(
            "Safelist of executable names that an MCP Toolset with "
            "transport='stdio' is allowed to launch. None disables the "
            "check."
        ),
    )

    # --- Outbound request guard (SSRF) -----------------------------------
    egress_allow: list[str] = Field(
        default_factory=list,
        description=(
            "Internal targets the agent web tools (http_request, web_fetch's "
            "local adapter, download) may reach. Every "
            "other loopback, private (RFC1918), link-local (incl. cloud "
            "metadata 169.254.169.254), CGNAT, ULA, multicast or reserved "
            "address is refused, on every redirect hop. Each entry is a CIDR "
            "('10.20.0.0/16'), a single IP, or an exact host name "
            "('registry.internal'). Empty by default. Env: "
            "PRIMER_EGRESS_ALLOW as a JSON list."
        ),
    )

    @field_validator("egress_allow")
    @classmethod
    def _validate_egress_allow(cls, v: list[str]) -> list[str]:
        from primer.common.netguard import parse_egress_allow

        parse_egress_allow(v)
        return v

    # --- Workspace probe -------------------------------------------------
    workspace_probe_interval_seconds: float = Field(
        default=30.0,
        description=(
            "How often the workspace probe loop pings each running "
            "workspace."
        ),
    )

    # --- Subprocess timeout ----------------------------------------------
    subprocess_timeout_seconds: float = Field(
        default=120.0,
        description=(
            "Maximum wall-clock seconds allowed for any git or init_command "
            "subprocess spawned by the local workspace backend. "
            "A hung ``git`` (e.g. waiting on index.lock or NFS) or a "
            "runaway init_command will be killed after this deadline and "
            "``SubprocessTimeoutError`` is raised, releasing the workspace "
            "commit lock. Override via ``PRIMER_SUBPROCESS_TIMEOUT_SECONDS`` "
            "or ``subprocess_timeout_seconds:`` in config.yaml."
        ),
    )


    # --- Session message log ----------------------------------------------
    session_message_write_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        allow_inf_nan=False,
        description=(
            "How long a write of session message records may stay unanswered by the workspace, counted from the moment the request is "
            "sent (the wait for the session's messages lock, which a turn persist holds across its git commit, is not counted, up to "
            "four times this value in all), before the writer abandons the batch and closes. An abandoned batch is lost from the "
            "transcript for good (counted in message_write_abandoned_total, logged with its seq range) and the turn's exit lands "
            "without it, so a workspace whose runtime connection dropped no longer holds a turn's exit for ever. A reconnect after a "
            "pod reschedule counts as not answering: raise this where reschedules are slow. Override via "
            "``PRIMER_SESSION_MESSAGE_WRITE_TIMEOUT_SECONDS``."
        ),
    )

    # --- Bootstrap -------------------------------------------------------
    auto_bootstrap: bool = Field(
        default=True,
        description=(
            "If True (default), run the first-boot auto-bootstrap on "
            "lifespan start when system_state.bootstrap_completed_at IS NULL. "
            "Set to False to skip auto-bootstrap and provision providers "
            "manually via the API or 'primer init'."
        ),
    )

    default_workspace_template: str = Field(
        default="local-default",
        description=(
            "Workspace template the seed materialises the default workspace "
            "(prime) from, at boot and on POST /v1/setup/seed. A deployment "
            "whose pods are ephemeral must "
            "point this at a template on a durable provider (e.g. "
            "k3s-default): the reserved local-default template puts the "
            "workspace on the API pod's own disk, which a k8s install "
            "loses at the first pod replacement."
        ),
    )

    event_retention_days: int = Field(
        default=30,
        description=(
            "Days of platform event-log history the retention pruner "
            "keeps. Rows behind every active subscription cursor AND "
            "older than this are deleted daily."
        ),
    )

    session_retention_days: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Days an ENDED session is kept after it ended; a leader-elected sweeper then deletes it (its slot, canvas, thread mappings and "
            "peer-message ledger with it) in bounded batches. Unset (the default): no session is ever deleted by age. Env: "
            "PRIMER_SESSION_RETENTION_DAYS."
        ),
    )

    webhook_delivery_retention_days: int = Field(
        default=30,
        ge=1,
        description=(
            "Days a completed webhook delivery is kept after it reaches done "
            "or failed. A leader-elected pruner deletes older terminal rows in "
            "bounded batches; pending and recovery-eligible rows are never "
            "deleted. Env: PRIMER_WEBHOOK_DELIVERY_RETENTION_DAYS."
        ),
    )

    event_dispatch_poll_seconds: float = Field(
        default=5.0,
        description=(
            "Event dispatcher poll fallback interval. The events_appended "
            "bus hint wakes it sooner; this bounds staleness when the "
            "hint is lost."
        ),
    )

    event_dispatch_batch: int = Field(
        default=200,
        description="Events read per dispatcher batch per subscription.",
    )

    event_sink_max_failures: int = Field(
        default=5,
        description=(
            "Consecutive sink failures on one event before the "
            "dispatcher skips it with an error log."
        ),
    )

    # --- Observability ---------------------------------------------------
    observability: ObservabilityConfig = Field(
        default_factory=ObservabilityConfig,
        description=(
            "OTEL tracing + Prometheus metrics configuration. "
            "Set enabled=False to disable all observability overhead."
        ),
    )

    # --- Auth ------------------------------------------------------------
    auth: AuthConfig = Field(
        default_factory=AuthConfig,
        description=(
            "Cookie-based session auth. Single-user in v1; the first "
            "POST /v1/auth/register creates the operator account. "
            "Subsequent boots require login. Set auth.enabled=False to "
            "disable the middleware entirely (development only)."
        ),
    )

    # --- Misc ------------------------------------------------------------
    log_level: Literal["debug", "info", "warning", "error"] = Field(
        default="info",
        description=(
            "Log level for application + uvicorn access logs. ``info`` by "
            "default (review 7.7): the same default the container entrypoint "
            "and config.example.yaml use, so pip and image installs agree."
        ),
    )
    log_file: Path | None = Field(
        default=None,
        description=(
            "If set, application logs are written to this file (rotated). "
            "None keeps stdout/stderr behaviour."
        ),
    )
    log_json: bool = Field(
        default=True,
        description=(
            "True (default) emits one JSON object per log line. "
            "False uses a human-readable single-line formatter."
        ),
    )

    def local_workspace_policy(self) -> "LocalWorkspacePolicy":
        """The local-workspace policy this process's topology and config give (ticket 01a1072f)."""
        from primer.workspace.local_policy import LocalWorkspacePolicy

        return LocalWorkspacePolicy.from_topology(
            runtime_mode=self.runtime_mode,
            scheduler_provider=(
                self.scheduler.provider if self.scheduler is not None else None
            ),
            enforce=self.local_workspaces.refuse_when_distributed,
            single_process=self.local_workspaces.single_process,
        )

    @model_validator(mode="after")
    def _apply_flat_session_secret_env(self) -> "AppConfig":
        """Honour PRIMER_SESSION_SECRET, the flat name the docs promise.

        env_prefix + env_nested_delimiter bind only PRIMER_AUTH__SESSION_SECRET
        onto ``auth.session_secret``; the flat name was silently dropped
        (extra="ignore"). It fills the field only when nothing else set it,
        so init args / YAML and the nested env name keep winning.
        """
        if self.auth.session_secret is None:
            flat = os.environ.get("PRIMER_SESSION_SECRET")
            if flat:
                self.auth.session_secret = flat
        return self

    @model_validator(mode="after")
    def _validate_worker_pool_headroom(self) -> "AppConfig":
        """Reject a Postgres worker lane whose pool can't cover its concurrency.

        When this process runs the worker pool on the Postgres scheduler/bus
        lane, a few connections are held for the life of the process from the
        SAME storage pool the turns draw from (the event bus's shared LISTEN,
        the claim-wake and the session-cancel watchers; no turn pins one), and
        every running turn draws short-lived connections from that pool for
        its storage, lease and rate-limiter calls. A worker can run up to
        2 x ``worker.concurrency`` turns while some wait on a provider limit
        (``_OVERCOMMIT_FACTOR`` in worker/pool.py). If ``db.config.pool.max_size``
        is below ``worker.concurrency + _WORKER_POOL_HEADROOM`` a busy process
        exhausts the pool: acquires block for ``acquire_timeout`` (30s) then
        fail with a saturated-pool ``ProviderError``, stalling turns (arch
        review A-I2). Fail fast at startup with a clear message instead of
        degrading silently under load.

        The guard only fires on the Postgres lane with a Postgres storage
        pool; the in-memory scheduler/bus (single-process / SQLite) has no
        such pool and is unaffected.
        """
        runs_worker = self.runtime_mode in (
            RuntimeMode.WORKER, RuntimeMode.API_PLUS_WORKER,
        )
        postgres_lane = (
            self.scheduler is not None
            and self.scheduler.provider == SchedulerProviderType.POSTGRES
        )
        db_is_postgres = (
            self.db is not None
            and self.db.provider == StorageProviderType.POSTGRES
        )
        if not (runs_worker and postgres_lane and db_is_postgres):
            return self
        pool = getattr(self.db.config, "pool", None)
        if pool is None:
            return self
        required = self.worker.concurrency + _WORKER_POOL_HEADROOM
        if pool.max_size < required:
            raise ConfigError(
                f"db.config.pool.max_size ({pool.max_size}) is too small for "
                f"worker.concurrency ({self.worker.concurrency}) on the "
                f"Postgres worker lane: a few connections are held for the "
                f"life of the process (the event bus's shared LISTEN, the "
                f"claim-wake and session-cancel watchers), and every running "
                f"turn draws short-lived connections from the same pool for "
                f"its storage, lease and rate-limiter calls (a worker can run "
                f"up to 2 x worker.concurrency turns while some wait on a "
                f"provider limit), so db.config.pool.max_size must be >= "
                f"worker.concurrency + {_WORKER_POOL_HEADROOM} (= {required}); "
                f"size it toward 2 x worker.concurrency + {_WORKER_POOL_HEADROOM} "
                f"for a busy worker. Raise db.config.pool.max_size or lower "
                f"worker.concurrency."
            )
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Source priority: init args > env > TOML > .env > secrets file.

        TOML path is read from ``$PRIMER_CONFIG_PATH`` at instantiation
        time. The CLI's YAML loader feeds its parsed dict through
        ``init_settings`` so a CLI-supplied YAML wins over env vars.
        """
        toml_path = os.environ.get("PRIMER_CONFIG_PATH") or None
        sources: list[PydanticBaseSettingsSource] = [init_settings, env_settings]
        if toml_path is not None:
            sources.append(TomlConfigSettingsSource(settings_cls, toml_file=toml_path))
        sources.extend([dotenv_settings, file_secret_settings])
        return tuple(sources)


def _outbound_address() -> str:
    """The address this machine uses to reach others, or its host name when it has no route."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            # connect on UDP sends no packet; 192.0.2.1 is a documentation address (RFC 5737).
            udp.connect(("192.0.2.1", 9))
            return udp.getsockname()[0]
    except OSError:
        return socket.gethostname()


def resolved_advertise_url(config: AppConfig) -> str:
    """The address another process of this deployment dials to reach this one (spec 5.5).

    ``advertise_url`` when set. Otherwise ``host`` itself, because that is where this process listens; a wildcard
    bind cannot be dialled, so it becomes the address this machine uses to reach others (not the host name, which
    another Kubernetes pod cannot resolve).
    """
    if config.advertise_url is not None:
        return config.advertise_url
    host = config.host
    if host in {"0.0.0.0", "::", ""}:
        host = _outbound_address()
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{config.port}"


def local_url(config: AppConfig) -> str:
    """The address this process reaches itself on (spec 5.5): loopback for a wildcard bind, else its own host.

    Some machines (a company VPN on a Mac) cannot reach their own outside address, so a process that holds a
    machine's connection dials itself here, not on the address it advertises.
    """
    host = {"0.0.0.0": "127.0.0.1", "": "127.0.0.1", "::": "::1"}.get(config.host, config.host)
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{config.port}"


__all__ = ["AppConfig", "ObservabilityConfig", "RequestLimitsConfig", "local_url", "resolved_advertise_url"]
