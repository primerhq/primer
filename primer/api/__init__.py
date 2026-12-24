"""FastAPI REST API for the primer framework.

Public surface, each imported from its own module: :func:`primer.api.app.create_app`,
:func:`primer.api.app.create_test_app` and :class:`primer.api.config.AppConfig` (DB params only; everything else lives
in storage).

Nothing is imported here: ``primer.runner`` reads the config model and must not load the server with it.
"""
