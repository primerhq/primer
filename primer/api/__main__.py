"""Entry point: ``python -m primer.api`` runs the API with uvicorn."""

from __future__ import annotations

import logging

import uvicorn

from primer.api.app import create_app
from primer.api.config import AppConfig, uvicorn_options
from primer.common.log import configure_logging
from primer.diagnostics.restart import install_restart_signal_handler


def main() -> None:
    config = AppConfig()  # type: ignore[call-arg]
    # Same pipeline as `primer api`: without it the URL-credential filter is not installed and uvicorn's access line
    # logs webhook capability tokens.
    configure_logging(
        level=getattr(logging, config.log_level.upper()),
        json_format=config.log_json,
        file_path=config.log_file,
        log_buffer_records=config.self_repair.log_buffer_records,
    )
    app = create_app(config)
    install_restart_signal_handler()
    uvicorn.run(app, **uvicorn_options(config))


if __name__ == "__main__":  # pragma: no cover
    main()
