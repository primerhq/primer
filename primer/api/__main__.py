"""Entry point: ``python -m primer.api`` runs the API with uvicorn."""

from __future__ import annotations

import logging

import uvicorn

from primer.api.app import create_app
from primer.api.config import UVICORN_GRACEFUL_SHUTDOWN_SECONDS, UVICORN_WS_PING_TIMEOUT_SECONDS, AppConfig
from primer.common.log import configure_logging
from primer.diagnostics.restart import install_restart_signal_handler


def main() -> None:
    config = AppConfig()  # type: ignore[call-arg]
    # Same pipeline as `primer api` (primer.cli._apply_logging): without it
    # the URL-credential filter is never installed and uvicorn's access
    # line logs webhook capability tokens.
    configure_logging(
        level=getattr(logging, config.log_level.upper()),
        json_format=config.log_json,
        file_path=config.log_file,
        log_buffer_records=config.self_repair.log_buffer_records,
    )
    app = create_app(config)
    install_restart_signal_handler()
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        log_level=config.log_level,
        timeout_graceful_shutdown=UVICORN_GRACEFUL_SHUTDOWN_SECONDS,
        ws_ping_timeout=UVICORN_WS_PING_TIMEOUT_SECONDS,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
