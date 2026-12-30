"""The FastAPI app factory; startup, routes, middleware and the MCP mount live in ``primer.api._app_*``.

Their names are re-exported here so ``from primer.api.app import X`` keeps working.
"""

from __future__ import annotations

import importlib
import logging

from fastapi import FastAPI

from primer.api.config import AppConfig
from primer.api.errors import register_error_handlers
from primer.api.version import API_VERSION, APP_VERSION
from primer.api.route_tools import build_generated_route_toolsets
from primer.api.registries.provider_registry import register_generated_api_toolset_ids

# Importing these registers each channel adapter factory. The SDKs are the optional ``channels`` extra: an absent one is
# skipped, and ``build_adapter`` raises ConfigError for a Channel row that names it.
for _channel_factory_mod in (
    "primer.channel.slack.factory",
    "primer.channel.telegram.factory",
    "primer.channel.discord.factory",
):
    try:
        importlib.import_module(_channel_factory_mod)
    except ModuleNotFoundError:
        logging.getLogger(__name__).debug(
            "channel platform not installed; skipping registration: %s",
            _channel_factory_mod,
        )
from primer.model.scheduler import RuntimeMode

# --- Facade re-exports: ``from primer.api.app import X`` stays valid ---------
from primer.api._app_bootstrap import (
    _bootstrap_web_fetch,
    _bootstrap_web_search,
    _build_storage_provider,
)
from primer.api._app_lifespan import _make_lifespan
from primer.api._app_mcp import (
    _make_mcp_auth_gate,
    _mcp_send_simple_response,
)
from primer.api._app_middleware import (
    _CONSOLE_CSP,
    _ConsoleStaticFiles,
    _GZipExceptMcp,
    _UI_DIR,
    _resolve_console_dist_dir,
    _resolve_ui_dir,
    _install_artifact_gate,
    _install_auth_middleware,
    _install_console_csp,
    _install_request_id,
    _install_root_redirect,
    _install_security_headers,
    _mount_console,
    _mount_metrics,
)
from primer.api._app_routes import _mount_routers
from primer.api.middleware.body_limit import BodySizeLimitMiddleware, body_limit_options


def create_app(config: AppConfig) -> FastAPI:
    """Production factory: builds the app + wires the lifespan handler."""
    # The API and the worker both boot through here: the message writers' write bound is a deployment setting.
    from primer.session.persistence import configure_write_timeout

    configure_write_timeout(config.session_message_write_timeout_seconds)

    # Swagger and ReDoc are always mounted: the API is exposed whatever the log level, and the console links to them.
    app = FastAPI(
        title="Primer Microagents Framework API",
        version=APP_VERSION,
        lifespan=_make_lifespan(config),
        contact={"name": "primer"},
        openapi_url=f"/{API_VERSION}/openapi.json",
        docs_url=f"/{API_VERSION}/docs",
        redoc_url=f"/{API_VERSION}/redoc",
    )
    # Gzip bodies of 1 KB and up; binary downloads pass through intact and WebSockets are untouched.
    app.add_middleware(_GZipExceptMcp, minimum_size=1024)
    # Inside the security-header and request-id middleware, so a 413 for an oversized body
    # still carries both; outside the routes, so it runs before FastAPI buffers the body.
    app.add_middleware(BodySizeLimitMiddleware, **body_limit_options(config.limits))
    _install_artifact_gate(app)
    _install_security_headers(app)
    _install_console_csp(app)
    _install_request_id(app)
    _install_auth_middleware(app)
    _mount_routers(app, runtime_mode=config.runtime_mode)
    # The console SPA: its config.json route must be registered before the
    # static mount so it wins the match for /console/config.json.
    _mount_console(app, docs_url=config.docs_url)
    _mount_metrics(app, config)
    _install_root_redirect(app)
    register_error_handlers(app)
    generated = build_generated_route_toolsets(
        app,
        publish_default_gates=True,
        _stable_route_graph=True,
    )
    register_generated_api_toolset_ids(set(generated.providers))
    app.state.generated_route_toolsets = generated
    return app


__all__ = ["create_app"]
