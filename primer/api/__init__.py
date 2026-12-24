"""FastAPI REST API for the primer framework.

Public surface, each imported from its own module:

* :func:`primer.api.app.create_app`: production factory.
* :func:`primer.api.app.create_test_app`: test factory.
* :class:`primer.api.config.AppConfig`: env-var-driven configuration (DB params only;
  everything else lives in storage).

Nothing is imported here: the machine program (``primer.runner``) reads the configuration model and must not load the
server with it.

See ``docs/superpowers/specs/2026-05-08-rest-api-foundation-design.md``
for the surrounding design.
"""
