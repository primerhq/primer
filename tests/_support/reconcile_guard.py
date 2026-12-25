"""A guard for the tests whose storage fakes sit under the workspace-lost session reconcile.

``reconcile_sessions_to_workspace_lost`` is best-effort: a query it cannot make is logged and swallowed, and so are a
patch that raises and a refusal whose re-read fails. That is right in production and wrong in a test: a storage fake
that cannot answer the reconcile the way a backend does turns it into a quiet no-op and the caller-level test passes for
the wrong reason. Import ``reconcile_query_must_not_fail`` into a test module and it fails any test in it during which
``primer.workspace.session_reconcile`` logged at ERROR or above (the check itself is :func:`reconcile_error_records`).
Tests that fail the query ON PURPOSE do not import it.
"""

from __future__ import annotations

import logging

import pytest


def reconcile_error_records(records) -> list:
    """The session_reconcile ERROR records in *records* (a caplog record list):
    every record at ERROR or above logged by ``primer.workspace.session_reconcile``.
    Non-empty means the reconcile swallowed an error, and the test's storage fake
    does not behave like a backend."""
    return [
        record for record in records
        if record.name.startswith("primer.workspace.session_reconcile")
        and record.levelno >= logging.ERROR
    ]


@pytest.fixture(autouse=True)
def reconcile_query_must_not_fail(caplog):
    yield
    errors = reconcile_error_records(caplog.records)
    assert not errors, (
        "the session reconcile logged an ERROR and swallowed it: the storage fake in this test does not behave like a backend\n" + caplog.text
    )
